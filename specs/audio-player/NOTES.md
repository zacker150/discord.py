# Work in progress: audio-player

Two models: `AudioPlayer.tla` (AudioPlayer and the VoiceClient methods) and `FFmpegSource.tla` (FFmpegAudio).
`wip/` holds the scripts that write the `.cfg` files (`gen.py` player, `genf.py` FFmpeg) and small TLC wrappers.
`tmp2.cfg` and `tmpS.cfg` are scratch configs (every bug fixed; 2 calls, and 3 calls with safety only). Delete at the end.

## Reproduced on the real library

`repro/test_*.py` state the right behavior. `xfail(strict, raises=AssertionError)` = reproduced. Each assertion message was
checked with `--runxfail`, except `AbortedStillPlaying`, which was only seen as `xfailed`. After the last edits the whole
folder has not been run in one go; the edited tests were run by themselves.

| Bug | In short | Where | Smallest fix (as modeled) |
|---|---|---|---|
| PlayWhilePaused | play() while paused strands the old player: thread, `after` and cleanup never finish | voice_client.py:628 | also raise "Already playing audio" when paused |
| UnlockedSlot | stop() clears the player that `after` just started (28 of 50 runs without any forced timing); two play() calls both start | voice_client.py:628-659 | one lock around play, stop, pause, resume and the source setter |
| UnlockedPlayer | pause() crossing stop() hangs the player; speaking stays on after stop or resume, or goes off under the next song | player.py stop, pause, resume, _speak calls | `_lock` around them, no effect after `_end`, stop posts "not speaking" before setting `_end` |
| OverlappingSends | a stopped player sends a frame and 5 silence frames into the next song; two packets share a nonce | player.py _do_run, send_silence | a VoiceClient lock around check and send |
| SwapUnpauses | setting `vc.source` resumes a paused player | player.py set_source | only assign the source, under `_lock` |
| LostSwap | a source set as the old one ends, or after it, is accepted and never played | player.py _do_run, set_source | under `_lock`: go on if the source changed; ValueError after the end |
| MixedFormats | a frame is encoded according to the new source, not its own: libopus reads 3840 bytes from a 61 byte buffer | player.py _do_run | ask the source the frame was read from |
| NoEncoder | replacing an Opus source by PCM ends playback with AttributeError | voice_client.py source setter | make the encoder in the setter |
| ReconnectWait | a second reconnect attempt ends playback; stop() has no effect for up to 30 s | player.py _do_run, voice_state.py:599 | wait in slices until connected, stopped or timed out |
| AbortedStillPlaying | after a timed-out reconnect wait, is_playing() stays true and play() always raises, also in `after` | player.py _do_run `return` | `self.stop()` before that return |
| MissedReconnect | an outage inside one slow read(): speaking is never announced on the new connection | player.py _do_run | compare `client.ws` for each frame |
| StuckRead | stop() can't end a player whose ffmpeg stalled: no `after`, the child stays | player.py stop | stop() kills the child of the source being read and of the current one |
| PaceRace | a reset of `loops` inside `loops += 1` makes the player sleep as long as it had played. Forced by a hook; Python 3.10+ with the GIL doesn't switch threads there | player.py resume, _do_run | only the player thread resets its pace |
| StreamError | the piped input stream raises: stdin stays open, the song never ends | player.py _pipe_writer | keep the exception as the error, close stdin |
| HelperOwnsSource | a dropped source with a helper thread is never collected: child and thread stay | player.py FFmpegAudio.__init__ | helpers get the pipes and a weak reference |
| WriterCrash | unhandled exception in the writer thread after cleanup(), or when the child quits early | player.py _pipe_writer | nothing the writer does to the pipe can raise out of it |
| ReaderSpins | at the end of stderr the reader loops at full speed until cleanup() (66,554 empty writes in 0.5 s) | player.py _pipe_reader | `if not data: return` |
| ExitRace | the failure is missed when output ends just before the exit: real ffmpeg on Windows, 50 of 50 runs; Linux, plain `sh` child, 0 of 200 | player.py _check_process_returncode | wait() for the exit at the end of the output |
| HiddenError | PCMVolumeTransformer hides the ffmpeg error from `after` | player.py PCMVolumeTransformer | pass `_current_error` on |
| LostStderr | the error says "<no stderr>" because the reader thread took the text | player.py _check_process_returncode | the reader keeps the text; wait for it |
| CleanupBeforeSpawn (not modeled) | refused `pipe=True` with a string: AttributeError in `__del__` | player.py _check_process_returncode | use getattr, as `_kill_process` does |

## TLC results so far

- `FFmpegSource.cfg` (all fixed, Blocks = 3): no error, 115,348 distinct states, 35 s.
- `FFmpegAsWritten`, `FFmpeg-ExitRace`: fail with FailureReported. `FFmpeg-WriterCrash`: NoCrash. `FFmpeg-ReaderSpins`: HelpersEnd.
  `FFmpeg-LostStderr`: MessageQuoted. `FFmpeg-StuckRead`: StopEnds.

## Not confirmed

- `FFmpeg-HelperOwnsSource`, `-HiddenError`, `-StreamError`: were waiting for a TLC slot at the pause.
- `AudioPlayer.tla` with every bug fixed has never finished a run. An earlier version ran until TLC found `AbortedStillPlaying`
  (that is how it was found). Since then no complete result. Its state count, coverage and per-bug configs are unknown.
- Existing tests: 414 passed, 2 failed in `test_voice_dave_client.py` (`test_free_threaded_import_warning`: a 20 s subprocess
  timeout on the busy machine). Run by themselves, those passed.

## Next steps

1. Run the remaining FFmpeg configs; read the coverage of `FFmpegSource`.
2. Run `tmp2` and `tmpS`. If too large, cut Calls or drop Worker for liveness and keep it for safety.
3. Write `AudioPlayer.cfg`, `AsWritten.cfg` and one config per player bug with `gen.py`, and run them. `AudioPlayer.cfg` is a draft without
   `AbortedStillPlaying`. The hang of pause() crossing stop() needs both UnlockedSlot and UnlockedPlayer left out.
4. Compare larger bounds (3 players, more calls, 2 drops). Check that every action is taken and every property can fail.
5. Run all of `repro/` once more. Write `README.md`, remove this file, `wip/` and the scratch configs, commit.
