# Test Discord gateway connections locally

## In plain words

The fake takes the server side of discord.py's event connection. Tests can disconnect a bot while events arrive, make it reconnect, and check exactly which events it receives. A test can run the same rules on an in-memory socket or on an ephemeral port bound to 127.0.0.1. No Discord account is involved.

## Discord background

One WebSocket is one connection. A login creates a session that can outlive it. Discord assigns each dispatch (an event such as a message) a sequence number. A client reconnecting with RESUME supplies its last number. Discord replays the gap before announcing RESUMED. IDENTIFY instead starts over. A guild is a Discord server. Shards split traffic by guild ID. Intents are bits selecting families of events, sometimes subject to approval. The client sends periodic heartbeats even when nothing happens.

## The fake

`Gateway(now, guilds, ...)` owns one bot's sessions, permissions, membership and rate counters. Supply a monotonic function in seconds. `connect()` returns a synchronous peer, `receive(text)` takes one client frame, and `out` holds dictionaries or integer close codes. `tick()` checks deadlines. Call `check(*expected_violations)` at the end of a rules test. It consumes the exact list of expected diagnostics. A server context checks automatically.

`Server.memory(url)` implements the socket methods discord.py uses. Call `cleanup()` after using memory alone. `async with Server(gw)` adds loopback and automatic cleanup. Loopback watches deadlines automatically for time.monotonic and the running event loop’s time method. Other clocks and memory sockets require explicit server.tick() calls. At exact equality a beat is still on time. Use `server.running(client, memory=True)` for a real client with local login responses. The default uses loopback. For a separate HTTP fake mount `server.handle` on its gateway paths and set `gw.url` and `gw.resume_url`. The login helper rejects unrelated REST calls. It patches only the client instance. Tests control the client's own identify delays and backoff.

```python
from fakes.gateway import Gateway, Plan, Server
from fakes.payloads import guild

async def example():
    gw = Gateway(lambda: 0, [guild(42)])
    server = Server(gw, Plan(hold={'GUILD_CREATE'}))
    wire = await server.memory()
    assert (await wire.receive()).json()['op'] == 10
    await wire.send_str('{"op":2,"d":{"token":"test","intents":1,'
                        '"properties":{"os":"x","browser":"x","device":"x"}}}')
    assert (await wire.receive()).json()['t'] == 'READY'
    await wire.release()
    assert (await wire.receive()).json()['t'] == 'GUILD_CREATE'
    await wire.close()
    await server.cleanup()
```

`gw.dispatch(name, body)` routes a supplied event. `join(guild)` adds a guild, `available(guild)` restores one and `delete(id, outage=...)` distinguishes a loss of service from leaving. Supply complete member fixtures when testing requests. For opcode 4 pass `voice=place.update` from the voice fake. The callback takes the data object and returns ordered (event name, body) pairs. Set the voice-states intent for state events. Use `connection.signal(1)`, `signal(7)`, `signal(9, resumable)` or `close(code)` to initiate server actions. Call `await server.flush()` after external actions and `await server.tick()` after changing virtual time. Client sends flush automatically.

Plans apply in order, then by path in `hosts`. `refuse` is an HTTP status or zero for reset. `first` can be 10, 7, a close code or None for silence. `lose` drops responses and `hold` gates them by name or opcode. `release(index)` permits reordering. `blackhole` loses writes, `broken` fails them, `close_gate` delays client close, and `abort()` resets a connection. An async `intercept(wire)` runs after each client input before delivery and can edit the queue, wait on an event or fail the test. The server releases its own gates during cleanup. Pending memory readers observe CLOSED, including after repeated cleanup. A test exception takes precedence over errors during cleanup. The loopback adapter reports errors from callbacks at cleanup. Memory calls raise them directly.

`hello_gate` delays HELLO (also the return from memory attach), `pause_gate` pauses transport reads or the memory writer, and `reset_on` drops the connection after a selected client opcode. `proxy_close(code)` can change the close code delivered to the client without changing the server decision. Use `gw.resume_urls[shard]` to advertise a different path per shard, such as `gw.resume_url + '/0'`. History, wires, connections, received messages, `data(op)`, client close codes, session logs and violations remain available for inspection.

## Properties

