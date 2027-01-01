# The voice socket reader

Discord sends voice packets over UDP. In discord.py one thread reads them: `SocketReader` in `discord/voice_state.py`.
It hands every packet to a list of listeners. There are two kinds:

- **IP discovery** (`discover_ip` in `discord/gateway.py`). Each connection starts with it. The bot asks the voice
  server "which address do you see me at?" and waits for the answer.
- **Receive extensions**, which record or transcribe what people say.

The event loop opens, closes and replaces the socket. Extensions add and remove listeners from any thread. The reader
sleeps while there is no socket or no listener.

This folder has a TLA+ model of all that, and a script that shows six bugs in the real code. TLA+ is a language for
describing a system as steps. The program TLC then tries every order in which the steps can happen.

With `Fixed = {}` the model describes the library at commit `6a4a72e4`, which has all six bugs.

## Bugs

All were reproduced on the library at `6a4a72e4`. Line numbers are those of that commit.
`Blocking` was found later. It was reproduced on Linux with the reader of commit `42bdac57`, which was held up between its two steps.

| Name | What goes wrong | Where | Trigger | Property broken | Config | Severity |
|---|---|---|---|---|---|---|
| `SelectLimit` | On Linux the reader can't read a socket whose descriptor is 1024 or higher. IP discovery fails, so voice never connects, and a full CPU core is busy meanwhile. | `voice_state.py:159` `_do_run` | a process with over a thousand open files or connections | `NoSpin` | `SelectLimit` | high for big bots, none on Windows |
| `NoLock` | The five methods look at the state and then change it, and another thread can get in between. Then a listener never gets a packet, or the reader spins on a closed socket (a full core), or the thread never ends, or it stays awake for nothing. | `voice_state.py:98-133` | an extension adds or removes a listener on its own thread at the moment another listener leaves, or the bot is moved or disconnected | `ListenersServed`, `NoSpin`, `ReaderEnds`, `SleepsWhenUnused` | `NoLock_Deaf`, `NoLock_Spin`, `NoLock_Stop`, `NoLock_Awake` | medium, only with a receive extension |
| `SkippedListener` | A listener that removes itself while it handles a packet makes the next listener miss that packet. | `voice_state.py:175` `_do_run` | a listener that wants one packet only; also any removal while a packet is handed out | `EveryListenerGetsIt` | `SkippedListener` | medium, only with two or more listeners |
| `StaleAnswer` | After a move, a second answer of the old voice server is taken for the new server's. The bot may then tell the new server a wrong port. | `voice_state.py:167-175`, `gateway.py:1272` | the first question took over a second to answer, so it was asked twice. The second answer waits in the socket until the next discovery. | `OwnAnswer` | `StaleAnswer` | low: it matters only if the router gives each destination its own port |
| `StartupReset` | `run()` resets what the first calls already set. A `stop()` before it is lost: the thread never ends. A `resume()` before it is lost: IP discovery gets no answer. | `voice_state.py:136-139` `run` | the new thread gets its first turn only after the connection has failed, or has its socket | `ReaderEnds`, `DiscoveryFinishes` | `StartupReset_Stop`, `StartupReset_Resume` | low: rare |
| `StopUndone` | After `stop()`, removing the last listener or pausing takes back its wakeup. The thread then waits forever. | `voice_state.py:104-118`, `149-153` | the reader is between two lines while `disconnect()` runs and the extension cleans up | `ReaderEnds` | `StopUndone` | low: a very short moment |
| `Blocking` | The reader waits in a read from a new socket. The first packet ends that, and isn't lost. If the socket is closed before it gets one, for example because the handshake fails, the thread never ends. Not modeled. | `voice_state.py:1170` `_create_socket` (commit 42bdac57) | on Linux, the reader has a packet waiting in the old socket, and the socket is replaced before it reads. The new one still blocks for a moment. | none | none | low: a few bytecodes wide |

A thread that never ends also keeps its voice client and everything it refers to in memory.

How hard they are to hit: `SelectLimit`, `SkippedListener` and `StaleAnswer` need no special timing between threads. The
others do, and the script holds one thread in front of one line, as the operating system could. Without holding
anything, `NoLock` and `StartupReset` still appeared when Python was told to switch threads every microsecond: `NoLock`
in 6 of 6,705 tries, and `StartupReset` in 22 of 600, with three busy threads. Python's normal interval is 5 ms. With
that, `StartupReset` did not appear in any run.

## Fixes

This is what each name in `Fixed` stands for.

| Name | Fix |
|---|---|
| `SelectLimit` | Wait with `poll()`, which has no such limit. Windows has no `poll()`, and its `select()` doesn't have the limit. |
| `NoLock` | One lock around each of the five methods. |
| `SkippedListener` | Go through a copy of the list, and leave out listeners that were removed since it was made. |
| `StaleAnswer` | Drop a packet whose sender is not the server that the socket is connected to now. |
| `StartupReset` | Set the first values in `__init__`, not in `run()`. |
| `StopUndone` | Once stopped, `pause()` and `unregister()` no longer clear `_running`. |
| `Blocking` | Make the socket nonblocking before the reader can see it. |

