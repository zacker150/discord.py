# The voice socket reader

Discord sends voice packets over UDP. In discord.py one thread reads them: `SocketReader` in `discord/voice_state.py`.
It hands every packet to a list of listeners. There are two kinds:

- **IP discovery** (`discover_ip` in `discord/gateway.py`). Each connection starts with it. The bot asks the voice
  server "which address do you see me at?" and waits for the answer.
- **Receive extensions**, which record or transcribe what people say.

The event loop opens, closes and replaces the socket. Extensions add and remove listeners from any thread. The reader
sleeps while there is no socket or no listener.

This folder has a TLA+ model of all that, scripts that show six bugs in the real code, and a patch that fixes them.
**The library itself is not changed.** TLA+ is a language for describing a system as steps. The program TLC then tries
every order in which the steps can happen.

## Bugs

All were reproduced on the unmodified library. All fixes are in `proposed.patch`. Line numbers are those of 6a4a72e4.

| Name | What goes wrong | Where | Trigger | Property broken | Config | Severity |
|---|---|---|---|---|---|---|
| `SelectLimit` | On Linux the reader can't read a socket whose descriptor is 1024 or higher. IP discovery fails, so voice never connects, and a full CPU core is busy meanwhile. | `voice_state.py:159` `_do_run` | a process with over a thousand open files or connections | `NoSpin` | `SelectLimit` | high for big bots, none on Windows |
| `NoLock` | The five methods look at the state and then change it, and another thread can get in between. Then a listener never gets a packet, or the reader spins on a closed socket (a full core), or the thread never ends, or it stays awake for nothing. | `voice_state.py:98-133` | an extension adds or removes a listener on its own thread at the moment another listener leaves, or the bot is moved or disconnected | `ListenersServed`, `NoSpin`, `ReaderEnds`, `SleepsWhenUnused` | `NoLock_Deaf`, `NoLock_Spin`, `NoLock_Stop`, `NoLock_Awake` | medium, only with a receive extension |
| `SkippedListener` | A listener that removes itself while it handles a packet makes the next listener miss that packet. | `voice_state.py:175` `_do_run` | a listener that wants one packet only; also any removal while a packet is handed out | `EveryListenerGetsIt` | `SkippedListener` | medium, only with two or more listeners |
| `StaleAnswer` | After a move, a second answer of the old voice server is taken for the new server's. The bot may then tell the new server a wrong port. | `voice_state.py:167-175`, `gateway.py:1272` | the first question took over a second to answer, so it was asked twice. The second answer waits in the socket until the next discovery. | `OwnAnswer` | `StaleAnswer` | low: it matters only if the router gives each destination its own port |
| `StartupReset` | `run()` resets what the first calls already set. A `stop()` before it is lost: the thread never ends. A `resume()` before it is lost: IP discovery gets no answer. | `voice_state.py:136-139` `run` | the new thread is held up until the connection has failed, or has its socket | `ReaderEnds`, `DiscoveryFinishes` | `StartupReset_Stop`, `StartupReset_Resume` | low: needs a long hold-up |
| `StopUndone` | After `stop()`, removing the last listener or pausing takes back its wakeup. The thread then waits forever. | `voice_state.py:104-118`, `149-153` | the reader is between two lines while `disconnect()` runs and the extension cleans up | `ReaderEnds` | `StopUndone` | low: a very short moment |

A thread that never ends also keeps its voice client and everything it refers to in memory.

How hard they are to hit: `SelectLimit`, `SkippedListener` and `StaleAnswer` need no special timing between threads. The
others do, and their scripts hold one thread in front of one line, as the operating system could. Without holding
anything, `NoLock` still appeared when Python was told to switch threads every microsecond: 6 of 6,705 tries. Its
normal interval is 5 ms. `StartupReset` did not appear in 300 tries on Windows, 300 on Linux, and 161 with three busy
threads.

## Fixes

| Name | Smallest fix |
|---|---|
| `SelectLimit` | Wait with `poll()`, which has no such limit. Windows has no `poll()`, and its `select()` doesn't have the limit. |
| `NoLock` | One lock around each of the five methods. |
| `SkippedListener` | Go through a copy of the list. |
| `StaleAnswer` | Drop a packet whose sender is not the server that the socket is connected to now. |
| `StartupReset` | Set the first values in `__init__`, not in `run()`. |
| `StopUndone` | Once stopped, `pause()` and `unregister()` no longer clear `_running`. |

**Why not compare the SSRC.** The answer to IP discovery repeats a number from the question, the SSRC, and comparing it
would also tell old answers from new ones. But nothing in the library has ever relied on it. If a server sent anything
else there, discovery would never finish, and moves that work today would fail. The patch doesn't look at it: an answer
with another SSRC is used, as today. The sender's address is safe to check. A connected UDP socket only accepts packets
from its server, so a packet from anywhere else can only be one that was waiting since before the move.

**The lock.** It is held for a few assignments and never while a listener runs. A listener may call any of the
methods, and a blocked listener holds up neither the event loop nor other threads. It is an `RLock`, so an object that
removes its listener when Python deletes it can't deadlock a thread that is inside one of the methods.

**`poll()` against `select()`.** Both gave the same result at the same speed for: no socket, a closed socket, a new
socket, a quiet one, a waiting packet, an "unreachable" error, that error after it was read, and a socket closed while
waiting. Checked on Windows (where both are `select()`) and Linux. Not checked on macOS.

### What users would notice
- After a move to another voice server, extensions no longer get packets of the old server that were still waiting.
- An extension's listener that was skipped now gets every packet.
- A removed listener can be deleted at once. Today a sleeping reader can keep the last one it called.
- A listener added while a packet is being handed out gets the next packet, not this one. Today it may get this one.
- Nothing else changes. The method names and arguments stay.

