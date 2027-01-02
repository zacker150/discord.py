# Audio playback

Two TLA+ models of how discord.py plays audio, and the 21 bugs that they and the code show.
All of them are fixed.

- [AudioPlayer.tla](AudioPlayer.tla): `AudioPlayer` in `discord/player.py`, and `play`, `stop`, `pause`, `resume` and the
  `source` setter of `VoiceClient` in `discord/voice_client.py`.
- [FFmpegSource.tla](FFmpegSource.tla): `FFmpegAudio` in `discord/player.py`, with its child process and helper threads.

TLA+ describes a program as states and steps. Its checker, TLC, tries every order of steps within the given bounds and
reports an order that breaks a property. "The original library" and the line numbers are those of commit 6a4a72e4. The models
describe the original library and the fixed one: `Fixed` lists the bugs that are treated as fixed.

## How playback works

`VoiceClient.play()` makes an `AudioPlayer`, a thread that reads a 20 ms frame, sends it, and sleeps. The client keeps it in
`_player`. `stop()`, `pause()` and `resume()` set two events that the thread looks at between frames. When the thread ends, it
calls the user's `after` function and then the source's `cleanup()`. Bots often call `play()` for the next audio in `after`,
which runs on the old player's thread. So the event loop, other application threads, the old player and the new player can all
be active at once, and can be interrupted between any two steps.

`FFmpegAudio` starts an `ffmpeg` process. With `pipe=True`, a writer thread copies the user's stream to it. With a `stderr`
object that isn't a real file, a reader thread copies the messages of ffmpeg to that object.

## Properties

| Property | In plain words |
|---|---|
| `OneSender` | Two threads are never inside `send_audio_packet` at once. |
| `NoStaleFrame` | A stopped player sends nothing after the next audio has begun. |
| `NoOrphan` | A player that is running is the one that `stop()` would stop. |
| `NoCrash` (AudioPlayer) | No client method fails because `_player` changed under it. |
| `StaysPaused` | A paused player stays paused until `resume()` or `stop()`. |
| `NoLostSwap` | A source that the `source` setter accepted isn't dropped because the old one ended. |
| `RightFormat`, `HasEncoder` | A frame is encoded exactly if its own source needs it, and then there is an encoder. |
| `SurvivesReconnect` | A lost connection ends playback only when the timeout has passed. |
| `FinishedIsNotPlaying` | Once `after` runs, `is_playing()` is false, so the next audio can be played. |
| `Cleaned` | A finished player cleaned up its source once, and nothing reads it afterwards. |
| `SpeakingOff`, `SpeakingOn` | The bot shows as speaking when it sends audio, and not when nothing plays. |
| `StopEnds` (both) | After `stop()`, the player's thread ends, having called `after` and cleaned up. |
| `CloseEnds` | When the connection closes for good, every player ends. |
| `CallsReturn` | Every client method returns. |
| `FailureReported` | If ffmpeg or its input stream fails, `after` gets the error. |
| `NoCrash` (FFmpegSource) | No helper thread dies of an unhandled exception. |
| `SongEnds` | Audio whose input has ended or failed ends too. |
| `NothingLeft` | A finished or dropped source leaves no process and no thread behind. |
| `HelpersEnd` | The helper threads end when ffmpeg does, also during a pause. |
| `MessageQuoted` | The error quotes what ffmpeg wrote. This doesn't hold: a known limit, see `LostStderr`. |

`after` runs at most once because `run()` has a single path through it. That it runs at all is part of `StopEnds`.

## Bugs

The configuration of the same name leaves out only that fix, and shows the bug. "File:line" is where the original library goes
wrong.