References below use G for [Gateway](https://docs.discord.com/developers/events/gateway.md), E for [Gateway Events](https://docs.discord.com/developers/events/gateway-events.md), O for [Gateway codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md), L for [the member request change](https://docs.discord.com/developers/change-log.md#introducing-rate-limit-when-requesting-all-guild-members) and A for [Application](https://docs.discord.com/developers/resources/application.md). Field names in backticks are short extracts. The schema includes the field rows from the core tables. Conformance means the bounded transition check below. Test means a deterministic witness in the gateway tests. There are 50 rows. Checks overlap across 10 TLC, 10 conformance, 9 schema, 19 fuzz and 26 deterministic test rows. The remaining 18 rows identify unchecked behavior, grouped by event family with selected field-level gaps. Each check applies only to the portion described in the evidence below. The table groups related rules and does not claim complete coverage of every field of every event. All listed checks passed for the fake. The unchecked rows explain coverage gaps. Client discrepancies are listed separately.

| ID | Reference and short extract | Observable rule | Check |
|---|---|---|---|
| H1 | G Connection Lifecycle, E Hello `heartbeat_interval` | First normal response is opcode 10 with an integer interval in milliseconds. | TLC, conformance, schema, fuzz |
| H2 | G Heartbeat Requests, O Gateway Opcodes `ACK` | A heartbeat before or after login gets 11. Discord may request an extra beat with 1. | TLC, conformance, fuzz |
| H3 | G Heartbeat Interval `jitter` | The first beat can occur within one interval. Accept early beats. Silence past the deadline closes the connection and permits resume. An outstanding request eventually clears under timeout fairness. | TLC, conformance, fuzz |
| H4 | E Heartbeat `s` | Client sends the last received sequence or null before events. Use the last dispatch handed to the transport. Held or lost dispatches do not count. The synchronous rules treat queued output as delivered. | test, fuzz |
| P1 | G Sending Events `4096 bytes`, E Payload Structure `op` | JSON text with integer opcode and data. Reject malformed input or more than 4096 UTF-8 bytes with 4002. | test, fuzz |
| P2 | E Event Names and Payload Structure `d`, `s`, `t`, G Connecting `encoding` | JSON, named dispatches with integer sequence, null name and sequence on controls. Invalid version closes with 4012. | schema, test, fuzz |
| I1 | E Identify Structure `properties`, Ready Event Fields `application`, A Application Structure `flags_new` | Require token, OS, browser, device and intents. Accept legacy dollar prefixes. Optional boolean compression, integer capabilities, presence, threshold 50 to 250 (default 50), shard pair. First success sends READY with version, user, guilds, session, resume URL, application ID and both flags, plus shard if supplied. | TLC, conformance, schema, test, fuzz |
| I2 | G Gateway Intents `4013`, Gateway Restrictions `4014` | Reject unknown bits and unapproved members, presences or message content. Approval is an input. | test |
| I3 | G List of Intents and Caveats `GUILDS` | Use separate guild and DM intent maps. Tests sample routing and exceptions. Always permit current-user member changes. Thread member changes reach members subscribers and current-user changes also reach guilds subscribers. Unlisted names have no intent gate. | test, fuzz |
| I4 | G Message Content Intent `MESSAGE_CONTENT` | Hide text, embeds, attachments, components and poll except for this bot’s own messages, DMs and mentions. Recheck referenced messages and forwarded snapshots separately. Author-based exceptions require author data. Interaction command targets are outside this filter. | test |
| C1 | O Gateway Close Event Codes `4001` through `4014` | Detect unknown opcode, decode failure, missing login, bad token, duplicate login, invalid resume index, flooding, bad shard, missing sharding, version and intent errors. | TLC, conformance, test, fuzz |
| C2 | G Initiating a Disconnect `1000` and `1001` | These two client closes invalidate the attached session. Other codes and TCP loss retain it until timeout. | TLC, conformance, test |
| C3 | O Gateway Close Event Codes `Reconnect`, G Resuming | Distinguish retry, new login and fatal codes. A session timeout prevents replay. | TLC, conformance, test |
| S1 | G Dispatch Events `sequence number` | Events retain relative order, including during a disconnect. | TLC, conformance, fuzz |
| S2 | G Preparing to Resume `resume_gateway_url`, E Resume `seq` | Token, session and cursor on the advertised URL with the same version and encoding. Replay exactly the missed suffix then RESUMED. Reject invalid cursors. | TLC, conformance, test, fuzz |
| S3 | E Reconnect and Invalid Session `boolean` | Opcode 7 can precede HELLO or arrive later. Opcode 9 true allows resume, false requires a new session. Failed setup, expired session and active invalidation are distinct stimuli. | TLC, conformance, test |
| R1 | G Rate Limiting `120` | Disconnect on event 121 within 60 seconds per connection. | test |
| R2 | G Max Concurrency `rate_limit_key` | One identify per shard ID modulo concurrency every five seconds. Start groups in order. Excess produces opcode 9. | test, fuzz |
| R3 | G Identifying and Session Start Limit Structure `remaining` | Global 1000 identifies per day across shards, excluding resumes. Exhaustion ends sessions and revokes the test credential. Report total, remaining, reset milliseconds and concurrency. | test, fuzz |
| R4 | E Activity example warning `5 times`, Update Presence `activities` | Check status, presence of since, AFK, activity name and type. The documented nullable integer type is optional in this fake. Limit updates to five in twenty seconds. | test |
| D1 | G Sharding Formula `guild_id`, Sharding for Large Bots | Zero-based shard pair, shift 22 then modulo, shardless traffic on zero. Multiple sessions allowed. Require sharding from 2500 guilds, at most 2500 per shard. Enforce supplied large-bot shard multiple. | test, fuzz |
| G1 | E Ready and Guild Create `unavailable` | READY lists unavailable guilds for the shard. Follow with guild details, an outage deletion or an unavailable guild. | schema, test, fuzz |
| G2 | E Guild Delete `unavailable` | True denotes outage. Restoration sends CREATE with false and joining normally omits the flag. Leaving removes membership. Outage requests use an explicit policy. | schema, test |
| G3 | E Request Guild Members and Guild Create Extra Fields `large_threshold` | Without presences or above 75000, include self and voice members only. Above threshold include online, role, nick or voice members. Filter offline presences. Embedded voice states omit guild ID. | schema, test |
| M1 | E Request Guild Members `user_ids` | One guild. Select prefix with limit or user IDs. Cap prefix and ID results at 100. Empty query needs members intent. Presences need presence intent. | test, fuzz |
| M2 | E Guild Members Chunk `chunk_index`, `chunk_count`, `not_found`, `nonce` | Ordered groups up to 1000 with zero-based indexes, total count, missing IDs and requested presences. Echo a nonce of at most 32 UTF-8 bytes, otherwise omit it. | schema, test, fuzz |
| M3 | L What's changing, E Rate Limited `retry_after` | Empty query and zero limit once per bot and guild per 30 seconds. Return RATE_LIMITED with opcode 8, seconds, guild and valid nonce. | schema, test |
| V1 | E Update Voice State `channel_id` | Validate guild, nullable channel, mute and deaf booleans then hand off to the voice fake. | test |
| A1 | E Request Soundboard Sounds, Request Channel Info `fields` | Opcode 31 returns sounds per guild. Opcode 43 returns requested status and start times. | schema, test |
| Z1 | G Payload Compression `compress` | Optional independent zlib packets for JSON. Transport takes precedence. | test |
| Z2 | G Transport Compression `Z_SYNC_FLUSH` | Per-connection zlib stream with flush suffix. | fuzz |
| Z3 | G Transport Compression `zstd-stream` | One packet per message, persistent context, no frame end. | fuzz |
| N1 | G Connecting, Disconnecting, E Reconnect | Discovery and client URL cache lifetime, greater disconnect probability on the initial URL, exact reconnect delay, client retry policy, heartbeat jitter distribution and handling of missing ACKs. | not checked, client scheduling and network behavior |
| N2 | G Encoding and Compression | Binary ETF, its key restrictions and 64-bit integer IDs, historical v6 behavior and capability negotiation. | not checked, the library requests JSON v10 |
| N3 | G Identifying, Rate Limiting, Privileged Intent Access Review, HTTP Restrictions | Real credential reset and owner notice, repeat offender bans, approval workflows, user thresholds and separate REST restrictions. | not checked, external account actions |
| N4 | G Sharding for Large Bots, Get Gateway and Get Gateway Bot | Migration above 150000 guilds, assigned count and increased concurrency, rounded daily allowance, guild pagination, authenticated discovery, caching and changing recommendations. | not checked, external provisioning and REST. Only configured counts and the limit object's shape are exercised |
| N5 | E Application Commands, Auto Moderation, Guild Audit Log Entry, Ban, Invite | Permission gates for moderation, bans, audit log and invites, command permission changes, action content redaction and optional identifiers. | not checked, no simulated permission or moderation service |
| N6 | E Channels and Threads | Channel and thread creation, update and delete triggers, last-message exceptions, pin deletion, access sync and private-thread changes, member count cap, voice-channel status and start time changes. | not checked, no channel lifecycle or permission engine |
| N7 | E Guilds, Integrations and Stage Instances | Changes to roles, expressions, guild metadata, scheduled events and subscriptions to them, integrations, stages, soundboard contents and redundant member adds. | not checked, fixture changes come from the test |
| N8 | E Messages, Polls, Typing Start, Webhooks and Interactions | Ephemeral routing and member omissions, update TTS, reactions, bulk deletion, votes per answer, typing, webhook changes and interaction creation. | not checked, no resource simulators. Supported injected objects still get shape checks |
| N9 | E Entitlements and Subscriptions | Creation, activation, renewal, refund, expiry and deletion distinctions. | not checked, no billing simulation |
| N10 | E Presence Update and Activity, Voice | Partial user changes, platform status, custom status privacy, bot-settable fields, streaming URL restrictions, buttons, timestamps, asset proxy, effects, failover and null endpoint handling. | not checked, no activity service or voice connection |
| N11 | G Tracking State, E Guild Create | Selection of visible threads, stages and scheduled events, client cache policies and continuous updates between snapshots. | not checked, fixture supplies visible data |
| N12 | E Thread Members Update `member_count` | The count is approximate and capped at 50. | not checked, only its integer type is validated |
| N13 | E Channel Pins Update `last_pin_timestamp` | Removing the final pin clears the timestamp. | not checked, no pin store |
| N14 | E Guild Audit Log Entry Create `VIEW_AUDIT_LOG` | Permission determines delivery. | not checked, permissions are outside this fake |
| N15 | E Invite Create and Delete `MANAGE_CHANNELS` | Channel permission determines delivery. | not checked, no channel permission calculation |
| N16 | G Session Start Limit, Sharding for Large Bots | Application-specific rounding above 150000 guilds. | not checked, the allowance function is configurable |
| N17 | E Guild Members Chunk `presences` | Generation of live presence data and partial users. | not checked, fixture provides presence data |
| N18 | E Activity Structure `buttons` | Application-specific button and URL restrictions. | not checked, only activity name and type are validated |

### Close codes

O's reconnect column describes permission to retry. The default session survival choices for server closes without explicit reset instructions are undocumented. These groups are exercised for each code.

| Code | Meaning | Reconnect | Default retains session |
|---|---|---|---|
| 4000 | Unknown error | yes | yes |
| 4001 | Bad opcode or command | yes | yes |
| 4002 | Decode failure | yes | yes |
| 4003 | Unauthenticated command | yes | yes |
| 4004 | Authentication failure | no | no |
| 4005 | Duplicate login | yes | yes |
| 4007 | Invalid sequence | yes, new login | no |
| 4008 | Event limit | yes | yes |
| 4009 | Session timeout | yes, new login | no |
| 4010 | Invalid shard | no | no |
| 4011 | Sharding required | no | no |
| 4012 | Invalid API version | no | no |
| 4013 | Invalid intents | no | no |
| 4014 | Disallowed intents | no | no |

### Source snapshots

Retrieved 2026-12-30. SHA-256 of raw Markdown bytes follows. The codes page scope is the main gateway section. L and A supplement the three primary pages.

| Page | SHA-256 |
|---|---|
| G | ee75f338c0efe1a169eeb0dc8529702064e749b55b285216cb8bc4047e202888 |
| E | e9a2faeaec7e808751063b707a474c75aee9a1ae3192472f71f3dc7d7628ab3d |
| O | 24486ec8a97af32d8b90364c4798ad3d8166e7afe83f3c34f2cf95ab58629acb |
| L | 8956501810bfb9e08ee2ed3134fdb695bd5d02be6570ae36547f550743f45995 |
| A | d82459bd061fd3a5c74132144dd516dfa53bf6c695a0414febfc21d5eb5d5ecf |

### Model

Gateway.tla models one connection at a time. The client may send duplicate logins, a bad cursor, a premature command or an unknown opcode. Each environment attempt records a stimulus and flips a bit, even when the server ignores it. The server state holds the phase (closed, fresh, logged in or invalidated), latest session history, outstanding heartbeat request and ordered outputs. Each log position is a sequence number. Dispatch values encode 100 times the event kind plus the sequence, with kinds 1 READY, 2 update and 3 RESUMED. Controls use their opcode, with negative nine for false. Close codes are integers.

Inputs 1 through 14 represent open, heartbeat, request a heartbeat, timeout, identify, dispatch, normal and abnormal client closes, session timeout, reconnect, both invalid-session values, unknown opcode and premature command. Inputs 20 through 25 supply cursors zero through five. Bound four allows READY, two missed events and RESUMED, enough to distinguish a reversed suffix. It also permits a second resume including replay of an earlier RESUMED. Actions needing a fifth entry are excluded. Both sides of the valid cursor range are exercised. There is no cutoff claim for longer logs or simultaneous sessions.

| Property | Meaning | Check | Result |
|---|---|---|---|
| Exact | Each attempt requires the entire successor and ordered reply, determined from the prior state. Obligations cover Hello, Heartbeat, Timeout, Ready, Delivery, Reconnect, Valid, Invalid, Replay, Logout and Errors. | TLC action property | passed |
| Progress | Every outstanding heartbeat request eventually clears. | TLC temporal property | passed under weak fairness of the heartbeat-or-timeout action while open |

Fairness allows a healthy connection to stay open. An unanswered request cannot persist indefinitely under this assumption. There is no fairness assumption on reconnect success. Timer expiry is an input, so this says nothing about real elapsed time.

The conformance test enumerates legal stimuli independently from the concrete peer and bounds and compares them with each graph adjacency list. For every edge it replays the shortest path to the source on a fresh Gateway, then compares the full abstract state, every response and the expected violations. At every noninitial source it repeats this with a prior login, repeated and interleaved beats, a request, logout and another connection. The prefix returns to the same modeled protocol state except for the last input label, which the first path step overwrites. An independent observer predicts all READY fields, including the next session ID, checks the registry, ownership, liveness and logs, and sends back the ID actually advertised. An extra trace interleaves three beats and a request with delivery and resume. Directed tests exercise two concurrent shard sessions and separate resume addresses.

This is agreement in both directions for these histories and bounded stimuli. The model tracks the latest session. It abstracts identity, credentials, other sessions, timing, throttling, field contents, shard coordination, compression and transport faults. The observer checks some of these separately on fixed data. The two histories do not exhaust the concrete states behind a projection.

### Evidence

TLC generated 8792 states including the initial state. Conformance matched 945 distinct states and 8791 edges over all 20 labels, with 224 to 504 edges per label. The test checks 17581 final steps including alternate histories. Prefix steps are also checked. The full-suite graph test took 58.17 seconds on the shared machine. Each mutation below must violate Exact except Unfair, which must violate Progress. Times exclude waiting for the shared runner. Early counterexample counts can vary.

| Configuration | Rule and fault | Generated | Distinct | TLC time | Result |
|---|---|---:|---:|---:|---|
| Gateway | Bound four | 8792 | 945 | 2 s | passed |
| IgnoreIdentify | I1 ignore a valid login | 19 | 11 | 1 s | counterexample |
| IgnoreResume | S2 ignore a valid resume | 1494 | 216 | 2 s | counterexample |
| NoDelivery | S1 log a live event without sending it | 189 | 72 | 1 s | counterexample |
| NoRequest | H2 omit a heartbeat request | 8 | 6 | 1 s | counterexample |
| NoTimeout | H3 stay open after timeout | 14 | 8 | 1 s | counterexample |
| NoReconnect | S3 omit RECONNECT | 35 | 20 | 1 s | counterexample |
| WrongValidity | S3 invert the resumable flag | 412 | 91 | 1 s | counterexample |
| IgnoreLogout | C2 ignore a normal client close | 23 | 15 | 2 s | counterexample |
| OptionalResume | S2 allow both success and silence | 1498 | 220 | 1 s | counterexample |
| NoInvalid | S3 omit invalidation output | 303 | 94 | 1 s | counterexample |
| IgnoreOpen | H1 ignore open | 2 | 2 | 0 s | counterexample |
| IgnoreBeat | H2 ignore a heartbeat | 3 | 3 | 1 s | counterexample |
| MissingSuffix | S2 skip missed events | 1809 | 274 | 1 s | counterexample |
| Unfair | H3 remove timer fairness | 8792 | 945 | 2 s | counterexample |

The Python 3.14 root suite passed 587 tests with six expected failures. The gateway suite on Python 3.10.22 passed 110 with five expected failures. The extended profile passed 3750 examples. The mutation script caught 118 Python edits with zero survivors. Pyright 1.1.394 reported no diagnostics on the gateway files and 19 warnings elsewhere in the repository. Ruff 0.12.0 accepted all 182 Python files on an LF checkout. Tests exercise selected fields and policies. Even a detected mutation establishes sensitivity only to that change.

| Hypothesis property | CI | Extended | Meaning |
|---|---:|---:|---|
| test_malformed | 50 | 1000 | Arbitrary bytes, text, recursive JSON, command and login phase yield protocol responses or diagnostics |
| test_clock_edges | 50 | 1000 | Deadline and both adjacent representable times agree |
| test_reset_rounding | 50 | 1000 | Real monotonic origin, fractional offsets, millisecond reporting and five-second exclusion |
| test_many_shards | 8 | 100 | Up to 40 simultaneous peers, READY and guild dispatch partition |
| test_chunks | 8 | 100 | Up to 4200 members, no gaps, duplicates or wrong nonce lengths |
| TestReplay | 12 | 200 | Stateful reconnect, cursor lag, missed updates, heartbeat and complete log, up to 50 steps |
| test_same_wire | 8 | 150 | Same bytes on memory and loopback, decode successive JSON, zlib and available zstd frames |
| test_real_client | 4 per combination | 50 per combination | Client and single-shard AutoShardedClient over each transport, identify, on-demand heartbeat and changed user |

`mutate.py` runs each witness on pristine source first. It compiles one edit at a time into an isolated module and executes the same deterministic, schema or wire test on it. It expands parametrized inputs and uses fixed Hypothesis examples for compression. A failure, including a malformed result raising in the witness, detects the edit. The mutation table records each exact change and witness. This measures those changes only.

### Library findings

Five strict expected failures exercise discord.py. `test_new_session[4007]` and `test_new_session[4009]` see a resume decision where Discord calls for a new login. `test_shard_retry` invalidates a shard session, then closes its replacement with 4000 before HELLO. The next attempt sends RESUME with null session ID and sequence. These tests inspect the first decision and make no claim about eventual recovery.

`test_identify_activity` and the strict variant of `test_change_presence_since` record differences from the documented structure. Both forms worked in the measurements below.

## Not proven

### Measured behavior

On 2026-12-30 two test bots were used, one observing the other. These observations were supplied separately. No automated test here uses Discord.

* Update Presence accepted 0.0, 0, null, fractional milliseconds, 1.5 and the string `text` for `since`. The other bot saw status and activity within 0.1 seconds and the connection stayed open. The default requires the field and ignores its value on opcode 3. The fake makes the same choice for IDENTIFY, which was not measured for these values.
* IDENTIFY with `game` in place of `activities` showed the same activity. A null game and status also worked. The fake normalizes this legacy shape while retaining the original input. For null game it fills absent since and AFK with null and false.
* Six updates in about five seconds caused silent loss of the sixth and subsequent nearby updates. The default drops excess updates, retaining the last accepted presence. The documented limit supplies the five-per-twenty-second window. The experiment does not establish how Discord computes the window.

### Undocumented choices

All times in `Policy` are seconds. Test configuration can vary the following.

| Option | Default and alternatives |
|---|---|
| grace, missed_code | Zero extra tolerance and 4000 on timeout. Set a tolerance and another close code. An exact deadline is accepted. |
| lifetime, survive | No invented retention duration. Supply a timeout or call session.expire() to force expiry, closing any attached connection with 4009. Override the server survival set above, including transport loss 1006. |
| versions, invalid_command | Support version 10 by default, or supply versions to test mismatches. Ambiguous command errors use 4001, or a configured close code. |
| reject_wrong_url, concurrent_resume | Record an incorrect URL and accept, or revoke and refuse with false. Refuse a simultaneous resume with true or transfer ownership after validation. |
| latest_heartbeat | Compare with the latest delivered sequence, or allow null and earlier delivered cursors. Before login accept null or a cursor sent to a disconnected live session at the same URL. Queueing does not prove client receipt. |
| rate_invalid, invalid_resume, resumed | Default both failed logins to false, or inject true. RESUMED data defaults to an empty dictionary and can be supplied. |
| empty_chunk, case_sensitive, large_at_threshold | One empty response or none, case-folded or exact prefix, threshold equality small or large. |
| reset_on_last, rolling, startup_order | Revoke on identify 1000 or 1001. Expire individual timestamps or the entire first-event window. Check startup group order or allow a partial deployment. |
| payload_compression | Leave optional compression off or compress each dispatch separately. |
| leave_flag, outage_delete | Omit the leave flag or set it false. During startup send a deletion or an unavailable creation. |
| join_flag, outage_code | Joining omits unavailable or sends false. During an outage ignore requests or close with a chosen code. |
| retry_invalid | G Preparing to Resume recommends disconnect and a fresh login after false. It uses “should”. The strict default rejects same-connection commands with 4003. Enable retry for same-connection login. |
| malformed_resume, check_compression | Malformed resume closes with 4001, a chosen code or, for None, opcode 9 false with revocation of the named session. Changed transport compression records a violation unless disabled. Version and encoding must still match. |
| strict_since, legacy_game, presence_limit_code | Use the measured defaults above. Enable integer-or-null checking, disable legacy IDENTIFY game, or supply a close code for excess updates. |
| round_allowance | Truncate fractional large-bot daily allowances by default or supply a rounding function. |
| event_schemas | Custom validators can extend or override dispatch schemas. Unknown object names otherwise fail at emission. |

The fake uses synthetic sequential session IDs, dense sequence numbers starting at one, fixture order and unbounded retained history. A valid identify counts before concurrency checking. Invalid credentials and malformed identifies do not consume slots. Presence limits are per connection. A zero result limit with a nonempty prefix returns no results. ID lookup de-duplicates in request order. Data supplied by a test determines available presences. Supplying invalid or incomplete fixture data can change the simulation. Fault plans can deliberately bypass normal output rules. No live service behavior, TLS, operating system scheduling, library thread lifetime, nested opaque resources in the shared schema or unsupported event family is proven. On memory sockets a test must advance rules time explicitly. Loopback uses a watchdog only with the two automatic clocks described above. A held pre-HELLO gate delays the start of that watchdog. `Server.cleanup` checks its handlers, recorded errors, socket wrappers and client diagnostics. It does not own arbitrary tasks created by a test.

### Compatibility

* Client controls reject non-null sequence and name fields. Invalid member limits fail even for ID lookups. A first beat claiming an unsent cursor is diagnosed. Held, lost or reordered events change the expected heartbeat. The relaxed setting still checks whether a cursor was sent.
* A false invalid-session reply blocks same-connection login by default. Refused simultaneous resumes leave the prior owner live. A wrong-URL refusal revokes the session. Changing the global URL leaves earlier advertisements intact. Compression changes are diagnosed. Individual payload compression survives resume.
* Outages discard stale guild data. Restore with a complete fixture. Use join for a new guild and available for restoration. Guild-only subscribers receive current-user thread membership changes. Nested message content is filtered.
* The default accepts legacy presence game and arbitrary since values. Excess presence updates disappear silently. Tests expecting rejection must choose strict options.
* Memory reset yields CLOSED with no frame data and close code 1006. Closed sockets ignore later releases and client close discards pending data. Reads of queued messages can finish synchronously. Cleanup opens gates, wakes readers and surfaces callback failures. Schema failures use explicit exceptions and remain active with optimization. Stricter core validation may reject incomplete fixtures.
* Custom loopback clocks require explicit tick calls. These adapters require local login and plan wiring for earlier harnesses. The older suites are not migrated or verified here.

## How to run

From the repository root with test dependencies installed, run `python -m pytest -q -k fakes_gateway`. Set `GATEWAY_LONG=1` for the extended run and add `--hypothesis-show-statistics` for counts. Use Python 3.14 or install the speed extra for zstd. Run `python specs/fakes-gateway/mutate.py` on 3.14.

From `specs/fakes-gateway` use the shared runner (first argument below) and a scratch directory. The graph test itself requires no Java.

```sh
python "$TLC_RUNNER" --heap 512m -config Gateway.cfg -dump dot,actionlabels "$SCRATCH/graph.dot" Gateway.tla
python graph.py "$SCRATCH/graph.dot"
python check_model.py "$TLC_RUNNER"
```