**Why not compare the SSRC.** The answer to IP discovery repeats a number from the question, the SSRC, and comparing it
would also tell old answers from new ones. But nothing in the library has ever relied on it. If a server sent anything
else there, discovery would never finish, and moves that work would fail. The sender's address is safe to check. A
connected UDP socket only accepts packets from its server, so a packet from anywhere else can only be one that was
waiting since before the move. Only host and port count: an IPv6 address has more fields, and `recvfrom()` doesn't
report the flow label.

**The lock** is held for a few assignments and never while a listener runs. A listener may call any of the methods, and
a blocked listener holds up neither the event loop nor other threads. It is an `RLock`, so an object that removes its
listener when Python deletes it can't deadlock a thread that is inside one of the methods.

**`poll()` against `select()`.** Both give the same result for: no socket, a closed socket, a new socket, a quiet one, a
waiting packet and an "unreachable" error. If the `select` module has no `poll()`, for example because a library patched
it, `select()` is used, with its limit.

## The library with the fixes

The library has the fixes below. The tests use real UDP sockets on 127.0.0.1. Those in `tests/test_voice_receive.py` run
a real `VoiceClient` against a fake voice server.

| Bug | Tests |
|---|---|
| `SelectLimit` | `test_socket_reader.py`: `test_a_socket_that_select_cannot_watch`, `test_a_descriptor_over_1024` (not on Windows), `test_a_platform_without_poll_uses_select`, `test_waiting_gives_what_select_gives`. `test_voice_receive.py`: `test_a_bot_joins_hears_and_leaves` |
| `NoLock` | `test_socket_reader.py`: `test_a_listener_that_joins_while_the_last_one_leaves_is_served`, `test_a_listener_that_joins_during_a_disconnect_does_not_wake_the_reader`, `test_a_listener_that_leaves_during_a_disconnect_does_not_undo_the_stop`, `test_a_reader_whose_last_listener_leaves_while_it_resumes_sleeps`, `test_a_listener_can_call_the_reader_and_holds_up_nobody` |
| `SkippedListener` | `test_socket_reader.py`: `test_a_listener_that_leaves_does_not_hide_the_packet_from_the_next`, `test_a_listener_is_not_called_after_it_was_removed`, `test_a_listener_added_during_a_packet_gets_the_next_one`, `test_a_removed_listener_is_freed`. `test_voice_receive.py`: `test_a_listener_for_one_packet_hides_it_from_nobody` |
| `StaleAnswer` | `test_socket_reader.py`: `test_a_packet_of_the_previous_server_is_dropped`, `test_only_host_and_port_tell_servers_apart`. `test_voice_receive.py`: `test_a_moved_bot_tells_the_new_server_its_own_answer` |
| `StartupReset` | `test_socket_reader.py`: `test_a_stop_before_the_thread_runs_ends_it`, `test_a_resume_before_the_thread_runs_is_kept`. `test_voice_receive.py`: `test_a_failed_join_leaves_no_thread_behind`, `test_a_bot_joins_although_the_thread_is_late` |
| `StopUndone` | `test_socket_reader.py`: `test_nothing_takes_back_a_stop`, `test_everything_works_after_threads_came_and_went` |
| `Blocking` | `test_voice_client.py`: `test_the_reader_only_gets_sockets_that_do_not_block` |

### Behavior that differs from `6a4a72e4`

- An extension's listener that was skipped now gets every packet.
- A listener added while a packet is handed out gets the next packet, not this one. Before, it could get this one.
- A removed listener can be deleted at once. Before, a sleeping reader could keep the last one it called.
- After a move to another voice server, extensions don't get packets of the old server that were still waiting.

The method names and arguments are the same.

## Properties

| Property | In plain words |
|---|---|
| `NoSpin` | The reader never asks again and again for a socket it can't read. |
| `EveryListenerGetsIt` | A packet reaches every listener that stays registered while it is handed out. |
| `OwnAnswer` | IP discovery uses the answer to its own question. |
| `ReaderEnds` | After `disconnect()` the thread ends. |
| `DiscoveryFinishes` | IP discovery gets an answer, or is cancelled. Nobody waits forever. |
| `ListenersServed` | Packets don't wait forever while somebody listens on an open socket. |
| `SleepsWhenUnused` | Without listeners the reader goes to sleep. |

`TypeOK` only checks the model itself. Every other property fails in at least one config below.

## Configs