| Bug | What goes wrong | When | File:line | Severity | Fix | Property |
|---|---|---|---|---|---|---|
| `UnlockedSlot` | `stop()` forgets the audio that `after` just started: it plays on, `is_playing()` says no, and nothing can stop it. Or two `play()` calls both start a source. Or a method fails with AttributeError. | `after` calls `play()` while `stop()` runs. Without any forced timing, 19 to 38 of 50 runs for a paused player, depending on the machine and its load | voice_client.py:628, 644, 657-659 | high | One lock around the check and start in `play()`; `stop()` clears `_player` only if it is still the player it stopped | `NoOrphan`, `NoCrash` |
| `PlayWhilePaused` | The paused player waits forever. Its `after` and `cleanup()` never run, and its ffmpeg stays. | `play()` while paused | voice_client.py:628 | high | Raise "Already playing audio" when paused too | `NoOrphan` |
| `UnlockedPlayer` | The bot shows as speaking when nothing plays, or not while audio plays. Or the player hangs in a pause that nobody can end. | `stop()` right after `play()`; `resume()` after the end; a stopped source that ends late; `pause()` on one thread during `stop()` on another | player.py:857-874, 790 | medium | Change and announce the state under the lock, and never after the end | `SpeakingOff`, `SpeakingOn`, `StopEnds` |
| `ReconnectWait` | Playback ends although the bot is still reconnecting; or `stop()` has no effect until the reconnect timeout, 30 s. | A second attempt to reconnect; `stop()` during an outage | player.py:816, voice_state.py:599 | high | Wait on the condition "stopped or connected". Once connected, go on, even if the connection is lost again before the player wakes | `SurvivesReconnect`, `StopEnds` |
| `AbortedStillPlaying` | `is_playing()` stays true after the thread has ended, so every `play()` raises, also in `after`. | The reconnect timeout passes | player.py:819 | high | Stop the player on that path too | `FinishedIsNotPlaying` |
| `StuckRead` | `stop()` can't end the player: no `after`, and ffmpeg stays. | ffmpeg stalls, for example on a dead network stream | player.py:801, 857 | high | `stop()` kills the ffmpeg process of the source | `StopEnds`, `CloseEnds` |
| `CleanupBeforeSpawn` | "Exception ignored in `__del__`" is printed. Not modeled. | `FFmpegPCMAudio('file', pipe=True)`, which rightly raises TypeError | player.py:219, 244 | low | `cleanup()` no longer checks the exit code, whose result it ignored | none |
| `ExitRace` | `after` gets None although ffmpeg failed. | Nearly always: 50 of 50 runs with a real ffmpeg and a missing file, on Windows and on Linux | player.py:222 | high | Wait for the exit once the output has ended | `FailureReported` |
| `ReaderSpins` | The thread that copies stderr uses a whole CPU: 66,554 empty writes in half a second. | From the end of ffmpeg until `cleanup()`, which is long during a pause | player.py:309 | medium | Stop at the end of stderr | `HelpersEnd` |
| `HelperOwnsSource` | A source that nobody uses any more keeps its ffmpeg process and thread forever. | It has a helper thread and was replaced through `source`, or never played | player.py:195, 201 | high | The helper threads don't refer to the source | `NothingLeft` |
| `WriterCrash` | An unhandled exception is printed from the writer thread. | `cleanup()` before the stream ends, or ffmpeg quits early | player.py:289, 297 | low | Ignore errors when closing | `NoCrash` |
| `StreamError` | The audio never ends. | Reading the user's stream raises, with `pipe=True` | player.py:286 | high | Close stdin and report the error to `after` | `SongEnds` |
| `HiddenError` | `after` gets None although ffmpeg failed. | The source is a `PCMVolumeTransformer`, as in the basic_voice example | player.py:805, 711 | medium | The transformer passes on the error of its source | `FailureReported` |
| `OverlappingSends` | A stopped player sends a frame and silence into the next audio. Two packets can get the same nonce, and both threads can be in the same Opus encoder. | `stop()` and `play()` right after each other, with a slow `read()` | player.py:826, 895 | medium | A lock around "am I stopped?" and the send | `OneSender`, `NoStaleFrame` |
| `LostSwap` | A new source is accepted and never played, or never cleaned up. | `source` is set just as the old one ends, or later | player.py:803-810, 880 | medium | Go on with the new source; after the end, raise the ValueError that exists for "Not playing anything" | `NoLostSwap`, `Cleaned` |
| `MixedFormats` | An Opus frame goes to the encoder, which reads 3840 bytes from a much smaller buffer; or raw PCM is sent as Opus. | `source` is changed to the other format during `read()` | player.py:826 | medium | Ask the source that the frame came from | `RightFormat` |
| `NoEncoder` | Playback ends with an AttributeError. | An Opus source is replaced by a PCM one, and no PCM was played before | voice_client.py:687 | medium | The setter makes the encoder | `HasEncoder` |
| `SwapUnpauses` | A paused player goes on. | `source` is set during a pause | player.py:880-884 | medium | Only change the source | `StaysPaused` |
| `MissedReconnect` | The bot isn't shown as speaking. | The connection is lost and restored during one slow `read()` | player.py:812 | low | Announce speaking on each new websocket | `SpeakingOn` |
| `EarlyAnnounce` | The bot isn't shown as speaking. | The connection is lost and the next websocket opens between two lines of the player that come right after each other. The player then says "speaking" before the handshake, which ends with "not speaking". | player.py:857, 869 at commit 42bdac57 | low | Take the websocket before asking whether the client is connected | `SpeakingOn` |
| `PaceRace` | The player sleeps for as long as it had already played. | `resume()` or the setter during `loops += 1`. Reproduced with a forced switch; CPython 3.10 and later with the GIL don't switch there | player.py:827, 868 | low | Only the player's thread sets its pace | `StopEnds` |

