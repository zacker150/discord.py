# Test Discord gateway connections locally

## In plain words

The fake takes the server side of discord.py's event connection. Tests can disconnect a bot while events arrive, make it reconnect, and check exactly which events it receives. A test can run the same rules on an in-memory socket or on an ephemeral port bound to 127.0.0.1. No Discord account is involved.

## Discord background

One WebSocket is one connection. A login creates a session that can outlive it. Discord assigns each dispatch (an event such as a message) a sequence number. A client reconnecting with RESUME supplies its last number. Discord replays the gap before announcing RESUMED. IDENTIFY instead starts over. A guild is a Discord server. Shards split traffic by guild ID. Intents are bits selecting families of events, sometimes subject to approval. The client sends periodic heartbeats even when nothing happens.

## The fake

`Gateway(now, guilds, ...)` owns one bot's sessions, permissions, membership and rate counters. Supply a monotonic function in seconds. `connect()` returns a synchronous peer, `receive(text)` takes one client frame, and `out` holds dictionaries or integer close codes. `tick()` checks deadlines. Call `check(*expected_violations)` at the end of a rules test. It consumes the exact list of expected diagnostics. A server context checks automatically.

`Server.memory(url)` implements the socket methods discord.py uses. Call `cleanup()` after using memory alone. `async with Server(gw)` adds loopback, a heartbeat watchdog and automatic cleanup. Use `server.running(client, memory=True)` for a real client with local login responses. The default uses loopback. For a separate HTTP fake mount `server.handle` on its gateway paths and set `gw.url` and `gw.resume_url`. The login helper rejects unrelated REST calls. It patches only the client instance. Tests control the client's own identify delays and backoff.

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

`gw.dispatch(name, body)` routes a supplied event. `available(guild)` joins or restores a guild and `delete(id, outage=...)` distinguishes a loss of service from leaving. Supply complete member fixtures when testing requests. For opcode 4 pass `voice=place.update` from the voice fake. The callback takes the data object and returns ordered (event name, body) pairs. Set the voice-states intent for state events. Use `connection.signal(1)`, `signal(7)`, `signal(9, resumable)` or `close(code)` to initiate server actions. Call `await server.flush()` after external actions and `await server.tick()` after changing virtual time. Client sends flush automatically.

Plans apply in order, then by path in `hosts`. `refuse` is an HTTP status or zero for reset. `first` can be 10, 7, a close code or None for silence. `lose` drops responses and `hold` gates them by name or opcode. `release(index)` permits reordering. `blackhole` loses writes, `broken` fails them, `close_gate` delays client close, and `abort()` resets a connection. An async `intercept(wire)` runs after each client input before delivery and can edit the queue, wait on an event or fail the test. History, wires, connections, received messages, `data(op)`, client close codes, session logs and violations remain available for inspection.

## Properties

