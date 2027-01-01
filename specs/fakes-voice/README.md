# Discord's side of a voice call

One `Placement` belongs to one bot in one guild. Pass the data of main gateway
opcode 4 to `place.update(data)` and dispatch the returned pairs in order. Give
the same object to `VoiceServer(place=place)`. The server has no connection to
Discord. Its loopback HTTP adapter substitutes ws for wss only for the allocated
endpoint. `Call` also supplies a real guild, connection state and voice client.

```py
async with Call() as call:
    link = await call.join()
    await until(lambda: call.rules.package is not None)
    group = Group(call.rules)
    link.push(group.start() + group.admit(12))
    await until(lambda: call.state.ws.seq_ack == 5 and call.rules.dave.pending is None)
```

`Group.start` introduces Alice and her proposal. In this example Alice's
commit arrives before the bot's. For the other order, push just `start()` and
wait for `rules.commits`. `Group.admit(tid, corrupt=True)` exercises recovery.
A transport-only call takes **both** `legacy=True, peer_version=0`. Setting only
`legacy=True` permits downgrade while still negotiating encryption by default.

The in-memory option `Call(memory=True)` goes through the same gateway dispatch,
voice JSON and binary handlers. It substitutes the discovery round trip for
discord.py's UDP I/O. In memory, `say` delivers to registered packet listeners
on the event loop. The bot's own audio isn't carried in memory: its UDP socket
leads nowhere, and discord.py drops the packets. Use loopback, or replace
`call.state.send_packet` with a function that passes each packet to
`loop.call_soon_threadsafe(call.datagram_received, packet, call.rules.source)`. Set `hold`
and call `arrive(event)` on entries of `pending` to choose exact order. Use
`queue(place.join(101))` for a move by somebody else,
`queue([place.allocate(None)])` for a lost server and `queue(place.join(None))`
for a kick. `place.update(data)` is what the bot asks for itself. An external gateway controls its
own delivery. `ops`, `links`, `link.received`, `link.sent`, `rules.datagrams`,
`chosen`, `speaking`, `audio`, `nonces` and `commits` are observations. Compare
`place.violations` with the exact list `server.expected` on normal exit.
Client mistakes are distinct from scripted server faults.

