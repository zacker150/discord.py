# Where Discord differs from its documentation

What the real Discord does in places where its public documentation says something else, or nothing. For anyone who models
Discord, for authors of the test fakes in `tests/fakes`, and for the design of the rate limiters.

- **Measured** on 2026-12-30 (31 December, 00:33 to 01:15 UTC) with two bots in one small server, from one place. The logins
  without the guilds intent, refused logins, [the order of a message and its reply](#a-message-and-the-reply-to-its-request),
  [voice session IDs](#session-id-token-and-endpoint) and [the end of a session in a call](#when-the-gateway-session-ends) came later
  the same day, [the order of messages](#the-order-of-messages), [`compress: true`](#close-codes-and-payloads), what happens to
  [a client that goes quiet](#close-codes-and-payloads), [SPEAKING](#7-the-last-speaking-decides-which-audio-is-heard) and
  [a new session while the old one is in a call](#when-the-gateway-session-ends) on 2026-12-31, and
  [embed images, pictures and files in components](#rest) and
  [edits and their events](#an-edit-and-its-reply) and [the library's presences](#presence) on 2027-01-01 (UTC), and
  [voice requests before READY](#requests-before-ready) on 2027-01-02. The scripts don't cover the last nine. API v10 and
  gateway v10 unless the text says otherwise. Limits can differ between bots and change at any time.
- **Library** and **fakes** mean `discord/` and `tests/fakes` next to this file. [The fakes](#the-fakes) lists where the fakes do
  something else.
- **Documentation** as of 2026-12-30, from [docs.discord.com](https://docs.discord.com/developers/intro).
- **"3 of 3"** means that each of 3 tries gave this result. *Certain* means that many replies fit and none contradicts.
  *Likely* means few tries that all agree. *Once* means a single try.
- The scripts are in [`discord-behaviour/`](discord-behaviour), see [Measuring again](#measuring-again).

## The most important ones

| # | Topic | Documentation | Discord |
|---|---|---|---|
| [1](#1-many-limits-count-by-steps-not-by-windows) | Rate limits | A limit "resets" at `X-RateLimit-Reset`. | On many routes one request becomes free after every step. `Reset` is when *all* are free, and each request moves it. |
| [2](#2-retry-after-is-not-the-time-to-wait) | 429 | Use the `Retry-After` header or `retry_after`. | They differ: 5 s and 0.917 s for the same 429. The body is right. |
| [3](#3-one-route-can-have-several-limits) | Rate limits | A bucket header names the limit. | A route can have more limits that no header names until they are hit. |
| [4](#4-a-wrong-resume-gives-invalid_session-not-a-close-code) | RESUME | A wrong sequence number closes with 4007. | Opcode 9 with `false`. The session is still there. |
| [5](#5-a-session-forgets-events-that-count-as-delivered) | RESUME | Missed events are replayed. | Not after a RESUME that broke off: the same RESUME is refused then, and the events are lost. |
| [6](#6-a-voice-server-can-close-with-4022-when-the-bot-only-moves) | Voice | After 4014 and 4022, don't reconnect. | Every move closes the old websocket with one of them. |
| [7](#7-the-last-speaking-decides-which-audio-is-heard) | Voice | Audio without SPEAKING closes with an "invalid SSRC error". | Nothing closes. Audio without any SPEAKING is heard, audio after a SPEAKING with a wrong SSRC isn't. |

## Rate limits

### 1. Many limits count by steps, not by windows

**Documentation** ([Rate Limits](https://docs.discord.com/developers/topics/rate-limits#header-format)): `X-RateLimit-Reset` is the
time "at which the rate limit resets", `X-RateLimit-Remaining` "the number of remaining requests that can be made". It doesn't
say how a limit counts. A window with a fixed end is the usual reading.

**Discord** has both kinds. Most routes for messages count by *steps*. This is known as a leaky bucket or GCRA. The bucket
stores a single time, `full`, when all requests are free again:

```
a request arrives at `now`:
    next = max(full, now) + step
    if next > now + limit * step:  429, `full` stays, retry_after = next - now - limit * step (but at least 0.3 s)
    else:                          full = next

X-RateLimit-Reset       = full
X-RateLimit-Reset-After = full - now
X-RateLimit-Remaining   = floor((now + limit * step - full) / step)
```

So after five messages at once (limit 5, step 1 s) the sixth is free after 1 s, not after 5 s. Six messages at once in a fresh
channel, in the order of Discord's clock:

| `now` | Remaining | Reset-After | Reset | Result |
|---|---|---|---|---|
| 251.683 | 4 | 1.000 | 252.683 | sent |
| 251.738 | 3 | 1.946 | 253.684 | sent |
| 251.738 | 2 | 2.945 | 254.683 | sent |
| 251.739 | 1 | 3.944 | 255.683 | sent |
| 251.756 | 0 | 4.929 | 256.685 | sent |
| 251.767 | 0 | 4.917 | 256.684 | 429, `retry_after` 0.917 |
| 253.053 | 0 | 4.631 | 257.684 | sent |

This explains everything that looked wrong:

- `Remaining` can stay the same or go up without a reset, because steps become free in between.
- Two replies name ends that are several seconds apart, because each request moves the end by one step.
- Replies that overtake each other show the numbers in a mixed order. Sorted by `Reset`, they are in order again.

| Counts by steps | Limit × step | | Fixed window | Limit per window |
|---|---|---|---|---|
| send a message | 5 × 1 s | | change a channel, set an overwrite (one bucket) | 10 per 10 s |
| edit a message | 5 × 1 s | | GET a member | 5 per 1 s |
| GET a message, GET messages (two buckets) | 5 × 1 s | | GET members | 10 per 10 s |
| typing, pin, unpin (three buckets) | 5 × 1 s | | GET the users of a reaction | 5 per 5 s |
| GET pins | 6 × 0.833 s | | GET the channels of a server | 10 per 60 s |
| the 4 routes to add and remove reactions (one bucket) | 1 × 0.25 s | | create a thread from a message | 50 per 300 s |
| all routes with a webhook's token (one bucket) | 5 × 0.4 s | | create a channel | 2000 per day |
| create, edit or delete a server command (three buckets) | 5 × 4 s | | GET gateway/bot | 2 per 5 s |
| replace all server commands | 2 × 30 s | | | |
| delete many messages at once | 1 × 3 s | | | |
| change the application | 10 × 30 s | | | |

Deleting messages and most other GETs say `Limit: 1000` with a step of 1 ms, so they have no limit that matters.

**How sure:** certain. `fit.py` predicts `Remaining` from `Reset-After` alone. This fits all 308 replies that it can check in
the step buckets above. In the fixed windows `Reset` stayed the same within 5 ms while `Remaining` went down by one each time. For GET
members the whole window was used up: 10 requests, then 9 left again after `Reset`. The kind can't be told from one reply. It
shows in the second one: either `Reset` moved by a step or it didn't.

**What it means**

- Library: when a reply leaves no request free, `Ratelimit` (`discord/http.py`) sleeps until the end that this reply named, and then
  counts all requests as free. The replies to the other requests on their way name later ends, but they don't prolong the sleep. So too
  many requests go out and get 429s. See [The rate limiters](#the-rate-limiters).
- Models: a model of a limiter needs both kinds of bucket. "`Remaining` goes down by one per request" and "all replies of a window
  name the same end" hold only for the right half of the table.

### 2. `Retry-After` is not the time to wait

**Documentation** ([Exceeding A Rate Limit](https://docs.discord.com/developers/topics/rate-limits#exceeding-a-rate-limit)): "Your
application should rely on the `Retry-After` header or `retry_after` field to determine when to retry the request." The example has
65 and 64.57 in them.

**Discord:** in a bucket that counts by steps, the header is `X-RateLimit-Reset-After` rounded up, so it waits for *all* requests
to be free. The body names the time until *one* is free, but never less than 0.3 s.

| Bucket | Reset-After | Header | Body | By the rule |
|---|---|---|---|---|
| messages, 5 × 1 s | 4.917 | 5 | 0.917 | 0.917 |
| webhook, 5 × 0.4 s | 1.695 | 2 | 0.3 | 0.095 |
| reactions, 1 × 0.25 s | 0.077 | 1 | 0.3 | 0.077 |

**How sure:** certain that they differ (these three, and 3 more in an earlier run: 5 in the header, 0.69 to 0.84 in the body). The
minimum of 0.3 s is likely (3 of 3). A request after `retry_after` was accepted.

**What it means:** the library uses the body, for bots and for webhooks, which is right. Waiting for `Reset-After` or the header after a
429 takes up to `limit - 1` steps too long: 4.9 s where 0.9 s are enough.

### 3. One route can have several limits

**Documentation:** the only hint is the scope `shared` ("per resource limit"), and that emoji routes don't follow the conventions.

**Discord**

- **A channel's name and topic:** two changes per 10 minutes, both fields together. The third one gets a 429 with scope `shared`
  and `retry_after` 597 to 600, counted from the first change. The headers of the same reply say "7 of 10 left, resets in 9.7 s". A
  topic change is refused after two new names, too.
- **A 429 with scope `shared` still uses up a request** of the bucket in the headers: 10 of 10.
- **A second bucket on the same route:** after ten such changes the window of 10 s was over, but the next two got a 429 with scope
  `user` and *another* `X-RateLimit-Bucket`. It fits 10 requests per 15 s. Its hash shows only when it is the one that refuses.
- **Creating a thread from a message isn't counted per channel**, although the docs name `channel_id` as a top-level resource. Messages
  in three channels used up the same 300 s window: 48, then 47, 46 and 45 left, always with the same `Reset`. Whether it is per
  server or per bot can't be told in one server. Sending messages is per channel, as documented.

**How sure:** the limit of 2 is likely (2 channels, one with names and one with topics). The second bucket was seen once. The shared
window for threads is certain for one window, whose first request is only known from the count.

**What it means:** a limiter can't foresee the limits that no header names. A 429 can name a bucket that isn't the route's usual
one, so a client shouldn't replace the known bucket because of it. The library does. `Remaining > 0` in a 429 is normal here. The
library counts threads for each channel, so a bot that creates more than 50 in 5 minutes in several channels gets 429s that it could
foresee.

### Smaller facts about limits

- **Requests that fail count.** 400 for an empty or too long message, 404 for an unknown one, 401 for a wrong webhook token: each took
  a request like the others (36 of 36). Only an invalid query (`wait=yes`) is refused before counting, and has no limit headers.
- **All routes of a webhook that use its token share one bucket**: send, get, edit and delete messages, get and edit the webhook
  itself. This is the "sudden drop" in `Remaining`: eight messages leave 1, then the first edit says 0.
- **`X-RateLimit-Reset` is rounded to milliseconds**, and ends that should be the same differ by up to 5 ms. In API v6 and v7
  the times are whole seconds.
- `Via: 1.1 google` was in every reply, also in each 429.

## Gateway

### 4. A wrong RESUME gives INVALID_SESSION, not a close code

**Documentation** ([Gateway close codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes#gateway-gateway-close-event-codes)):
4007, "The sequence sent when resuming the session was invalid. Reconnect and start a new session." For broken payloads 4002, "You
sent an invalid payload to Discord."

**Discord** answers with opcode 9 and `d: false`, keeps the connection open, and **the session can still be resumed** with the
right data. 4007 never came.

| What is wrong in the RESUME | Answer | The right RESUME afterwards |
|---|---|---|
| `seq` 1 or 1000 too high, 0, -1, 1.5, a string, null | opcode 9, `false`, after 2 to 6 s | RESUMED |
| `seq` missing | opcode 9, `false`, after 3 to 4 s | RESUMED |
| `session_id` null, unknown, or ended with close code 1000 | opcode 9, `false`, at once | RESUMED |
| `session_id` missing | nothing within 12 s, connection open | RESUMED |
| session of another bot | opcode 9, `false`, after 4 to 6 s | RESUMED, and the other bot's session works, too |
| token of another bot, or not a token | opcode 9, `false`, after 2 to 5 s. Not 4004. | RESUMED |
| gateway version 9 for a session of version 10 | opcode 9, `false`, after 5 s | RESUMED |

A RESUME at the default gateway works (2 of 2). After an opcode 9 with `false`, an IDENTIFY on the same connection gives READY (2 of
2), although the docs say "your app should disconnect".

**How sure:** certain, two rounds with the same results, and two earlier runs of the live tests.

**What it means:** a model should have opcode 9 here, not 4007 or 4002. The library starts a new session after every opcode 9 with
`false`, so it only loses the events that a correct RESUME would have brought. A client must allow for 6 s until the answer.

### 5. A session forgets events that count as delivered

**Documentation** ([Resuming](https://docs.discord.com/developers/events/gateway#resuming)): "the Gateway will send the missed events in
order". It doesn't say how far back a session goes or how long it lives.

**Discord** keeps the events after the newest number that it takes for received:

- **A heartbeat** with number 4 makes a RESUME with 3 fail, 4 works (2 of 2). Without a heartbeat, 1 works.
- **A RESUME does the same with everything that it replays.** After RESUMED only the newest numbers work (4 of 4 older ones
  refused). RESUMED has a sequence number of its own, one higher than the last event.
- **If the connection breaks right after the RESUME was sent, the same RESUME is refused** (2 of 2, connection cut after 0 and 30 ms).
  The missed events are lost, and the bot needs a new session.
- **A session lives for about 2 minutes** after its connection closed: resumed after 20 to 114 s (8 of 8), refused after 120 s and later
  (9 of 9). A call that a newer session has taken over [goes on after that](#when-the-gateway-session-ends).
- **A session can be resumed while its old connection is still open** (2 of 2). The new one gets all events. The old one stays open,
  still gets heartbeat ACKs, and got an opcode 9. It was still open after 20 s.

**What it means:** the library can't avoid the loss. It should not treat "resumed" as "nothing was missed" if a RESUME broke off
before.

### Close codes and payloads

| Topic | Documentation | Discord | Tries |
|---|---|---|---|
| Payload over 4096 bytes | "the connection will be closed with a 4002" | A heartbeat of 4097 or 20,000 bytes (filled up with spaces) gets its ACK. | 4 of 4 |
| Gateway version | 4012 for "an invalid version" | 5 gives 4012. 99 gives READY with `v: 99`. No version gives READY with `v: 6`. | 3 of 3 each |
| No heartbeat at all | No code or time | Closed 60.6 s after HELLO (interval 41.25 s), once with **1000** and once without a close code (1006 in the client). After the 1000 the session could be resumed, although a 1000 from the client ends it. | 2 of 2 closed, RESUME once |
| At least one heartbeat, then none | Discord may ask for one with opcode 1. It doesn't say when. | Asked with opcode 1, each time 49.5 or 49.6 s after the last heartbeat (interval 41.25 s). A client that answers stays connected. | Asked 4 times in one session. 3 of 3 sessions stayed open: 200 s, 200 s and 30 minutes |
| Session after a close by Discord | "Reconnect: true" for 4001, 4002, 4005 | It survives 4002 for text that isn't JSON or has no `op`. It is gone after 4001, 4005, and 4002 for wrong data in a known opcode. | 3 of 3, 4005 once |
| IDENTIFY with `properties: null` | - | Opcode 9 with `false`, no close code | 3 of 3 |
| Voice state for a server that the bot isn't in | - | Nothing happens | 3 of 3 |
| Logins that are refused | - | One refused with 4013 (unknown intent) uses up one of the logins of the day. One with 4010 (invalid shard) doesn't. | 6 of 6 each |
| `compress: true` in IDENTIFY, without `compress=` in the address | ["Per-packet compression for *some* events"](https://docs.discord.com/developers/events/gateway#payload-compression), without saying which | READY (2,335 bytes of JSON) and GUILD_CREATE (6,396 and 6,584) come as binary messages, each a complete zlib stream (`78 9c`). HELLO, heartbeat ACK, GUILD_MEMBERS_CHUNK (136), PRESENCE_UPDATE (439) and MESSAGE_CREATE (12 sizes from 882 to 2,881) stay text. So it isn't a plain limit below 2,881 bytes. Unknown: larger messages of other kinds, and events repeated after a RESUME. The same with and without `v` and `encoding` in the address. With `compress: false` everything is text. | 2 logins with `true` and one with `false`. The sizes of MESSAGE_CREATE in another login |
| Heartbeat with a number that is too high | - | ACK (3 of 3), and the session can be resumed | once |

### Logins without the guilds intent

**Documentation:** the [list of intents](https://docs.discord.com/developers/events/gateway#list-of-intents) puts GUILD_CREATE under
GUILDS. The [event itself](https://docs.discord.com/developers/events/gateway-events#guild-create) is sent "when a user is initially
connecting, to lazily load and backfill information for all unavailable guilds sent in the Ready event". It doesn't say that this
needs the intent.

**Discord:** no GUILD_CREATE at all came within 12 s after READY (4 of 4, two logins without intents and two with only the
members intent). It came in a login with only the guilds intent. READY still lists the servers, by ID.

**What it means:** the library only knows the IDs then. Its servers stay `unavailable`, without a name, channels or members. Nothing may
wait for a GUILD_CREATE without a timeout.

### A message and the reply to its request

**Documentation:** nothing about which comes first.

**Discord:** MESSAGE_CREATE came before the reply to the request that sent the message, 30 of 30, by 12 to 614 ms. The library hands
over the reply a little later than it arrives, so the shortest of these times say little.

**What it means:** code that waits for the event of its own message has to start before it sends. A model or a fake should allow both
orders, because Discord promises none.

### The time of an edit

**Documentation:** `edited_timestamp` is an ISO8601 timestamp, without a precision.

**Discord**, measured on 2027-01-01 (UTC):

| Where | `edited_timestamp` of one edit | Tries |
|---|---|---|
| MESSAGE_UPDATE | `2027-01-01T04:50:44.219214+00:00`, with microseconds | 48 of 48 |
| GET of the message | `….219000+00:00`, cut off after the milliseconds | 48 of 48 |
| Copy in a forwarded message (`message_snapshots`), in the reply and in MESSAGE_CREATE | `….219000+00:00` | 6 of 6 |

The `timestamp` of a message has only milliseconds in the copy too, and its ID has the same ones (12 of 12).
The same happens to the `timestamp` of an embed. A bot sent one with `.123456`. MESSAGE_CREATE had `.123456`, and the copy `.123000`
(4 of 4).

The components of a copy aren't the same as those of the message in MESSAGE_CREATE: a message with one button, 4 of 4. Which fields
differ was not looked at.

**What it means:** cut both times off after the milliseconds before comparing them. Rounding, or allowing a small difference, is
wrong. **Fakes:** only MESSAGE_UPDATE has the microseconds. The reply to an edit was not measured and has milliseconds there.

### An edit and its reply

**Documentation:** nothing about which comes first.

**Discord:** the event came first in 117 of 120 edits, and the reply in 3. Times as the library sees them:

| Request | Event | Event first | Reply first |
|---|---|---|---|
| Pin or unpin a message | MESSAGE_UPDATE | 62 of 64, by 6 to 389 ms | 2, by 1 and 9 ms |
| Tags of a forum post | THREAD_UPDATE | 24 of 24, by 10 to 132 ms | - |
| A new tag of a forum | CHANNEL_UPDATE | 8 of 8, by 9 to 68 ms | - |
| Name of a scheduled event | GUILD_SCHEDULED_EVENT_UPDATE | 23 of 24, by 1 to 223 ms | 1, by 2 ms |

A GET right after the reply had the change: 24 of 24 for tags, 24 of 24 for messages, and 10 of 10 for the AFK timeout of a server.
Pinning a message that is pinned brings no event (8 of 8).

The `features` of a server couldn't be measured. In a server that isn't a Community, Discord refuses `INVITES_DISABLED` with 403 (code
50001, Missing Access), also for an administrator, and ignores `RAID_ALERTS_DISABLED` without an error.

**What it means:** both orders happen, even one edit at a time. Mostly, the gateway has told the change before the reply does, and can
have told a newer one too. So a reply must not overwrite the copy blindly. And nothing may rely on the event being there already.
[cached-edits](cached-edits/README.md) has the rules.

### The order of updates

**Documentation:** nothing about changes of one message that happen at the same moment.

**Discord:** the updates of one message keep their order if each request waits for the reply to the one before. If they overlap, the
last update can be an old one.

| Requests for one message | The last event was the newest state | The last reply was |
|---|---|---|
| Pin and unpin, one after the other | 24 of 24 | 24 of 24 |
| Pin and unpin at once | 22 of 24 | 22 of 24, wrong in two other tries |
| Unpin, edit and pin at once | 13 of 16 | not counted |
| 4 edits of the text, one after the other | 16 of 16 | 16 of 16 |
| 4 or 5 edits of the text at once | 64 of 64 | 58 of 58, not counted in the others |

Among the edits of the text, those before the last one came in another order than their `edited_timestamp` in 6 of the 8 tries
that compared it.

**What it means:** neither the last event nor the last reply is always right, and a pin has no time or version that would tell. Send
changes of one message one after another if the cached copy has to be right.

### The end of a poll

**Documentation:** the results may not be exact at first, `is_finalized` tells when they are.

**Discord**, after a request that ended a poll without votes, 8 of 8:

1. MESSAGE_UPDATE without `results`, 26 to 161 ms before the reply.
2. The reply, with `is_finalized: false` and an empty `answer_counts`.
3. MESSAGE_UPDATE with `is_finalized: true`, 140 to 1346 ms after the reply. It lists each answer, with a `count` of 0.
4. MESSAGE_CREATE of type 46 with the result, 35 to 551 ms later. Its embed had `poll_question_text`, `total_votes` and
   `victor_answer_votes`, and no winner.

### Interested users of a scheduled event

**Documentation:** `user_count` is optional, and `with_user_count` asks for it in a GET.

**Discord:** only that GET has it. It is missing in GUILD_CREATE, in GUILD_SCHEDULED_EVENT_CREATE and _UPDATE, and in the reply to an
edit. The creator isn't counted, and brings no GUILD_SCHEDULED_EVENT_USER_ADD (8 of 8). So a bot can only count the users of scheduled
events that were created while it was connected.

### The order of messages

**Documentation:** nothing about messages that are sent at the same moment.

**Discord:** they can arrive in another order than their times (`timestamp`), also two messages of one author.

| Sent at the same moment, in one channel | Arrived after a newer one | How much newer |
|---|---|---|
| 12 messages of one bot | 4 of 12 | 1, 10, 27 and 43 ms |
| 3 messages of one bot | 1 of 3 | 71 ms |
| A message of one bot and a reply of another bot to an earlier message | once | 68 ms |

The last two rows come from one scenario with 17 messages, where both bots were connected. Both got all of them in the same order.

This was counted in the traces of one full run of the [live tests](../tests/live). It had 56 messages, and no others arrived after a
newer one. The scenarios `http.burst` and `messages.commands` print these numbers in each run.

**What it means:** the time of the last message isn't always the latest time. A cooldown that goes by the times of messages must not
go back with an older one ([#31](https://github.com/zacker150/discord.py/pull/31)). Models and fakes should allow both orders.

### Presence

- **The limit is a fixed window, and Discord says nothing.** The docs only say "Clients may only update their game status 5 times
  per 20 seconds" ([Activity](https://docs.discord.com/developers/events/gateway-events#activity-object)). The window begins with the
  first update and ends 20 s later. More updates in it are lost without an error, and Discord doesn't catch up on them. Five updates
  at 0 to 16 s and four more at 20.6 to 22.4 s all arrived. A window that rolls along would have lost three. Two other plans fit
  as well.
- **With this library before it had a limit of its own** (once): of six calls of `Client.change_presence()` within 1.3 s, others saw the first
  five, each after 0.07 to 0.10 s. They never saw the sixth, also not after the 20 s. The connection stayed open. A change 21 s after the first
  one arrived after 0.07 s. Meanwhile `guild.me` had the sixth presence, and the others saw the fifth.
- **Discord counts for the session, not for the connection** (once each, on 2027-01-01). Five updates in 1.2 s, then a lost connection and a RESUME: one
  more update 3.1 s after the first was never seen. As a control, the same with two updates before the RESUME: the one after it was seen.
  A new session starts afresh: five updates, a new login, and three more 12.1 to 12.8 s after the first: all seen.
- **The presence in IDENTIFY doesn't count** (once). All five updates right after the login were seen.
- **Of updates at the same instant, others may see only some** (once). Of four updates within a few milliseconds they saw the first and the last.
- **Types aren't checked, but fields must be there.** `since` may be 0.0, 1.5 or a text, `afk` a text, and an unknown `status`
  counts as online. A missing `since`, `afk` or `status` closes with 4002 (once each). The docs have `since` as "?integer".
- **The old field `game`** still works in place of `activities`, in IDENTIFY and in a presence update.
- **Discord tells a bot hardly anything about its own presence** (12 logins on 2027-01-01, two of them with the presences intent). The bot logged
  in with or without a presence, and mostly changed it right after READY. Without the intent GUILD_CREATE never had a presence of the bot. With
  it, it had the one of the login both times, once although the change was sent before GUILD_CREATE came. No PRESENCE_UPDATE about the bot came
  in any of them until 2 s after the client was ready. With the intent the bot then also asked for itself with Request Guild Members and
  `presences: true`: both answers had no presence. Not measured: what comes later than that, or in the GUILD_CREATE of a server that the bot
  joins or whose outage ends. The library [remembers the presence](gateway-limiter/README.md#changes-of-the-presence) for `guild.me`.

### Requests for members

These match the docs, or the docs say nothing (once each, the first two also in the live tests):

- A second request for all members gets RATE_LIMITED with `retry_after`, `opcode` and `meta`, as documented.
- An invalid `nonce` (33 bytes, or a number) is left out of the answer, as documented.
- `query` ignores upper and lower case. With `limit: 0` a name still finds members.
- An ID that is asked for twice comes back as a member and in `not_found`.
- No match, unknown IDs and an empty list each bring one chunk without members.
- Neither `query` nor `user_ids` closes with 4002. A server that the bot isn't in brings no answer.

## Voice

### 6. A voice server can close with 4022 when the bot only moves

**Documentation** ([Voice close codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes#voice-voice-close-event-codes)):
4014 "Disconnect individual client (you were kicked, the main gateway session was dropped, etc.). Should not reconnect." and
4022 "Disconnect all clients due to call terminated (channel deleted, voice server changed, etc.). Should not reconnect."

**Discord:** the code only says whether somebody is left in the old channel.

| What happens to the bot | Others stay in the channel | Nobody stays |
|---|---|---|
| It moves, or another bot moves it | 4014 (8 of 8) | 4022 (4 of 4) |
| It leaves, or another bot disconnects it | 4014 (4 of 4) | 4022 (8 of 8) |
| Its channel is deleted | - | 4022 (4 of 4) |

If the main gateway connection closes with 4000, the voice connection stays for at least 5 s (once).

**How sure:** certain, 28 of 28, and an earlier run agrees.

**What it means:** after a move the bot must connect again, whatever the code. Only the state event says whether it was a move. The
library waits for a new server event after both codes, which is right.

### 7. The last SPEAKING decides which audio is heard

**Documentation** ([Speaking](https://docs.discord.com/developers/topics/voice-connections#speaking)): "You must send at least one
Opcode 5 Speaking payload before sending voice data, or you will be disconnected with an invalid SSRC error." It doesn't say what
happens to one with another SSRC than the one from READY, or to one that comes early.

**Discord** closed none of these connections. It takes a SPEAKING at any time after IDENTIFY, also before READY. The SSRC in the last
one decides whether others hear the bot, also if that one has no flags. A bot joined, sent SPEAKING as in the table and played a tone for 3 s, while another bot
listened:

| SPEAKING from the bot | The tone is heard | Tries |
|---|---|---|
| none | yes | 5 of 5 |
| right SSRC, after the handshake | yes | 6 of 6 |
| right SSRC, between READY and Select Protocol | yes | 6 of 6 |
| wrong SSRC, after the handshake | no | 5 of 5 |
| wrong SSRC, between READY and Select Protocol | no | 6 of 6 |
| SSRC of the connection before, before READY | no | 5 of 5 |
| SSRC of the connection before, before READY. Then the right one after the handshake | yes | 5 of 5 |
| wrong SSRC, between READY and Select Protocol. Then the right one after the handshake | yes | 6 of 6 |
| right SSRC, then a wrong one, both after the handshake | no | 5 of 5 |
| wrong SSRC without flags (`speaking: 0`), after the handshake | no | 4 of 4 |
| right SSRC, then a wrong one without flags, both after the handshake | no | 4 of 4 |
| wrong SSRC, then the right one without flags, both after the handshake | yes | 4 of 4 |

"Yes" means that 149 or 150 of the 150 packets arrived, "no" that none did. Where the bot announced a wrong SSRC first and
the right one later, they arrived under another number than the bot's own (15 of 15), so a listener can't rely on it. The other bot was told of each SPEAKING with the flag for
voice, but of none without flags. Every connection got a new SSRC, 3 to 5 higher than the one before.

**How sure:** certain, 61 connections, and all tries of a row agree. Not measured: what counts after a RESUME of the voice
websocket. The library never sends one.

**What it means**

- Library: a player that stops or resumes while the voice client reconnects sends a SPEAKING with the old SSRC. The library sends
  one with the new SSRC after each handshake, and another one before it plays. Without them the bot would be silent, and no error
  would say so.
- Models: SPEAKING is allowed in every state after IDENTIFY. Two logins never had the same SSRC.

### Order of the events

The docs promise two events and no order. The state event always came first: 28 of 28 joins and moves, 24 of 24 joins and 14 of 14
joins and moves on the same day. The server event followed 0.07 to 0.38 s later, 0.18 s in the middle of the first 28. A model should
still allow both orders, because Discord promises none.

Two moves by requests right after each other brought two state events, but only one server event (once).

Asking for the channel that the bot is in brings one state event, and the voice websocket stays. Leaving without being in voice
brings nothing (4 of 4 each).

### Requests before READY

**Documentation** ([Update Voice State](https://docs.discord.com/developers/events/gateway-events#update-voice-state)): it doesn't say from
when on a new connection Discord takes the request.

**Discord** (January 2, 2027; the bot wasn't in voice, and READY came 0.24 to 1.34 s after IDENTIFY):

| The bot sends | Discord | Tries |
|---|---|---|
| A join right after IDENTIFY, before READY | Ignores it without a word: no 4003, no events, and the bot isn't in voice | 2 of 2 |
| The same join again after GUILD_CREATE | An ordinary join, with both events | 2 of 2 |
| A join and a leave, or joins of two channels, before READY | Ignores all of them | 1 each |
| A join right at READY, before GUILD_CREATE | Both events, after GUILD_CREATE | once |
| A join right after RESUME, before RESUMED | Both events, after RESUMED | once |

**What it means:** a voice request between IDENTIFY and READY is lost, and nothing says so. After a RESUME it isn't. The library sends
them at any time. A `connect()` or `move_to()` of a `VoiceClient` recovers, because the client joins again after READY, unless it has `reconnect=False`. A
`Guild.change_voice_state()` is lost.

### Session ID, token and endpoint

**Documentation** ([Voice connections](https://docs.discord.com/developers/topics/voice-connections)): the session ID comes with the state
event, token and endpoint with the server event. It doesn't say how long each of them stays the same.

**Discord**

- **The session ID in the state event is the ID of the gateway session** that joined (2 of 2 logins). It stayed the same in all
  11 steps of each login: joins, moves, moves by a request, another region, mute, leaves and being disconnected.
- **The token is new after each join and each move that the bot asks for itself.** After a move by a request of the REST API it stayed
  the same (4 of 4).
- **The endpoint belongs to the call.** A bot that joins or moves to a channel where another bot is gets the endpoint of that bot
  (17 of 17 server events). A channel that was empty had another endpoint each time (14 of 14, and 2 of 2 in the live tests).

**What it means:** a session ID can't tell an old voice connection from a new one. Neither can the token alone, nor the endpoint alone:
a bot that leaves and comes back while somebody else stays in the channel gets the same endpoint.

### When the gateway session ends

**Documentation:** 1000 and 1001 from the client end the session. It says nothing about a call that the bot is in.

**Discord**

- **Closed with 1000:** other sessions of the same bot and other bots hear after 0.1 to 0.2 s that it left (6 of 6).
- **Closed with 4000:** nobody hears anything within 5 s (6 of 6, of which 3 with the library, which sends 4000). The bot is still in
  the channel: when the session was resumed after that and closed with 1000, others heard that it left (2 of 2).
- **The bot logs in again while Discord still has it in a channel:** its old connection was closed with 4000, and it couldn't
  resume. The new session joins that channel. Discord sends the state event and then a voice server, as for any join (9 of 9, of
  which 3 without a voice client). It does the same if the new session joins another channel (once). The state event had the ID of
  the new session whenever that was looked at (5 of 5, the other channel included). Without a new session, asking for the same
  channel brings [no server event](#order-of-the-events).
- **The end of the old session doesn't touch a call that the new one has taken over.** Three calls were watched until 182, 182 and
  184 s after the old connection closed, and a session lives for about 2 minutes. The bot had joined the same channel in two of them
  and another one in the third. No voice event came, and the voice connection stayed open in all 680 looks at each.
- **A request to leave from that new session** brings nothing (once, with a join right after it). GUILD_CREATE said that the bot was
  in the channel. Without a join, it was still there 34 s and 38 s after the close (2 of 2).

**What it means:** `Client.close()` sends 4000 instead of 1000 (library as of ad366594, also seen against the gateway fake). A voice
client leaves the call before that. But nobody hears that a bot left if it joined with only `Guild.change_voice_state`: others still
see it in the channel for at least 5 s after `close()`. A bot that comes back after a lost session only needs to join again.

**Not measured:** the new session mutes the bot without joining, or somebody moves the bot in the old session after the new login.

### The voice websocket

| Topic | Documentation | Discord (once each) |
|---|---|---|
| Wrong token in IDENTIFY | 4004 | 4006, like for a wrong session |
| Unknown opcode | 4001 | Nothing within 3 s |
| Version 3 | "will be rejected" since November 2024 | READY |
| Version 99 | - | READY |
| Second login with the same data | - | READY. The older connection closes with 4006. |
| Login with the data from before a move | "you cannot re-use the previous session" | 4006, as documented |
| RESUME before a protocol was selected | - | 4006 |
| RESUME after a cut (1 s and 15 s) or a close with 4000 | - | RESUMED |
| RESUME after a close with 1000, or with a `seq_ack` that is 1000 too high | - | 4006 |

As documented: 4003 before IDENTIFY, 4005 for a second one, 4002 for text that isn't JSON, 4006 for selecting a protocol twice, 4017
without DAVE.

## REST

| Topic | Documentation | Discord | Tries |
|---|---|---|---|
| Components V2 with empty old fields | "Providing `content`, `embeds`, `sticker_ids`, `poll`, or `shared_client_theme` will fail with a 400" ([Create Message](https://docs.discord.com/developers/resources/message#create-message)) | `""`, `[]` and null are accepted, for messages and webhooks. Real content gives 400 with 50035. | 12 of 12 empty, 4 of 4 real |
| Turning an old message into Components V2 | `content` must be reset with null | Null works, `""` too. Leaving it out gives 400, as documented. | once each |
| Edit with a new file, without `attachments` | "Any provided files will be **appended**" ([Edit Message](https://docs.discord.com/developers/resources/message#edit-message)) | The new file replaces the old one. The note for v10 on the same page fits: the list "must contain all attachments". Messages of webhooks are the same. Of three such edits at once, the files of one are left. | 2 of 2, and later 4 of 4. Webhook and three at once: once each |
| `User-Agent` | "must provide a valid User Agent", others "may be blocked" | Every one works: without a comma, `Python/3.14 aiohttp/3.14`, a word, an empty one | once each, earlier too |
| Server commands with `integration_types: null` or `contexts: null` | Lists, not nullable, for global commands only | Accepted. Real values are accepted and dropped. Text gives 400. | once each, earlier too |
| `enforce_nonce` | "in the past few minutes" | Remembered for 300 s, forgotten after 420 s | 6 and 2 tries |
| The same PUT, PATCH or DELETE twice in a row | - | The second one changes nothing more and succeeds: pinning, unpinning, a reaction, renaming a thread, joining a thread, a new forum tag, renaming an event, starting an event. Pinning and renaming a thread leave one system message. Deleting a message gives 404 / 10008, and ending an event 403 / 180000. | once each |
| A poll, a forward, a reply or a message with a button, sent twice with one `nonce` and `enforce_nonce` | as above | One message each | once each |
| `placeholder`, `placeholder_version` and `width` that a bot sets for an embed image | Nothing says that they are ignored ([Embed Image Structure](https://docs.discord.com/developers/resources/message#embed-object-embed-image-structure)) | Ignored without an error. The embed has the real values of the image. | 2 of 2 |
| Embed with an image that Discord hasn't loaded yet | `width`, `height` and `placeholder` are optional | In the response and in MESSAGE_CREATE, both sizes are 0 and the placeholder and its version are missing. A GET one second later has all four. The next embed with the same URL has them at once. | 2 of 2 |
| Picture in a component with a link to Discord's CDN, as when a received view is sent back | All fields but `url` are "provided by the API as part of the response" ([Unfurled Media Item](https://docs.discord.com/developers/components/reference#unfurled-media-item)). There is no `loading_state`. | In the response, `loading_state` is 1 (loading), and size and placeholder are missing. A GET one second later has `loading_state` 2 (loaded), the size, and the placeholder with version 1. | 3 edits with 2 pictures each. `loading_state` and the GET: one of them |
| Files in Components V2 messages of webhooks | "Providing `content`, `embeds`, `files[n]` or `poll` will fail with a 400" ([Execute Webhook](https://docs.discord.com/developers/resources/webhook#execute-webhook)). The files of an ordinary message must be reset with null before it is turned into V2 ([Edit Webhook Message](https://docs.discord.com/developers/resources/webhook#edit-webhook-message)). | Accepted in a new message, and when turning an ordinary one into V2: with its file left out, set to null, shown by a component, or replaced by an upload | New message 4 of 4, each way of turning 2 of 2 |
| `attachments` of a Components V2 message | "any attached files that are not referenced in embeds or components" ([Message Object](https://docs.discord.com/developers/resources/message#message-object)) | Empty in the response to the message, to an edit and to a GET, also if no component shows the file (2 messages) | all messages of 4 runs |
| Names of files | `name` of a [file component](https://docs.discord.com/developers/components/reference#file) is "the name of the file" | `name` is the original name or the `title`. The link has a cleaned one: `my file (1).txt` becomes `my_file_1.txt`, `naïve.txt` `naive.txt`, `q?x#y&z.txt` `qxyz.txt`, `a+b%20c.txt` `ab20c.txt` and `x日本語.txt` `x.txt`. `attachment://` works with both the cleaned and the original name. | 2 of 2 or more each |
| A file name of which nothing is left, like `日本語.txt` | - | The file gets a random name, and `attachment://日本語.txt` another one, so a new message gives 400. An ASCII name with a `title` works. So does an ordinary message that is then turned into V2 with the stored name. | 400: 4 of 4, the others 2 of 2 |
| Several files with the same name | - | `attachment://` means the last one. Both components show it. | 4 of 4 |
| Edit that removes a file, but doesn't send the components that show it | - | Accepted. The component stays, with `attachment://a.txt` as its link, `name` and `size` null and no attachment ID. Sending it back gives 400, unless a file with that name is uploaded. | 4 of 4, sending back 2 of 2 |
| Edit of a Components V2 message with a new upload | The `attachments` list "must contain all attachments" ([Edit Message](https://docs.discord.com/developers/resources/message#edit-message)) | If the list has the ID of an old file and the components show both, 400: the old one "was not found". Without components and `attachments`, a component shows the new file if it has the same name. | 2 of 2 |

- **`owner`** is there in the application object for both bots. The docs call it optional, so this is no contradiction.
- **Undocumented fields are common.** `fields.py` finds 29 in the application, 13 in a server, 23 in GUILD_CREATE and 10 in READY. No
  required field was missing, and none was null against the docs.

### January 1, 2027 OpenAPI comparison

The standard and preview v10 documents at [Discord's December 22, 2026 OpenAPI snapshot](https://github.com/discord/discord-api-spec/tree/860a27080be053cf05dc1a7f810eec5e0631ef43/specs) describe HTTP resources. Live results below use bot credentials.

| Request or response | Observation |
|---|---|
| Same author and nonce, same channel | A second enforced send returns the first message. |
| Same author and nonce, different channel with `enforce_nonce` | 404 / 10008 while the first result is active. A subsequent valid request in the original channel replays the original. |
| Invalid enforced replay | A retry with a negative embed colour returned 400 / 50035, including in another channel with the original still present and after its deletion. |
| Enforced replay just after deletion | Deletion returned 204. Valid retries in the original channel and another channel returned 404 / 10008 immediately after deletion. The lifetime after deletion is unmeasured. |
| Two sends without enforcement followed by an enforced retry | All three requests returned 200. The retry returned the second message. |
| Integer and string nonce | They shared the same binding. Negative integers down to -2^63 were accepted. One less returned 400 / 50035. |
| Embed colour and allowed-mentions parse | 0xFFFFFF was accepted. 0x1000000 and a repeated parse category each returned 400 / 50035. |
| Send with nonexistent sticker, negative embed color, repeated mention ID or out-of-range integer nonce | 400. Nonexistent sticker is 50081. The others are 50035. |
| Null flags or TTS | Accepted. |
| Poll duration | Discord discarded the fraction in 1.4, 1.5 and 1.9 hours. All three expired after one hour. A duration of 0.5 hours returned 400 / 50035. Null and omitted durations both expired after 24 hours. 768.9 hours expired after 768 hours, and 769 hours returned 400 / 50035. |
| Webhook name or override username at 81 characters | 400 / 50035. |
| Webhook avatar | With a configured webhook avatar, the response returned its hash when the override was omitted or empty and returned null for a valid HTTPS override. An HTTP override also returned 200. A malformed URL and an FTP URL returned 400 / 50035. |
| Webhook null flags, null TTS and empty name | Null flags and null TTS each returned 200 on message creation. An empty webhook name returned 400 / 50035 on webhook create and edit. |
| Duplicate integration types or contexts in command registration | Either field alone returned 400 / 50035 on command create and edit. Bulk replacement is unmeasured. |
| Repeated message ID in bulk delete | Two distinct message IDs returned 204. Repeating one returned 400 / 50035 with `SET_TYPE_ALREADY_CONTAINS_VALUE` at the repeated entry. |
| Bulk delete request length | 0, 1 and 101 IDs each returned 400 / 50035 with `BASE_TYPE_BAD_LENGTH` on `messages` and the message "Must be between 2 and 100 in length." |
| Bulk delete with an unknown ID or an ID from another channel | Both combinations returned 204. The requested message in the target channel was deleted. The message in the other channel and an untouched message remained available. |
| Repeated role ID when editing a member | One occurrence returned 200. The repeat returned 400 / 50035 with `SET_TYPE_ALREADY_CONTAINS_VALUE` at the repeated entry in `roles`. |
| Repeated role ID when creating a server emoji | One occurrence returned 201. The repeat returned 400 / 50035 with `SET_TYPE_ALREADY_CONTAINS_VALUE` at the repeated entry in `roles`. |
| Repeated role ID when editing a server emoji | One occurrence returned 200. The repeat returned 400 / 50035 with `SET_TYPE_ALREADY_CONTAINS_VALUE` at the repeated entry in `roles`. |
| Repeated role ID in a prune estimate | One occurrence in the `include_roles` query returned 200. The repeat returned 400 / 50035 with `SET_TYPE_ALREADY_CONTAINS_VALUE` at the repeated entry in `include_roles`. The prune request sends the same field in its JSON body and was left untested because it removes members. |
| Message reply and embed response | The reference includes type 0. An omitted field inline value returns false. Message authors have flags, public_flags and primary_guild. |
| Current user/application, guild/member/role | Bot login includes account fields and private app metadata. The sampled member's avatar, banner, nick, premium time and communication deadline were present as null. All three sampled roles included icon and unicode_emoji. |
| Single-ban deletion parameter | Discord validates delete_message_seconds in the query as well as JSON. 604801 was rejected and 0 passed parameter validation. No existing user was banned and message deletion was not tested. |

## Matches the documentation

- API versions 3 and 5 give 400 with 50041, and so does 11. Without a version it is v6: its errors have the old format.
- `wait` accepts `True`, `true`, `1`, `False` and `0`, and refuses `TRUE`, `yes` and an empty value.
- Webhooks: 401 with 50027 for a wrong token, 404 with 10015 for a deleted webhook, 404 with 10008 for an unknown message or without
  `thread_id` for one in a thread.
- A file component only accepts `attachment://` and the name of a file of this message. An edit with the link that a received one has
  gives 400, and so does a removed file. Thumbnails and galleries accept the received link.
- 50006 for an empty message, 50035 for 2001 characters, 10063 for an unknown command, 400 for a nonce of 26 characters.
- Commands: creating one with a known name gives 200 and keeps the ID. Replacing all of them keeps the ID for the same name and
  type, and gives a new one for another type.
- Gateway: 4001, 4002, 4003, 4004, 4005, 4010 and 4013 for the documented mistakes. 1000 and 1001 from the client end the session.

## The rate limiters

`simulate.py` runs the real `HTTPClient.request` against a server that counts by steps. Averages of 100 runs with the library as of
ad366594, requests that take 0.15 to 0.4 s. With "latest end" the limiter is changed so that it sleeps until the latest end that any
reply named, also if that reply came after the sleep began.

| Load on 5 × 1 s | 429s | 429s, latest end | Last one sent after | The same, latest end | Best possible |
|---|---|---|---|---|---|
| 12 at once | 4.3 | 0 | 7.6 s | 10.6 s | 7 s |
| 30 at once | 40.2 | 0 | 25.4 s | 26.4 s | 25 s |
| 60 in 60 s | 13.8 | 2.0 | 61.0 s | 62.9 s | - |

The real Discord gave 3 429s for 12 messages at once. With a fixed window the first two loads cause no 429s in either version. At the
speed of a webhook (5 × 0.4 s) it is 3.2 and 0 for 12 at once.

**HTTP limiter**

- After the latest `Reset` of all replies, every request is free, for both kinds of bucket, as long as none is still on its way.
  Waiting for it causes no 429s but costs time.
- One request is free earlier in a bucket that counts by steps. The step can be learned while the bucket isn't full: it is the
  difference of `Reset` between two requests in a row. If that is 0, it is a window.
- After a 429, `retry_after` alone is enough (see [2](#2-retry-after-is-not-the-time-to-wait)).
- `max_ratelimit_timeout` compares with `Reset-After`. For replacing all commands that says 60 s where 30 s are enough.

**Webhook limiter**

- One lock for all routes with the same token is right, because they share one bucket.
- After "0 left" it sleeps until `Reset`, up to 2 s. One step of 0.4 s is enough. The sleep causes no 429s, it only takes longer.

## The fakes

The defaults of the fakes in `tests/fakes` follow these measurements where they cover the same thing. The known differences:

| Fake | Discord | Fake |
|---|---|---|
| Gateway | A wrong RESUME is answered after 2 to 6 s, unless the session is unknown. | At once |
| Gateway | A client that goes quiet is asked for a heartbeat about 50 s after its last one, and stays connected if it answers. | Never asked. Without a heartbeat for 60 s the connection closes with 1000. A test asks with `signal(1)`. |
| Gateway | A request for an empty list of IDs brings an empty `not_found`. | No `not_found` |
| HTTP | All limits in [1](#1-many-limits-count-by-steps-not-by-windows) | Those for sending, editing and getting messages, reactions, webhooks with a token, server commands and GET gateway/bot. A test adds others with `Limits.bind`. |
| HTTP | The limits in [3](#3-one-route-can-have-several-limits) that no header names | Only if a test adds them with `shared=` |
| HTTP | File names are [cleaned](#rest), and a component has the original name. | Names stay as they are. |
| HTTP | Embed images and pictures in components have their size and placeholder once Discord has loaded them. | Never |
| Voice | A wrong token closes with 4006. | 4004 |
| Voice | Nothing happens after an unknown opcode. | 4001 |
| Voice | Text that isn't JSON closes with 4002. | 4020 |
| Voice | Version 3 gets READY. | 4020 |
| Voice | Audio without any SPEAKING is heard (5 of 5). | 4020, and the test fails, because the documentation requires a SPEAKING. |
| Voice | Audio after a SPEAKING with a wrong SSRC isn't heard, and nothing says so. | 4020, and the test fails |
| Voice | A login at the address from before a move gets 4006. | The connection is refused, and the test fails with `wrong endpoint`. |
| Voice | A second login with the same data closes the older connection with 4006. | 1000, as soon as the second one connects |
| Voice | A RESUME before a protocol was selected, or after a close with 1000, closes with 4006. | RESUMED |

The voice fake closes with 4022 after a move or leave. A test that has somebody else in the channel passes `others_stay=True` for 4014.

## Not measured

**Needs a person** who clicks or uses a command:

- Is a second response within 3 s refused with 40060, and one after 3 s with 40060 or 10062?
- Is the first follow-up private exactly if the defer was? What does a GET of the loading message return?
- Which error does a follow-up before the first response get?
- Which bucket do interaction tokens have, and do they really not count for the global limit?
- Does an interaction response accept null `content`? Does an optional text input accept an empty text?
- Does GUILD_SCHEDULED_EVENT_USER_ADD or _REMOVE come for each user who joins or leaves the interested users?
- Does a button work when its message is deleted in between? Do two quick clicks arrive in order?

**Not tried yet**

- Of [presences](#presence) sent at the same instant, do those that nobody sees count among the five in 20 seconds?

**Can't be measured fairly**

- The global limit, the ban after 10,000 invalid requests, 4008 after 120 messages and 1000 logins: only by breaking them. Once, 219
  voice state updates went out in two bursts, two seconds apart, and the connection was still open five seconds later. Whether these
  messages count isn't known.
- 4009 for a session that timed out: an old session gave opcode 9, and nothing else is known that causes 4009.
- Limits of big bots, a login that Discord refuses because it needs shards, more than one chunk of members: they need thousands of
  servers or members.
- A voice server that fails, a server event without an endpoint, a call without DAVE: a bot can't cause them.
- Events that come twice or late: the docs allow them, but none showed up. Only [messages](#the-order-of-messages) came in another
  order, and [updates of requests that overlap](#the-order-of-updates).

## Measuring again

The scripts were run with Python 3.14 and aiohttp 3.14. They need a server where both bots are
administrators, and a file with the token of each bot. They never print a token, and delete the channels, webhooks and commands that they create.

```sh
cd specs/discord-behaviour
python rate_limits.py a.txt SERVER --out data      # 1, 2, 3
python fit.py data                                 # does the rule fit all replies?
python gateway.py a.txt b.txt SERVER               # 4, 5, close codes, intents, presence, members, order, compression
python voice.py a.txt b.txt SERVER                 # 6
python accepts.py a.txt SERVER                     # REST
python fields.py a.txt SERVER                      # fields that the docs don't list
PYTHONPATH=../.. python simulate.py                # the library's limiter, without Discord. Also with --latest-end
```

`--only NAME` runs a single part. `gateway.py` needs about 50 logins of the first bot in all, so run its parts one by one and look at
the number of logins left that it prints. Don't run two scripts for the same bot at once: they share limits and disturb each
other. `messages` and `rename` in `rate_limits.py` cause one 429 each on purpose. After a second one in the same part a script sends
nothing but deletions.
