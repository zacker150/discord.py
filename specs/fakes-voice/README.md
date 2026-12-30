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
on the event loop. Real RTP playback uses the loopback adapter. Set `hold`
and call `arrive(event)` on entries of `pending` to choose exact order. Use
`queue(place.join(101))` to move, `queue([place.allocate(None)])` for a lost
server and `queue(place.join(None))` for a kick. An external gateway controls its
own delivery. `ops`, `links`, `link.received`, `link.sent`, `rules.datagrams`,
`chosen`, `speaking`, `audio`, `nonces` and `commits` are observations. Compare
`place.violations` with the exact list `server.expected` on normal exit.
Client mistakes are distinct from scripted server faults.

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
| G3 | V same “token” | A move changes the token and invalidates the old session even at the same host. | Fuzz |
| G4 | G Voice Server Update “null endpoint” | Allocation or failover sends a host or null. A null allocation precludes connection until replaced. | Conformance |
| G5 | G Update Voice State “self_deaf”, R Voice State Structure “self_video” | Guild and channel, local flags, user, session, server flags and nullable request timestamp. Null channel means leave. | Schema |
| V1 | V Voice Gateway Versioning “below 4” | Reject absent and discontinued versions. Support 4–8 with legacy heartbeat shape below 8. | Conformance |
| V2 | V same “v” | Cap future versions at 8 and report the negotiated version and millisecond interval in Hello. | Schema |
| A1 | V Establishing a Voice Websocket Connection “session_id” | Identify must match server, user, session and token. The stale token case uses 4004. Field-specific identity checks are examples. | TLC |
| A2 | O Voice Close Event Codes “4002” | Bad identity data, premature payloads and duplicate authentication close with 4002, 4003 and 4005. Other malformed requests give 4020. | Conformance |
| A3 | O Voice Opcodes “Ready” | An unknown JSON opcode gives 4001. Success returns 2 with IP, port, modes and SSRC. | TLC |
| A4 | V Indicating DAVE Protocol Support “max_dave_protocol_version”, O “4017” | Negotiate the lowest shared maximum up to v1. Absent or zero means unsupported and is refused by default since March 1, 2026. | TLC |
| H1 | V Heartbeating “nonce” | An integer heartbeat gets opcode 6 with the same nonce. | TLC |
| H2 | V Buffered Resume “seq_ack” | v8 heartbeat and resume carry the last received number. No received number allows omission or −1. Reject impossible positions. | Conformance |
| H3 | O Voice Close Event Codes “4009” | A timed-out session closes. The deadline itself is a test input. | Fuzz |
| U1 | V IP Discovery “70” | Discovery is optional. Big-endian request and response have type 1 and 2, length 70, matching SSRC, 64 address bytes and a port. | Fuzz |
| U2 | V Establishing a Voice UDP Connection “once” | Select UDP at most once per session, even after resume. A duplicate gives 4006, unknown protocol 4012. | TLC |
| U3 | V Transport Encryption Modes “secret_key” | Offer XChaCha20-Poly1305, optionally AES-256-GCM. Reject unavailable and retired modes with 4016. Return chosen mode, 32 bytes and DAVE version. | Schema |
| U4 | V Transport Encryption and Sending Voice “RTP” | Authenticate the variable header, strip the incremental four-byte nonce, and decrypt transport audio. Check version, payload type and SSRC. | Fuzz |
| S1 | V Speaking “delay” | Require speaking before audio and a nonzero mask from bits 0–2. Bot delay is zero. Invalid SSRC disconnects. | TLC |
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
| D9 | D Key Packages and Validation “not_before” | Check basic credential, 64-bit identity, maximum lifetime, suite and package signature. Only one pending package, consumed packages cannot be reused. | Conformance |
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

Each accepted socket takes ownership of one resumable session. Replacement
ends the previous socket. A client close retires its socket before waiting
on the optional close gate. A fresh Identify resets transport, replay,
membership and group state. Audio observations and used packages span
sessions. The rules object has no I/O.

* Clear `gates['handshake']` to queue the first client message and subsequent
  writes before processing. Clear `gates[2]` or `gates[4]` to hold Ready or the
  session description after processing. A close overtakes either hold.
  An allocation change invalidates a held result.
* Start a second loopback server with `VoiceServer(place=first.place)`.
  Its `endpoint` is independent. Dispatch `second.allocate()` to switch the
  shared placement. Clear `gates['udp']` to retain discovery replies and use
  `answer()` to send the oldest held reply, or repeat the last recorded reply
  if none is held. The reply retains its original host, port and destination.
