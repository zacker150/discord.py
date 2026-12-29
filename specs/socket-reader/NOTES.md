# Socket reader: state of the work (paused 2026-12-29)

Branch `tla/socket-reader`, based on `release` (6a4a72e4). Slug `socket-reader`, module `SocketReader`.
Briefs: `<scratchpad>/briefs/model.md` and `background.md`. No library code is changed.

## Done
- `SocketReader.tla`: three threads (event loop, extension, reader), every step of register/unregister/pause/
  resume/stop, startup, select/recv/delivery, IP discovery, socket replacement, the network. `Fixed` has six bugs.
- Configs: `SocketReader` (all fixed, all properties), `Safety` (all fixed, safety only, two extension listeners),
  `AsWritten`, and one per bug (several for `StartupReset` and `NoLock`).
- `repro/repro.py`: ten cases against the real library.
- `.venv` in the worktree. Linux wheels for the WSL runs are in `C:/Users/zacke/AppData/Local/Temp/sr-linux-deps`.

## Bugs, all reproduced against the real code
| Name | What happens | Where | Smallest fix |
|---|---|---|---|
| StartupReset | `run()` clears `_end` and pauses, so a `stop()` or `resume()` that came first is lost: the thread never ends, or IP discovery times out | `voice_state.py` `run` | give the fields their first values in `__init__` (`_idle_paused = False`); `run()` only runs the loop |
| NoLock | register/unregister/pause/resume/stop check and then act without a lock: a listener is never served, or the reader spins on a closed socket (about 400,000 selects/s, a full core), or never ends | the five methods | one lock around each method |
| StopUndone | `unregister()` or `pause()` after `stop()` clears `_running`; a reader between its two checks then waits forever | `unregister`, `pause`, `_do_run` | don't clear `_running` once `_end` is set |
| SkippedListener | the for loop walks the live list, so a listener that removes itself makes the next one miss the packet | `_do_run` | loop over `list(self._callbacks)` |
| SelectLimit | on Linux `select()` refuses descriptors >= 1024: no packets, no IP discovery, and a full core of spinning | `_do_run` | `poll` where it exists |
| StaleAnswer | a second answer left in the socket is taken for the new voice server's answer after a move | `gateway.py` `discover_ip` | compare the SSRC in the answer (bytes 4-8) with the one asked for |

How they were reproduced: SkippedListener, SelectLimit and StaleAnswer need no forced thread timing. The other three
use `Hold`, which stops a thread in front of one line. Without holds: StartupReset 0 of 300 (Windows and Linux) and
0 of 161 with three busy threads; the lost listener of NoLock 6 of 6705 with a 1 microsecond switch interval.

## Confirmed by a run
- `Safety`: no error, 10,764,255 distinct states, 43,134,387 generated, 21 min 50 s on a loaded PC. Every action was
  taken except the three `Run*` startup actions, which the StartupReset fix removes. The fairness formula was rewritten
  afterwards; safety doesn't use it.
- Failed as expected, on the current model but with the older fairness formula: `StartupReset_Stop` (ReaderEnds),
  `StartupReset_Resume` (DiscoveryFinishes), `NoLock_Deaf` (ListenersServed), `NoLock_Stop` (ReaderEnds),
  `StopUndone` (ReaderEnds).
- Failed as expected, on an earlier version of the model (before `net`/`ready` were made smaller, two listeners):
  `NoLock_Spin` (NoSpin), `SkippedListener` (EveryListenerGetsIt), `SelectLimit` (NoSpin), `StaleAnswer` (OwnAnswer).
- `repro.py`, Windows: every case except `high_descriptor` (skipped there) reproduced. Linux (WSL, Python 3.10): every
  case reproduced except `lost_listener`, which had a mistake in the script; it is fixed and reproduces on Windows. The
  `stop_undone_*` cases were also rewritten after the Linux run and rerun on Windows only.
- Baseline tests: 415 of 416 passed in a loaded run split in three. The one failure,
  `test_voice_dave_client.py::test_free_threaded_import_warning[unavailable]`, passed when rerun alone.

## Not confirmed
- **Liveness of the fixed design.** `SocketReader.cfg` has never finished. It was too slow (about 400,000 states/min),
  so `MaxAudio` went to 0 and the fairness conditions went from nine to five. That version has no result yet.
- `AsWritten.cfg` has never been run.
- Every per-bug config on the final model.

## Next steps
1. Read `/tmp/SocketReader.log`, `/tmp/_ops1.log`, `/tmp/_g1s1.log` (Git Bash paths): full bounds, one extension call,
   and one socket with one discovery. Choose bounds that finish in about a minute; if needed split into two configs
   (two sockets with few calls, one socket with more calls). Delete `_ops1.cfg`, `_sock1.cfg`, `_g1s1.cfg`.
2. Make `Safety.cfg` smaller, or keep it as the long run.
3. Run `AsWritten` and all per-bug configs again on the final model; record state counts and times.
4. Check that `SleepsWhenUnused` can fail (expected: NoLock, `resume` against `unregister`). No config shows it yet.
5. Run all of `repro.py` again on Windows and WSL.
6. Write `README.md`, then remove this file.

## For the README
- Looked like bugs, but aren't: a listener can be called once more after it was removed; a new socket is noticed up to
  0.25 s late on Linux; ICMP errors make `recv` fail once and are then gone; one failed select per closed socket.
- Seen, not listed as a bug: packets that arrive while the reader is idle stay in the kernel, so a listener added later
  first gets old audio (seen on Windows with a throwaway script). Nothing documents this either way.
- Left out: cancelling `channel.connect()` only soft-disconnects, so the thread lives until someone calls
  `disconnect()` (read in the code, not run; belongs to the connection lifecycle); a descriptor reused between
  `fileno()` and the system call; listeners that never return or raise BaseException; using the state after
  `disconnect()`.
- Assumptions: listeners return, threads get to run, an answer asked for repeatedly gets through eventually.