### Together with the DAVE patch
`specs/dave-session/proposed.patch` (cd6cbba0, branch `tla/dave-session`) changes other lines. It touches
`gateway.py`, which this patch doesn't, and `voice_state.py` only from `VoiceConnectionState.__init__` on, below
everything this patch changes. Both apply cleanly in either order, with the same result. With both:

- none of the scripts of either folder finds its bug (`davey_versions.py` and `plaintext_rate.py`, which only measure,
  were not run), and all checks of `check_fix.py` pass;
- the same 18 tests fail as with the DAVE patch alone. Its README explains them;
- `ruff format --check` wants one line of the DAVE patch wrapped (`can_encrypt`). It does so without this patch too.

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
| `SocketReader` | all fixed: two sockets, two voice servers | passes | 549,619 | 7 min 7 s |
| `OneSocket` | all fixed: one socket, three listener calls | passes | 112,366 | 1 min 23 s |
| `Safety` | all fixed: also a second listener and audio. The first four properties only. | passes | 9,621,439 | 8 min 55 s |
| `AsWritten` | nothing fixed | `NoSpin` fails | 10,448 | 8 s |
| `StartupReset_Stop` | all but `StartupReset` | `ReaderEnds` fails | 43,238 | 12 s |
| `StartupReset_Resume` | all but `StartupReset` | `DiscoveryFinishes` fails | 43,238 | 13 s |
| `NoLock_Deaf` | all but `NoLock` | `ListenersServed` fails | 68,329 | 19 s |
| `NoLock_Spin` | all but `NoLock` | `NoSpin` fails | 5,366 | 2 s |
| `NoLock_Stop` | all but `NoLock` | `ReaderEnds` fails | 196,626 | 49 s |
| `NoLock_Awake` | all but `NoLock` | `SleepsWhenUnused` fails | 196,626 | 45 s |
| `StopUndone` | all but `StopUndone` | `ReaderEnds` fails | 72,287 | 19 s |
| `SkippedListener` | all but `SkippedListener` | `EveryListenerGetsIt` fails | 7,512 | 3 s |
| `SelectLimit` | all but `SelectLimit` | `NoSpin` fails | 1,098 | 2 s |
| `StaleAnswer` | all but `StaleAnswer` | `OwnAnswer` fails | 5,062 | 2 s |

All gave the expected result, on a shared PC with 2 workers. Where a `NoSpin`, `EveryListenerGetsIt` or `OwnAnswer`
failure ends the search early, the number of states varies a little between runs.

`Safety` takes every step except the three of `run()` that the `StartupReset` fix removes. `StartupReset_Stop` takes
those.

## Commands

From this folder, with `tla2tools.jar`:

    java -cp tla2tools.jar tlc2.TLC -lncheck final -config SocketReader.cfg SocketReader.tla

Add `-coverage 1` to count how often each step was taken.

The scripts need the library's `voice` extra. They print `REPRODUCED` if the bug is there:

    python repro/repro.py                    # all cases, about 30 s
    python repro/repro.py stale_answer       # one case

`high_descriptor` needs Linux. To try the fix, apply `proposed.patch` to a copy of the repository:

    DISCORD_SRC=<copy> python repro/repro.py
    DISCORD_SRC=<copy> python repro/check_fix.py

With the patch alone, all 416 tests pass, no script finds a bug, and pyright 1.1.394 and ruff 0.12 report nothing new.
`check_fix.py` tries to break the patch: listeners that call the reader, raise or block; memory; `poll()` against
`select()`; moves; and 15 s of threads adding and removing listeners while the socket is replaced.

## What the model covers

Three threads: the event loop, an extension and the reader. Another thread can run between any two accesses to the
shared state. The event loop can close or replace the socket, start and cancel discoveries, and disconnect twice, at any
moment outside its own steps. Listeners can remove themselves or add others from inside a call. Answers can be lost, late
or doubled. A select that is running while its socket is closed may report an error, a timeout or a packet.

`Fixed` names the bugs that are treated as fixed. `{}` is the code as it is.

**Bounds.** Each bug needs at most one socket, two voice servers, one soft disconnect and two listener calls. The passing
configs cover at least that, together with a second socket, a third listener call, a second listener and audio, though not
all in one config. Larger numbers were not tried.

## Assumptions TLC doesn't check
- A thread that can run eventually does, and listeners return.
- If the bot keeps asking, an answer gets through at some point. (In the library, the timeout of `connect()` ends the
  wait otherwise.)
- Nothing forces a connection, a listener or a packet to appear.

## Looked like bugs, but aren't
- A removed listener can be called once more, if the reader was just about to call it. A lock held during calls would
  prevent that, and could deadlock.
- On Linux the reader may notice a new socket up to 0.25 s late. The code says so. The packets wait.
- An "unreachable" error makes one `recv` fail and is then gone.
- One failed select after a socket is closed. The next look at `_running` stops it.

## Known limits
- Packets that arrive while nobody listens stay in the socket. A listener that is added later first gets those, however
  old they are, as today. RTP timestamps tell them apart.
- `StaleAnswer` compares addresses. A second answer from the *same* address is still used after a move within one server.
  It is right unless the router changed the port in between.
- If `channel.connect()` is cancelled from outside, for example by `asyncio.wait_for`, the voice client stays registered
  and its reader thread lives until `disconnect()` is called on it. That call does end it. This belongs to the connection
  lifecycle.
- A listener that raises something other than an `Exception`, such as `SystemExit`, ends the reader thread, as today.

## Left out
- A descriptor number that the system reuses between Python looking it up and the system call. Python itself allows this.
- Connecting again with a voice client after `disconnect()`. The library makes a new one.
- What the rest of the voice connection does with an error or a timeout.