## How the fixes fit together

- `VoiceClient._player_lock` guards `_player` and the state of the player. The player gives it up while it waits for a
  connection.
- `VoiceClient._send_lock` is held while a player sends. It is separate because sending takes `dave_lock`. No code takes
  `_send_lock` while it holds `_player_lock` or `dave_lock`, and the event loop never takes it.
- `read()`, `is_opus()`, `cleanup()` and `after` never run under either lock. `LockedRead.cfg` shows what holding one during
  `read()` would do. Other user code can run under them:

  | Lock | Code |
  |---|---|
  | `_send_lock` | Everything in `send_audio_packet`, so also what a subclass of `VoiceClient` overrides there |
  | `_send_lock` | Log handlers, for the warning "Dropping voice frames while waiting for the DAVE group to become ready" and the debug message "A packet has been dropped" |
  | `_player_lock` | `is_connected()`, `is_playing()` and `is_paused()` of a subclass |
  | `_player_lock` | Log handlers, for the error "Speaking call in player failed". That needs a closed event loop or a missing websocket |

  Such code must not wait for another thread that uses the voice client.

## What users notice

- `play()` checks the type of the source before the connection, so with two mistakes the other error is raised.
- **`play()` raises ClientException, "Already playing audio", while audio is paused.** It used to start the new source and
  leave the paused one behind forever. A bot that guards with `if vc.is_playing(): vc.stop()` needs
  `if vc.is_playing() or vc.is_paused(): vc.stop()`. Calling `stop()` without a check works too.
- Playback goes on after a reconnect that takes several attempts, and `stop()` works during an outage.
- After an outage that lasts too long, `play()` works again.
- `stop()` ends ffmpeg at once, also when it stalls.
- `after` gets the failures of ffmpeg.
- `after` waits for ffmpeg to exit once its output has ended. See the known limits.
- A source that is replaced or never played takes its ffmpeg process with it.
- `after` gets the errors of a piped stream.
- `after` gets the failures of ffmpeg behind a volume transformer too.
- Setting `source` raises ValueError once the audio has ended.
- Setting `source` keeps a pause.
- The bot shows as speaking from the first frame, not from before the first `read()`.

## Tests

The tests of each fixed bug are under its name in `tests/test_voice_player.py` and
`tests/test_voice_ffmpeg.py` with a Python program in place of ffmpeg. They use real
threads and processes, and hold a thread at a chosen point, so that each run has the order of events that shows the bug.
`tests/audio_rig.py` has a real `VoiceClient` whose websocket, UDP socket and libopus are fake.

`tests/test_voice_player_end_to_end.py` joins a voice server on 127.0.0.1 over a real websocket and UDP. The bot plays, pauses,
reconnects, stops and plays the next source, with a real child process in place of ffmpeg.

[mutate.py](mutate.py) takes one piece out of the fixes at a time, 47 in all, and runs the tests on each. They catch 46. The
last one, `equivalent_speak_after_end`, changes nothing that can be observed. Every place that takes one of the two locks is among
them, or can't work without it because it waits on the lock or notifies it. So no lock depends on the model alone.

    python specs/audio-player/mutate.py <empty folder>

## Known limits

- `LostStderr`: with a `stderr` object, `FFmpegProcessError` says `<no stderr>`, because the reader thread took the text. The
  text is in the user's object. A fix would have to keep a copy and wait for the reader, which can block in the user's `write()`.
  `FFmpeg-LostStderr.cfg` shows it.
- `after` waits without a limit for the ffmpeg process to exit once its output has ended, because only the exit code tells
  a failure from a normal end. Until then `is_playing()` is true. `stop()` ends the wait. In 30 measured runs, ffmpeg exited
  within 15 ms: 10 each for a normal end, a missing file and `-t` with input left. A program in its place that closes its
  output and lives on delays `after` for as long as it lives.