* `wait_reader=False` allows entry before the reader starts. If entry is
  cancelled while a test holds the reader thread, network resources close
  immediately and the reader stops when the test releases it.
  `Call.close` records the main gateway close code.

### Undocumented choices and explicit faults

* `Placement.state_first` selects either order. `repeat_pair=False` emits only
  state for the same channel, true makes a fresh pair. The channel move uses
  a fresh synthetic session string and token. `rotate_session=False` keeps
  the first session string. Whether Discord changes the
  session string as well as the token is unspecified. Set the new endpoint
  before a move to vary the host. Use `allocate` to replace the host alone.
  The test chooses when to close the prior socket. For a moderator move,
  a member disconnect applies to `link.authenticated`. A socket waiting
  for Identify has no known member yet. `link.end(code)` always injects a
  socket close, including before authentication. A stale allocation cannot
  authenticate, send media or resume.
* `interval` uses the Hello example. There is no inferred heartbeat grace,
  transition timeout or buffer capacity. Supply `heartbeat_timeout` and
  `transition_timeout` in seconds and call `rules.tick()` with the injected
  clock advanced, or use `dave.advance(expired=True)`. Pass responses to
  `link.push`. Evict through an absolute sequence position with
  `buffer.evict(n)`. `first_seq` defaults to 1. JSON replay uses the binary
  counter width. `buffer.newest` chooses newest or oldest possible occurrence
  of an ambiguous wrapped value. ACKs may lag writes in flight and may not
  decrease. The fake cannot observe the client's last read. The server sends
  Resumed before replay, numbers `send` events and leaves Hello, Ready,
  Description, ACK and Resumed unnumbered. `numbered` selects the JSON
  opcodes to number, including responses from authentication onward.
  Use `hello_first=False` to number Hello as part of authentication. Binary frames always have the sequence prefix.
  `hello_first=False` withholds Hello until successful authentication.
  `validate_output=False` allows deliberately malformed scripted frames.
  Default checks on scripted data cover field types and selected values.
  They do not certify arbitrary nested MLS or media bodies.
* `invalid_ssrc` and `bad_version` default to 4020. `missed` defaults to
  4006 for an evicted gap. Wrong user maps to bad authentication, wrong
  session to invalid session. `close_codes` overrides rejection codes by the
  exact reason string, including malformed binary data, stale identity,
  ordering and ACK errors. `reuse_allocation=False` requires another allocation
  after a session is invalidated by 4006. By default the same credentials
  may start a fresh Identify. `zero_ssrc=False` excludes zero from sink maps.
  `strict_padding` expects zeros in the unused
  request bytes. `sees_port` simulates NAT. `require_speaking=False` permits
  the zero mask after the mandatory initial indication. `contiguous_nonce=False`
  permits gaps or reordered packets. The default checks a contiguous sender
  trace, which network loss can disrupt. The first Speaking message is
  mandatory under V, even with the zero-mask option. The exact invalid-SSRC
  close code is unspecified.
* Discovery binds the UDP source, independently of a simulated NAT port.
  Without discovery, the selected address is the source. Unauthenticated,
  outdated and other-source packets go to `rules.dropped` without closing a
  socket. `late_media='violation'` also records a cleanup violation. A new
  session starts unbound. Packets cannot be distinguished when sessions
  reuse the identical address, port, SSRC and test key.
  `aes` advertises optional AES on a
  capable CPU. The key, address, `port`, `ssrc` and nonce padding are fixture
  values. Each endpoint has a single session owner.
* `peer_version` is the lowest other supported maximum. The caller chooses
  transition IDs, dispatch timing, Alice's arrival, `group.transition_id`,
  and `dave.others_ready`. Only one transition is scheduled at a time.
  `immediate_membership=False` rejects ID zero on commit and welcome.
  The default extends the opcode 21 convention to both. A membership ID
  remains reportable through execution until consumed, reassigned to a
  protocol transition or cleared on reset. The test scripts timeout via
  `advance(expired=True)`. A sole-member reset clears proposals, packages,
  membership IDs and epoch and creates a fresh Alice session with the same
  external sender. Peer helpers live in `tests/fakes/voice_peer.py`.
  `Group.admit` batches removal and addition. The initial peer path checks
  the recipient's real MLS processing. On the initial bot commit path, Alice processes the welcome.
  The gateway checks public commit fields only. Both installed davey versions send bare key packages, so opcode 26
  also accepts that form alongside the MLSMessage wrapper. Set
  `bare_packages=False` to require the wrapper. The epoch payload
  follows D opcode 24, which omits the transition ID mentioned in V.
