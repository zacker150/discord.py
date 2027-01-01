# Virtual time and Discord JSON for tests

## In plain words

Tests can make a day pass without sleeping, detect a stalled coroutine, and build Discord JSON that the library can actually read. The shared helpers live under `tests/fakes`. They never log in to Discord. The only network traffic in the tests is local.

## Discord background

A guild is a server, a member is a user in a guild and a role carries permissions. A thread is a channel. A snowflake is a 64-bit ID whose high bits encode a creation time. READY lists initially unavailable guilds. GUILD_CREATE normally supplies their full details. An interaction carries a command or component action. Its resolved data maps IDs to the objects that the command refers to.

## The fake

```python
import asyncio
from fakes.clock import fake_clock
from fakes.payloads import message, snowflake, validate

@fake_clock
async def test_message():
    loop = asyncio.get_running_loop()
    before = loop.time()
    await asyncio.sleep(86400)
    assert loop.time() == before + 86400
    body = message(snowflake(1700000000), content='hello')
    validate('MESSAGE_CREATE', body)
```

`run(coro)` returns the result or raises. `settle()` drains ready work and `until(predicate)` waits for a condition. `ThreadClock` can replace the time module on a synchronous adapter. Its optional `before_sleep` hook can block or raise. `FakeClockLoop` exposes the underlying selector loop for low-level scenarios. Call `finish()` when owning it directly.

**Socket safety.** An empty poll cannot tell whether a packet is still travelling. The fake polls with zero timeout before every jump. If a descriptor other than the loop's self-pipe remains registered without ready events, it refuses to jump with `UnsafeJump`. A real server test needs its own real event loop. Wait for a protocol acknowledgement or a recorded receipt for every expected transmission before calling synchronous `skip(seconds)`. The offset lasts for that loop. No generic helper can infer completion from silence, including after `settle()`. Manual skips expire all intervening deadlines at once.

Each loop owns a threading event. The selector opens a self-pipe only when it must block on both a real descriptor and a thread. This avoids creating a local TCP connection for every loop on Windows. If registration fails, the loop closes both socket ends and can retry.

For a known cross-thread producer, enter `with loop.external():` on the loop thread before starting it and await its signal inside the block. The producer must post using `call_soon_threadsafe`. This explicit promise freezes time. An undeclared future thread cannot be distinguished from a deadlock. A promised producer which never posts can wait forever.

Executor jobs register automatically. While a job runs, an otherwise idle loop waits up to the next deadline in real time and advances by elapsed time. This lets a worker await a coroutine that sleeps. The guard covers both the job and delivery to its asyncio future. Either callback can arrive first, even during registration. Cancelling the wrapper leaves a running job guarded. Once both futures are done, the job no longer blocks `skip()`, even if bookkeeping callbacks are still queued. Combining a worker with a frozen promise or a quiet socket still requires a real wake-up. Manual skips reject nonfinite or negative steps, positive steps lost to rounding, and real-loop offsets that would make the clock resolution ineffective.

**Shutdown** works like `asyncio.run`, with the following differences. The runner cancels a snapshot of pending tasks and waits for them before closing the remaining async generators together. An async context manager in a cancelled task can therefore finish its own exit. New tasks created by a cancellation handler or generator can run while it awaits them.

* Automatic generator finalizers continue through the generator phase. An ordinary child task already pending at the cancellation snapshot still receives cancellation, even if a finalizer awaits it. The child in `test_existing_finalizer_child` is cancelled by both runners on all four tested Python versions.
* The fake waits for registered workers and declared producers, runs a batch of callbacks that are ready or due and repeats the phases for remaining work. This cancels a heartbeat started during cleanup. Draining callbacks alone does not advance to future timers.
* Unobserved task errors, callback errors and generator cleanup failures, including `pytest.fail()`, fail the scenario. A main exception, cancellation or interrupt stays primary. An explicit cause survives, with the cleanup failure attached as context and, where available, a note.
* If nothing can wake cleanup, the fake cancels the stalled work and lets cooperative cancellation handlers finish before reporting `Hang`. Like `asyncio.run`, it can run forever if a cancellation handler or generator never finishes while timers keep firing. A producer that never fulfils its promise can also block shutdown. Cleanup that stalls a second time after that cancellation is abandoned, so its tasks and sockets can stay open after `Hang`.
* A million turns without any progress of time, socket event or worker raise `EndlessLoop` and name the busy tasks. That takes several seconds, and turns a task that restarts itself without a pause into a failure. `FakeClockLoop.endless` changes the number. The length of a run whose time goes on is unlimited. So this doesn't stop a test that waits for something that never happens while a client is connected, because its heartbeats and reconnects move the time on. Put a limit on such a wait: `await asyncio.wait_for(until(...), 600)` ends after 600 virtual seconds.

