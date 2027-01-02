# Test Discord gateway connections locally

## In plain words

The fake takes the server side of discord.py's event connection. Tests can disconnect a bot while events arrive, make it reconnect, and check exactly which events it receives. A test can run the same rules on an in-memory socket or on an ephemeral port bound to 127.0.0.1. No Discord account is involved.

## Discord background

One WebSocket is one connection. A login creates a session that can outlive it. Discord assigns each dispatch (an event such as a message) a sequence number. A client reconnecting with RESUME supplies its last number. Discord replays the gap before announcing RESUMED. IDENTIFY instead starts over. A guild is a Discord server. Shards split traffic by guild ID. Intents are bits selecting families of events, sometimes subject to approval. The client sends periodic heartbeats even when nothing happens.

## The fake

`Gateway(now, guilds, ...)` owns one bot's sessions, permissions, membership and rate counters. Supply a monotonic function in seconds. `connect()` returns a synchronous peer, `receive(text)` takes one client frame, and `out` holds dictionaries or integer close codes. `tick()` checks deadlines. Call `check(*expected_violations)` at the end of a rules test. It consumes the exact list of expected diagnostics. A server context checks automatically.

`interval` is the HELLO heartbeat interval in milliseconds. By default the fake advertises 41250 ms and waits 60 seconds. With a custom interval the deadline scales in the same proportion, allowing at least one second beyond the interval for scheduling. For an exact deadline, pass `timeout` in seconds. For example, `Gateway(now, interval=20, timeout=0.5)` waits half a second after each heartbeat.

`Server.memory(url)` implements the socket methods discord.py uses. Call `cleanup()` after using memory alone. `async with Server(gw)` adds loopback and automatic cleanup. Loopback watches deadlines automatically for time.monotonic and the running event loop’s time method. Other clocks and memory sockets require explicit server.tick() calls. At exact equality a beat is still on time. Use `server.running(client, memory=True)` for a real client with local login responses. The default uses loopback. For a separate HTTP fake mount `server.handle` on its gateway paths and set `gw.url` and `gw.resume_url`. The login helper rejects unrelated REST calls. It patches only the client instance. Tests control the client's own identify delays and backoff. Pass an ordered tuple of expected diagnostics as `running(..., expected=(... ,))`. On an unexpected diagnostic it interrupts the body and raises an assertion naming the violation. During cleanup, `running()` refuses new connections and cancels the client before opening gates. It closes sockets left outside `client.ws` and closes HTTP even if a cancelled `client.close()` left the session open. A new memory connection yields once even if a script immediately asks for another reconnect.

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

`gw.dispatch(name, body)` routes a supplied event. Dispatches and guild fixtures may contain extra JSON fields. The fake preserves them and still checks the required fields and types in the schema. When using a core builder to add an extra field, pass `allow_extra=True` to that builder, for example `guild(42, allow_extra=True, lazy=True)`. `join(guild)` adds a guild, `available(guild)` restores one and `delete(id, outage=...)` distinguishes a loss of service from leaving. Supply complete member fixtures when testing requests. For opcode 4 pass `voice=[place]` with one `Placement` of the voice fake per guild. A callback also works. It takes the data object and returns ordered (event name, body) pairs. Set the voice-states intent for state events. Use `connection.signal(1)`, `signal(7)`, `signal(9, resumable)` or `close(code)` to initiate server actions. Call `await server.flush()` after external actions and `await server.tick()` after changing virtual time. Client sends flush automatically.

For scripted startup and member replies, set `Plan(manual_guilds=True, manual_members=True)`. These flags suppress generation before events enter history. READY still lists the guilds. Tests can restore one with `gw.available(guild)` or supply a validated reply with `session.emit('GUILD_MEMBERS_CHUNK', data)` and then flush. A manual member script owns throttling and response timing. Malformed inputs are still diagnosed.

