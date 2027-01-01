# Tests against the real Discord

This program runs the library with two bots in a real server. It breaks their connections on purpose, looks whether the library
recovers, and compares what Discord does with what is known about it.

## What it needs

- The library's dependencies: `pip install -e .[voice]`. For the voice scenarios also the Opus library (on Windows it comes
  with discord.py). Without them these scenarios aren't run, and the output says so.
- Two bots with all three privileged intents, and a file with the token for each.
- A test server where both bots are administrators.

## Running it

From the root of the repository, with `PYTHONPATH` set to it (in PowerShell `$env:PYTHONPATH = '.'`):

```sh
export PYTHONPATH=.
python tests/live --list
python tests/live --bot-a ../a.txt --bot-b ../b.txt --server 123            # everything but "interactive"
python tests/live --bot-a ../a.txt --bot-b ../b.txt --server 123 gateway    # all that begin with "gateway."
python tests/live --bot-a ../a.txt --bot-b ../b.txt --server 123 long-run --minutes 120 --seed 7
python tests/live --bot-a ../a.txt --bot-b ../b.txt --server 123 interactive
```

`PYTHONPATH` decides which library is tested. To compare two of them, run the same command with `PYTHONPATH` set to another
checkout. The first line of the output says which library and commit it was.

A full run takes about 16 minutes plus `--minutes` (10 by default) and needs 37 logins of the first bot and 11 of the second
one. The program first reads how many logins Discord still allows, says how many it needs, and refuses to use more than half
of what is left. A run can need more than it says if a scenario fails.

`interactive` needs a person who presses the buttons and uses the commands that it posts in `text-1`. The person has to be an
administrator of the server. The scenario replaces the first bot's commands in the test server, so it refuses to run if there are
any, and deletes its own at the end. The bot's commands for all servers stay as they are.

## What it does in the server

It creates a category `live-tests-…` with two text and two voice channels, uses only these, and deletes them at the end, also
after an error or Ctrl+C. If the process is killed or the computer goes down, delete the category by hand.

Other people and bots can be in the server:

- Only administrators see the channels and can join them. Other bots don't get the messages unless they are administrators.
- Events from other servers, other channels and other people are ignored. The program moves and disconnects only its own two bots.
- The most at once are 12 messages, 8 webhook messages and 12 changes of a reaction. The library may get a few 429s for them.
  Nothing tries to reach the limit for all requests of a bot or the one for invalid requests.
- The bots ask only for the members of the test server, also if they are in other servers.

The bots go offline and online many times. Don't use them for something else meanwhile.

## Results

Each scenario ends in one of these:

- `passed`.
- `failed`: the library did not do what the scenario expects, or left tasks, threads or sockets behind.
- `differs`: Discord behaved differently than `assumptions.py` says. The output names the assumption and the models for which it
  matters.

These scenarios are known to fail as long as the pull requests next to them aren't merged:

| Scenario | What the library does | Fixed by |
| --- | --- | --- |
| `voice.new-session` | It forgets its voice clients when a new session begins. Until the bug in the next row is fixed, the scenario fails earlier because of that one. | [#237](https://github.com/zacker150/discord.py/pull/237) |
| `voice.play`, `voice.moves`, `voice.reordered`, `voice.faults`, `voice.new-session`, `dave.rejoin`, `long-run` | It sends no audio in encrypted calls with davey 0.2. | [#43](https://github.com/zacker150/discord.py/pull/43) |
| `voice.faults` | The audio sometimes ends for good when the voice connection is lost: 5 of 127 times without encryption, on the fake. | [#110](https://github.com/zacker150/discord.py/pull/110) |
| `voice.moves`, `long-run` | After two moves in a row the voice client keeps the wrong channel. | [#51](https://github.com/zacker150/discord.py/pull/51) |
| `gateway.resume-url-503` | At the default gateway it asks for another compression than it expects. | [#154](https://github.com/zacker150/discord.py/pull/154) |
| `gateway.dead-resume-url` | It tries a dead resume URL for ever. | [#168](https://github.com/zacker150/discord.py/pull/168) |
| `gateway.close-codes` | It resumes after 4007 and 4009, and stays open after 4014. | [#170](https://github.com/zacker150/discord.py/pull/170), [#157](https://github.com/zacker150/discord.py/pull/157) |
| `gateway.close-during-reconnect` | `start()` goes on waiting after `close()`. | [#169](https://github.com/zacker150/discord.py/pull/169) |
| `gateway.reopen` | It closes with 4000 instead of 1000, and can't start again after `clear()`. | [#153](https://github.com/zacker150/discord.py/pull/153), [#179](https://github.com/zacker150/discord.py/pull/179) |
| `members.chunking` | `chunk()` waits for ever after RATE_LIMITED. | [#94](https://github.com/zacker150/discord.py/pull/94) |

The exit code is 1 if something failed, 2 if the program could not start and 130 after Ctrl+C. `results/` has a folder for each
run, with `summary.txt` and one trace for each scenario: a JSON object per line, with the time in seconds since the scenario
began. The traces hold no tokens, message texts of other people, addresses or paths. IDs are replaced by short names.

## How it works

`proxy.py` stands between the library and Discord for the gateway, the voice websocket and voice UDP. It can cut a connection,
close it with a code, stall it in either direction, delay or reorder messages and packets, and refuse new connections. The
library itself isn't changed: the program wraps `HTTPClient.ws_connect` of its clients, and keeps them from loading the members of
other servers. In `long-run` it also shortens the pauses between attempts to reconnect. From the proxy to Discord the
connections use TLS with the usual certificate checks. HTTP requests don't go through the proxy.

The program's own tests run every scenario against a small fake of Discord on 127.0.0.1, which answers as the real one was
measured to. A plain `pytest` doesn't collect them:

```sh
pytest tests/live -o python_files='check_*.py'
```

The scenarios that are known to fail are listed in `check_scenarios.py` too, as `KNOWN`, with what they print. Their tests are
expected to fail in exactly this way (`xfail`). When a fix is merged, they fail for real until the scenario is removed from `KNOWN`
and from the table above. Those in `SOMETIMES` depend on a race in the library, so they may pass too. The voice scenarios also run
without encryption, which shows what comes after a bug in the encryption.

## Assumptions

What is known about Discord, from its documentation and from measurements. A scenario says `differs` if Discord does something
else. The table comes from `assumptions.py`; `python tests/live/assumptions.py` prints it. The second column names the TLA+ models
for which it matters: folders in `specs/`, unless a model isn't merged yet.

| Assumption about Discord | Models | Checked by | Not checked, or only in part |
| --- | --- | --- | --- |
| Discord accepts a RESUME at the default gateway, so a session can go on when its resume URL is dead. | gateway-client, shard-supervisor | gateway.resume-at-default | - |
| Discord replays the missed events, then sends RESUMED. | ready-chunking | gateway.resume | - |
| Close codes 1000 and 1001 from the client end the session. After 4000 or a lost connection it goes on. | gateway-client | gateway.sessions | - |
| Discord answers a RESUME of a session that is gone with INVALID_SESSION. | gateway-client | gateway.sessions | - |
| Discord answers a RESUME with a sequence number that is too high with INVALID_SESSION, not with close code 4007. The session can still be resumed with the right number. | gateway-client | gateway.sessions | - |
| After close code 4009 Discord wants a new session. The documentation says that the session timed out then. | gateway-client, shard-supervisor | gateway.close-codes | Only the library's side, with a 4009 from the proxy. An old session gets INVALID_SESSION, and nothing is known that makes Discord send 4009. |
| Discord answers a RESUME whose session ID is null with INVALID_SESSION, not with close code 4002. | gateway-client, shard-supervisor | gateway.sessions | - |
| Discord compresses payloads after an IDENTIFY with `compress: true` if the URL asks for no compression. | gateway-client | gateway.sessions | - |
| Resuming elsewhere than at the resume URL leads to more disconnects. | gateway-client | - | Discord documents it without a number. It would take days with many sessions to measure. |
| Discord closes a connection that sends more than 120 messages in 60 s. | gateway-client, gateway-limiter | - | Checking it means breaking the limit on purpose. Tried once with 219 voice state updates: the connection was still open 5 s later. Whether these count isn't known. |
| A bot may IDENTIFY once in 5 s (`max_concurrency` is 1), so the shards of one bot start one after the other. | shard-supervisor | shards.drops | - |
| Discord answers a request for all members with chunks that arrive in order on one connection. | ready-chunking | members.chunking | The order only shows in a server with more than 1000 members. |
| Discord allows one request for all members per server in 30 s. It answers another one with RATE_LIMITED. | ready-chunking | members.chunking | - |
| A request for members can get lost if the connection breaks before the answer. Nobody has observed it. | ready-chunking | members.lost-request | One try per run. That it wasn't lost once doesn't show that it can't be. |
| A chunk may be older than an event that came before it. | ready-chunking | - | Somebody would have to join or change in the same moment, and two bots can't do that. |
| The state event of a join or a move came before the server event whenever it was measured. Discord promises no order, so both have to work. | voice-client-api, dave-session | voice.moves, voice.events | The order is written down each time and not compared. voice.reordered makes both orders happen. |
| State events arrive in the order in which things happened, and so do server events. A leave doesn't overtake them. | voice-client-api | voice.events | - |
| A move to another channel brings one state event and one server event. Two moves in a row can bring a single server event. | voice-client-api | voice.moves | Two moves in a row are only written down, because it depends on the timing. |
| Joining the channel the bot is in already brings a state event but no server event. | voice-client-api | voice.events | - |
| Leaving when the bot isn't in voice brings nothing. | voice-client-api | voice.events | - |
| After a move Discord closes the old voice websocket: with 4014 if somebody stays in the old channel, else with 4022. | voice-client-api | voice.moves | 4014 is compared. The other codes are only written down, because it depends on the timing which of them come. |
| A server event can come without an endpoint, and another one follows. | voice-client-api | - | It happens when a voice server fails. A bot can't cause that. |
| If the bot keeps asking, an answer to IP discovery gets through. | socket-reader | voice.play | - |
| The voice server follows the protocol text: a change is announced, both sides get ready, then it is executed. | dave-session | dave.rejoin | - |
| The external sender is the same for a whole voice connection. It may come before the session description. | dave-session | dave.rejoin | - |
| The server adds a client again when it sends a new key package. | dave-session | dave.rejoin | - |
| Proposals go only to clients that the server counts as members, or to all before the first group exists. | dave-session | dave.rejoin | - |
| After it announced a new group, the server doesn't use a key package from before. | dave-session | - | The server doesn't say which key package it used, and only an upgrade in mid-call would show it. |
| What the server does with a key package that arrives while an earlier one is committed: revoke or finish the old one. | dave-session | - | It takes two key packages within one round trip, with a commit between them. That can't be timed from outside. |
| When the state event of a move is late, the server tries to add the client at most twice before it arrives. | dave-session | - | The server's delays can't be controlled from outside. |
| A call is downgraded with a numbered transition, and upgraded with a new epoch and another one. | dave-session | - | It needs a client without DAVE in the call. The library always offers DAVE. |
| Sending messages and all requests with the token of a webhook have a limit that comes back one request at a time: every 1 s and 0.4 s. `X-RateLimit-Remaining` is the number of these steps that fit into the limit besides `X-RateLimit-Reset-After`. | http-ratelimit, webhook-ratelimit | http.burst, webhooks.burst | Other routes have windows with a fixed end. None of them is compared. |
| In such a bucket `X-RateLimit-Reset` is the time when all requests are free. Each accepted request moves it on by one step, so the replies to a burst name different ends. | http-ratelimit, webhook-ratelimit | http.burst, webhooks.burst | - |
| `X-RateLimit-Reset` minus `X-RateLimit-Reset-After` is Discord's time when it answered. | http-ratelimit | http.burst, http.shared-bucket | - |
| A reply with `X-RateLimit-Remaining` always has `X-RateLimit-Reset-After` too, as a finite number. | http-ratelimit, webhook-ratelimit | http.burst, http.shared-bucket, webhooks.burst | - |
| Different routes can share a bucket. Each channel has its own. | http-ratelimit | http.shared-bucket | - |
| A 429 from Discord has a `Via` header and a JSON body with a finite `retry_after`, which can be shorter than the header `Retry-After`. | http-ratelimit, webhook-ratelimit | http.burst, http.shared-bucket, webhooks.burst | Only the headers, and only if a 429 comes. None is caused on purpose. |
| A bot has a global limit, and a 429 says if it was that one. | http-ratelimit | - | Reaching it takes a flood of requests. |
| A connection can break after Discord handled the request. | http-ratelimit, webhook-ratelimit, interaction-response | - | HTTP doesn't go through the proxy, so nothing can break it at the right moment. |
| Messages that are sent at the same moment can arrive in another order than their times, also two of one author. [#31](https://github.com/zacker150/discord.py/pull/31) keeps a cooldown right then. | command-concurrency | http.burst, messages.commands | How many and by how much is only written down, because it depends on the timing. |
| An edit brings MESSAGE_UPDATE, which can come before or after the reply to the request. | view-store | messages.basic | - |
| Within 3 s, Discord refuses a second response to an interaction with code 40060. | interaction-response | interactive | - |
| After 3 s, Discord refuses a response with 40060 if there was one before, or with 10062. | interaction-response | interactive | - |
| The first follow-up after a defer is private exactly if the defer was. | interaction-response | interactive | - |
| Updates of replies to commands and clicks carry the deprecated field `interaction`. | view-store | interactive | - |
| Follow-ups work for 15 minutes after an interaction. | interaction-response | - | The person would have to wait that long. |
| Discord may deliver an interaction twice. | interaction-response | interactive | It is reported if it happens. Nothing can make it happen. |
| Discord delivers the events of one user in order. | view-store | - | The program doesn't know in which order a person really clicked. |