References below use G for [Gateway](https://docs.discord.com/developers/events/gateway.md), E for [Gateway Events](https://docs.discord.com/developers/events/gateway-events.md), O for [Gateway codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md), L for [the member request change](https://docs.discord.com/developers/change-log.md#introducing-rate-limit-when-requesting-all-guild-members) and A for [Application](https://docs.discord.com/developers/resources/application.md). Field names in backticks are short extracts. The schema includes the field rows from the core tables. Conformance means the bounded transition check below. Test means a deterministic witness in the gateway tests. A row can have several checks. Each check applies only to the portion described in the evidence below. All listed checks passed for the fake. The unchecked rows explain coverage gaps. Client discrepancies are listed separately.

| ID | Reference and short extract | Observable rule | Check |
|---|---|---|---|
| H1 | G Connection Lifecycle, E Hello `heartbeat_interval` | First normal response is opcode 10 with an integer interval in milliseconds. | TLC, conformance, schema, fuzz |
| H2 | G Heartbeat Requests, O Gateway Opcodes `ACK` | A heartbeat before or after login gets 11. Discord may request an extra beat with 1. | TLC, conformance, fuzz |
| H3 | G Heartbeat Interval `jitter` | The first beat can occur within one interval. Accept early beats. Silence past the deadline closes the connection and permits resume. An outstanding request eventually clears under timeout fairness. | TLC, conformance, fuzz |
| H4 | E Heartbeat `s` | Client sends the last received sequence or null before events. Check against generated events after login, subject to the delivery caveat below. | test, fuzz |
| P1 | G Sending Events `4096 bytes`, E Payload Structure `op` | JSON text with integer opcode and data. Reject malformed input or more than 4096 UTF-8 bytes with 4002. | test, fuzz |
| P2 | E Event Names and Payload Structure `d`, `s`, `t`, G Connecting `encoding` | JSON, named dispatches with integer sequence, null name and sequence on controls. Invalid version closes with 4012. | schema, test, fuzz |
| I1 | E Identify Structure `properties`, Ready Event Fields `application`, A Application Structure `flags_new` | Require token, OS, browser, device and intents. Accept legacy dollar prefixes. Optional boolean compression, integer capabilities, presence, threshold 50 to 250 (default 50), shard pair. First success sends READY with version, user, guilds, session, resume URL, application ID and both flags, plus shard if supplied. | TLC, conformance, schema, test, fuzz |
| I2 | G Gateway Intents `4013`, Gateway Restrictions `4014` | Reject unknown bits and unapproved members, presences or message content. Approval is an input. | test |
| I3 | G List of Intents and Caveats `GUILDS` | Route by the documented event-to-bit table with separate DM bits. Always permit current-user member changes. Thread changes without members intent require the current user. Unlisted names have no intent gate. | test, fuzz |
| I4 | G Message Content Intent `MESSAGE_CONTENT` | Hide text, embeds, attachments, components and poll except for bot authors, DMs and mentions. Command targets travel in interaction data. | test |
| C1 | O Gateway Close Event Codes `4001` through `4014` | Detect unknown opcode, decode failure, missing login, bad token, duplicate login, invalid resume index, flooding, bad shard, missing sharding, version and intent errors. | conformance, test, fuzz |
| C2 | G Initiating a Disconnect `1000` and `1001` | These two client closes invalidate the attached session. Other codes and TCP loss retain it until timeout. | TLC, conformance, test |
| C3 | O Gateway Close Event Codes `Reconnect`, G Resuming | Distinguish retry, new login and fatal codes. A session timeout prevents replay. | conformance, test |
| S1 | G Dispatch Events `sequence number` | Events retain relative order, including during a disconnect. | conformance, fuzz |
| S2 | G Preparing to Resume `resume_gateway_url`, E Resume `seq` | Token, session and cursor on the advertised URL with the same version and encoding. Replay exactly the missed suffix then RESUMED. Reject invalid cursors. | TLC, conformance, test, fuzz |
| S3 | E Reconnect and Invalid Session `boolean` | Opcode 7 can precede HELLO or arrive later. Opcode 9 true allows resume, false requires a new session. Failed setup, expired session and active invalidation are distinct stimuli. | TLC, conformance, test |
| R1 | G Rate Limiting `120` | Disconnect on event 121 within 60 seconds per connection. | test |
| R2 | G Max Concurrency `rate_limit_key` | One identify per shard ID modulo concurrency every five seconds. Start groups in order. Excess produces opcode 9. | test, fuzz |
| R3 | G Identifying and Session Start Limit Structure `remaining` | Global 1000 identifies per day across shards, excluding resumes. Exhaustion ends sessions and revokes the test credential. Report total, remaining, reset milliseconds and concurrency. | test, fuzz |
| R4 | E Activity example warning `5 times`, Update Presence `activities` | Check status, idle time, AFK, activity name and type. Limit updates to five in twenty seconds. | test |
| D1 | G Sharding Formula `guild_id`, Sharding for Large Bots | Zero-based shard pair, shift 22 then modulo, shardless traffic on zero. Multiple sessions allowed. Require sharding from 2500 guilds, at most 2500 per shard. Enforce supplied large-bot shard multiple. | test, fuzz |
| G1 | E Ready and Guild Create `unavailable` | READY lists unavailable guilds for the shard. Follow with guild details, an outage deletion or an unavailable guild. | schema, test, fuzz |
| G2 | E Guild Delete `unavailable` | True denotes outage. Restoration and joining send CREATE. Leaving removes membership. | schema, test |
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

Gateway.tla follows the connection lifecycle, with a hostile client free to send a duplicate login, an out-of-range sequence, a premature command or an unknown opcode. The state tuple contains connection phase, the last session's dispatch history, a heartbeat request bit, the last stimulus and the ordered output list. A new login replaces the tracked stream. Each log entry is READY, an update or RESUMED. Its position gives its sequence number. Outputs encode dispatch kind times 100 plus sequence, control opcode (negative nine for false) or close code. Inputs 1 through 14 represent opening, heartbeat, server request, timeout, identify, dispatch, normal close, abnormal close, server timeout, reconnect, both invalid-session values, bad opcode and early command. Inputs 20 through 25 request resume with cursor zero through five.

Bound four permits READY, two distinct missed sequence positions and RESUMED, the shortest trace that can detect reversed replay. It also permits repeated resumes, no gap, one gap, replay of an earlier RESUMED and events after resumption. Cursors zero through five include both invalid sides. At the bound, actions requiring an additional log entry are outside the input alphabet. Other actions still run. One connection at a time suffices for replacement and recovery. This is a finite experiment, with no cutoff claim for concurrent sessions, larger logs or numerical limits.

Weak fairness applies to the disjunction of heartbeat and timeout on an open connection. A healthy client can keep a connection open indefinitely. A silent one cannot postpone the deadline forever. A continuously pending request therefore cannot stay open forever. The model assumes no fairness of client actions or reconnect success. It abstracts elapsed time, the precise reason for failure, client diagnostics, credentials, session IDs, field contents, sharding, compression and rate limits. The conformance test spaces logins by five seconds, advances beyond the deadline for timeout and uses the same abstract identity for the latest session. Each reachable state has a shortest input path. For every outgoing edge the test replays that path on a fresh rules object, independently enumerates available stimuli from the peer and bounds, and compares the whole tuple including all outputs. It checks reachability and all 20 input labels. This establishes agreement for one representative per abstract source and every bounded stimulus. Hidden concrete states with the same projection may differ.

### Evidence

The model reached 462 distinct states in 4326 generated states. Conformance matched all 4325 edges, with all 20 input labels exercised between 108 and 248 times each. The graph check took 2.82 s on Python 3.14. These totals count the initial state once and include transitions back to known states.

TLC checked four invariants, two action properties and one progress property in two seconds. Each fault changes a server action. The checker must report the named property. Times below exclude waiting for the shared runner. Counts before an early counterexample can vary with worker scheduling.

| Configuration | Rule and fault | Generated | Distinct | TLC time | Result |
|---|---|---:|---:|---:|---|
| Gateway | All properties, bound four | 4326 | 462 | 2 s | passed |
| Greeting | H1 omit the greeting | 2 | 2 | 1 s | counterexample |
| Acknowledged | H2 answer with a request | 3 | 3 | 1 s | counterexample |
| Ready | I1 omit the first dispatch | 144 | 19 | 1 s | counterexample |
| Ordered | S2 skip missed events | 1047 | 137 | 1 s | counterexample |
| Logout | C2 retain a normal logout | 112 | 39 | 1 s | counterexample |
| Invalidated | S3 retain a revoked session | 402 | 61 | 1 s | counterexample |
| Progress | H3 keep requesting instead of timing out | 5289 | 508 | 2 s | counterexample |

The two voice event orders and a subsequent disconnect also passed against the separate voice fake's Placement callback. This manual integration check uses the voice branch and is independent of the standalone gateway suite.

The full suite on Python 3.14 passed 542 tests with four expected failures. The gateway suite on Python 3.10 passed 77 with three expected failures. The long profile passed 3750 generated cases. The Python mutation run caught 82 edits with zero survivors.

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

Three strict expected failures document two behaviors in discord.py. `test_identify_activity` observes `game` without the required `activities` array in the initial presence. `test_new_session[4007]` and `test_new_session[4009]` observe a request to resume when Discord calls for a new login. The tests inspect the first decision, without claiming the client cannot eventually recover.

## Not proven

### Undocumented choices

All times in `Policy` are seconds. Test configuration can vary the following.

| Option | Default and alternatives |
|---|---|
| grace, missed_code | Zero extra tolerance and 4000 on timeout. Set a tolerance and another close code. An exact deadline is accepted. |
| lifetime, survive | No invented retention duration. Supply a timeout or expire manually with 4009. Override the server survival set above, including transport loss 1006. |
| versions, invalid_command | Support version 10 by default, or supply versions to test mismatches. Ambiguous command errors use 4001, or a configured close code. |
| reject_wrong_url, concurrent_resume | Record an incorrect resume URL and accept, or refuse. Refuse a second simultaneous resume, or replace the current peer. |
| latest_heartbeat | Compare with the latest generated sequence, or disable this check for in-flight, lost or held events. A server cannot know exactly when the client read them. |
| rate_invalid, invalid_resume, resumed | Default both failed logins to false, or inject true. RESUMED data defaults to an empty dictionary and can be supplied. |
| empty_chunk, case_sensitive, large_at_threshold | One empty response or none, case-folded or exact prefix, threshold equality small or large. |
| reset_on_last, rolling, startup_order | Revoke on identify 1000 or 1001. Expire individual timestamps or the entire first-event window. Check startup group order or allow a partial deployment. |
| payload_compression | Leave optional compression off or compress each dispatch separately. |
| leave_flag, outage_delete | Omit the leave flag or set it false. During startup send a deletion or an unavailable creation. |
| event_schemas | Custom validators can extend or override dispatch schemas. Unknown object names otherwise fail at emission. |

The fake uses synthetic sequential session IDs, dense sequence numbers starting at one, fixture order and unbounded retained history. A valid identify counts before concurrency checking. Invalid credentials and malformed identifies do not consume slots. Presence limits are per connection. A zero result limit with a nonempty prefix returns no results. ID lookup de-duplicates in request order. Data supplied by a test determines available presences. Supplying invalid or incomplete fixture data can change the simulation. Fault plans can deliberately bypass normal output rules. No live service behavior, TLS, operating system scheduling, library thread lifetime, nested opaque resources in the shared schema or unsupported event family is proven. On memory sockets a test must advance rules time explicitly. Real loopback uses the watchdog. `Server.cleanup` checks its handlers, recorded errors, socket wrappers and client diagnostics. It does not own arbitrary tasks created by a test.

## How to run

From the repository root with test dependencies installed, run `python -m pytest -q -k fakes_gateway`. Set `GATEWAY_LONG=1` for the extended run and add `--hypothesis-show-statistics` for counts. Use Python 3.14 or install the speed extra for zstd. Run `python specs/fakes-gateway/mutate.py` on 3.14.

From `specs/fakes-gateway` use the shared runner (first argument below) and a scratch directory. The graph test itself requires no Java.

```sh
python "$TLC_RUNNER" --heap 512m -config Gateway.cfg -dump dot,actionlabels "$SCRATCH/graph.dot" Gateway.tla
python graph.py "$SCRATCH/graph.dot"
python check_model.py "$TLC_RUNNER"
```