* `plan` is a deque of successful opens (None), close codes or exceptions.
  `loss` counts dropped main events, numeric voice opcodes or `'udp'` replies.
  `gates` pause open, sent, handshake, in-memory close or a particular
  response opcode. `latency(name)` supplies event delay or jitter.
  `gateway_down` makes the gateway write fail. These are test controls,
  not limits or policies attributed to Discord.

## Compatibility

* `gates[4]` holds an approved session description. `gates['handshake']`
  holds first-message processing. Closing or replacing a link is terminal,
  overtakes queued replies and prevents further processing. Writes after
  client close or replacement raise `ConnectionResetError`. Observe the
  session via `server.rules` and the socket via `link.authenticated`.
* A supplied placement retains an assigned host. Allocate explicitly for
  another host. `asked` and `loss['udp']` apply to discovery replies.
  Other-source or detached UDP is recorded and dropped by default.
  Zero is a valid sink-map SSRC by default.
* Frame wire bytes are fixed at construction. Invalid scripted events can
  raise before delivery. An evicted resume gap leaves the previous ACK intact.
* `advance(expired=True)` replaces unchecked `execute()`. A winning commit
  advances the epoch at announcement. A known late invalid report can
  trigger recovery. Epoch-one preparation or downgrade resets the peer.
  `rules.group` and `rules.package` are read-only observations. Creating a
  second group for an established session raises. Existing peer imports
  from `fakes.voice` still work.

## Evidence and reproduction

Four bounded scenarios start from an unopened connection or an empty
placement. In the placement graph, two channels distinguish same-channel
requests from moves. State and server events are independently pending.
An old socket can send a heartbeat, try the old token or request resume
against a new allocation. A null endpoint and replacement host exercise
failover. The replay checks queued event bodies and removes individual
events. Production gateway dispatch and scheduling are integration tests.

The session graph combines transport selection, speaking, two accepted
packets, heartbeat ACKs, explicit eviction and reconnect. Three events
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
tuple, input, output and successor indices. TLC explores 1,124 rows and
4,322 edges. The rows represent 325 distinct protocol states and 1,120
distinct state/input pairs.
Rows include different incoming histories of the same protocol state.
Input counts exclude the initial marker.

| Scenario | Protocol states | Inputs | State/input pairs | Rows | Edges |
|---|---:|---:|---:|---:|---:|
| Placement | 33 | 16 | 138 | 139 | 560 |
| Session | 276 | 23 | 945 | 946 | 3,675 |
| Downgrade | 5 | 9 | 11 | 12 | 27 |
| Group | 11 | 9 | 26 | 27 | 60 |

Replay checks each row's independent input set and compares the entire
abstract successor and output for each edge. It branches from reachable
objects, rebuilding a prefix when a native peer cannot be copied.
The check covers the listed input alphabet and one path per recorded edge.
Output labels distinguish event type, opcode, sequence position, close code,
accepted audio (100) and rejected overlap (-1). Additional assertions cover
wire fields, sequence, nonce echo and peer processing.

All 18 safety faults and the liveness fault violate their intended
properties. Combining the order, readiness, epoch, recovery and retention
faults violates `EventOrder`. All 96 targeted Python substitutions fail a
check. They include 26 independent cases and six replay probes, two of
which overlap the independent cases. These counts apply to those edits only.

| Hypothesis property | Short | Long |
|---|---:|---:|
| Discovery bytes and one-byte corruption | 48 | 1000 |
| Mixed replay, wrap and eviction | 48 | 1000 |
| RTP header length, nonce wrap and authenticated audio | 48 | 1000 |
| Deadline rounding, nonce echo and transition expiry | 48 | 1000 |
| Malformed JSON, binary and UDP inputs | 48 | 1000 |
| Placement histories and credential rotation | 48 | 1000 |
| Concurrent real clients and adapter equivalence | 4 | 32 |

The budgets count successful examples, excluding discarded draws. The last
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

Three strict expected failures isolate library behavior. After a move, a
fresh Identify carries the old heartbeat acknowledgement. A 4021 refusal during
reconnection leads to another socket. With davey 0.2, discord.py processes a
welcome and execution without activating the sending key. Independent peers
exchange encrypted audio with both davey APIs.