Plans apply in order, then by path in `hosts`. `refuse` is an HTTP status or zero for reset. `first` can be 10, 7, a close code or None for silence. `lose` drops responses and `hold` gates them by name or opcode. `release(index)` permits reordering. `blackhole` loses writes, `broken` fails them, `close_gate` delays client close, and `abort()` resets a connection. An async `intercept(wire)` runs after each client input before delivery and can edit the queue, wait on an event or fail the test. The server releases its own gates during cleanup. Pending memory readers observe CLOSED, including after repeated cleanup. A test exception takes precedence over errors during cleanup. The loopback adapter reports errors from callbacks at cleanup. Memory calls raise them directly.

`hello_gate` delays HELLO (also the return from memory attach), `pause_gate` pauses transport reads or the memory writer, and `reset_on` drops the connection after a selected client opcode. `proxy_close(code)` can change the close code delivered to the client without changing the server decision. Use `gw.resume_urls[shard]` to advertise a different path per shard, such as `gw.resume_url + '/0'`. A flush skips wires waiting for HELLO. Closing discards unread memory frames and releases the encoder and transport references. There is no server decoder for client JSON. History, wires, connections, received messages, `data(op)`, client close codes, session logs and violations remain available for inspection.

## Properties

The defaults follow the [two-bot gateway measurements](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#gateway) where they differ from the public documentation. See the [comparison and limits](#measured-behavior) below.

References below use G for [Gateway](https://docs.discord.com/developers/events/gateway.md), E for [Gateway Events](https://docs.discord.com/developers/events/gateway-events.md), O for [Gateway codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md), L for [the member request change](https://docs.discord.com/developers/change-log.md#introducing-rate-limit-when-requesting-all-guild-members) and A for [Application](https://docs.discord.com/developers/resources/application.md). Field names in backticks are short extracts. The schema includes the field rows from the core tables. Conformance means the bounded transition check below. Test means a deterministic witness in the gateway tests. There are 50 rows. Checks overlap across 10 TLC, 10 conformance, 8 schema, 19 fuzz and 24 deterministic test rows. The remaining 20 rows identify unchecked behavior, grouped by event family with selected field-level gaps. Each check applies only to the portion described in the evidence below. The table groups related rules and does not claim complete coverage of every field of every event. All listed checks passed for the fake. The unchecked rows explain coverage gaps. Client discrepancies are listed separately.

| ID | Reference and short extract | Observable rule | Check |
|---|---|---|---|
| H1 | G Connection Lifecycle, E Hello `heartbeat_interval` | First normal response is opcode 10 with an integer interval in milliseconds. | TLC, conformance, schema, fuzz |
| H2 | G Heartbeat Requests, O Gateway Opcodes `ACK` | A heartbeat before or after login gets 11. Discord may request an extra beat with 1. | TLC, conformance, fuzz |
| H3 | G Heartbeat Interval `jitter` | The first beat can occur within one interval. Accept early beats. Silence past the deadline closes with 1000 and permits resume. An outstanding request eventually clears under timeout fairness. | TLC, conformance, fuzz |
| H4 | E Heartbeat `s` | The sender should use its latest sequence. The heartbeat thread can sample it before the event reader advances. Both transports accept null or any sequence already sent on this connection, including the accepted RESUME cursor. Before login a nonnegative integer can refer to an earlier connection. A high number after login gets an ACK and a diagnostic. | test, fuzz |
| P1 | G Sending Events `4096 bytes`, E Payload Structure `op` | JSON text with integer opcode and data. Malformed JSON gets 4002. Padded heartbeats of 4097 and 20000 bytes get ACK despite the documented limit. | test, fuzz |
| P2 | E Event Names and Payload Structure `d`, `s`, `t`, G Connecting `encoding` | JSON, named dispatches with integer sequence, null name and sequence on controls. Extra dispatch fields are allowed. Version 5 gets 4012, 99 is echoed and omission selects 6. | schema, test, fuzz |
| I1 | E Identify Structure `properties`, Ready Event Fields `application`, A Application Structure `flags_new` | Require token, OS, browser, device and intents. Null properties get opcode 9 false. Accept legacy dollar prefixes. Optional boolean compression, integer capabilities, presence, threshold 50 to 250 (default 50), shard pair. First success sends READY with version, user, guilds, session, resume URL, application ID and both flags, plus shard if supplied. | TLC, conformance, schema, test, fuzz |
| I2 | G Gateway Intents `4013`, Gateway Restrictions `4014` | Reject unknown bits and unapproved members, presences or message content. Approval is an input. | test |
| I3 | G List of Intents and Caveats `GUILDS` | Use separate guild and DM intent maps. Tests sample routing and exceptions. Always permit current-user member changes. Thread member changes reach members subscribers and current-user changes also reach guilds subscribers. Unlisted names have no intent gate. | test, fuzz |
| I4 | G Message Content Intent `MESSAGE_CONTENT` | Hide text, embeds, attachments, components and poll except for this bot’s own messages, DMs and mentions. Recheck referenced messages and forwarded snapshots separately. Author-based exceptions require author data. Interaction command targets are outside this filter. | test |
| C1 | O Gateway Close Event Codes `4001` through `4014` | Detect unknown opcode, decode failure, missing login, bad token, duplicate login, invalid resume index, flooding, bad shard, missing sharding, version and intent errors. | TLC, conformance, test, fuzz |
| C2 | G Initiating a Disconnect `1000` and `1001` | These two client closes invalidate the attached session. Other codes and TCP loss retain it until timeout. | TLC, conformance, test |
| C3 | O Gateway Close Event Codes `Reconnect`, G Resuming | Distinguish retry, new login and fatal codes. A session timeout prevents replay. | TLC, conformance, test |
| S1 | G Dispatch Events `sequence number` | Events retain relative order, including during a disconnect. | TLC, conformance, fuzz |
| S2 | G Preparing to Resume `resume_gateway_url`, E Resume `seq` | Accept the advertised or default gateway with matching version and encoding. Require a delivered cursor at least as new as the last confirmed position. Replay the suffix once, then number RESUMED. A valid heartbeat advances the confirmed position. So does replay, even before the client reads it. | TLC, conformance, test, fuzz |
| S3 | E Reconnect and Invalid Session `boolean` | Opcode 7 can precede HELLO or arrive later. Opcode 9 true allows resume. A wrong RESUME gets 9 false and leaves the session intact. Active invalidation or expiry ends it. A fresh login can use the same socket. | TLC, conformance, test |
| R1 | G Rate Limiting `120` | Disconnect on command 121 within 60 seconds per connection. Heartbeats do not count in the fake. | test |
| R2 | G Max Concurrency `rate_limit_key` | One identify per shard ID modulo concurrency every five seconds. Start groups in order. Excess produces opcode 9. | test, fuzz |
| R3 | G Identifying and Session Start Limit Structure `remaining` | Global 1000 identifies per day across shards, excluding resumes. Exhaustion ends sessions and revokes the test credential. Report total, remaining, reset milliseconds and concurrency. | test, fuzz |
| R4 | E Activity example warning `5 times`, Update Presence `activities` | Require status, since and AFK. Check activity name and type. Accept the optional activity fields emitted by discord.py and check their outer types. Accept any JSON value for since and either game or activities. Silently discard updates past five per fixed twenty-second window. | test |
| D1 | G Sharding Formula `guild_id`, Sharding for Large Bots | Zero-based shard pair, shift 22 then modulo, shardless traffic on zero. Multiple sessions allowed. Require sharding from 2500 guilds, at most 2500 per shard. Enforce supplied large-bot shard multiple. | test, fuzz |
| G1 | E Ready and Guild Create `unavailable` | READY lists unavailable guilds for the shard. Follow with guild details or a deletion for an outage. | schema, test, fuzz |
| G2 | E Guild Delete `unavailable` | True denotes outage. Restoration sends CREATE with false and joining normally omits the flag. Leaving removes membership. Valid member requests get no reply during outages. Validate first. | schema, test |
| G3 | E Request Guild Members and Guild Create Extra Fields `large_threshold` | Without presences or above 75000, include self and voice members only. Above threshold include online, role, nick or voice members. Filter offline presences. Embedded voice states omit guild ID. | schema, test |
| M1 | E Request Guild Members `user_ids` | One guild. Select prefix with limit or user IDs. Cap prefix and ID results at 100. Zero limit still permits prefix matches. Unknown guilds get no answer. Empty query needs members intent. Presences need presence intent. | test, fuzz |
| M2 | E Guild Members Chunk `chunk_index`, `chunk_count`, `not_found`, `nonce` | Ordered groups up to 1000 with zero-based indexes, total count, missing IDs and requested presences. A repeated ID appears in not_found. Echo a nonce of at most 32 UTF-8 bytes, otherwise omit it. | schema, test, fuzz |
| M3 | L What's changing, E Rate Limited `retry_after` | Empty query and zero limit once per bot and guild per 30 seconds. Return RATE_LIMITED with opcode 8, seconds, guild and valid nonce. | schema, test |
| V1 | E Update Voice State `channel_id` | Require a guild owned by the shard, nullable channel and mute and deaf booleans. Ignore unknown guilds. Placements or a callback supply events. Diagnose their absence. | test |
| A1 | E Request Soundboard Sounds, Request Channel Info `fields` | Soundboard enumeration and channel status or start time queries. | not checked, opcodes 31 and 43 are refused as not modelled |
| Z1 | G Payload Compression `compress` | Optional independent zlib packets for JSON. | test. The docs don't say which messages are compressed. [Measured](../discord-behaviour.md#close-codes-and-payloads): READY and GUILD_CREATE. The fake sends everything else as text, also where nothing was measured |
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
| N10 | E Presence Update and Activity, Voice | Partial user changes, platform status, custom status privacy, display of activity extras, streaming URL restrictions, button and timestamp contents, asset proxy, effects, failover and null endpoint handling. | not checked, no activity service or voice connection |
| N11 | G Tracking State, E Guild Create | Selection of visible threads, stages and scheduled events, client cache policies and continuous updates between snapshots. | not checked, fixture supplies visible data |
| N12 | E Thread Members Update `member_count` | The count is approximate and capped at 50. | not checked, only its integer type is validated |
| N13 | E Channel Pins Update `last_pin_timestamp` | Removing the final pin clears the timestamp. | not checked, no pin store |
| N14 | E Guild Audit Log Entry Create `VIEW_AUDIT_LOG` | Permission determines delivery. | not checked, permissions are outside this fake |
| N15 | E Invite Create and Delete `MANAGE_CHANNELS` | Channel permission determines delivery. | not checked, no channel permission calculation |
| N16 | G Session Start Limit, Sharding for Large Bots | Application-specific rounding above 150000 guilds. | not checked, the fake truncates fractional allowances |
| N17 | E Guild Members Chunk `presences` | Generation of live presence data and partial users. | not checked, fixture provides presence data |
| N18 | E Activity Structure `buttons` | Application-specific button and URL restrictions. | not checked, no URL service validation or button simulation |

### Close codes

O's reconnect column describes permission to retry. Session survival follows the measurements below where available. Unmeasured choices are approximations. These groups are exercised for each code.

| Code | Meaning | Reconnect | Default retains session |
|---|---|---|---|
| 4000 | Unknown error | yes | yes |
| 1000 | Heartbeat timeout from server | yes | yes |
| 4001 | Bad opcode or command | yes | no |
| 4002 | Decode failure | yes | yes for malformed JSON or missing opcode, no for rejected command data |
| 4003 | Unauthenticated command | yes | yes |
| 4004 | Authentication failure | no | no |
| 4005 | Duplicate login | yes | no |
| 4007 | Explicitly scripted invalid sequence close | yes, new login | no |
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

Gateway.tla models one connection at a time. The client may send duplicate logins, a bad cursor, a premature command or an unknown opcode. Each environment attempt records a stimulus and flips a bit, even when the server ignores it. The server state holds the phase (closed, fresh or logged in), latest session history, outstanding heartbeat request, ordered outputs, the length of the delivered prefix (`sent`) and the lowest acceptable sequence (`low`). Disconnected updates extend only the history. Synchronous delivery is ordered, so the acceptable cursors are exactly `low..sent`. A heartbeat confirms the latest event in this model. A successful resume advances `low` through RESUMED. A rejected cursor changes neither bound. Adapters use sets for gaps and reordering. Each log position is a sequence number. Dispatch values encode 100 times the event kind plus the sequence, with kinds 1 READY, 2 update and 3 RESUMED. Controls use their opcode, with negative nine for false. Close codes are integers.

Inputs 1 through 14 represent open, heartbeat, request a heartbeat, timeout, identify, dispatch, normal and abnormal client closes, session timeout, reconnect, both invalid-session values, unknown opcode and premature command. Inputs 20 through 25 supply cursors zero through five. Bound four allows READY, two missed events and RESUMED, enough to distinguish a reversed suffix. It also permits a second resume from the first RESUMED or rejection of an older number. Actions needing a fifth entry are excluded. Both sides of the valid cursor range are exercised. There is no cutoff claim for longer logs or simultaneous sessions.

| Property | Meaning | Check | Result |
|---|---|---|---|
| Initial | Start closed, with empty log and output, no outstanding request, no sent events and no previous stimulus. | TLC initial property | passed |
| Shape | Exact tuple domains, bounded history, legal phase, event kinds and both cursor bounds. | TLC invariant | passed |
| Available | At each state, compare an independently specified input set with enabled Next edges bearing that label and a toggled bit. | TLC invariant | passed |
| Exact | Each attempt requires the entire successor and ordered reply, determined from the prior state. Obligations cover Hello, Heartbeat, Timeout, Ready, Delivery, Reconnect, Valid, Invalid, Replay, Logout and Errors. | TLC action property | passed |
| Progress | Every outstanding heartbeat request eventually clears. | TLC temporal property | passed under weak fairness of the heartbeat-or-timeout action while open |

Fairness allows a healthy connection to stay open. An unanswered request cannot persist indefinitely under this assumption. There is no fairness assumption on reconnect success. Timer expiry is an input, so this says nothing about real elapsed time.

The conformance test enumerates legal stimuli independently from the concrete peer and bounds and compares them with each graph adjacency list. It snapshots each checked breadth-first prefix in memory, restores an independent rules object and clock for each outgoing edge, then compares the full abstract state, every response and the expected violations. At every noninitial source it repeats this with a prior login, repeated and interleaved beats, a request, logout and another connection. The prefix returns to the same modeled protocol state except for the last input label, which the first path step overwrites. An independent observer predicts all READY fields, including the next session ID, checks the registry, ownership, liveness and logs, and sends back the ID actually advertised. Extra traces interleave one to five beats and a request with delivery and resume. Directed tests exercise two concurrent shard sessions and separate resume addresses.

This is agreement in both directions for these histories and bounded stimuli. The model tracks the latest session. It abstracts identity, credentials, other sessions, timing, throttling, field contents, shard coordination, compression and transport faults. The observer checks some of these separately on fixed data. The graph does not establish that arbitrary histories sharing a projection behave identically. For example, 120 presence updates immediately after login exceed the connection budget and 1000 identifies hit the daily budget. Neither limit exists in the model. The graph driver explicitly disables expiry with infinite lifetime and spaces logins five seconds apart. Fifty generated walks of 80 steps in CI and 500 in the extended run sample all 20 labels, checking each prefix without snapshots.

### Evidence

TLC generated 27132 states and found 2219 distinct states. The graph test compared all 27131 edges including 628 successful resumes and 5868 refusals with opcode 9. Labels occurred on 382 to 1656 edges each. With the second history it checked 54261 final steps. The graph test took 24.68 seconds in the root suite. Initial is deliberately a state formula checked only at startup. TLC prints a reminder about this. The other safety checks apply throughout.

| Configuration | Generated | Distinct | Seconds | Result |
|---|---:|---:|---:|---|
| Gateway | 27132 | 2219 | 4 | passed |
| IgnoreIdentify | 19 | 11 | 1 | Exact violated |
| IgnoreResume | 1358 | 190 | 2 | Exact violated |
| NoDelivery | 434 | 63 | 2 | Exact violated |
| NoRequest | 8 | 6 | 1 | Exact violated |
| NoTimeout | 14 | 8 | 1 | Exact violated |
| NoReconnect | 35 | 20 | 2 | Exact violated |
| WrongValidity | 374 | 70 | 1 | Exact violated |
| IgnoreLogout | 23 | 15 | 1 | Exact violated |
| OptionalResume | 1278 | 172 | 1 | Exact violated |
| NoInvalid | 426 | 77 | 1 | Exact violated |
| IgnoreOpen | 2 | 2 | 1 | Exact violated |
| IgnoreBeat | 3 | 3 | 1 | Exact violated |
| MissingSuffix | 1482 | 228 | 2 | Exact violated |
| Unfair | 22117 | 2007 | 4 | Progress violated |
| Frozen | — | — | 1 | Available violated |
| Invented | — | — | 1 | Initial violated |
| Disabled | 31 | 23 | 1 | Available violated |
| Misreported | 31 | 23 | 2 | Available violated |
| Unknown | 38 | 25 | 1 | Available violated |
| Stutter | 39 | 25 | 2 | Available violated |
| Overflow | 2276 | 347 | 2 | Available violated |
| ExtraState | 1419 | 213 | 2 | Shape violated |
| NoBranch | 30 | 23 | 1 | Available violated |
| Partial | 479 | 72 | 2 | Available violated |
| ExtraLabel | — | — | 0 | Available violated |
| ReuseReplay | 1398 | 198 | 3 | Exact violated |
| IgnoredAck | 883 | 95 | 1 | Exact violated |
| EndOnReject | 46 | 26 | 2 | Exact violated |
| TimeoutCode | 14 | 8 | 1 | Exact violated |
| OfflineCursor | 1555 | 245 | 2 | Exact violated |

The model mutations test login, replay, live delivery, control replies, logout, timer fairness, initial state, state and label shapes, enabledness, misreporting, stuttering, overflow, an impossible offline cursor, repeated replay, ignored confirmation, rejection that destroys a session and the wrong timeout code. Partial removes delivery only at authenticated log length two. A dash means TLC stopped at initialization before printing counts. Early counterexamples can vary with scheduling.

The 270 gateway tests pass on Python 3.10 and 3.14, with no expected failures. The extended run passed 3750 Hypothesis cases plus 500 generated graph walks. Resource audits excluding graph tests found no new open loops, sockets, threads or pending tasks after 418 loops on each Python version. The mutation run caught 163 individual edits with zero survivors. Pyright 1.1.394 reported no gateway diagnostics and 19 warnings elsewhere. Ruff 0.12.0 accepted all files on an LF checkout.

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

`test_short_interval` checks four heartbeats on the original socket for Client and AutoShardedClient at both 20 and 50 ms over each transport. `test_rates` checks that IDENTIFY and 119 presence updates fill the command budget even with 121 heartbeats between them. `test_memory_read` checks a delayed heartbeat after a newer event arrives. Separate runs on Python 3.10 and 3.14 used a frozen gateway clock, 50 ms heartbeats and five USER_UPDATE events spaced 30 ms apart. Each version passed 100 in-memory runs and 100 loopback runs without a heartbeat diagnostic. On both versions and transports a real Client also sent 125 heartbeats at 20 ms and a presence update on the original connection.

`mutate.py` runs each witness on pristine source first. It compiles one edit at a time into an isolated module and executes the same deterministic, schema or wire test on it. It expands parametrized inputs and uses fixed Hypothesis examples for compression. A failure, including a malformed result raising in the witness, detects the edit. The mutation table records each exact change and witness. This measures those changes only. An earlier run of 500 generated walks caught a skipped offline update on resumption after three sessions. They missed a dropped live update conditional on exactly four previous beats and an outstanding heartbeat request. The directed trace in `test_repeated` catches that fault. `test_retention_deadline` checks immediate expiry at a lifetime of zero and cancellation of the old expiry deadline after a successful resume. No finite sampling claim covers arbitrary counts.

In a guarded Python 3.14 run, refusing a valid threshold of 250 stopped a real client with an unexpected large_threshold violation after one zstd connection in 0.008 seconds. Peak process commit was 66.07 MiB, starting from 60.13 MiB committed. The closed wire retained no encoder. This is a measurement of one fault and machine, not a resource bound.

A separate in-memory integration with voice at `3f7714d5` used the placement callback for join, move and leave with each event order. After fresh authentication for each allocation and explicit voice disconnect on leave, authenticated link counts were 1, 1 and 0. This does not test the real client’s voice move logic.

### Library findings

Three tests cover discord.py bugs that are fixed. The [gateway client model](../gateway-client/README.md) and the [shard supervisor model](../shard-supervisor/README.md) describe them. `test_prehello` sends RECONNECT before HELLO over both transports, and the client still gets to READY. `test_new_session` closes with 4007 and 4009, and the client decides for a new login. `test_shard_retry` invalidates a shard session, then closes its replacement with 4000 before HELLO. The next attempt sends IDENTIFY. The last two inspect the first decision and make no claim about eventual recovery.

Cancelling the client in `before_identify_hook` ends the heartbeat thread, although the WebSocket has started it before `Client.connect` assigns the socket to `client.ws`. The fixture also stops handlers belonging to its own sockets on exit. `test_cancel_identify` checks on both transports that no thread is left after that.

## Not proven

### Measured behavior

The [gateway observations](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#gateway) were supplied separately. Automated tests use local connections only. These comparisons exercise the measured examples. They do not establish universal limits.

* **Wrong RESUME (section 4).** `test_wrong_resume` checks invalid or absent sequence numbers, unknown and null session IDs and a wrong token. The reply is opcode 9 false. A subsequent correct attempt succeeds. A **missing session_id is uncertain**. One earlier attempt got INVALID_SESSION. The later measurement saw no response for 12 seconds. The fake follows the latter and keeps the connection open without scheduling a reply. Other responses are immediate even when Discord took up to six seconds. The fake models one bot and cannot test cross-bot session isolation.
* **Retention (section 5).** `test_retention` covers success at 20 and 114 seconds and failure at 120. The default cutoff of 115 seconds is an estimate. `test_confirmed` checks rejection of 3 after a heartbeat at 4, success at 4 and success at 1 without a heartbeat. `test_interrupted_replay` cuts both transports before reading the replay. The fake counts through RESUMED when queued, so the old cursor fails even if no replay frame arrived. Exactly when Discord commits the replay is unknown.
* **Takeover (section 5).** `test_live_takeover` checks that the new socket gets events while the old one remains open, gets opcode 9 and receives heartbeat ACKs. The fake uses false for the displaced connection. The measurement did not establish the flag.
* **Close codes and payloads.** `test_measured_close` uses a 41.25-second interval, checks the socket is open at that time and closed with 1000 by 60.6 seconds, and resumes the session. The fake uses a 60-second deadline. A high heartbeat after login gets an ACK and a diagnostic without advancing the confirmed position. `test_wire_size` checks through 20000 bytes. The fake imposes no payload byte cap. Larger sizes were not measured.
* **Presence.** `test_windows` sends five updates from 0 through 16 seconds, then more from 20 through 22.4. The first accepted update starts a fixed window. Excess updates vanish. `test_windows_of_a_session` checks that a resumed session goes on counting and a new one starts afresh. `test_presence_fields` checks that missing since, AFK or status yields 4002. Unknown status becomes online. AFK and since accept arbitrary JSON values. The legacy game field works at login and on later updates. For a null game at login only, the fake fills missing since and AFK with null and false.
* **Members.** `test_extra_members` checks a case-insensitive query with limit zero, repeated IDs, empty lists and unknown guilds. `test_refused` checks 4002 when both selectors are absent.
* **Voice requests before READY.** From IDENTIFY until READY goes out, opcode 4 is [ignored](../discord-behaviour.md#requests-before-ready). After RESUME it is taken, and its events follow RESUMED. `Plan(hold={'READY'})` keeps a login open that long. `test_voice_before_ready` checks both.

### Undocumented choices

`Policy.lifetime` defaults to 115 seconds. Zero expires immediately and `float("inf")` disables automatic expiry. Call `session.expire()` to force expiry.

The one-second scheduling allowance for short intervals and the exemption of heartbeats from the 120-command limit are test choices. They allow accelerated heartbeats without exhausting a normal minute's command budget. The two-bot measurements did not establish how Discord counts them. The fake checks a heartbeat against the current connection only after login because a heartbeat before RESUME carries no session ID.

Both presence forms accept the fields sent by Game, Streaming, Activity and CustomActivity at login and on changes. This undocumented tolerance models the client payloads. It makes no claim about which extra fields Discord displays. The client rejects Spotify locally in both paths.

Other fixed choices are undocumented approximations. JSON is the default. The fake accepts numeric versions from 6 up and uses current payload schemas for all of them. It diagnoses changed compression, malformed RESUME fields, invented cursors, wrong credentials and version mismatches separately from wire responses. Invalid commands without an observed error code generally use 4001. A timeout at exact equality is still on time. Transport loss uses 1006. Session IDs are sequential, sequence numbers dense and RESUMED data empty.

The event and daily login limits use rolling windows. Valid identifies count before concurrency checking. A login refused with 4013 (invalid intents) counts, and one refused with 4010 (invalid shard) doesn't, as [measured](../discord-behaviour.md) (6 of 6 each). Other refusals were not measured and do not count. Malformed credentials do not count, exhaustion occurs on the thousandth login and presence limits are per connection. Guild order follows fixtures. Threshold equality is small. Joins and leaves omit unavailable, restoration sends false, outages send a deletion. Use complete data to restore. Prefix matching uses case folding. A nonempty prefix with zero limit uses the usual cap of 100. ID selection follows request order. Empty results produce a single chunk. Received messages and session histories remain available for inspection and can grow without bound.

### Integrating with other tests

* Close-code survival, version list, response shape, invalidation, rate windows, rounding, compression, guild flags, query behavior, delivery validation and schema selection are fixed. There are no custom event validator overrides. Unsupported event names require a schema. Opcodes 31 and 43 return a diagnostic containing “not modelled”.
* Use the manual plan flags to script startup or chunks without editing logs. Validate reply and forward fixtures separately. For voice supply a guild and `Gateway(voice=[place])`. `Server.running(client, voice=[VoiceServer(place=place)])` connects a real client to both, and the end of a gateway session ends its call.
* A synchronous output counts as delivered. In memory the fake records delivery when the client reads a dispatch. A heartbeat may still name an earlier delivered event. Loopback cannot tell what has been read. Server close clears pending memory frames. Use explicit timer ticks for custom clocks. Declare expected client violations when entering running().
* The test helper patches local login endpoints. It does not implement TLS or a production network. For REST traffic use `Rest(gateways=[gw])` of the HTTP fake with `login=False`. `server.link(rest.store)` sends written messages to the bots. The bots read the event before the reply to the request goes out, as on Discord for sent messages (30 of 30, 12 to 614 ms earlier). For [edits](../discord-behaviour.md#an-edit-and-its-reply) it is the usual order, 117 of 120. A bot that doesn't read delays the reply by 0.1 seconds. `Plan(hold={'MESSAGE_CREATE'})` with `wire.release()` gives the other order, and `link(store, event_first=False)` leaves the order open.

## How to run

From the repository root with test dependencies installed, run `python -m pytest -q -k fakes_gateway`. Set `GATEWAY_LONG=1` for the extended run and add `--hypothesis-show-statistics` for counts. Use Python 3.14 or install the speed extra for zstd. Run the mutation script on 3.14 under the memory guard. Set GUARD and TLC_RUNNER to the shared scripts. The guard is a machine safety measure for deliberately faulty code.

From `specs/fakes-gateway` use the shared runner and a scratch directory. Use absolute paths to the interpreter and scripts when the guard runs in a virtual environment on Windows. The graph test itself requires no Java.

```sh
python "$GUARD" python mutate.py
python "$GUARD" python "$TLC_RUNNER" --heap 512m -config Gateway.cfg -dump dot,actionlabels "$SCRATCH/graph.dot" Gateway.tla
python graph.py "$SCRATCH/graph.dot"
python "$GUARD" python check_model.py "$TLC_RUNNER"
```