- A custom source whose `read()` never returns keeps its player after `stop()`. The same goes for a custom source that wraps
  an FFmpeg source, because `stop()` can't see the inner one. `PCMVolumeTransformer` is handled.
- If the user's stream blocks in `read()`, the writer thread stays until that returns. The ffmpeg process does end.
- If `stop()` comes during the last `read()` of a source that was just replaced, that source is stopped too.
- Calling `send_audio_packet` directly while a player runs isn't covered by the lock.

## Looked like bugs, but aren't

- **A replaced source isn't cleaned up.** The migration guide wraps it: `vc.source = PCMVolumeTransformer(vc.source)`. It is
  cleaned up when nothing refers to it.
- **`cleanup()` runs again when a source is deleted.** `AudioSource.__del__` does that on purpose.
- **`after` runs before `cleanup()`.** A slow `after` keeps ffmpeg a little longer, nothing else.
- **Playback ends when a reconnect takes longer than the timeout.** The code says so: "but not forever".

## Configurations

Run from this folder. Add `-workers 2` or more as you like.

    java -cp tla2tools.jar tlc2.TLC -config AudioPlayer.cfg AudioPlayer.tla
    java -cp tla2tools.jar tlc2.TLC -config FFmpegSource.cfg FFmpegSource.tla

Files that start with `FFmpeg` belong to `FFmpegSource.tla`, all others to `AudioPlayer.tla`. States are distinct states. For a
configuration that fails, the number is where TLC stopped, and varies from run to run. The longest configurations take some
minutes.

| File | What it checks | Result | States |
|---|---|---|---|
| `AudioPlayer.cfg` | Everything fixed, one player. All properties | no error | 488,918 |
| `NextSong.cfg` | Everything fixed, three players. Safety | no error | 13,731,534 |
| `NextSongEnds.cfg` | Everything fixed, two players. Liveness | no error | 116,496 |
| `LargeOnePlayer.cfg` | Everything fixed, one player, three calls, two outages. Safety | no error | 3,534,000 |
| `LargeMixed.cfg` | Everything fixed, two players, all methods, one outage. Safety | no error | 24,039,891 |
| `AsWritten-OnePlayer.cfg` | The original library, one player | `NoCrash` fails | 8,191 |
| `AsWritten-NextSong.cfg` | The original library, three players | `NoCrash` fails | 2,615 |
| `EarlyAnnounce.cfg` | Without the fix for `EarlyAnnounce` | `SpeakingOn` fails | 211,762 |
| `LockedRead.cfg` | Everything fixed, but with the lock held during `read()` | `CallsReturn` fails | 536,281 |
| `AbortedStillPlaying.cfg` | Without the fix for `AbortedStillPlaying` | `FinishedIsNotPlaying` fails | 32,940 |
| `LostSwap.cfg` | Without the fix for `LostSwap` | `NoLostSwap` fails | 2,885 |
| `LostSwap-Cleanup.cfg` | Without the fix for `LostSwap` | `Cleaned` fails | 36,443 |
| `MissedReconnect.cfg` | Without the fix for `MissedReconnect` | `SpeakingOn` fails | 37,844 |
| `MixedFormats.cfg` | Without the fix for `MixedFormats` | `RightFormat` fails | 45,513 |
| `NoEncoder.cfg` | Without the fix for `NoEncoder` | `HasEncoder` fails | 40,353 |
| `OverlappingSends.cfg` | Without the fix for `OverlappingSends` | `OneSender` fails | 26,882 |
| `OverlappingSends-Late.cfg` | Without the fix for `OverlappingSends` | `NoStaleFrame` fails | 19,305 |
| `PaceRace.cfg` | Without the fix for `PaceRace` | `StopEnds` fails | 492,974 |
| `PlayWhilePaused.cfg` | Without the fix for `PlayWhilePaused` | `NoOrphan` fails | 3,020 |
| `ReconnectWait.cfg` | Without the fix for `ReconnectWait` | `SurvivesReconnect` fails | 21,089 |
| `ReconnectWait-Stop.cfg` | Without the fix for `ReconnectWait` | `StopEnds` fails | 592,857 |
| `StuckRead.cfg` | Without the fix for `StuckRead` | `StopEnds` fails | 488,918 |
| `StuckRead-Close.cfg` | Without the fix for `StuckRead` | `CloseEnds` fails | 488,918 |
| `SwapUnpauses.cfg` | Without the fix for `SwapUnpauses` | `StaysPaused` fails | 8,706 |
| `UnlockedPlayer.cfg` | Without the fix for `UnlockedPlayer` | `SpeakingOff` fails | 69,004 |
| `UnlockedPlayer-Hang.cfg` | Without the fix for `UnlockedPlayer` | `StopEnds` fails | 1,225,593 |
| `UnlockedPlayer-NextSong.cfg` | Without the fix for `UnlockedPlayer` | `SpeakingOn` fails | 205,754 |
| `UnlockedSlot.cfg` | Without the fix for `UnlockedSlot` | `NoOrphan` fails | 7,405 |
| `UnlockedSlot-Crash.cfg` | Without the fix for `UnlockedSlot` | `NoCrash` fails | 1,879 |
| `FFmpegSource.cfg` | Everything fixed, audio of 3 blocks. All properties except `MessageQuoted` | no error | 127,424 |
| `FFmpegLarge.cfg` | The same with 6 blocks | no error | 253,040 |
| `FFmpegAsWritten.cfg` | The original library. TLC reports whichever failure it meets first | `FailureReported` or `StopEnds` fails | 1,734 |
| `FFmpeg-LostStderr.cfg` | Everything fixed. Shows the known limit | `MessageQuoted` fails | 9,767 |
| `FFmpeg-ExitRace.cfg` | Without the fix for `ExitRace` | `FailureReported` fails | 2,894 |
| `FFmpeg-HelperOwnsSource.cfg` | Without the fix for `HelperOwnsSource` | `NothingLeft` fails | 5,253 |
| `FFmpeg-HiddenError.cfg` | Without the fix for `HiddenError` | `FailureReported` fails | 5,620 |
| `FFmpeg-ReaderSpins.cfg` | Without the fix for `ReaderSpins` | `HelpersEnd` fails | 11,316 |
| `FFmpeg-StreamError.cfg` | Without the fix for `StreamError` | `SongEnds` fails | 33,100 |
| `FFmpeg-StuckRead.cfg` | Without the fix for `StuckRead` | `StopEnds` fails | 27,991 |
| `FFmpeg-WriterCrash.cfg` | Without the fix for `WriterCrash` | `NoCrash` fails | 1,809 |