On a move or departure the authenticated socket closes with 4022 when the old
channel empties. Pass `others_stay=True` to `place.join` or `place.update` for
4014 when others remain. The default assumes the bot was alone. This follows
the [voice measurements](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#voice).
An unauthenticated handshake using a stale allocation still gets 4006.

## Sources

Retrieved 2026-12-30. SHA-256 covers the downloaded Markdown or HTML bytes.
Section names below refer to these snapshots. The voice sections of the two
multi-topic gateway references define the relevant events and codes.

| Key | Page | SHA-256 |
|---|---|---|
| V | [Voice](https://docs.discord.com/developers/topics/voice-connections.md) | `dc50c7f593260c43b9073e9b83e1a46d6c3c980f4413d23aa85f89db0d690130` |
| O | [Voice codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md#voice) | `24486ec8a97af32d8b90364c4798ad3d8166e7afe83f3c34f2cf95ab58629acb` |
| G | [Gateway events](https://docs.discord.com/developers/events/gateway-events.md) | `e9a2faeaec7e808751063b707a474c75aee9a1ae3192472f71f3dc7d7628ab3d` |
| R | [Voice resource](https://docs.discord.com/developers/resources/voice.md) | `19efc1f09903d6848d93be5793f5d6e16473dde1527ef7d71f98b06210e7228d` |
| D | [DAVE whitepaper](https://daveprotocol.com/) | `bb1d5eb46b6b63589cf5f03bf6fd0aca9fbef1730d2ae833fecfd264c27ed09c` |

A second HTML response on the same day had SHA-256
`41fa4c5a7c1485ba4d6cc9bc04b96e29f2450467627e0f96a635771ad0866733`.
The main content was byte-identical. The footer varied.

## Rule table

Each row has one primary check. **TLC** includes replay of every edge in the
bounded graph. **Conformance** means a separate executable example against the
wire rules or a real client. **Schema** checks required keys, types, nullability
or binary layout. **Fuzz** denotes a named Hypothesis property. **Not checked**
identifies scope limits. The short quoted field or phrase locates each rule.

| ID | Source and section | Observable rule | Primary check |
|---|---|---|---|
| G1 | V Retrieving Voice Server Information “two” | A successful join or move produces state and server events. | TLC |
| G2 | V same “MOVE_MEMBERS” | A full channel is silent unless the bot can override capacity. | TLC |
| G3 | V same “token” | The bot's own move changes the token and the endpoint name. A move by request changes only the name. The session ID stays. Sockets from before a move are stale. | Fuzz |
| G4 | G Voice Server Update “null endpoint” | Allocation or failover sends a host or null. A null allocation precludes connection until replaced. | Conformance |
| G5 | G Update Voice State “self_deaf”, R Voice State Structure “self_video” | Guild and channel, local flags, user, session, server flags and nullable request timestamp. Null channel means leave. | Schema |
| V1 | V Voice Gateway Versioning “below 4” | Reject absent and discontinued versions. Support 4–8 with legacy heartbeat shape below 8. | Conformance |
| V2 | V same “v” | Cap future versions at 8 and report the negotiated version and millisecond interval in Hello. | Schema |
| A1 | V Establishing a Voice Websocket Connection “session_id” | Identify must match server, user, session and token. A wrong token uses 4004, one from before a join or move 4006. Field-specific identity checks are examples. | TLC |
| A2 | O Voice Close Event Codes “4002” | Bad identity data, premature payloads and duplicate authentication close with 4002, 4003 and 4005. Other malformed requests give 4020. | Conformance |
| A3 | O Voice Opcodes “Ready” | An unknown JSON opcode gives 4001. Success returns 2 with IP, port, modes and SSRC. | TLC |
| A4 | V Indicating DAVE Protocol Support “max_dave_protocol_version”, O “4017” | Negotiate the lowest shared maximum up to v1. Absent or zero means unsupported and is refused by default since March 1, 2026. | TLC |
| H1 | V Heartbeating “nonce” | An integer heartbeat gets opcode 6 with the same nonce. | TLC |
| H2 | V Buffered Resume “seq_ack” | v8 heartbeat and resume carry the last received number. No received number allows omission or −1. Reject impossible positions. This does not prove the last read was acknowledged. | Conformance |
| H3 | O Voice Close Event Codes “4009” | A timed-out session closes. The deadline itself is a test input. | Fuzz |
| U1 | V IP Discovery “70” | Discovery is optional. Big-endian request and response have type 1 and 2, length 70, matching SSRC, 64 address bytes and a port. After discovery, Select Protocol must use a returned address and port. | Fuzz |
| U2 | V Establishing a Voice UDP Connection “once” | Select UDP at most once per session, even after resume. A duplicate gives 4006, unknown protocol 4012. | TLC |
| U3 | V Transport Encryption Modes “secret_key” | Offer XChaCha20-Poly1305, optionally AES-256-GCM. Reject unavailable and retired modes with 4016. Return chosen mode, 32 bytes and DAVE version. | Schema |
| U4 | V Transport Encryption and Sending Voice “RTP” | Authenticate the variable header, strip the incremental four-byte nonce, and decrypt transport audio. Check version, payload type and SSRC. | Fuzz |
| S1 | V Speaking “delay” | Require a speaking message before audio. A server on loopback can get the audio first although the bot sent it later, so it keeps early audio until the bot has answered a ping or left. If the server stops first, it waits up to a second for the answer. SPEAKING counts from Identify on. The SSRC in the last one must be the session's when audio comes, else the audio is refused in the same way. SPEAKING with another valid SSRC doesn't disconnect by itself. Accept masks 0–7. Bot delay is zero. | TLC |
| S2 | V Media Sink Wants “any” | From v5 after Ready, replace the map. Default all, range 0–100, zero blocks the SSRC. | Conformance |
| S3 | V Speaking “user_id”, D Voice Gateway Opcodes “user_ids” | Peer speaking identifies user and stream. Connect lists users and disconnect names one. | Schema |
| R1 | V Resuming Voice Connection “Resumed” | Resume authenticates a live session. Opcode 9 has null data and retains selection. Failure requires a fresh connection. | TLC |
| R2 | V Buffered Resume “missed” | Replay exactly the unacknowledged suffix in order or close on an evicted gap. | TLC |
| R3 | V same “wrapping” | Wire numbers wrap. Mixed binary and JSON replay preserves the original bytes. | Fuzz |
| C1 | O Voice Close Event Codes “Should not reconnect” | 4014, 4021 and 4022 stop. 4015 suggests resume and 4006 requires a new session. See all codes below. | Conformance |
| D1 | V Binary Websocket Messages “uint16”, D Voice Gateway Opcodes “opcode” | 25, 27, 29 and 30 start with server sequence then opcode. Client 26 and 28 omit the sequence. | Schema |
| D2 | V Audio Frame E2EE “0xFAFA”, D Silence Packets “silence” | Require the marker except synthetic silence. A second real peer decrypts audio after the exchange. | Conformance |
| D3 | D Protocol Version Changes “ready” | Prepare downgrade with 21. Only matching 23 counts, all participants must be ready or the transition must expire. | TLC |
| D4 | D Voice Gateway Opcodes “transition_id” | ID zero on opcode 21 applies immediately. Changing protocol uses 24 with epoch and version. Epoch 1 starts a group. | TLC |
| D5 | D Protocol Version Changes “timeout” | 22 executes a prepared nonzero transition after readiness or timeout. Under weak timeout fairness a pending downgrade completes. | TLC |
| D6 | D Recovery from Invalid Commit or Welcome “31” | A matching invalid report before or after execution returns the recipient to pending membership. | TLC |
| D7 | D Commit Handling and Welcome Handling “transition” | A continuing member gets 29, a joining member gets 30. The winning commit advances the gateway epoch before senders switch. | TLC |
| D8 | D Sole member reset “epoch” | The last member gets epoch 1 followed by an immediate initialization transition. | TLC |
| D9 | D Key Packages and Validation “not_before” | Require an initial package. Check basic credential, 64-bit identity, maximum lifetime, suite and package signature. Only one pending package, consumed packages cannot be reused. | Conformance |
| D10 | D External Sender and Initial Group Creation “external_senders” | Send a credential and public key before the initial Add. Both parties use the same channel and sender. | Conformance |
| D11 | D Proposal Handling “revoke” | The external sender signs Add and Remove. Append and revoke use MLS variable vectors. | Conformance |
| D12 | D Commit Ordering and Voice Gateway Commit Validity “references” | First matching public commit for this epoch wins. Check outstanding references and required welcome recipients. Drop stale commits. | Conformance |
| D13 | D Recovery from Invalid Commit or Welcome “re-add” | Alice removes the old leaf and admits the fresh package in one commit after a bad welcome. | Conformance |
| N1 | V Voice Data Interpolation “five” | Silence tail, two-channel Opus at 48 kHz and playback quality belong to the encoder and player tests. | Not checked |
| N2 | R List Voice Regions “optimal”, Get and Modify Voice State “suppress” | HTTP regions, voice state reads, stage permissions, timestamp changes and resulting REST events are outside this gateway. | Not checked |
| N3 | G Voice Channel Effect Send “emoji”, Voice Channel Status and Start Time Updates “status” | Effects, soundboard, status and stage lifecycle events do not participate in connection setup. | Not checked |
| N4 | D Voice Gateway Commit Validity “signature key” | No complete MLS verifier for update paths, inline trees, all local group extensions, or splitting welcomes across several recipients. | Not checked |
| N5 | D Initial Group Creation “pending” | No automatic multi-bot mixer, late pending-member fan-out, removal scheduling on every disconnect or selection among many simultaneous speakers. | Not checked |
| N6 | D Protocol Version Changes “ten seconds” | Receiver key retention, ratchets, key rotation, transform ranges, video quality and group identity displays are delegated to peers or outside this audio fake. | Not checked |
| N7 | V Voice Gateway Versioning “options” | No auxiliary v5–7 video, platform or channel-option opcodes. No TLS, NAT traversal, UDP reachability or guarantee of real network timing. | Not checked |
| N8 | O Voice Opcodes “Media Sink Wants” | Server-to-client opcode 15 is not modelled. The client-to-server direction is covered by S2. | Not checked |

### Close codes

The table reflects O, Voice Close Event Codes. An unspecified entry gives no
code-specific retry advice. A failed resume follows V, Resuming Voice Connection,
and returns to the main gateway flow unless the code precludes reconnecting.
`ADVICE` records these distinctions. Any code can be sent with `link.end(code)`
or scripted in `plan`. No request rate is invented for 4021.

| Code | Cause | Advice |
|---|---|---|
| 4001 | Unknown opcode | Unspecified |
| 4002 | Invalid identifying payload | Unspecified |
| 4003 | Not identified | Unspecified |
| 4004 | Invalid token | Unspecified |
| 4005 | Already identified | Unspecified |
| 4006 | Invalid session, including repeated selection | Start fresh |
| 4009 | Session timeout | Unspecified |
| 4011 | Unknown server | Unspecified |
| 4012 | Unrecognized protocol | Unspecified |
| 4014 | Individual disconnected | Stop |
| 4015 | Server crashed | Try resume |
| 4016 | Unrecognized mode | Unspecified |
| 4017 | DAVE required | Unspecified |
| 4020 | Malformed request | Unspecified |
| 4021 | Rate limit | Stop |
| 4022 | Call terminated | Stop for all participants |

### Ownership and timing

Membership belongs to the placement. A socket can be unauthenticated while
the bot is already in a channel. Conversely, an authenticated socket can
still belong to a previous placement. A gateway can choose to disconnect
only identified links on a move. A network close can interrupt any socket.

The current link owns the session. A replacement ends its predecessor.
A fresh Identify resets replay, transport and group state. Audio observations
and used packages span sessions. A client close retires the socket immediately,
even if its caller is waiting for the close gate. A write after client close
or replacement raises. A server close can cross an in-flight client write.

| Control | Effect |
|---|---|
| `place.join(channel, full=True, move_members=False)` | Exercise capacity denial. Set `move_members=True` to override. |
| `place.join(channel)`, `place.update(data)` | A move, or with None a kick, by somebody else, and the bot's own request. |
| `place.endpoint`, `server.endpoint` | The current name of the server, such as `voice2.127.0.0.1:5000`. Connecting under an older name is a violation. |
| `place.allocate(None)`, `other.allocate()` | Lose a host or assign a new one. Start the other server with the same placement. |
| `gates['open']`, `gates['sent']`, `gates['close']` | Clear to hold the connection attempt, return from a main gateway write, or return from an in-memory close. |
| `gates['handshake']` | Hold processing of the first client message. Later writes queue behind it. |
| `gates[2]`, `gates[4]` | Hold delivery of Ready or the session description. A close overtakes either gate and the handshake gate. |
| `gates['udp']`, `asked`, `answer()` | Hold discovery replies, observe a request and deliver one held answer in arrival order from its original host. |
| `plan.append(code)`, `link.end(code)` | Close the next socket on acceptance or the current link now. |
| `wait_reader=False` | Enter before the client reader reaches its read loop. A test holding the thread must release it during shutdown. |
| `Call.close(code=...)` | Record a main gateway close and refuse subsequent writes. |
| `rules.tick()` | Check injected heartbeat and transition deadlines. Pass returned frames to `link.push`. A detached execution waits in the v8 buffer for resume. A new Identify discards it. |
| `rules.buffer.evict(n)` | Evict through absolute position n. A failed resume across a gap preserves the previous ACK. |
| `rules.dave.others_ready`, `advance(expired=True)` | Hold another member or explicitly expire a transition. |
| `rules.dave.script(op, data)` | Script a server transition, including overtaking and duplicate messages. Pass the returned frame through `rules.emit` for numbering. |

The fixture records processor, UDP callback and request errors and fails normal exit on
unexpected errors or violations. It tracks the reader's entry after startup
has cleared any early stop request. On exit it closes the voice client,
awaits the call's connector, handshake and poller tasks and joins its reader
and voice keepalives. Cancellation during exit propagates after cleanup
finishes. A test that starts its own task with `create_task(call.join())`
owns that task and must await it, even on failure. Abandoning it can log
an unretrieved exception on Python 3.10.

### Undocumented choices and limits

* **Placement order.** The default is state then server, as in all
  [measured](../discord-behaviour.md) joins and moves. The server event followed
  after 0.07 to 0.42 seconds.
  Leave, kick and mute produce only state. The documentation leaves the order
  open, and `state_first=False` reverses the pair. The fake returns both events
  at once.
* **Placement credentials.** [Measured](../discord-behaviour.md) with two bots in
  11 steps each. The voice session ID is the ID of the gateway session that joined, and stays
  through moves, kicks and rejoins. `Gateway(voice=[place])` supplies it. Without
  a gateway it is `s1`. Each join and move has a new endpoint (14 of 14), also in the
  same region. The names here differ only in a `voiceN.` prefix, and lead to the same
  server. The bot's own moves and joins change the token. Moves by
  request (4 of 4) keep it. A login with the data from before the bot's own move
  gets 4006. After a move by request the old token is still right, and the fake
  accepts it. How Discord answers that was not measured. A socket opened before a
  move gets 4006 even with new credentials. Reallocation alone rotates only the
  token. Leave restores the join host.
* **End of the gateway session.** When a bot closes its session with 1000, its
  other sessions and other bots in the guild get a voice state without a channel
  0.1 to 0.2 seconds later (6 of 6). With 4000 the session lives on, and nobody
  hears anything within 5 seconds. `Gateway` tells the bot's own other sessions.
  A test with several bots passes `(VOICE_STATE_UPDATE, place.state)` to their
  gateways. Sessions that end in other ways were not measured, and are treated
  the same. A leave sent by a session that didn't join does nothing, as measured.
  A join by such a session brings both events, with the ID of that session, as
  measured for the channel that the bot is in (9 of 9) and for another one (once).
  The ID was looked at in 5 of these 10. A mute was not measured. Here it takes the
  call over, too, and brings both events. The end of the old session then brings
  nothing, as measured (3 of 3).
* **Authentication and buffering.** Hello precedes authentication and uses
  the example interval. Supply `heartbeat_timeout` and `transition_timeout`
  in seconds. There is no inferred timeout or buffer capacity. Wrong users
  give 4004, unavailable sessions and evicted gaps give 4006, SSRCs that
  aren't 32-bit numbers, old versions and malformed non-identity payloads give 4020. A fresh
  Identify may reuse current credentials after 4006. The v8 replay counter
  starts at one. JSON uses the binary 16-bit width. Ambiguous wrapped ACKs
  select the newest occurrence, and ACKs cannot decrease. Hello, Ready,
  session description, heartbeat ACK and Resumed are never replayed.
  Resumed precedes the retained suffix. Frames snapshot the serialized
  payload once. Reading JSON data returns a new copy.
* **Media.** Discovery uses zero padding. Each well-formed request gets a
  reply. Select Protocol binds the source. With `sees_port`, a simulated NAT
  port maps back to the original sender. The last request wins if two
  senders map to the same public pair. Other-source, detached and stale
  audio goes to `rules.dropped`. Identical reused source, SSRC and test key
  make delayed media indistinguishable. Normal `say` requires a selected,
  current transport. Zero is a valid sink SSRC and a zero speaking mask
  counts as a speaking indication. SPEAKING is accepted from Identify on, with any
  32-bit SSRC, as [measured](../discord-behaviour.md#7-the-last-speaking-decides-which-audio-is-heard).
  `rules.speaking` has the masks and `rules.announced` the SSRCs of the session.
  A zero mask sets the SSRC, too (12 of 12).
  Discord doesn't close the connection for audio after the wrong SSRC, but nobody
  hears it. The fake refuses such audio with 4020, so that a test notices. A player
  that stops or resumes during a reconnect announces the old SSRC. discord.py then
  announces the new one on each new websocket. If a bot sends audio between a wrong
  and a right SPEAKING without reading in between, the fake accepts that audio: it
  looks like audio that overtook the websocket. After a resume the last SPEAKING
  still counts, which wasn't measured. Discord also plays audio without any
  SPEAKING (5 of 5). The fake refuses it, because the documentation requires one.
  Refused early audio is in `rules.datagrams`. If the connection broke before the bot could
  answer, the audio is in `rules.dropped`, too. Each accepted nonce must exceed the previous
  one in the session, including after resume. A failed send can consume a
  nonce before the packet reaches the receiver. The playback test checks
  consecutive values in the lossless part of its trace. Wrap within a
  session is rejected.
  `aes` advertises optional AES on capable CPUs. Ports and keys are
  test values. The first Identify of a placement gets SSRC 1 and each later one
  an SSRC that is 4 higher, since Discord gives a new one each time. Resume keeps
  it. `VoiceRules(ssrc=...)` sets one for all sessions.
* **DAVE.** `peer_version` supplies the other participant's maximum.
  Strict preparation rejects overlap. In an explicit script, a later
  announcement supersedes a pending one. Duplicate or unrelated executions
  go on the wire without switching the current sender. Late readiness for
  an executed or overtaken ID is ignored. Unknown readiness is refused.
  ID zero acts immediately for commits and welcomes as for opcode 21.
  A membership ID accepts one invalid report, including after execution,
  until reassigned to a protocol transition or cleared by reset. A sole
  member reset clears group data and creates a new Alice session.
  Opcode 24 follows D without a transition ID. Opcode 26 accepts the
  MLSMessage wrapper and both davey versions' bare packages.
  The strict wire path requires a package before initial admission.
  `Group.submit` checks public commit fields separately. Alice processes
  the initial bot welcome. The peer helper is in `tests/fakes/voice_peer.py`.

## Evidence and reproduction

Four bounded scenarios start from an unopened connection or an empty
placement. In the placement graph, two channels distinguish same-channel
requests from moves. State and server events are independently pending.
A stale socket can send a heartbeat. A reconnect can present the original
Identify or Resume bytes, or the new credentials in a Resume. After a move
by request the original Identify still succeeds. A null endpoint and replacement host exercise
failover. The replay checks queued event bodies and removes individual
events. Production gateway dispatch and scheduling are integration tests.

The session graph combines transport selection, speaking with the session's
SSRC or another one, two accepted packets, heartbeat ACKs, explicit eviction and reconnect. Three events
distinguish a prefix, an interior gap and a suffix. The middle event is a
pending DAVE transition. A cut includes both 4015 and Hello. A failed
resume keeps its closed state until a fresh Identify. The downgrade graph
includes a held peer, duplicate readiness, overlap and timeout. Only a
continuously enabled downgrade timeout has weak fairness. Neither client
readiness nor time advancement or delivery is assumed.

The group graph uses real opcode 26 packages, one client commit path via
opcode 28, Alice's welcome, ready and invalid replies through the wire
handler, expiry, late reports, replacement and sole-member reset. Three
epochs exercise repeated recovery. The group abstraction records phase and
epoch, with peer membership and epoch checked on replay. It omits proposal
bytes and IDs that do not change the modeled choices. These bounds do not
prove arbitrary group sizes or histories.

`verify.py` uses the supplied runner and exports all action-labelled DOT
edges. Each sorted row in `graph.json` contains area, state tuple, prior
tuple, input, output and successor indices. TLC explores 1,213 rows and
4,815 edges. The rows represent 346 distinct protocol states and 1,209
distinct state/input pairs.
Rows include different incoming histories of the same protocol state.
Input counts exclude the initial marker.

| Scenario | Protocol states | Inputs | State/input pairs | Rows | Edges |
|---|---:|---:|---:|---:|---:|
| Placement | 40 | 18 | 184 | 185 | 766 |
| Session | 290 | 24 | 988 | 989 | 3,962 |
| Downgrade | 5 | 9 | 11 | 12 | 27 |
| Group | 11 | 9 | 26 | 27 | 60 |

The `Contracts` invariant independently checks when each input is enabled
and the complete next tuple, including preserved fields, and output.
Replay enumerates the specified input alphabet at each row and checks each
edge from one reachable prefix. Native peers require rebuilding the prefix.
Additional seeded walks revisit rows through repeated heartbeats, resumes
and leave/rejoin histories. Replay compares the abstract successor and output,
including frame order and sequences, input logs, violations, dropped packets,
audio and nonces. Output labels encode event type, opcode, sequence position,
close code, accepted audio (100) and refused overlap (-1). The alphabet
does not discover arbitrary inputs accepted by Python. Paths merged at the
same row can differ in unmodelled state. The walks sample those differences
and cannot establish that every such history has identical future behavior.

The 19 named safety mutations and one liveness mutation are checked with
the named properties in isolation from `Contracts`. The combined mutation
violates `EventOrder`. All 20 independent action substitutions fail
`Contracts`, including lost outputs, unexpected updates and missing
rejections. The Python runner changes one source fragment per case and
first runs each targeted test on the unchanged module. Its 167 substitutions
include four divergent replay histories or observations, a fresh nonce,
and 27 applicable behaviors from a separate 40-case set. The other 13 target
removed controls. The mutation results only cover those substitutions.

| Hypothesis property | Short | Long |
|---|---:|---:|
| Discovery bytes and one-byte corruption | 48 | 1000 |
| Mixed replay and eviction | 48 | 1000 |
| RTP header length, nonce ordering and authenticated audio | 48 | 1000 |
| Deadline rounding, nonce echo and transition expiry | 48 | 1000 |
| Malformed JSON, binary and UDP inputs | 48 | 1000 |
| Placement histories and credential rotation | 48 | 1000 |
| Concurrent real clients and adapter equivalence | 4 | 32 |

A separate example crosses the 16-bit sequence wrap. The budgets count successful examples, excluding discarded draws. The last
property creates two to six pairs of clients per example. The short and long
profiles are deterministic. Adapter tests depend on real event-loop scheduling.
Tests run from the repository root with the voice and test extras installed.

```sh
python -m pytest tests/test_fakes_voice.py tests/test_fakes_voice_model.py tests/test_fakes_voice_fuzz.py tests/test_fakes_voice_lifecycle.py
VOICE_LONG=1 python -m pytest tests/test_fakes_voice_fuzz.py --hypothesis-show-statistics
python specs/fakes-voice/mutate.py
cd specs/fakes-voice
python verify.py /path/to/tlc.py --mutate
```

Three tests cover library bugs that are fixed. `test_fresh_identify_ack`: after
a move, a fresh Identify doesn't carry the old heartbeat acknowledgement.
`test_4021_during_reconnect`: a 4021 refusal during reconnection ends the
client without another socket. `test_bot_audio`: with davey 0.2, discord.py activates
the sending key after a welcome and its execution. Independent peers exchange
encrypted audio with both davey APIs.
