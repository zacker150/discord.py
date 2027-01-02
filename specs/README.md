# TLA+ models

discord.py runs many things at once: tasks of the bot, threads, timers, and messages from Discord that come whenever they like. Its
worst bugs need an unlucky order of these, which a test rarely meets. Each folder here has a model of one such part. TLC, the TLA+
model checker, tries every order of its steps and reports one that breaks a property.

There are two kinds: [models of the library](#models-of-the-library), and [models of the fakes](#models-of-the-fakes) that play
Discord in the tests.

## What a green run shows

A config is one run of TLC. It sets the bounds (how many tasks, calls and faults) and the properties. Most configs are one of these:

- **All bugs fixed.** TLC must find no error. Then no order of steps within these bounds breaks the properties that the config
  lists. A config without liveness properties says nothing about waiting forever.
- **Something wrong on purpose**: one fix left out, a wrong fix, or an assumption dropped. TLC must report the property that the
  README names. That shows that the property can fail, and what the fix is for.

A few configs document a known limit, or only check `TypeOK` to see that every step is reachable. The table of configs in each folder's
README has the expected result of each. So a folder is green if every config gives its *expected* result, not if none reports an
error.

A green run does **not** show:

- **That the Python code does what the model says.** TLC never sees the code. Five models are compared with it step by step:
  [command-concurrency](command-concurrency/README.md) in `tests/test_ext_commands_limits_model.py`,
  [command-update](command-update/README.md) in `tests/test_ext_commands_update_model.py`,
  [event-waiters](event-waiters/README.md) in `tests/test_event_waiters_model.py`, [guild-cache](guild-cache/README.md) in
  `tests/test_guild_cache_model.py`, and [help-command](help-command/README.md) in `tests/test_ext_commands_help_model.py`. Random
  behaviors of a sixth one, [command-translator](command-translator/README.md), are replayed in
  `tests/test_app_commands_translator_model.py`. For the other parts, tests reproduce the bugs on the real library.
- **Anything beyond the bounds.** Most READMEs say why their bounds should be large enough.
- **That Discord behaves as assumed.** Each README lists its assumptions. [`discord-behaviour.md`](discord-behaviour.md) has what
  was measured, and [`tests/live`](../tests/live/README.md#assumptions) checks assumptions against the real Discord.
- **Anything about real time.** In most models a timer fires at some later moment, and 5 s is the same as 1000 s.

`Fixed` in a config is the set of bugs that are treated as fixed. `{}` is the library before the fixes, at the commit that the
folder's README names. The line numbers in the README are those of that commit. The full set stands for the library as it is
here.

CI doesn't run TLC. It runs the tests, which include the comparisons of command-concurrency, command-translator, command-update,
event-waiters, help-command and the fakes with their models.

## Models of the library

Files are relative to `discord/`. Under "Main properties", "Never" are safety properties and "In the end" are liveness properties. The
last column has distinct states, as given in the folder's README. Where the largest config has only safety properties, the largest one
with liveness properties follows.

| Model | System | Files | Main properties | Largest configs without an error |
|---|---|---|---|---|
| [audio-player](audio-player/README.md) | Playing audio in a call: the player thread, `play`, `stop`, `pause`, `resume`, a new `source`, and the `ffmpeg` process with its helper threads | `player.py`, `voice_client.py` | Never: two players send at once (`OneSender`), old audio comes after new (`NoStaleFrame`), nothing can stop a player (`NoOrphan`).<br>In the end: a stopped player ends (`StopEnds`), every call returns (`CallsReturn`), no process is left (`NothingLeft`). | `LargeMixed`: 24,039,891, safety.<br>`AudioPlayer`: 488,918.<br>`FFmpegLarge`: 253,040 |
| [cached-edits](cached-edits/README.md) | What the library remembers about messages, threads, polls and scheduled events that the bot edits, while replies and events come in different orders | `message.py`, `threads.py`, `channel.py`, `guild.py`, `poll.py`, `scheduled_event.py`, `interactions.py`, `webhook/async_.py`, `webhook/sync.py`, `utils.py`, `state.py` | Never: an edit undoes an earlier one that it doesn't mention (`OwnEditsKept`, `OthersKept`), a finished poll changes (`StaysFinal`).<br>In the end: the copy is right (`Settles`, `Converges`), a poll has its exact result (`GetsResult`), every call gets its turn (`EveryCallEnds`). | `ListEditLarge`: 1,366,895, safety.<br>`OneValueLarge`: 821,942, safety.<br>`ListEditAnyOrder`: 121,649.<br>`OneValueEdit`: 90,850.<br>`PollCountAnyOrder`: 27,968, votes.<br>`Interested`: 23,832 |
| [command-concurrency](command-concurrency/README.md) | Limits on commands: how many uses run at once, and how often one may be used. And what a use of a subcommand does when its extension is reloaded, or its task is cancelled | `ext/commands/cooldowns.py`, `ext/commands/core.py`, `ext/commands/bot.py`, `ext/commands/hybrid.py`, `app_commands/checks.py` | Never: too many uses run (`LimitRespected`, `CooldownRespected`), or one is refused without a reason (`RefusedOnlyWhenFull`, `RefusedForAReason`), or a use loses its subcommand (`KeepsItsVersion`), or hides that it was cancelled (`CallerHears`).<br>In the end: every use ends (`EveryInvocationEnds`) or is decided (`EveryMessageDecided`). | `CooldownRebuilt`: 632,728.<br>`FourTasks`: 113,760 |
| [command-translator](command-translator/README.md) | Replacing the translator of a bot's slash commands, which is the bot's own code, while commands are uploaded or the client closes | `app_commands/tree.py`, `app_commands/commands.py`, `state.py`, `client.py` | Never: an unloaded translator is in use (`InstalledIsLoaded`), one is unloaded twice (`UnloadedOnce`) or never (`NothingLost`, `CloseLeavesNothing`), an older call wins (`NewestDecides`), an upload mixes two (`SyncIsWhole`) or two states of the commands (`SyncIsOneState`).<br>In the end: `close()`, `set_translator()` and `sync()` return (`CloseReturns`, `CallsReturn`, `SyncReturns`). | `TwoSyncs`: 36,432,223, safety.<br>`MoreTranslators`: 1,793,141.<br>`Sync`: 1,953,137, with `sync()` |
| [command-update](command-update/README.md) | Changing a command while the bot runs, with `Command.update`: what stays, and what the bot tells Discord | `ext/commands/core.py`, `ext/commands/hybrid.py`, `ext/commands/cog.py` | Never: something that was set before is lost (`NothingLost`), text and slash commands have different subcommands (`TextAndSlashAgree`), Discord gets an old description (`DiscordGetsIt`), a refused update changes something (`RefusedChangesNothing`), a slash use runs without its cog (`SlashUseHasCog`). | `Settings`: 36,016, safety |
| [dave-session](dave-session/README.md) | End-to-end encryption of calls (DAVE): new keys when people join and leave, moves, downgrades | `gateway.py`, `voice_state.py`, `voice_client.py` | Never: audio leaves unencrypted in an encrypted call (`NoPlaintext`), or the player has no key (`PlayerKeepsPlaying`).<br>In the end: the bot gets the keys of the call (`Converges`), also after a refused message (`Recovers`). | `DaveSessionFour`: 10,824,837, safety.<br>`DaveSessionDeep`: 1,762,882 |
| [event-waiters](event-waiters/README.md) | Who gets an event: tasks in `wait_for`, whose `check` can do anything, handlers and listeners. Also tasks in `wait_until_ready`, and waits that begin before the next start of the client | `client.py`, `state.py`, `gateway.py`, `ext/commands/bot.py` | Never: one check keeps an event from others (`EveryWaiterAsked`, `EveryEventHandled`), a wait gets an event from before it (`OnlyNewEvents`), a waiting task is forgotten (`StaysListed`).<br>In the end: a wait that got its event ends (`Served`), one that is over is forgotten (`EndedNotKept`), and who waits for the client to get ready gets there (`ReadyServed`). | `ThreeWaiters`: 5,005,888, safety.<br>`Reopened`: 7,659,857, safety.<br>`ReopenedLive`: 944,228 |
| [extension-lifecycle](extension-lifecycle/README.md) | Loading, unloading and reloading a bot's plugins (*extensions*) and their classes (*cogs*) | `ext/commands/bot.py`, `ext/commands/cog.py`, `ext/commands/core.py`, `ext/commands/hybrid.py`, `app_commands/tree.py` | Never: an extension is half there (`AllOrNothing`), a failed reload changes something (`LastSuccessWins`), others lose commands (`OthersUntouched`), a check is skipped (`RegisteredChecksRun`), a cog is used before it is ready (`OnlyLoadedCogs`).<br>In the end: every operation ends (`EveryoneFinishes`), also a cancelled one (`CancelEnds`). | `ExtOthers`: 1,061,999.<br>`CogUses`: 255,591.<br>`ExtHelp`: 259,782.<br>`ExtThreeTasks`: 191,694.<br>`ExtHangSetup`: 124,858, with hooks that never return |
| [gateway-client](gateway-client/README.md) | The main connection to Discord of a bot without shards: log in, resume, reconnect, close, start again | `client.py`, `gateway.py`, `http.py`, `ext/commands/bot.py` | Never: the connection loop crashes (`NoCrash`), a connection is left open (`NoOrphans`), or attempts follow without a pause (`FailuresArePaced`).<br>In the end: the bot gets online (`Connects`), `close()` ends everything (`CloseCompletes`), threads end (`ThreadsEnd`). | `LoginsSafety`: 2,894,634, safety.<br>`Reopen`: 904,770 |
| [gateway-limiter](gateway-limiter/README.md) | The limit on what a bot sends over its main connection. A second module, `BackgroundSends`: requests that let everything else go first. A third one, `PresenceLimiter`: the limit on changes of its presence | `gateway.py`, `client.py`, `shard.py`, `state.py` | Never: more messages in any 60 seconds than the limit (`LimitHolds`), or than Discord allows with the heartbeats (`DiscordAccepts`), or a wait of more than 60 seconds (`WaitIsBounded`).<br>In the end: every message goes out (`EverybodyGoes`), also one in the background (`BackgroundGoes`).<br>Presence, never: a call returns, and nobody sees its presence or a later one (`DoneMeansSeen`), or `guild.me` shows something else (`CacheIsRight`).<br>In the end: `close()` ends, although a cleanup waits for a call (`ClosingEnds`). | `PresencesLarger`: 37,442,327, safety.<br>`Presences`: 1,984,064.<br>`Background`: 111,099.<br>`Larger`: 13,680, safety.<br>`GatewayLimiter`: 3,808 |
| [guild-cache](guild-cache/README.md) | What the library knows about a server and its members after outages, new logins and partial updates. A second module, `MemberCache`: who is a member | `guild.py`, `state.py`, `member.py`, `message.py`, `threads.py`, `stage_instance.py` | Never: something deleted is still cached (`CacheMatchesServer`, `GhostsAreKnown`), a member who is there gets lost (`ValidMembersStay`), a message keeps an old channel (`MessageFollows`).<br>In the end: the cache is right (`EventuallyRight`), also the list of members (`MembersSettle`). | `GuildDeep`: 2,175,761, safety.<br>`MembersDeep`: 1,070,086, safety.<br>`MembersLive`: 37,342.<br>`GuildLive`: 18,479 |
| [help-command](help-command/README.md) | Several people who use `!help` at once, while the bot moves, replaces or removes the help command | `ext/commands/help.py`, `ext/commands/context.py`, `ext/commands/core.py`, `ext/commands/bot.py` | Never: an answer goes to another user (`AnswersItsOwnUser`), an error gets to another use (`ErrorsReachOwnHandler`) or to nobody (`ErrorsAreSeen`), a check is skipped (`CogCheckRuns`, `OwnChecksRun`).<br>In the end: every use ends (`UsesEnd`). | `Moves`: 1,129,560.<br>`Registration`: 16,733, safety |
| [http-ratelimit](http-ratelimit/README.md) | Keeping HTTP requests within Discord's rate limits | `http.py`, `utils.py` | Never: a refusal that the bot could foresee (`NoForeseeable429`), a free request while others wait (`NoIdleTokens`), a slow cancellation (`CancelIsPrompt`), an old request in a client that was started again (`OwnOpening`), a message twice because a reply was lost (`KeyedNeverTwo`).<br>In the end: every request ends (`EveryRequestEnds`). | `BothKinds`: 38,206,431, safety.<br>`FixedLive`: 3,359,895 |
| [interaction-response](interaction-response/README.md) | Answering a slash command or a click: one first response, then follow-ups, and the error handlers | `interactions.py`, `webhook/async_.py`, `app_commands/tree.py`, `ext/commands/context.py`, `ext/commands/core.py`, `ext/commands/hybrid.py` | Never: "done" without an accepted response (`DoneMeansAccepted`), a lost message (`SendNotLost`), a private one made public (`FallbackKeepsPrivate`), an error handled twice (`HandlersRunOnce`).<br>In the end: calls and commands end (`EveryCallReturns`, `CommandEnds`), the user gets an answer (`UserGetsAnswer`). | `DuplicateUserCode`: 2,064,234, safety.<br>`Privacy`: 509,931 |
| [ready-chunking](ready-chunking/README.md) | When a bot counts as ready, which servers it announces, and loading their members. Two more modules, `VoiceSessions` and `VoiceCleared`: which voice calls a new login ends or brings back | `state.py`, `client.py`, `shard.py` | Never: `on_ready` too early (`ReadyIsNotEarly`), a wrong list of servers (`CacheMatchesDiscord`), a wait that nothing can end (`NoOrphan`), a voice client that the library forgets (`NoVoiceOrphan`).<br>In the end: the bot becomes ready (`ClientBecomesReady`), servers are announced (`GuildsAreAnnounced`), members arrive (`MembersArrive`), `close()` returns (`CloseReturns`). | `Larger`: 3,697,741, liveness as invariants.<br>`Liveness`: 10,626, as temporal formulas.<br>`VoiceReopened`: 154,167, voice calls |
| [shard-supervisor](shard-supervisor/README.md) | A large bot with several main connections (*shards*): launch, reconnect and close them. A second module, `LoginSpacing`: logins close together | `shard.py`, `client.py` | Never: two connections for one shard (`OneSocketPerShard`), a shard comes back though the user disconnected it (`DisconnectSticks`), one waits for another's pause (`NobodyWaitsForAnothersBackoff`).<br>In the end: shards come back (`ShardsComeBack`), `close()` ends (`CloseFinishes`), users' calls return (`UserCallsEnd`).<br>Logins: never two within 5 seconds (`LoginsApart`), and everybody gets a turn (`EverybodyGoes`). | `ReopenSafety`: 1,513,504, safety.<br>`Reopen`: 118,984, of liveness only `ShardsComeBack`.<br>`NoReconnect`: 7,119 |
| [socket-reader](socket-reader/README.md) | The thread that reads voice packets and hands them to listeners, and the bot's question for its own address | `voice_state.py`, `gateway.py` | Never: the thread uses a full core (`NoSpin`), a listener misses a packet (`EveryListenerGetsIt`), an old answer counts (`OwnAnswer`).<br>In the end: the thread ends (`ReaderEnds`), the address is found (`DiscoveryFinishes`). | `Safety`: 14,095,389, safety.<br>`SocketReader`: 740,169 |
| [tasks-loop](tasks-loop/README.md) | Background loops (`@tasks.loop`): start, stop, cancel, restart, a new interval | `ext/tasks/__init__.py` | Never: two tasks for one loop (`OneTask`), a run after `stop()` or `cancel()` (`StopIsFinal`, `NoBodyAfterCancel`), a lost error (`ErrorsReported`).<br>In the end: a loop goes on (`KeepsRunning`), or ends when told to (`StopEnds`, `CancelEnds`). | `Deeper`: 515,508, safety.<br>`DeeperLive`: 318,618 |
| [view-store](view-store/README.md) | Which buttons or form answer a click or a submission, and when they time out | `ui/view.py`, `ui/modal.py`, `interactions.py`, `webhook/async_.py`, `state.py`, `abc.py`, `channel.py`, `client.py`, `message.py` | Never: a click gets lost (`ClickReachesView`), a form gets another user's text (`OnlyOwnUser`), something is left of an ended view (`NothingLeft`).<br>In the end: a view times out (`TimesOut`), `wait()` returns (`WaitReturns`), a submission is handled (`SubmissionHandled`). | `ImportedAndOwn`: 9,144,619, safety.<br>`MoreViews`: 5,365,178, safety.<br>`MoreModals`: 3,111,232, safety.<br>`ImportedModal`: 3,220,904.<br>`ModalStore`: 2,690,096.<br>`ViewLife`: 53,466 |
| [voice-client-api](voice-client-api/README.md) | Joining, moving between and leaving voice channels, with several calls at once, and coming back after a new login | `voice_state.py`, `voice_client.py`, `abc.py`, `client.py`, `state.py` | Never: a client comes back after `disconnect()` (`StaysEnded`), `move_to()` returns in the wrong channel (`HonestMove`), an old client ends its successor (`NoEviction`).<br>In the end: calls end (`CallsEnd`), library and Discord agree on the channel (`Settles`), ended clients are gone (`Vanishes`). | `Passing31`: 510,952,812, safety.<br>`Session22`: 1,663,234, with new gateway sessions |
| [webhook-ratelimit](webhook-ratelimit/README.md) | Requests to one webhook, in async code and in threads | `webhook/async_.py`, `webhook/sync.py`, `errors.py`, `utils.py` | Never: a request before the limit resets (`NoEarlySend`), a lock that nobody releases (`LockHasOwner`), a message sent twice because of a fix (`NoAddedDuplicates`), a wait for a client that is closed (`EndsWithClient`).<br>In the end: every request ends (`EveryCallFinishes`). | `WebhookRatelimit`: 789,530 |

Some models take another one's results for granted. shard-supervisor has a whole connection as one step, and gateway-client has the
inside of that step. interaction-response counts on webhook-ratelimit, and voice-client-api leaves encryption, audio and the reader
thread to their own models.

## Models of the fakes

The fakes in `tests/fakes` are stand-ins for Discord that run on the same computer. The tests connect the real library to them. A
fake that is wrong makes tests wrong, so the rules of each fake have a model too. Each has a single config, and no bugs: TLC must find
no error.

| Model | Plays | Code | Properties | States | Comparison with the code |
|---|---|---|---|---|---|
| [fakes-core](fakes-core/README.md) | The clock: a day passes at once | `tests/fakes/clock.py` | Time never goes back (`Monotonic`), timers fire in order (`Timers`), a stuck test is noticed (`Deadlock`) | 280 | `tests/test_fakes_core_graph.py` |
| [fakes-gateway](fakes-gateway/README.md) | The main connection: log in, resume, missed events | `tests/fakes/gateway.py` | Each answer is the one that the rules ask for (`Exact`), a request for a heartbeat is answered or times out (`Progress`) | 2,219 | `tests/test_fakes_gateway_model.py` |
| [fakes-http](fakes-http/README.md) | The REST API: messages, webhooks, rate limits | `tests/fakes/http.py` | Refused requests are counted (`Accounting`), one that fails before it arrives changes nothing (`Before`), a deleted webhook is gone (`Deleted`) | 1,104 | `tests/test_fakes_http_graph.py` |
| [fakes-interactions](fakes-interactions/README.md) | Slash commands, clicks and forms, and their deadlines | `tests/fakes/interactions.py` | One first response (`Once`), in time (`Prompt`), private answers stay private (`PrivateReply`) | 3,411 | `tests/test_fakes_interactions.py` |
| [fakes-voice](fakes-voice/README.md) | The voice server, with encryption and changes of the keys | `tests/fakes/voice.py` | 20 invariants, and a change of keys is carried out in the end (`EventuallyExecute`) | 1,213 | `tests/test_fakes_voice_model.py` |

TLC's graph of each of these models is in the repository. The test in the last column takes every edge of it with the real
fake, so the comparison needs no Java and runs in CI.

How it all fits together:

```mermaid
flowchart LR
    D[The real Discord] -- measured --> B[discord-behaviour.md]
    B -- assumptions --> M[Models of the library]
    B -- defaults --> F[Fakes in tests/fakes]
    FM[Models of the fakes] -- every edge --> F
    F -- play Discord --> T[Tests of the library]
    M -- bugs and their orders --> T
```

- [`discord-behaviour.md`](discord-behaviour.md) records where the real Discord differs from its documentation. The scripts that
  measured it are in `discord-behaviour/`. There is no model in that folder.
- The fakes follow these measurements. [The exceptions](discord-behaviour.md#the-fakes) are listed there.
- The models of the library have a Discord of their own, simpler than the fakes. The two aren't compared with each other.
- [`tests/live`](../tests/live/README.md) runs the library against the real Discord.
  [Its table of assumptions](../tests/live/README.md#assumptions) says which model depends on which one.

## Running them

You need Java and `tla2tools.jar` from the [TLA+ project](https://github.com/tlaplus/tlaplus/releases). The examples are
for TLC 1.8.0, which needs Java 11 or later.

**One model.** Go to its folder first: TLC doesn't accept a module in another one. Then name the config and its module:

```sh
JAR=/path/to/tla2tools.jar
cd specs/shard-supervisor
java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -workers auto -noGenerateSpecTE -config ShardSupervisor.cfg ShardSupervisor.tla
```

It ends with `No error has been found` and 6,304 distinct states. Useful options:

- `-noGenerateSpecTE` keeps TLC from writing a `..._TTrace_....tla` and a `.bin` file next to the model whenever a property fails.
- `-lncheck final` checks liveness once, when all states are known. That is faster for large configs.
- `-coverage 1` counts how often each step was taken.
- `-Xmx8g`, before `-cp`, gives Java more memory.

If a property fails, TLC prints the steps that lead there. It stops at the first failure, so the number of states then varies from
run to run.

**All configs of a model.** Eleven folders have a script that runs them one after another and compares each with the expected result:
cached-edits, command-concurrency, command-translator, command-update, event-waiters, gateway-client, guild-cache, help-command,
interaction-response, ready-chunking and view-store.

```sh
cd specs/gateway-client
python run_all.py "java -XX:+UseParallelGC -cp $JAR tlc2.TLC -workers auto -noGenerateSpecTE"
```

Names of configs after the command limit it to these. They are separated by spaces, and in command-concurrency,
command-update, help-command and ready-chunking by commas.

In the other folders, use a loop in bash and compare with the table in the README:

```sh
run() {  # run MODULE CONFIG...
    module=$1; shift
    for c; do
        java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -workers auto -noGenerateSpecTE -config "$c" "$module.tla" > "${c%.cfg}.out"
        echo "${c%.cfg}: $(grep -Em1 'No error|violated|failed' "${c%.cfg}.out")"
    done
}
cd specs/dave-session
run DaveSession *.cfg
```

| Folder | Commands |
|---|---|
| audio-player | `run FFmpegSource FFmpeg*.cfg`, `run AudioPlayer $(grep -l Players *.cfg)` |
| extension-lifecycle | `run CogRegistration Cog*.cfg`, `run ExtensionLifecycle Ext*.cfg` |
| http-ratelimit | `run HttpReopen $(grep -l Openings *.cfg)`, `run LostReply $(grep -l Keyed *.cfg)`, `run HttpRatelimit $(grep -l Kinds $(grep -L -e Openings -e Keyed *.cfg))`, `run HttpBuckets $(grep -l Routes *.cfg)`, `run MergedRetry $(grep -l "Limiters =" *.cfg)`, `run TwoLimiters $(grep -L -e Kinds -e Routes -e "Limiters =" *.cfg)` |
| webhook-ratelimit | `run WebhookReopen $(grep -l Others *.cfg)`, `run WebhookRatelimit $(grep -L Others *.cfg)` |
| shard-supervisor | `run LoginSpacing $(grep -l Space *.cfg)`, `run ShardSupervisor $(grep -L Space *.cfg)` |
| gateway-limiter | `run PresenceLimiter Presences*.cfg`, `run BackgroundSends Background*.cfg`, `run Rejoin Rejoin*.cfg`, `run GatewayLimiter $(ls *.cfg | grep -v -e Presences -e Background -e Rejoin)` |
| All others, with the fakes | One module: `run MODULE *.cfg` |

All of them together take many hours. The longest run in the READMEs is `Passing31` of voice-client-api with 2 h 57 min.

The fakes' READMEs say how to make their graphs again after a change of the model.

## When a library file changes

Find the file here, then search the README and the `.tla` file of each model for the function that changed. Several READMEs have a
table of the code that each step stands for, under "What is modeled".

| File in `discord/` | Models |
|---|---|
| `abc.py` | ready-chunking, view-store, voice-client-api |
| `app_commands/checks.py` | command-concurrency |
| `app_commands/commands.py` | command-translator |
| `app_commands/tree.py` | command-translator, extension-lifecycle, interaction-response |
| `channel.py` | cached-edits, view-store |
| `client.py` | command-translator, event-waiters, gateway-client, gateway-limiter, ready-chunking, shard-supervisor, view-store, voice-client-api |
| `errors.py` | webhook-ratelimit |
| `ext/commands/bot.py` | command-concurrency, event-waiters, extension-lifecycle, gateway-client, help-command |
| `ext/commands/cog.py` | command-update, extension-lifecycle |
| `ext/commands/context.py` | command-concurrency, help-command, interaction-response |
| `ext/commands/cooldowns.py` | command-concurrency |
| `ext/commands/core.py` | command-concurrency, command-update, extension-lifecycle, help-command, interaction-response, tasks-loop |
| `ext/commands/help.py` | help-command |
| `ext/commands/hybrid.py` | command-concurrency, command-update, extension-lifecycle, interaction-response |
| `ext/tasks/__init__.py` | tasks-loop |
| `gateway.py` | dave-session, event-waiters, gateway-client, gateway-limiter, socket-reader |
| `guild.py` | cached-edits, guild-cache |
| `http.py` | gateway-client, http-ratelimit |
| `interactions.py` | cached-edits, interaction-response, view-store |
| `member.py` | guild-cache |
| `message.py` | cached-edits, guild-cache, view-store |
| `player.py` | audio-player |
| `poll.py` | cached-edits |
| `scheduled_event.py` | cached-edits |
| `shard.py` | gateway-limiter, ready-chunking, shard-supervisor |
| `stage_instance.py` | guild-cache |
| `state.py` | cached-edits, command-translator, event-waiters, gateway-limiter, guild-cache, ready-chunking, view-store, voice-client-api |
| `threads.py` | cached-edits, guild-cache |
| `ui/modal.py` | view-store |
| `ui/view.py` | view-store |
| `utils.py` | cached-edits, http-ratelimit, webhook-ratelimit |
| `voice_client.py` | audio-player, dave-session, voice-client-api |
| `voice_state.py` | dave-session, gateway-limiter, socket-reader, voice-client-api |
| `webhook/async_.py` | cached-edits, interaction-response, view-store, webhook-ratelimit |
| `webhook/sync.py` | cached-edits, webhook-ratelimit |

A model needs a change if the code now does something else between two points where another task or thread can run: a new `await`, a
moved assignment, another order of two steps. The model then gets the same steps, and its configs run again. A bug fix gets a name
in `Fixed` and a config that leaves it out and must fail. Renaming and refactoring between such points changes nothing.

After a change in `tests/fakes`, the test in the last column of [the fakes' table](#models-of-the-fakes) fails if code and model differ.
If Discord behaves differently than assumed, `discord-behaviour.md` comes first, then the fakes and the models that
[depend on it](../tests/live/README.md#assumptions).

## What isn't modeled

Most READMEs end with a list, "Left out". The gaps that several models share:

- **Contents.** What messages, embeds, events and audio packets contain, and the objects made from them.
- **Real durations**, and how long something takes under load.
- **Larger numbers** of tasks, shards, servers and calls than the bounds of the configs. Several models have one server, one message or one
  command, because others share nothing with it.
- **Other libraries.** asyncio, aiohttp, davey and ffmpeg are taken to work as documented.
- **Python before 3.12.** There, `asyncio.wait_for` runs its work in a task of its own, which adds orders. gateway-client and
  shard-supervisor leave them to the tests.
- **More than one reopening** of a client with `clear()`.

Gaps in one area:

| Area | Left out |
|---|---|
| Voice | Video, decryption, and encryption versions above 1. The steps of joining with voice clients in several servers at once, and channels that aren't cached. The settings of the audio encoder, and `FFmpegOpusAudio.probe()`. |
| Gateway and shards | Threads that call `dispatch()`, and members that join or change while a server loads. |
| HTTP | Logging in, files and forms, downloads from Discord's file server, and values in the rate limit headers that aren't whole numbers. |
| Webhooks | A request to the same webhook from an aiohttp trace callback in async code, which hangs. Several processes that use one webhook. |
| Interactions | Errors in autocomplete, attachments, and the error handlers of groups and cogs, which run like the command's own. |
| Views | `Client.remove_dynamic_items`, and what a button's callback does. |
| Commands | What happens to the uses that are running if `Command.update` gives the command a new limiter. `Command.update` on a copy of a command, as each instance of a cog has. Callbacks that invoke their own command with `wait=True`. |
| Extensions | Hooks that load other extensions, and the inside of command groups: nesting, aliases, names used twice. |
| Background loops | Time zones, daylight saving time, and calls from other threads. |

No model covers the rest of the library, such as the arguments and converters of commands, what an upload of slash commands
contains, permissions, and what else is in the cache, such as users and roles.