### Bounds

The player model is split, because one model of everything is too large to check for liveness.

- `AudioPlayer.cfg`: one player, two calls of any method except `play()` from two threads, one more from `after`, and one outage.
  It leaves out what a second player does.
- `NextSong.cfg`: up to three players, with `play`, `stop` and `pause`. It leaves out source changes and outages, but not the
  final close. `NextSongEnds.cfg` checks liveness for two players and one call, plus one from each `after`.
- `LargeOnePlayer.cfg` and `LargeMixed.cfg` check safety with more calls and outages, and with everything together.

Two calls are enough to interrupt a call with another one, which is what each of these bugs needs. A third player is there so that
two forgotten ones could meet. Every action is taken in some run, and every property except the sanity check `TypeOK` fails in some
configuration.

## Assumptions

- Every thread keeps running. A lock that is free again and again is obtained in the end.
- An ffmpeg process that has closed its output exits, and a killed one dies.
- The reconnect timeout passes, but `StopEnds` doesn't count on it.
- Not assumed: that a stalled `read()`, a pause, an outage or an over-long sleep ever ends.

## Left out

- An error in `after` after an intentional `stop()`. No property covers it: the model takes for granted that a killed
  process isn't reported as failed, and has no Ogg page that is cut short.
  `test_stop_in_the_middle_of_an_ogg_page_is_not_an_error` and `test_real_ffmpeg` do.
- The moment between loading the source and noting it for `stop()`. The model makes that one step, and assumes that `stop()`
  reaches the source being read. `test_stop_reaches_a_source_that_is_replaced_as_its_read_begins` covers it.
- The settings of the encoder. The model only knows whether there is one.
  `test_setting_a_source_does_not_replace_the_encoder_of_the_next_audio` covers them.
- Packets sent without a gap to catch up lost time. The model only knows a sleep that is too long.
  `test_a_new_source_does_not_catch_up_what_the_old_one_lost`, `test_lost_time_is_not_caught_up_by_a_burst` and
  `test_a_pause_during_a_slow_read_is_not_caught_up_by_a_burst` cover that.
- Encryption, packet contents and timing. How the connection itself recovers.
- The user's `stderr` object failing. Child processes that ffmpeg itself starts.
- Exceptions that aren't `Exception`, such as SystemExit, raised in a source or in `after`.
- `FFmpegOpusAudio.probe()`, which uses no shared state.
