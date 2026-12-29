# State of this work (paused, work in progress)

There is no README yet. **No TLC config has passed yet, and none of the per-bug configs has been run.**
The bugs below are confirmed by running the real library, not by the model.

## Confirmed by a run

Each script in `repro/` runs the real `VoiceClient`, `VoiceConnectionState`, `DiscordVoiceWebSocket` and real `davey`
against a fake voice server on 127.0.0.1. Run from `repro/`: `../../../.venv/Scripts/python <script>`.
Exit code 0 and `REPRODUCED` mean the bug is there. The last version of every script was run on both versions of davey.

| Bug | What happens | Where | davey 0.2.2 | davey 0.1.7 | Smallest fix (modeled, not applied or tested) |
|---|---|---|---|---|---|
| NoDaveyTransitions (critical) | The bot joins an encrypted call and never sends audio. Since davey 0.2.0, `process_commit` and `process_welcome` don't install keys; `prepare_transition` and `execute_transition` do, and the library never calls them. `pyproject.toml` allows `davey>=0.1.0`, so a fresh install gets 0.2.2. | gateway.py:1075-1106, 1186-1231; voice_state.py:289, 354 | yes | no | Call both methods, let `can_encrypt` ask `session.can_encrypt`, require `davey>=0.2.0` |
| LostSender (high) | Opcode 25 is dropped while there is no session. If the call upgrades later, every welcome is refused, for good. Discord documents that 25 may come "immediately on voice gateway connection". | gateway.py:1139 | yes | yes | Keep the sender on the state, give it to a new session, clear it on reset |
| StaleChannel (high) | A move whose voice server event comes first never updates `bot.channel`. The group id is then the old channel's. | voice_state.py:404 | yes, every welcome refused | yes, but only `bot.channel` is wrong: davey 0.1.7 accepts the group | Call `_update_voice_channel` in that branch too |
| PlaintextAfterReset (medium, privacy) | The player checks `is_connected()`, the bot is moved and the state reset to version 0, and the frame goes to the old server without DAVE. One 20 ms frame, still transport encrypted. The script holds the player's thread in that gap; how often it happens by itself was not measured. | voice_client.py:491, voice_state.py:854 | yes | yes | In `_get_voice_packet`, under the lock, drop the frame when not connected |
| LateDowngrade (medium) | A downgrade is announced, the call upgrades again (opcode 24), then the downgrade is executed. The client treats the new encrypted group as version 0: it sends plaintext, and after a damaged welcome it sends no new key package. | gateway.py:1113, 1206, 1229 | yes | yes | Clear `dave_pending_transitions` on epoch 1 |
| StuckPassthrough (medium) | After a downgrade, a call that is encrypted again keeps accepting unencrypted audio, if the welcome has transition id 0 or the downgrade was never executed. | voice_state.py:364-370, gateway.py:1204, 1227 | yes (the script makes the missing `prepare_transition` call itself) | no | Turn passthrough off whenever a version above 0 takes effect, including with id 0 |
| IgnoredCommitAcked (low) | davey returns `False` for a commit it ignored; the client still reports ready. | gateway.py:1195 | yes | no, it raises | Return when `process_commit` returns `False` |
| PhantomExecuted (low) | `on_dave_transition_executed` is called for a transition the client refused or doesn't know. | gateway.py:1103 | yes | yes | Let `_execute_transition` say whether it executed |

LateDowngrade and the "never executed" half of StuckPassthrough need a server that overlaps a downgrade and an upgrade.
The protocol text neither describes nor forbids that. StaleChannel is also in the scope of the connection lifecycle model.

Test suite, unchanged library, davey 0.2.2: 415 of 416 passed in four parallel parts.
`test_voice_reconnect.py::test_reconnecting_goes_on_until_it_works[failures0]` failed there; that file passed alone
(23 of 23). The suite passes although no audio can be sent, because it uses stand-ins for davey.

## The model so far

`DaveSession.tla` parses. Two early runs, both with every bug "fixed", both failed:

1. One optional event, all properties: `Converges` violated after 34,788 distinct states (1 min 46 s). This is a mistake
   in the model: `ChannelEvent` only has weak fairness, and the handler keeps disabling it. It needs `SF_vars`.
2. Two optional events, safety only: `CapNotHit` violated after 1,881,091 distinct states (1 min 14 s). No other
   invariant had failed by then, but the search was not complete. The trace is a chase: a welcome for an old key package
   fails, the client replaces its newest key package, and so the welcome already on its way for that one fails too, and
   so on. **Undecided** whether this is a client bug, an assumption about the server, or a modelling artifact.
   It has not been tried against the real code. libdave has the same rule (only the newest key package counts).

## Next steps

1. `ChannelEvent`: strong fairness.
2. The chase: reproduce it with real davey, with two welcomes in flight. Then list it as a bug, or state the assumption
   about the server (e.g. it ignores opcode 31 for a transition older than its last welcome) and model that.
3. The server should not use a first commit made before a sole member reset (`ServerReceive`, `kp = "old"`).
4. Get `DaveSession.cfg` to pass in about a minute; `MaxEvents = 2` may need smaller state. Then `DaveSessionDeep.cfg`.
5. Run `AsWritten.cfg`, the per-bug configs and `DesignReadyFlag.cfg`; check each fails with the property in its comment.
   `DesignReadyFlag` shows that fixing NoDaveyTransitions without changing `can_encrypt` lets davey raise in the player.
6. `-coverage 1`, bounds, README.md. Put the "Looked like bugs, but aren't" list there: audio stops from opcode 24 until
   the group is ready (intended, tested); invalid proposals re-key without opcode 31 (intended, tested); a frame already
   built when an upgrade executes; overlapping commits use the newest group's key (davey's behavior, like libdave's).

## Assumptions about the server to state in the README

It sends proposals only to clients it counts as members, or to everyone before the first group exists. It adds a client
again when that client sends a new key package. Failed sends mean the websocket is closing.

## Files outside the repository

- `C:/Users/zacke/AppData/Local/Temp/davey-src-dave-session`: davey 0.1.7 and 0.2.2 sources, the protocol text, and
  `venv017` with davey 0.1.7.
- `/tmp/dave` (Git Bash): `run.sh` and `show.py`, which run TLC and shorten its traces, and the two outputs above.