`payloads` supplies `user`, `member`, `role`, `channel`, `thread`, `guild`, `unavailable_guild`, `message`, `voice_state`, `application` and `interaction`. The first argument is an integer or decimal string. For members and voice states it identifies the user. Overrides use wire types. `snowflake(at)` takes Unix seconds or an aware datetime and returns a string. `validate(kind, body)` accepts object names and supported dispatch names case-insensitively, raising ValueError on a violation. Call it again after modifying a payload.

The generated `tests/fakes/schema.json` has 80 object shapes, 659 field entries including inherited rows and 44 enum bindings. The objects map uses Discord's trailing question mark for optional keys and leading question mark for nullable types. Each entry is a field rule under P4–P7. `schema.py` names the original headings in SECTIONS and ENUMS. The generator merges event extras, handles the READY application subset and the unavailable guild example, and includes source digests so prose-only edits also cause a diff. Status sets and other inline constraints require manual review on drift.

The validator checks incoming payloads. The January 1, 2027 [OpenAPI comparison](https://github.com/discord/discord-api-spec/tree/860a27080be053cf05dc1a7f810eec5e0631ef43/specs) observed public flags and primary-guild information on message users, nullable member profile and role icon fields, and guild home and widget fields. Builders provide those defaults. The current-user and current-application REST builders add account and application metadata only to their corresponding REST projections. It checks wire types before applying event and cross-field rules. The builder supplies the matching primary color or flag representation when only one is overridden. When supplying both, keep them consistent. Pass `guild_id` at construction for a guild interaction and supply a member override if needed. A DM interaction uses a user. The authorizing user can differ from the user who acted.

## Properties

The table groups field-level rules by the check that enforces them. Every field row in the schema is part of P4–P7. The resource tables cover users and profiles, guilds and members, channels and thread metadata, messages and embeds, voice states, applications, emoji, stickers, webhooks, roles and role tags. The gateway tables cover Hello, Ready, Guild Create, Guild Members Chunk, Message Create, presence, activity and voice events. Interactions include resolved objects, data variants and callback resources. These labels correspond to the pages in the source table.

| ID | Observable rule | Reference and short extract | Check |
|---|---|---|---|
| C1 | Loop time never decreases. | Event loop, loop.time, “monotonic clock” | TLC, replay, fuzz |
| C2 | Automatic jumps follow ready work and reach the earliest live deadline exactly. Ties have no promised order. | Fixture policy. Event loop, Scheduling delayed callbacks, permits one clock resolution early. | TLC, replay, fuzz, test |
| C3 | Cancelling a timer suppresses it. Repeated cancellation is harmless. | Event loop, Handle.cancel, “Cancel the callback” | TLC, replay, fuzz |
| C4 | A promised producer freezes time. A cross-thread callback wakes the selector. | Developing with asyncio, Concurrency and multithreading, “from another OS thread” | TLC, replay, test |
| C5 | Readable sockets are served. A registered but quiet socket precludes automatic jumps. | Event loop, Watching file descriptors, “available for reading”. Refusal is a test policy. | TLC, replay, test |
| C6 | An idle closed system with no live finite timer raises Hang. | Test policy for Event loop, Running and stopping the loop | TLC, replay, test |
| C7 | With eventual absence of other work and weakly fair polling, each live timer fires unless cancelled or closed. | Fixture policy for Coroutines and tasks, Sleeping | TLC, replay |
| C8 | Unhandled callbacks and task failures fail the scenario, including retained tasks. | Developing with asyncio, Detect never-retrieved exceptions, “Task exception was never retrieved” | TLC, replay, test |
| C9 | Model Close clears pending work. Python tests compare cancellation and generator cleanup with asyncio.run and check the fixture differences above. | Runners, asyncio.run, “finalizing asynchronous generators” | TLC, replay, fuzz, test |
| C10 | Manual advancement rejects negative and nonfinite steps and guards active producers on the fake loop. | Test policy for Event loop, loop.time | test |
| C11 | Synchronous sleeps add their durations under a lock, unless interrupted. | Test policy for thread-based adapters | test |
| C12 | Concurrent settle calls drain ready work and due timers. Virtual until uses one private context for the first and all later evaluations. | Fixture policy for Event loop, Scheduling callbacks | test |
| C13 | Finished tasks and their results can be collected during a run. The runner also checks retained direct tasks. | Fixture policy for Developing with asyncio, Detect never-retrieved exceptions | test |
| C14 | A worker can await a timer. Its guard covers wrapper cancellation and result delivery in either callback order and permits a skip once both futures finish. | Fixture policy for Event loop, Executing code in thread or process pools | test |
| P1 | Wire IDs are unsigned 64-bit decimal strings. | Reference, Snowflakes, “up to 64 bits” | schema, fuzz |
| P2 | The upper 42 bits count milliseconds from 2015-01-01 UTC. Generated lower bits are zero. | Reference, Snowflakes, “Discord Epoch” | schema, fuzz |
| P3 | The message send time is in the snowflake millisecond. Dates need a timezone. | Message Structure, “when this message was sent”. Reference, ISO8601 Date/Time. Exact agreement is a fixture invariant. | schema, fuzz |
| P4 | Each unmarked field must exist. Optional fields can be absent. | Reference, Nullable and Optional Resource Fields, “names that are suffixed with a question mark” | schema, fuzz |
| P5 | Null needs an explicitly nullable type or a null-only tag. | Reference, Nullable and Optional Resource Fields, “types that are prefixed”. Permissions, Role Tags Structure, “set to null” | schema, fuzz |
| P6 | Known fields, list elements and nested objects have the table types. Booleans cannot substitute for integers. | Resource and event structures below, “Field” and “Type” columns | schema, fuzz |
| P7 | Enum values belong to the corresponding table, including channel, message and interaction types. | Channel Types, Message Types, Interaction Type and the other ENUMS sections in schema.py | schema, fuzz |
| P8 | Permissions, allow and deny are decimal strings. | Permissions, “variable-length integer serialized into a string” | schema, fuzz |
| P9 | The everyone role shares its guild ID. | Permissions, Role Object, “same ID as the guild” | schema, test |
| P10 | Default reaction selects exactly one emoji identifier. Forum tags allow at most one. | Channel, Default Reaction Structure and Forum Tag Structure, “Exactly one” and “At most one” | schema, test |
| P11 | A thread is an announcement, public or private thread with valid archive duration. | Channel Types and Thread Metadata Structure, “60, 1440, 4320, 10080” | schema, test |
| P12 | READY guilds start unavailable. GUILD_CREATE has an unavailable variant and GUILD_DELETE permits an absent flag. | Gateway Events, Ready, “start out as unavailable”, Guild Create and Guild Delete. Guild, Example Unavailable Guild | schema, test |
| P13 | READY uses a two-integer shard pair when present and a partial application with id, flags and flags_new. | Gateway Events, Ready Event Fields, “Contains id, flags, and flags_new” | schema, test |
| P14 | GUILD_CREATE includes active threads and excludes archived threads. Embedded voice states omit the guild ID. Separate voice updates use their own tables and the server endpoint can be null. | Gateway Events, Guild Create Extra Fields, “All active threads”, Voice State Update and Voice Server Update Event Fields | schema, test |
| P15 | Member chunks have a zero-based index below the count, at most 1,000 members and at most 32 UTF-8 nonce bytes. | Gateway Events, Request Guild Members and Guild Members Chunk, “up to 1000 members per chunk” | schema, test |
| P16 | Non-ping interactions carry data and locale. A guild supplies a member with an invoking user. DMs supply the user directly. The context, if supplied, must agree. | Interactions, Interaction Structure and Interaction Context Types, “when invoked in a DM” | schema, test |
| P17 | Resolved IDs match keys numerically. A member needs a corresponding user and omits user, deaf and mute. Channels need id and type, allow the listed fields, and require metadata for threads. | Interactions, Resolved Data Structure, “corresponding User” and “thread_metadata” | schema, test |
| P18 | Extra top-level fields require allow_extra. | Undocumented policy for evolving tables | schema, test |
| P19 | Guild event members include pending. A member attached to MESSAGE_CREATE omits user. | Guild, Guild Member Structure, “pending” and “won't be included” | schema, test |
| P20 | A standalone emoji needs a name. A deleted reaction emoji may have null name. | Emoji Structure, “only in reaction emoji objects” | schema, test |
| P21 | Callback response interaction types and resource types use distinct enums. Activity and message resources depend on callback type. | Interactions, Interaction Callback Object and Interaction Callback Resource Object, “Only present if type” | schema, test |
| P22 | Incoming activities carry up to two button labels. Presence status is online, idle, dnd or offline. Offline users have no active platforms. | Gateway Events, Activity Buttons, “array of strings”, Presence Update and Client Status | schema, test |
| P23 | Mention members are partial. Ephemeral events omit guild and member. Webhook events omit member. Channel type uses the channel enum. | Gateway Events, Message Create Extra Fields, “Missing for ephemeral messages and messages from webhooks” | schema, test |
| P24 | References carry channel IDs. Replies identify the same channel and guild. Thread starters identify a parent message and have no content, embeds or attachments. Only types 19, 21 and 23 allow referenced_message. A forward pairs its source ID with one snapshot of the documented subset. | Message Structure note 4, Message Reference Content Attribution, Message Reference Types and Message Snapshot Structure, “author is excluded” | schema, test |
| P25 | Select components supply values. Entity selects supply IDs. Command options carry a value or nested options. | Interactions, Message Component Data and Application Command Interaction Data Option, “mutually exclusive”. [Component reference](https://docs.discord.com/developers/components/reference.md#channel-select-interaction-response-structure) | schema, test |
| P26 | PING omits data and locale. Guild installation owners identify the guild or use zero in a bot DM. Modal metadata refers to a command or component. | Interactions, Interaction Structure and Authorizing Integration Owners. Message, Modal Submit Interaction Metadata | schema, test |
| P27 | Color matches primary_color. Additional role colors require the enhanced guild feature when the feature list is available. | Permissions, Role Colors Object, “primary_color” | schema, test |
| P28 | Application flags fit 31 bits and agree with the low bits of flags_new when both are present. | Application Flags, “beyond bit 30” | schema, test |
| N1 | Username and nickname sanitization, content limits, attachment size policy, mentions and intent-based redaction depend on request context. | Usernames and Nicknames, Message Structure and Create Message, “MESSAGE_CONTENT” | not checked, outside structural validation |
| N2 | Permissions arithmetic, member filtering, thread visibility, role assignment, partial payload selection and authorization depend on server state. | Permissions, Permission Hierarchy. Gateway Events, Request Guild Members. Channel, Threads, “active threads” | not checked, state belongs to the server fakes |
| N3 | Opaque resources, payload types on additional pages, arbitrary extra nested keys, REST request parameters, endpoint and delivery behavior are outside the field tables here. | Reference, API Versions. Application, Integration Types. Message, “message components” | not checked, separate API areas |
| N4 | Concurrent real producers, OS scheduling, relative timing between distant peers and non-cooperative tasks have no progress guarantee. | Developing with asyncio, Concurrency and multithreading, “not thread safe” | not checked, requires environmental assumptions |

## Clock model and evidence

Asyncio specifies monotonic time, cancellation, thread-safe posting and readiness callbacks. Its documented delayed callbacks may run up to one resolution early. Exact automatic jumps, refusal to pass an idle socket, explicit promises, raising Hang, and escalating unobserved errors to assertions are fixture policies. The model combines these policies with the documented scheduling constraints.

`Clock.tla` describes one polling decision at a time. A state records time, two live timer bits, the external source, the last observed output and a sticky error bit. The client can schedule either future deadline, cancel even absent handles, post work, supply a readable socket, leave it idle, promise or release an external wake, log an error or close. Cancellation labels record the input even if the handle is absent. Only terminal stuttering follows Close. Poll has mutually exclusive cases. Timers requires the expected delivery and Preserve protects other live handles. Failure checks persistence through intervening actions.

`Contracts` independently specifies the guard and complete postcondition of every action. At each reachable state, `ENABLED` checks both that the input is possible exactly when predicted and that no possible successor differs from the expected state. Updating selected tuple entries with `EXCEPT` preserves the rest, including unrelated timers, sources and errors. This also checks actions whose output equals the current state. Poll consumes ready sources, retains a promise or idle socket, and changes time only on a timer delivery.

Two ordered future instants are the smallest domain that distinguishes first from last and permits cancellation of either while retaining the other. Zero, one or two pending handles and a single source cover every branch of the decision. One pending error suffices to distinguish success from failure. These bounds do not establish a cutoff theorem. Simultaneous arrivals, tied deadlines, races, arbitrary queue lengths, task cancellation internals and floating-point arithmetic are outside the graph. Only Poll has weak fairness. A client that keeps posting work or withholds a promised wake need never reach a timer.

TLC generated 2,159 states including repeated successors, found 280 distinct states, and completed in 2 s. The action-labelled dump contains 2,158 edges over 14 labels, including 274 polls, 274 closes and six terminal self-loops. Counts for negative runs vary with parallel search order. An invariant violation at initialization counts as one generated and one distinct state. Times use TLC’s own elapsed time, excluding the scheduling queue.

Replay walks a path from Init to every edge on a single loop per path. Each step compares live handles by identity and multiplicity, their callbacks and arguments, the ready queue and every dequeued handle, socket registration and readiness, time, errors and outputs. A three-poll path delivers both timers and observes Hang. The test uses a real socket pair, posts a thread-safe callback before releasing the promise, and checks terminal `loop.close()` and `check_errors()` on Close. Replay observes a blocking request by calling the event's wait with zero timeout. A separate real thread wakes a blocking loop. The model has no tasks or generator phases. A separate comparison exercises `finish()` on complete scenarios.

For each tested input sequence the deterministic projection checks the model's predicted effect and rejects extra effects. This does not enumerate every possible Python input or history leading to the same vertex. C4–C5 model one promised or ready source, C8 models a reported error bit, and C9 models terminal clearing. Task lifetimes, concurrent cleanup, threads, patched clocks and OS socket behavior have separate tests. The replay checks individual C7 transitions. TLC checks liveness.

| Fault | Counterexample | Generated | Distinct | TLC time |
|---|---|---:|---:|---:|
| AllowLateSecond | Contracts | 1,184 | 210 | 2 s |
| back | Monotonic | 143 | 71 | 2 s |
| cancel | Cancellation | 153 | 68 | 2 s |
| CancelLosesSource | Contracts | 29 | 20 | 2 s |
| CancelReportsError | Contracts | 1 | 1 | 2 s |
| CancelWrongTime | Contracts | 1 | 1 | 2 s |
| DisableFirst | Contracts | 1 | 1 | 2 s |
| Drop | Timers | 103 | 66 | 2 s |
| DropArrive | Contracts | 1 | 1 | 2 s |
| DropReadyOnError | Contracts | 29 | 20 | 2 s |
| early | Timers | 127 | 66 | 2 s |
| ExtraTime | Contracts | 1 | 1 | 2 s |
| FailCleanClose | Contracts | 1 | 1 | 2 s |
| FakeError | Contracts | 1 | 1 | 1 s |
| Forget | Failure | 356 | 155 | 2 s |
| ForgetSecond | Contracts | 2 | 2 | 2 s |
| GhostFirst | Contracts | 1 | 1 | 2 s |
| hang | Deadlock | 95 | 54 | 2 s |
| HideError | Contracts | 1 | 1 | 2 s |
| ignore | Failure | 237 | 108 | 2 s |
| InventReady | Contracts | 1 | 1 | 1 s |
| JumpOnClose | Contracts | 1 | 1 | 2 s |
| LateTwo | Contracts | 39 | 28 | 2 s |
| leak | Cleanup | 259 | 107 | 2 s |
| LieCancel | Contracts | 1 | 1 | 2 s |
| LoopSoon | Contracts | 29 | 20 | 2 s |
| LosePromise | Contracts | 41 | 32 | 2 s |
| LoseSibling | Contracts | 9 | 6 | 2 s |
| LostSecond | Preserve | 1,408 | 258 | 2 s |
| MissFirst | Contracts | 1 | 1 | 2 s |
| MissSecond | Contracts | 1 | 1 | 2 s |
| NoTerminalStep | Contracts | 5 | 4 | 2 s |
| OverwritePromise | Contracts | 41 | 32 | 2 s |
| ReleaseAnywhere | Contracts | 1 | 1 | 2 s |
| Reopen | Contracts | 5 | 4 | 2 s |
| starve | Progress | 2,159 | 280 | 2 s |
| StuckRelease | Contracts | 41 | 32 | 2 s |
| SwapSource | Contracts | 1 | 1 | 2 s |
| wake | Wake | 180 | 75 | 2 s |

Each Python mutation runs in a temporary copy against a selected test. All 63 clock and 87 payload faults failed a test. The five deterministic Hypothesis properties each run 40 examples in CI and passed 1,000 examples in the long profile.

| Property | Oracle |
|---|---|
| test_asyncio_order | Identical schedules and cancellations on an unmodified asyncio selector loop, the fake and independently sorted live deadlines. Deadlines are distinct. |
| test_asyncio_shutdown | Each program runs on plain asyncio.run with short real sleeps and on the fake. Traces preserve order and multiplicity per owner, allowing different interleavings across owners. Programs include cancellation in progress, retained and dropped generators, async context managers, done and call_soon callbacks, tasks created during cleanup, shield, gather and nested gather, wait, as_completed, wait_for and, when available, TaskGroup and timeout. |
| test_exact_deadlines | Each wake equals the sorted floating-point sum of start and delay, including subnormal and large values. |
| test_overrides_and_wire | Every builder accepts both ID representations. Unicode overrides and IDs survive JSON round trips. Independent epoch arithmetic checks message time. |
| test_malformed_overrides | Random field substitutions raise ValueError or retain the supplied value and validate after a JSON round trip. This checks consistency, not an independent Discord oracle. |

## Windows verification

These core counts include the clock, graph and payload tests. The expected failure is `test_application_without_owner`, see [Not proven](#not-proven).

| Python | Passed | Expected failures |
|---|---:|---:|
| 3.10 | 103 | 1 |
| 3.12 | 105 | 1 |
| 3.14 | 105 | 1 |

TaskGroup and timeout cases run on Python 3.11 or later. The real-loop comparison uses a fresh `asyncio.run` per program. Its socket allocation depends on the host.

## Caller compatibility

Each Windows run used Python 3.14 and a separate archive of the indicated revision with the shared core files from `0e5a6bba` overlaid.

| Suite | Revision | Passed | Expected failures | Failed |
|---|---|---:|---:|---:|
| Interactions | `5a9f6e57` | 48 | 1 | 0 |
| HTTP | `d1965419` | 52 | 4 | 0 |
| Voice | `3f7714d5` | 54 | 3 | 0 |
| Gateway | `f60af8ad` | 134 | 7 | 0 |

The shared public builder names, signatures and defaults are stable. Validation requires the final wire shape at construction. For example, use `interaction(1, guild_id='9', member=member(2))` for a guild actor. A temporary DM with a nonzero guild installation owner fails validation. Use received button labels, select values, valid channel types, compatible message extras and the partial field sets described above. Supply timezone-aware timestamps and references that identify the original message for replies, thread starters and forwards. Both message and MESSAGE_CREATE check mention members. Use a real-loop receipt barrier before manual advancement. An unresolved worker still guards the clock after cancellation of its wrapper. Explicitly observe expected task exceptions.

## Not proven

The field tables are a snapshot. No live Discord account, network endpoint or undocumented response sample is an oracle here. All eleven builders have default, required-field deletion, nullability, wrong-type and JSON checks. Actual discord.py parses each default shape, including direct-message and guild interactions. A schema-valid application without the optional owner triggers `KeyError('owner')` in `discord/appinfo.py` at the unconditional lookup. `test_application_without_owner` is a strict xfail. The occurrence of that omission on the live current-application endpoint is unknown.

**Undocumented choices and options**

* Ties follow asyncio. Selector internals, task exception bookkeeping and clock resolution depend on CPython. The timer oracle checks order only. Plain task construction is observed via scheduling of the first step. Direct eager tasks that never schedule a step are outside that check.
* Virtual `until` checks immediately and after each turn in the same copied context. Predicate writes persist between checks and stay local to that copy. A real loop evaluates in the calling task and polls every millisecond. A zero-duration ThreadClock sleep skips the hook. Clock pacing during executor work depends on actual scheduling.
* Like `asyncio.run`, shutdown can issue a second cancellation to a task already handling the caller’s first one, so await the task when its cleanup must finish.
* `discord.py` resolves command users and members by exact string keys, so numerically equal IDs with different leading zeros can validate yet resolve to a `User` or `Object` instead of a `Member`.
* Caller-scheduled `aclose()` tasks are ordinary tasks and must be awaited by the caller if closure must finish before shutdown.
* Pin sources, consistency between DM channel types and guild references, and agreement between context-command target IDs and message references are unchecked.
* Snowflakes accept leading zeros and compare by numeric value. Numeric seconds use their decimal spelling and integer arithmetic to truncate to milliseconds independently of the caller's decimal context. The fixture accepts calendar dates in `YYYY-MM-DDTHH:MM:SS` form, an optional decimal fraction, and either `Z` or a signed `HH:MM` offset. Hours are 00–23, minutes and seconds 00–59. Fractional digits beyond microseconds are truncated. Tests cover Python 3.10, 3.12 and 3.14.
* Where Discord gives no minimum set of partial fields, both omission and presence are accepted. The field-specific minima in `_PARTIAL` cover reaction emoji IDs and names, resolved channel IDs and types, and resolved member roles and join times. The Guild Member table requires `flags` and the Resolved Data omissions do not list it. Discord's [User Command Interaction example](https://docs.discord.com/developers/interactions/application-commands.md#user-commands) omits it. Resolved members accept either form and check the type when present. Full members still require flags.
* A partial message may omit its reference. Only the listed keys are accepted in a snapshot. A user context command can have no target message. A reference can identify a guild even when the enclosing resource lacks a guild ID. The owner of a user installation need not match the actor. The default DM permission bits and owner are examples, overridable by the caller.
* `run` starts at zero unless given `start`. By default it temporarily patches time.monotonic, time.perf_counter and time.time process-wide. `patch_time=False` leaves all three real. Use `wall_start` for the Unix epoch offset, `loop.wall_offset` for wall-clock changes, and `patch_datetime=True` with clock patching to replace datetime in discord.utils and discord.ext.tasks. `fake_clock` takes the same options, as in `@fake_clock(patch_datetime=True)`. Without that option the library's dates stay real while snowflakes follow the patched time, so interactions count as expired and `Context.send` posts to the channel. Keep unrelated threaded work outside those patches.
* No automatic jump is safe for bytes in transit. Choose a real loop with explicit `skip` at a barrier or an in-memory scenario with automatic jumps. A producer outside the loop needs the explicit `external()` promise. No progress guarantee covers infinite ready work, ignored cancellation or an unfulfilled promise.
* Builder IDs, usernames, locale, example attachment size, permissions, default channel, voice session and UTC dates are fixture choices, overridable by keyword. A timestamp-derived ID has no uniqueness guarantee within a millisecond. The timestamp check is stronger than the field table alone. Objects are JSON dictionaries. Unknown top-level fields are rejected unless `allow_extra=True`. Unknown nested fields are tolerated except for explicit subsets such as snapshots and resolved channels. Extra data must still serialize to JSON. Partial tables check known fields when present. Resource references without a table here check only the object container. Presence users follow the documented ID-only exception. There is no inference of whether a server would choose to include an optional field.
* A test of a resource shape says nothing about HTTP status codes, OAuth scopes, permissions computation, actual intent selection, deliveries, traffic limits or stateful gateway transitions. The separate fakes own those decisions.

## How to run

From the repository root, with Python 3.14 and the test and voice extras installed, these commands exercise the checks.

```sh
python -m pytest -q
python -m pytest tests/test_fakes_core_clock.py tests/test_fakes_core_payloads.py tests/test_fakes_core_graph.py --hypothesis-show-statistics
python specs/fakes-core/schema.py
python specs/fakes-core/mutate.py
ruff format --check tests/fakes specs/fakes-core tests/test_fakes_core_clock.py tests/test_fakes_core_graph.py tests/test_fakes_core_payloads.py
pyright tests/fakes specs/fakes-core tests/test_fakes_core_clock.py tests/test_fakes_core_graph.py tests/test_fakes_core_payloads.py
```

Set `FAKES_LONG=1` for the long Hypothesis profile. The schema check downloads the listed pages with a generic user agent, prints a unified diff and returns nonzero on drift. `--write` updates the snapshot. Review prose changes and inline constraints as well as table changes. `--cache DIR` reads the same raw bytes from files named after each URL basename, using .md also for cached Python HTML.

From `specs/fakes-core`, pass an absolute path to the shared TLC runner and the path of an empty scratch directory.

```sh
python check_model.py "$TLC_RUNNER" "$SCRATCH"
python graph.py "$SCRATCH/Clock.dot"
git diff -- clock.graph
```

The runner provides TLC, memory scheduling and the `--all` batch option. For other TLC environments the model requires only the standard modules. The base options are `-config Clock.cfg -dump dot,actionlabels Clock.dot Clock.tla`. Negative configurations either select a Fault value and a property or change one action in scratch and check the independent Contracts invariant. The runner and scratch output are external to the repository.

## Source snapshots

Retrieved 2026-12-30. Digests cover raw bytes before parsing. The repository stores field names, types, enum values and digests only.

| Page | SHA-256 |
|---|---|
| [gateway-events.md](https://docs.discord.com/developers/events/gateway-events.md) | e9a2faeaec7e808751063b707a474c75aee9a1ae3192472f71f3dc7d7628ab3d |
| [application-commands.md](https://docs.discord.com/developers/interactions/application-commands.md) | 0dd514577c06b4b7eb146aa08ad9b828589b0dc51a737ffe27a197ee4c532d64 |
| [receiving-and-responding.md](https://docs.discord.com/developers/interactions/receiving-and-responding.md) | 362139cd3c105a37ff5d01b6fc5227f170e7bf39eab1dab315b58b4b86cb1d27 |
| [reference.md](https://docs.discord.com/developers/reference.md) | b23f32afb8845839d574390451820d5bdf185699fd2262c006ca40bff84e97ac |
| [application.md](https://docs.discord.com/developers/resources/application.md) | d82459bd061fd3a5c74132144dd516dfa53bf6c695a0414febfc21d5eb5d5ecf |
| [channel.md](https://docs.discord.com/developers/resources/channel.md) | 2228e28c487773801ffa827ccc7838f2758e15b7e990c17af938c31e07719778 |
| [emoji.md](https://docs.discord.com/developers/resources/emoji.md) | 059cce1109a17a7792fff1cddf3c5c941e818411f48f92de68d079320692ec79 |
| [guild.md](https://docs.discord.com/developers/resources/guild.md) | 31a7e099e03a99832c00e35d1824d9f1071e2ca757e277e88819f77b15bd164e |
| [message.md](https://docs.discord.com/developers/resources/message.md) | 2b6d151ae653c495801b1df76b14abbf305d19bfa38747a5ea6406b979a1a29c |
| [sticker.md](https://docs.discord.com/developers/resources/sticker.md) | b67c364fe74cee2dbf6a67dfc90a3e931f32abe833ca2ed35ba3e2adc5f8d7f0 |
| [user.md](https://docs.discord.com/developers/resources/user.md) | 4b772c07abbab97406d9dcfe83cca18b3b591eb3cadeb9fce6b4c97ae6ad07ac |
| [voice.md](https://docs.discord.com/developers/resources/voice.md) | 19efc1f09903d6848d93be5793f5d6e16473dde1527ef7d71f98b06210e7228d |
| [webhook.md](https://docs.discord.com/developers/resources/webhook.md) | 2e22a677824f0f1be935c98a9123d9d8ef768ad71153917639bcf29cd371ecfc |
| [permissions.md](https://docs.discord.com/developers/topics/permissions.md) | 4f731407fd09b746db4809a88b52b65500ef147bcba72d7f4ca0804ba0f9c7d1 |
| [asyncio-dev.html](https://docs.python.org/3.14/library/asyncio-dev.html) | 84aea9a901ff60b1db6761ba3079d61a3676a63a74457e5063f2229a1b8d0284 |
| [asyncio-eventloop.html](https://docs.python.org/3.14/library/asyncio-eventloop.html) | dc2e95302b9ea156472d40ac06e5510386cb9edb2a35d751ba4081e5d206e69b |
| [asyncio-runner.html](https://docs.python.org/3.14/library/asyncio-runner.html) | 932e214d6bacaf4cd460e8aec6a3efa83f337e4381fe689ee9d6367f72a6a6d2 |
| [asyncio-task.html](https://docs.python.org/3.14/library/asyncio-task.html) | 47a9de9eb2d91b63855c8eb2a0158976964cf591c452dedb396d36e49677dd87 |