| Config | What is fixed | Expected result | Different states | Time |
|---|---|---|---|---|
| `SocketReader` | all fixed: two sockets, two voice servers | passes | 740,169 | 25 min 24 s |
| `OneSocket` | all fixed: one socket, three listener calls | passes | 133,610 | 5 min 16 s |
| `Safety` | all fixed: also a second listener and audio. Only `NoSpin`, `EveryListenerGetsIt`, `OwnAnswer` and `TypeOK`. | passes | 14,095,389 | 29 min 44 s |
| `AsWritten` | nothing fixed | `NoSpin` fails | 10,742 | 30 s |
| `StartupReset_Stop` | all but `StartupReset` | `ReaderEnds` fails | 48,838 | 38 s |
| `StartupReset_Resume` | all but `StartupReset` | `DiscoveryFinishes` fails | 48,838 | 40 s |
| `NoLock_Deaf` | all but `NoLock` | `ListenersServed` fails | 81,070 | 1 min 4 s |
| `NoLock_Spin` | all but `NoLock` | `NoSpin` fails | 6,164 | 13 s |
| `NoLock_Stop` | all but `NoLock` | `ReaderEnds` fails | 227,822 | 2 min 50 s |
| `NoLock_Awake` | all but `NoLock` | `SleepsWhenUnused` fails | 227,822 | 2 min 13 s |
| `StopUndone` | all but `StopUndone` | `ReaderEnds` fails | 85,848 | 57 s |
| `SkippedListener` | all but `SkippedListener` | `EveryListenerGetsIt` fails | 7,786 | 8 s |
| `SelectLimit` | all but `SelectLimit` | `NoSpin` fails | 1,181 | 10 s |
| `StaleAnswer` | all but `StaleAnswer` | `OwnAnswer` fails | 7,104 | 12 s |

All gave the expected result, on a busy shared PC with 4 workers. Where a `NoSpin`, `EveryListenerGetsIt` or `OwnAnswer`
failure ends the search early, the number of states varies a little between runs.

`Safety` takes every step except the three of `run()` that the `StartupReset` fix removes. `StartupReset_Stop` takes
those.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -lncheck final -config SocketReader.cfg SocketReader.tla

Add `-coverage 1` to count how often each step was taken.

`repro/repro.py` needs the library's `voice` extra. It runs the library of this checkout, or the one in `DISCORD_SRC`, and
prints `REPRODUCED` for each bug that is there:

    python repro/repro.py                    # all cases, about 30 s
    python repro/repro.py stale_answer       # one case

`high_descriptor`, the case for `SelectLimit`, needs Linux.

## What the model covers

Three threads: the event loop, an extension and the reader. Another thread can run between any two accesses to the
shared state. The event loop can close the socket, open a new one, replace one that is still open (a move that starts with
`move_to()`), start and cancel discoveries, and disconnect twice, at any moment outside its own steps. Listeners can
remove themselves or add others from inside a call. Answers can be lost, late or doubled. The kernel drops packets of a
server that the socket is no longer connected to, but keeps those that came before. A select that is running while its
socket is closed or replaced may report an error, a timeout or a packet.

**Bounds.** Each bug needs at most one socket, two voice servers, one soft disconnect and two listener calls. The passing
configs cover at least that, together with a second socket, a third listener call, a second listener and audio, though not
all in one config. Larger numbers were not tried.

## Assumptions TLC doesn't check
- A thread that can run eventually does, and listeners return.
- If the bot keeps asking, an answer gets through at some point. (In the library, the timeout of `connect()` ends the
  wait otherwise.)
- Nothing forces a connection, a listener or a packet to appear.

## Looked like bugs, but aren't
- A listener that another thread removes can be called once more, if the reader was just about to call it. A lock held
  during calls would prevent that, and could deadlock.
- On Linux the reader may notice a new socket up to 0.25 s late. The code says so. The packets wait.
- An "unreachable" error makes one `recv` fail and is then gone.
- One failed select after a socket is closed. The next look at `_running` stops it.

## Known limits
- The model has no property for "a removed listener is not called anymore". The library's tests cover that.
- Packets that arrive while nobody listens stay in the socket. A listener that is added later first gets those, however
  old they are. RTP timestamps tell them apart.
- The `StaleAnswer` fix compares addresses. A second answer from the *same* address is still used after a move within one
  server. It is right unless the router changed the port in between.
- If `channel.connect()` is cancelled from outside, for example by `asyncio.wait_for`, the voice client stays registered
  and its reader thread lives until `disconnect()` is called on it. That call does end it. This belongs to the connection
  lifecycle.
- A listener that raises something other than an `Exception`, such as `SystemExit`, ends the reader thread.
- `poll()` was not tried on macOS.

## Left out
- A descriptor number that the system reuses between Python looking it up and the system call. Python itself allows this.
- Connecting again with a voice client after `disconnect()`. The library makes a new one.
- What the rest of the voice connection does with an error or a timeout.
