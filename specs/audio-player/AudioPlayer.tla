----------------------------- MODULE AudioPlayer -----------------------------
(* AudioPlayer (discord/player.py) and the VoiceClient methods that drive it  *)
(* (discord/voice_client.py). FFmpegAudio is modeled in FFmpegSource.tla.     *)
(*                                                                            *)
(* Each player has its own OS thread. The event loop, a second application    *)
(* thread and every player's `after` callback may call the VoiceClient.       *)
(* Threads switch between any two actions. An action does at most one read    *)
(* or one write of something another thread can change, unless its comment     *)
(* says why more is safe.                                                     *)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANTS
    Fixed,    \* names of the bugs that are fixed
    Players,  \* 1..n: at most n calls of play() get as far as making a player
    Sources,  \* 1..m: audio sources
    Opus,     \* the sources that are already Opus encoded; the others are PCM
    Methods,  \* the VoiceClient methods that are called: a subset of "play", "stop", "pause", "resume", "swap"
    Calls,    \* how many calls Loop and Worker make in total; `after` may make one more each time it runs
    Drops,    \* how often the voice connection is lost
    Loop,     \* the event loop thread
    Worker    \* another application thread

VARIABLES
    pl,       \* pl[p]: the player, see Unused
    cl,       \* cl[c]: the VoiceClient call that thread c is in
    slot,     \* VoiceClient._player, 0 for None
    lock,     \* the thread that holds the lock over several actions, 0 when free. As written it is
              \* AudioPlayer._lock, which only set_source takes. Fixed, one lock guards _player and the players' flags.
    conn,     \* "up", "down" (reconnecting), "opening" (client.ws is the new websocket, whose handshake hasn't ended),
              \* or "closed" (for good)
    speaking, \* the last speaking state the current voice connection was told
    encoder,  \* VoiceClient.encoder exists
    srcs,     \* srcs[s]: "unused", "owned", "cleaned", "released" (swapped out: the caller's again)
    calls, drops, \* budgets left
    bad       \* names of things that went wrong; each is one safety property

vars == <<pl, cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

Callers == {Loop, Worker} \cup Players  \* a player's thread calls from `after`

Unused == [ pc    |-> "unused",
            end   |-> FALSE,  \* _end
            res   |-> TRUE,   \* _resumed
            src   |-> 0,      \* source
            rd    |-> 0,      \* the source the current frame was read from
            lost  |-> FALSE,  \* `loops += 1` overwrote a reset of loops
            fresh |-> FALSE,  \* client.ws is the websocket that it last announced speaking on, `ws` in _do_run
            got   |-> "same", \* what it read from client.ws: "same" as `ws`, a "new" one, or one that is "old" by now
            seen  |-> FALSE,  \* ghost: it looked at the current connection
            want  |-> FALSE ] \* ghost: the user paused it

Idle == [pc |-> "idle", obj |-> 0]

NotRunning == {"unused", "new", "dead"}
Sending == {"sending", "psilence", "tailsilence"}  \* inside send_audio_packet

Fix(b) == b \in Fixed

\* play() has just started the first song.
Init ==
    /\ pl = [p \in Players |-> IF p = 1 THEN [Unused EXCEPT !.pc = "start", !.src = 1] ELSE Unused]
    /\ cl = [c \in Callers |-> Idle]
    /\ slot = 1
    /\ lock = 0
    /\ conn = "up"
    /\ speaking = FALSE
    /\ encoder = (1 \notin Opus)
    /\ srcs = [s \in Sources |-> IF s = 1 THEN "owned" ELSE "unused"]
    /\ calls = Calls
    /\ drops = Drops
    /\ bad = {}

------------------------------------------------------------------------------
(* Helpers *)

\* AudioPlayer._speak: posted to the loop in order, for the websocket of this moment.
Say(v) == speaking' = IF conn = "up" THEN v ELSE speaking

\* _resumed.set() wakes a thread that is inside _resumed.wait(), whatever happens to the flag next.
SetResumed(r) == [r EXCEPT !.res = TRUE, !.pc = IF @ = "pwait" THEN "top" ELSE @]

\* resume() and set_source() write loops = 0 and _start = now. If the player is between the load and the
\* store of `loops += 1`, it then puts the old count back. The two writes are one action: between them the
\* player could only compute a delay of 0.
ResetPace(r) == IF Fix("PaceRace") THEN r ELSE [r EXCEPT !.lost = @ \/ r.pc = "loaded"]

\* _connected.set(), also when clear() follows at once: wakes the threads inside wait().
Wake(f) == [p \in Players |-> IF f[p].pc = "connwait" /\ ~Fix("ReconnectWait")
                              THEN [f[p] EXCEPT !.pc = "woken"] ELSE f[p]]

\* Any of the unused sources, but of one kind always the first.
NewSource == { s \in Sources : /\ srcs[s] = "unused"
                               /\ \A t \in Sources : (srcs[t] = "unused" /\ t < s) => (t \in Opus) # (s \in Opus) }

Load == [stop |-> "stop_load", pause |-> "pause_load", resume |-> "resume_load", swap |-> "swap_load"]
Enter == [stop |-> "stop_end", pause |-> "pause_clear", resume |-> "resume_pace", swap |-> "swap_lock"]

Goto(c, pc) == cl' = [cl EXCEPT ![c].pc = pc]
Hold(c, pc, p) == cl' = [cl EXCEPT ![c].pc = pc, ![c].obj = p]
Unlock(c) == lock' = IF lock = c THEN 0 ELSE lock
Return(c) == cl' = [cl EXCEPT ![c] = Idle] /\ Unlock(c)

------------------------------------------------------------------------------
(* VoiceClient methods, called by thread c *)

\* Loop and Worker call what they like. An `after` callback may make one call.
Call(c) ==
    /\ cl[c].pc = "idle"
    /\ \/ /\ c \in Players
          /\ pl[c].pc = "after"
          /\ pl' = [pl EXCEPT ![c].pc = "acted"]
          /\ UNCHANGED calls
       \/ /\ c \notin Players
          /\ calls > 0
          /\ calls' = calls - 1
          /\ UNCHANGED pl
    /\ \E m \in Methods : Goto(c, m)
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, drops, bad>>

\* play: `if not self.is_connected(): raise`
\* Fix UnlockedSlot: play holds the lock from here to its end.
PlayConnected(c) ==
    /\ cl[c].pc = "play"
    /\ Fix("UnlockedSlot") => lock = 0
    /\ IF conn = "up" THEN Goto(c, "play_slot") /\ lock' = (IF Fix("UnlockedSlot") THEN c ELSE lock)
                      ELSE cl' = [cl EXCEPT ![c] = Idle] /\ UNCHANGED lock
    /\ UNCHANGED <<pl, slot, conn, speaking, encoder, srcs, calls, drops, bad>>

\* is_playing: `self._player is not None and ...`
PlaySlot(c) ==
    /\ cl[c].pc = "play_slot"
    /\ Goto(c, IF slot = 0 THEN "play_make" ELSE "play_check")
    /\ UNCHANGED <<pl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* is_playing: `... self._player.is_playing()`, which loads _player again. It reads _resumed, then _end. _end is
\* never cleared, so the answer is one that both flags together gave at one of the two moments.
\* Fix PlayWhilePaused: a paused player counts as playing here.
PlayCheck(c) ==
    /\ cl[c].pc = "play_check"
    /\ IF slot = 0
       THEN Return(c) /\ bad' = bad \cup {"crash"}
       ELSE /\ UNCHANGED bad
            /\ IF ~pl[slot].end /\ (pl[slot].res \/ Fix("PlayWhilePaused"))
               THEN Return(c)  \* ClientException: Already playing audio
               ELSE Goto(c, "play_make") /\ UNCHANGED lock
    /\ UNCHANGED <<pl, slot, conn, speaking, encoder, srcs, calls, drops>>

\* play: make the encoder if the source is PCM, and the AudioPlayer. Nobody else knows the player yet.
PlayMake(c) ==
    /\ cl[c].pc = "play_make"
    /\ IF \E p \in Players : pl[p].pc = "unused"
       THEN LET p == CHOOSE q \in Players : pl[q].pc = "unused" /\ \A r \in Players : r < q => pl[r].pc # "unused"
            IN \E s \in NewSource :
                /\ pl' = [pl EXCEPT ![p].pc = "new", ![p].src = s]
                /\ srcs' = [srcs EXCEPT ![s] = "owned"]
                /\ encoder' = (encoder \/ s \notin Opus)
                /\ Hold(c, IF Fix("UnlockedSlot") THEN "play_start" ELSE "play_set", p)
                /\ UNCHANGED lock
       ELSE Return(c) /\ UNCHANGED <<pl, srcs, encoder>>  \* the model's bound
    /\ UNCHANGED <<slot, conn, speaking, calls, drops, bad>>

\* play: `self._player = AudioPlayer(...)`, and then `self._player.start()`, which loads _player again. A thread can
\* only be started once. Fix UnlockedSlot: start the player first, so that _player never is one that failed to start.
PlaySet(c) ==
    /\ cl[c].pc = "play_set"
    /\ slot' = cl[c].obj
    /\ IF Fix("UnlockedSlot") THEN Return(c) ELSE Goto(c, "play_start") /\ UNCHANGED lock
    /\ UNCHANGED <<pl, conn, speaking, encoder, srcs, calls, drops, bad>>

PlayStart(c) ==
    /\ cl[c].pc = "play_start"
    /\ LET p == IF Fix("UnlockedSlot") THEN cl[c].obj ELSE slot
       IN IF p # 0 /\ pl[p].pc = "new"
          THEN pl' = [pl EXCEPT ![p].pc = "start"] /\ UNCHANGED bad
          ELSE bad' = bad \cup {"crash"} /\ UNCHANGED pl
    /\ IF Fix("UnlockedSlot") THEN Goto(c, "play_set") /\ UNCHANGED lock ELSE Return(c)
    /\ UNCHANGED <<slot, conn, speaking, encoder, srcs, calls, drops>>

\* stop, pause, resume: `if self._player:`. source.setter: `if self._player is None: raise ValueError`.
\* Fix UnlockedSlot: load _player once. stop does it under the lock, so that it sees the player of a play() that
\* found the connection up just before it was closed.
HasPlayer(c) ==
    /\ cl[c].pc \in {"stop", "pause", "resume", "swap"}
    /\ (Fix("UnlockedSlot") /\ cl[c].pc = "stop") => lock = 0
    /\ IF slot # 0
       THEN IF Fix("UnlockedSlot")
            THEN Hold(c, Enter[cl[c].pc], slot)
            ELSE Goto(c, Load[cl[c].pc])
       ELSE IF c = Loop /\ conn = "closed" /\ cl[c].pc = "stop"
            THEN Goto(c, "pulse")
            ELSE cl' = [cl EXCEPT ![c] = Idle]
    /\ UNCHANGED <<pl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `self._player.<method>()` loads _player again.
LoadPlayer(c) ==
    /\ \E m \in DOMAIN Load :
        /\ cl[c].pc = Load[m]
        /\ IF slot = 0
           THEN cl' = [cl EXCEPT ![c] = Idle] /\ bad' = bad \cup {"crash"}
           ELSE Hold(c, Enter[m], slot) /\ UNCHANGED bad
    /\ UNCHANGED <<pl, slot, lock, conn, speaking, encoder, srcs, calls, drops>>

(* AudioPlayer.stop, pause and resume, as written: one action per flag.       *)
(* Fix UnlockedPlayer: under the lock, and nothing at all once _end is set.   *)
(*   stop:   `if not end: speak(none); _end.set(); _resumed.set()`            *)
(*   pause:  `if not end: _resumed.clear(); speak(none)`                      *)
(*   resume: `if not end: _resumed.set(); speak(voice)`                       *)
(* These are single actions. Without the lock, others only read the flags.    *)
(* stop posts its speaking state before _end lets anybody play the next song. *)

StopEnd(c) ==
    /\ cl[c].pc = "stop_end"
    /\ LET p == cl[c].obj IN
        IF Fix("UnlockedPlayer")
        THEN /\ lock = 0
             /\ IF pl[p].end THEN UNCHANGED <<pl, speaking>>
                ELSE pl' = [pl EXCEPT ![p] = SetResumed([@ EXCEPT !.end = TRUE])] /\ Say(FALSE)
             /\ Goto(c, "stop_none")
        ELSE /\ pl' = [pl EXCEPT ![p].end = TRUE]
             /\ Goto(c, "stop_res")
             /\ UNCHANGED speaking
    /\ UNCHANGED <<slot, lock, conn, encoder, srcs, calls, drops, bad>>

StopRes(c) ==
    /\ cl[c].pc = "stop_res"
    /\ pl' = [pl EXCEPT ![cl[c].obj] = SetResumed(@)]
    /\ Goto(c, "stop_speak")
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

StopSpeak(c) ==
    /\ cl[c].pc = "stop_speak"
    /\ Say(FALSE)
    /\ Goto(c, "stop_none")
    /\ UNCHANGED <<pl, slot, lock, conn, encoder, srcs, calls, drops, bad>>

\* stop: `self._player = None`
\* Fix UnlockedSlot: under the lock, and only if it still is the player that was stopped.
StopNone(c) ==
    /\ cl[c].pc = "stop_none"
    /\ IF Fix("UnlockedSlot") THEN lock = 0 /\ slot' = (IF slot = cl[c].obj THEN 0 ELSE slot) ELSE slot' = 0
    /\ IF c = Loop /\ conn = "closed" THEN Hold(c, "pulse", 0) ELSE cl' = [cl EXCEPT ![c] = Idle]
    /\ UNCHANGED <<pl, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

PauseClear(c) ==
    /\ cl[c].pc = "pause_clear"
    /\ LET p == cl[c].obj IN
        IF Fix("UnlockedPlayer")
        THEN /\ lock = 0
             /\ IF pl[p].end THEN UNCHANGED <<pl, speaking>>
                ELSE pl' = [pl EXCEPT ![p].res = FALSE, ![p].want = TRUE] /\ Say(FALSE)
             /\ Return(c)
        ELSE /\ pl' = [pl EXCEPT ![p].res = FALSE, ![p].want = TRUE]
             /\ Goto(c, "pause_speak")
             /\ UNCHANGED <<speaking, lock>>
    /\ UNCHANGED <<slot, conn, encoder, srcs, calls, drops, bad>>

PauseSpeak(c) ==
    /\ cl[c].pc = "pause_speak"
    /\ Say(FALSE)
    /\ Return(c)
    /\ UNCHANGED <<pl, slot, conn, encoder, srcs, calls, drops, bad>>

ResumePace(c) ==
    /\ cl[c].pc = "resume_pace"
    /\ pl' = [pl EXCEPT ![cl[c].obj] = ResetPace(@)]
    /\ Goto(c, "resume_set")
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

ResumeSet(c) ==
    /\ cl[c].pc = "resume_set"
    /\ LET p == cl[c].obj IN
        IF Fix("UnlockedPlayer")
        THEN /\ lock = 0
             /\ IF pl[p].end THEN UNCHANGED <<pl, speaking>>
                ELSE pl' = [pl EXCEPT ![p] = SetResumed([@ EXCEPT !.want = FALSE])] /\ Say(TRUE)
             /\ Return(c)
        ELSE /\ pl' = [pl EXCEPT ![p] = SetResumed([@ EXCEPT !.want = FALSE])]
             /\ Goto(c, "resume_speak")
             /\ UNCHANGED <<speaking, lock>>
    /\ UNCHANGED <<slot, conn, encoder, srcs, calls, drops, bad>>

ResumeSpeak(c) ==
    /\ cl[c].pc = "resume_speak"
    /\ Say(TRUE)
    /\ Return(c)
    /\ UNCHANGED <<pl, slot, conn, encoder, srcs, calls, drops, bad>>

\* AudioPlayer.set_source: `with self._lock:`
\* Fix SwapUnpauses: only `self.source = source`; the pause around it protected nothing.
SwapLock(c) ==
    /\ cl[c].pc = "swap_lock"
    /\ lock = 0
    /\ lock' = c
    /\ Goto(c, IF Fix("SwapUnpauses") THEN "swap_source" ELSE "swap_clear")
    /\ UNCHANGED <<pl, slot, conn, speaking, encoder, srcs, calls, drops, bad>>

\* set_source: `self.pause(update_speaking=False)`
SwapClear(c) ==
    /\ cl[c].pc = "swap_clear"
    /\ pl' = [pl EXCEPT ![cl[c].obj].res = FALSE]
    /\ Goto(c, "swap_source")
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* set_source: `self.source = source`. The old source is the caller's again (it is often wrapped in the new one).
\* Fix LostSwap: raise ValueError if the player has ended.
\* Fix NoEncoder: make the encoder first, as play() does.
SwapSource(c) ==
    /\ cl[c].pc = "swap_source"
    /\ IF Fix("SwapUnpauses") THEN Return(c) ELSE Goto(c, "swap_pace") /\ UNCHANGED lock
    /\ LET p == cl[c].obj IN
        IF (Fix("LostSwap") /\ pl[p].end) \/ NewSource = {}
        THEN UNCHANGED <<pl, srcs, encoder, bad>>
        ELSE \E s \in NewSource :
             /\ pl' = [pl EXCEPT ![p].src = s]
             /\ srcs' = [srcs EXCEPT ![s] = "owned", ![pl[p].src] = IF @ = "owned" THEN "released" ELSE @]
             /\ encoder' = (encoder \/ (Fix("NoEncoder") /\ s \notin Opus))
             /\ bad' = IF pl[p].end THEN bad \cup {"lost swap"} ELSE bad
    /\ UNCHANGED <<slot, conn, speaking, calls, drops>>

\* set_source: `self.resume(update_speaking=False)`
SwapPace(c) ==
    /\ cl[c].pc = "swap_pace"
    /\ pl' = [pl EXCEPT ![cl[c].obj] = ResetPace(@)]
    /\ Goto(c, "swap_set")
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

SwapSet(c) ==
    /\ cl[c].pc = "swap_set"
    /\ pl' = [pl EXCEPT ![cl[c].obj] = SetResumed(@)]
    /\ Return(c)
    /\ UNCHANGED <<slot, conn, speaking, encoder, srcs, calls, drops, bad>>

------------------------------------------------------------------------------
(* The voice connection, as the player sees it. It runs on the event loop, so *)
(* it cannot do anything while that thread is inside a VoiceClient call.      *)

LoopIsFree == cl[Loop].pc = "idle"

\* VoiceConnectionState.state leaves `connected`
Drop ==
    /\ LoopIsFree /\ conn = "up" /\ drops > 0
    /\ conn' = "down"
    /\ drops' = drops - 1
    /\ UNCHANGED <<pl, cl, slot, lock, speaking, encoder, srcs, calls, bad>>

\* VoiceConnectionState.disconnect(cleanup=False), before every further attempt to reconnect:
\* `self._connected.set(); self._connected.clear()`. The handshake may have failed.
RetryPulse ==
    /\ LoopIsFree /\ conn \in {"down", "opening"}
    /\ conn' = "down"
    /\ pl' = Wake(pl)
    /\ UNCHANGED <<cl, slot, lock, speaking, encoder, srcs, calls, drops, bad>>

\* `self.ws = await self._connect_websocket(...)`
NewSocket ==
    /\ LoopIsFree /\ conn = "down"
    /\ conn' = "opening"
    /\ pl' = [p \in Players |-> [pl[p] EXCEPT !.fresh = FALSE, !.got = IF @ = "new" THEN "old" ELSE @]]
    /\ UNCHANGED <<cl, slot, lock, speaking, encoder, srcs, calls, drops, bad>>

\* The handshake on it ends. load_secret_key has sent "not speaking", after all that the player said before.
Reconnect ==
    /\ LoopIsFree /\ conn = "opening"
    /\ conn' = "up"
    /\ speaking' = FALSE
    /\ pl' = [p \in Players |-> [Wake(pl)[p] EXCEPT !.seen = FALSE]]
    /\ UNCHANGED <<cl, slot, lock, encoder, srcs, calls, drops, bad>>

\* VoiceConnectionState.disconnect(): closed for good. It calls VoiceClient.stop(), then wakes the waiters.
Close ==
    /\ LoopIsFree /\ conn # "closed"
    /\ conn' = "closed"
    /\ Goto(Loop, "close")
    /\ UNCHANGED <<pl, slot, lock, speaking, encoder, srcs, calls, drops, bad>>

CloseStop ==
    /\ cl[Loop].pc = "close"
    /\ Goto(Loop, "stop")
    /\ UNCHANGED <<pl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

ClosePulse ==
    /\ cl[Loop].pc = "pulse"
    /\ pl' = Wake(pl)
    /\ cl' = [cl EXCEPT ![Loop] = Idle]
    /\ UNCHANGED <<slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

------------------------------------------------------------------------------
(* AudioPlayer.run, on the player's own thread p *)

Step(p, pc) == pl' = [pl EXCEPT ![p].pc = pc]

\* Fix UnlockedPlayer: the thread announces speaking only under the lock, and only if it is neither stopped nor paused.
Announce(p, pc) ==
    /\ pl' = [pl EXCEPT ![p].pc = pc, ![p].fresh = (pl[p].got = "new"), ![p].got = "same",
                        ![p].seen = (@ \/ ~Fix("MissedReconnect")) /\ conn = "up"]
    /\ IF Fix("UnlockedPlayer")
       THEN /\ lock = 0
            /\ IF pl[p].end \/ ~pl[p].res THEN UNCHANGED speaking ELSE Say(TRUE)
       ELSE Say(TRUE)

\* _do_run: `self._speak(SpeakingState.voice)`
\* Fix MissedReconnect: not here, but before the first frame on each websocket (see CheckConnected).
Start(p) ==
    /\ pl[p].pc = "start"
    /\ IF Fix("MissedReconnect") THEN Step(p, "top") /\ UNCHANGED speaking ELSE Announce(p, "top")
    /\ UNCHANGED <<cl, slot, lock, conn, encoder, srcs, calls, drops, bad>>

\* `while not self._end.is_set():`
Top(p) ==
    /\ pl[p].pc = "top"
    /\ Step(p, IF pl[p].end THEN "tail" ELSE "paused?")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `if not self._resumed.is_set():`
CheckPaused(p) ==
    /\ pl[p].pc = "paused?"
    /\ Step(p, IF pl[p].res THEN "read" ELSE "pause")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Entering send_audio_packet.
\* Fix OverlappingSends: a lock of the VoiceClient is held around the check and the send. A song's frame needs a player
\* that is not stopped. Closing silence needs that no other player has taken over.
SendLockFree == Fix("OverlappingSends") => \A q \in Players : pl[q].pc \notin Sending
MaySendSilence(p) == Fix("OverlappingSends") => slot \in {0, p}

\* `self.send_silence()` before waiting
PauseSilence(p) ==
    /\ pl[p].pc = "pause"
    /\ SendLockFree
    /\ Step(p, IF MaySendSilence(p) THEN "psilence" ELSE "pwaiting")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

PauseSilenceSent(p) ==
    /\ pl[p].pc = "psilence"
    /\ Step(p, "pwaiting")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Entering `self._resumed.wait()`. SetResumed ends the wait.
PauseWait(p) ==
    /\ pl[p].pc = "pwaiting"
    /\ Step(p, IF pl[p].res THEN "top" ELSE "pwait")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `data = self.source.read()`: load the source, and go into read(). It may stall, like ffmpeg on a dead network stream.
\* Fix StuckRead: under the lock, look at _end and note the source for stop().
\* "LockedRead" is not a fix but a mistake to avoid: keeping the lock while read() runs. See LockedRead.cfg.
Read(p) ==
    /\ pl[p].pc = "read"
    /\ Fix("StuckRead") => lock = 0
    /\ IF Fix("StuckRead") /\ pl[p].end
       THEN Step(p, "tail") /\ UNCHANGED bad
       ELSE /\ \E pc \in {"reading", "stalled"} : pl' = [pl EXCEPT ![p].pc = pc, ![p].rd = pl[p].src]
            /\ bad' = IF srcs[pl[p].src] = "cleaned" THEN bad \cup {"used after cleanup"} ELSE bad
    /\ lock' = IF Fix("LockedRead") THEN p ELSE lock
    /\ UNCHANGED <<cl, slot, conn, speaking, encoder, srcs, calls, drops>>

\* read() returns a frame, returns nothing, or raises.
ReadReturns(p) ==
    /\ pl[p].pc = "reading"
    /\ \E pc \in {"frame", "empty", "raised"} : Step(p, pc)
    /\ lock' = IF Fix("LockedRead") THEN 0 ELSE lock
    /\ UNCHANGED <<cl, slot, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Fix StuckRead: after setting _end, and without the lock, stop() interrupts the source being read and the current
\* one, so a stalled read() returns nothing.
\* FFmpegSource.tla models how: it kills the child process.
ReadInterrupted(p) ==
    /\ pl[p].pc = "stalled"
    /\ Fix("StuckRead") /\ pl[p].end
    /\ Step(p, "empty")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `if not client.is_connected():`
\* Fix MissedReconnect: also announce speaking if client.ws is not the websocket it was announced on.
\* Fix EarlyAnnounce: read client.ws before asking is_connected(), and not after it. The player may be held up between the
\* two, and a new websocket is there before its handshake. What it says on that one is taken back as the handshake ends.
ReadSocket(r) == [r EXCEPT !.got = IF r.fresh THEN "same" ELSE "new"]
HasLatest(r) == r.got = "new" \/ (r.got = "same" /\ r.fresh)
Compare(r) == IF r.got = "same" THEN "format" ELSE "announce"  \* `if current is not ws:`

CheckConnected(p) ==
    /\ pl[p].pc = "frame"
    /\ pl' = [pl EXCEPT ![p] =
                IF Fix("MissedReconnect") /\ Fix("EarlyAnnounce") THEN [ReadSocket(@) EXCEPT !.pc = "connected?"]
                ELSE [@ EXCEPT !.pc = IF conn # "up" THEN "connwaiting" ELSE IF Fix("MissedReconnect") THEN "socket" ELSE "format",
                               !.seen = (conn = "up")]]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Fix EarlyAnnounce: is_connected(), after client.ws. If the connection was replaced in between, the next frame gets the new
\* websocket. After a wait, a connection that is lost again already counts as the one from before.
CheckSocket(p) ==
    /\ pl[p].pc \in {"connected?", "again?"}
    /\ pl' = [pl EXCEPT ![p] =
                IF conn = "up" THEN [@ EXCEPT !.pc = Compare(pl[p]), !.seen = HasLatest(pl[p])]
                ELSE IF @.pc = "connected?" THEN [@ EXCEPT !.pc = "connwaiting", !.got = "same", !.seen = FALSE]
                ELSE [@ EXCEPT !.pc = "format", !.got = "same", !.seen = FALSE]]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `if client.ws is not ws: ws = client.ws`, as it was after both. With the fix, only the read after a wait.
LoadSocket(p) ==
    /\ pl[p].pc = "socket"
    /\ LET r == ReadSocket(pl[p])
       IN pl' = [pl EXCEPT ![p] = [r EXCEPT !.pc = IF Fix("EarlyAnnounce") THEN "again?" ELSE Compare(r)]]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Entering `client.wait_until_connected(client.timeout)`, that is _connected.wait(). Wake ends the wait.
ConnWait(p) ==
    /\ pl[p].pc = "connwaiting"
    /\ Step(p, IF conn = "up" THEN "woken" ELSE "connwait")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Fix ReconnectWait: wait on a condition, "stopped or connected", which stop() and a new connection notify. If the
\* connection is lost again before the player wakes, it goes on waiting.
ConnCondition(p) ==
    /\ pl[p].pc = "connwait"
    /\ Fix("ReconnectWait") /\ (pl[p].end \/ conn = "up")
    /\ Step(p, "woken")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

ConnTimeout(p) ==
    /\ pl[p].pc = "connwait"
    /\ Step(p, "timedout")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* Fix ReconnectWait: after "connected", go on even if the connection is lost again already. The frame is lost, and the
\* player waits again at the next one.
\* `if self._end.is_set() or not connected: return`. is_connected() is read just before _end, which is never cleared:
\* one action, for the reason given at PlayCheck.
\* Fix AbortedStillPlaying: also call self.stop(), as every other way out of the loop does.
ConnDecide(p) ==
    /\ pl[p].pc \in {"woken", "timedout"}
    /\ IF ~pl[p].end /\ (conn = "up" \/ (Fix("ReconnectWait") /\ pl[p].pc = "woken"))
       THEN /\ IF Fix("MissedReconnect") THEN Step(p, "socket")
               ELSE pl' = [pl EXCEPT ![p].pc = "announce", ![p].got = "new"]
            /\ UNCHANGED bad
       ELSE /\ Step(p, IF Fix("AbortedStillPlaying") THEN "aborted" ELSE "fin")
            /\ bad' = IF pl[p].pc = "woken" /\ conn \in {"down", "opening"} /\ ~pl[p].end THEN bad \cup {"gave up"} ELSE bad
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops>>

\* `self._speak(SpeakingState.voice)` after a reconnect. The thread also resets its own pace here.
SpeakAgain(p) ==
    /\ pl[p].pc = "announce"
    /\ Announce(p, "format")
    /\ UNCHANGED <<cl, slot, lock, conn, encoder, srcs, calls, drops, bad>>

\* `play_audio(data, encode=not self.source.is_opus())` loads self.source again.
\* Fix MixedFormats: ask the source the frame came from.
SendFrame(p) ==
    /\ pl[p].pc = "format"
    /\ SendLockFree
    /\ LET asked == IF Fix("MixedFormats") THEN pl[p].rd ELSE pl[p].src
           mixed == (asked \in Opus) # (pl[p].rd \in Opus)
           stale == \E q \in Players : q > p /\ pl[q].pc \notin NotRunning
       IN IF Fix("OverlappingSends") /\ pl[p].end
          THEN Step(p, "top") /\ UNCHANGED bad
          ELSE IF asked \notin Opus /\ ~encoder
          THEN Step(p, "raised") /\ bad' = bad \cup {"no encoder"}
          ELSE /\ Step(p, "sending")
               /\ bad' = bad \cup (IF mixed THEN {"mixed formats"} ELSE {})
                             \cup (IF stale THEN {"stale frame"} ELSE {})
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops>>

\* `self.loops += 1`: the load ...
FrameSent(p) ==
    /\ pl[p].pc = "sending"
    /\ Step(p, "loaded")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* ... and the store. The next delay is 20 ms, or the time already played if a reset was overwritten.
Count(p) ==
    /\ pl[p].pc = "loaded"
    /\ Step(p, IF pl[p].lost THEN "longsleep" ELSE "top")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* time.sleep() of any length. Nothing interrupts it.
LongSleep(p) ==
    /\ pl[p].pc = "longsleep"
    /\ pl' = [pl EXCEPT ![p].pc = "top", ![p].lost = FALSE]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* `if not data: self.stop(); break`, and run()'s `except Exception: self.stop()`: AudioPlayer.stop on this thread.
\* Fix LostSwap: under the lock, if self.source is no longer the source that ran dry, go on with the new one.
OwnStop(p) ==
    /\ pl[p].pc \in {"empty", "raised", "aborted"}
    /\ (Fix("LostSwap") \/ Fix("UnlockedPlayer")) => lock = 0
    /\ LET swapped == pl[p].pc = "empty" /\ pl[p].src # pl[p].rd /\ ~pl[p].end
           next == IF pl[p].pc = "raised" THEN "fin" ELSE "tail"
       IN IF swapped /\ Fix("LostSwap")
          THEN Step(p, "top") /\ UNCHANGED <<speaking, bad>>
          ELSE /\ bad' = IF swapped THEN bad \cup {"lost swap"} ELSE bad
               /\ IF Fix("UnlockedPlayer")
                  THEN /\ pl' = [pl EXCEPT ![p] = [@ EXCEPT !.end = TRUE, !.res = TRUE, !.pc = next]]
                       /\ IF pl[p].end THEN UNCHANGED speaking ELSE Say(FALSE)
                  ELSE /\ pl' = [pl EXCEPT ![p].end = TRUE, ![p].pc = next \o " resume"]
                       /\ UNCHANGED speaking
    /\ UNCHANGED <<cl, slot, lock, conn, encoder, srcs, calls, drops>>

OwnStopRes(p) ==
    /\ pl[p].pc \in {"tail resume", "fin resume"}
    /\ pl' = [pl EXCEPT ![p].res = TRUE, ![p].pc = IF @ = "tail resume" THEN "tail speak" ELSE "fin speak"]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

OwnStopSpeak(p) ==
    /\ pl[p].pc \in {"tail speak", "fin speak"}
    /\ Say(FALSE)
    /\ Step(p, IF pl[p].pc = "tail speak" THEN "tail" ELSE "fin")
    /\ UNCHANGED <<cl, slot, lock, conn, encoder, srcs, calls, drops, bad>>

\* `if client.is_connected(): self.send_silence()`
EndSilence(p) ==
    /\ pl[p].pc = "tail"
    /\ SendLockFree
    /\ Step(p, IF conn = "up" /\ MaySendSilence(p) THEN "tailsilence" ELSE "fin")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

EndSilenceSent(p) ==
    /\ pl[p].pc = "tailsilence"
    /\ Step(p, "fin")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* _call_after. In "after" the callback may call play (see Call), and then returns.
After(p) ==
    /\ pl[p].pc = "fin"
    /\ Step(p, "after")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

AfterReturns(p) ==
    /\ pl[p].pc \in {"after", "acted"}
    /\ cl[p].pc = "idle"
    /\ Step(p, "clean")
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, srcs, calls, drops, bad>>

\* run: `self.source.cleanup()`
Clean(p) ==
    /\ pl[p].pc = "clean"
    /\ Step(p, "dead")
    /\ bad' = IF srcs[pl[p].src] = "cleaned" THEN bad \cup {"cleaned twice"} ELSE bad
    /\ srcs' = [srcs EXCEPT ![pl[p].src] = "cleaned"]
    /\ UNCHANGED <<cl, slot, lock, conn, speaking, encoder, calls, drops>>

------------------------------------------------------------------------------

InCall(c) ==
    \/ PlayConnected(c) \/ PlaySlot(c) \/ PlayCheck(c) \/ PlayMake(c) \/ PlaySet(c) \/ PlayStart(c)
    \/ HasPlayer(c) \/ LoadPlayer(c)
    \/ StopEnd(c) \/ StopRes(c) \/ StopSpeak(c) \/ StopNone(c)
    \/ PauseClear(c) \/ PauseSpeak(c) \/ ResumePace(c) \/ ResumeSet(c) \/ ResumeSpeak(c)
    \/ SwapLock(c) \/ SwapClear(c) \/ SwapSource(c) \/ SwapPace(c) \/ SwapSet(c)
    \/ (c = Loop /\ (CloseStop \/ ClosePulse))

Thread(p) ==
    \/ Start(p) \/ Top(p) \/ CheckPaused(p) \/ PauseSilence(p) \/ PauseSilenceSent(p) \/ PauseWait(p)
    \/ Read(p) \/ ReadReturns(p) \/ ReadInterrupted(p) \/ CheckConnected(p) \/ CheckSocket(p) \/ LoadSocket(p) \/ ConnWait(p) \/ ConnCondition(p)
    \/ ConnDecide(p) \/ SpeakAgain(p) \/ SendFrame(p) \/ FrameSent(p) \/ Count(p)
    \/ OwnStop(p) \/ OwnStopRes(p) \/ OwnStopSpeak(p)
    \/ EndSilence(p) \/ EndSilenceSent(p) \/ After(p) \/ AfterReturns(p) \/ Clean(p)

Next ==
    \/ \E c \in Callers : Call(c) \/ InCall(c)
    \/ \E p \in Players : Thread(p) \/ ConnTimeout(p) \/ LongSleep(p)
    \/ Drop \/ RetryPulse \/ NewSocket \/ Reconnect \/ Close

\* Every thread keeps running (WF). A player that waits for the send lock gets it in the end, although another player
\* takes it for a moment every 20 ms (SF). Not assumed: that anybody calls anything, that the connection comes back,
\* that a stalled read() returns, that a long sleep is short, or that a player told to stop is helped by the reconnect
\* timeout.
Fairness ==
    /\ \A c \in Callers : WF_vars(InCall(c))
    /\ \A p \in Players : /\ WF_vars(Thread(p))
                          /\ SF_vars(PauseSilence(p) \/ SendFrame(p) \/ EndSilence(p))
                          /\ WF_vars(~pl[p].end /\ ConnTimeout(p))

Spec == Init /\ [][Next]_vars /\ Fairness

------------------------------------------------------------------------------
(* Safety *)

CallersIdle == \A c \in Callers : cl[c].pc = "idle"
Running(p) == pl[p].pc \notin NotRunning

TypeOK ==
    /\ slot \in Players \cup {0}
    /\ lock \in Callers \cup {0}
    /\ conn \in {"up", "down", "opening", "closed"}
    /\ speaking \in BOOLEAN /\ encoder \in BOOLEAN
    /\ \A p \in Players : pl[p].src \in Sources \cup {0} /\ pl[p].rd \in Sources \cup {0}
    /\ srcs \in [Sources -> {"unused", "owned", "cleaned", "released"}]

\* Two threads are never inside send_audio_packet at once.
OneSender == Cardinality({p \in Players : pl[p].pc \in Sending}) <= 1
\* A song's frame is never sent after a later song began.
NoStaleFrame == "stale frame" \notin bad
\* Outside a call, a player that has not been stopped is the one that stop() would stop.
NoOrphan == CallersIdle => \A p \in Players : (Running(p) /\ ~pl[p].end) => slot = p
\* No VoiceClient method fails with an AttributeError on None or by starting a thread twice.
NoCrash == "crash" \notin bad
\* A paused player stays paused until resume() or stop().
StaysPaused == \A p \in Players : pl[p].want => (~pl[p].res \/ pl[p].end)
\* A source accepted by the setter is not dropped unplayed because the old one ended.
NoLostSwap == "lost swap" \notin bad
\* A frame is encoded, or not, as its own source needs; and a PCM frame always finds an encoder.
RightFormat == "mixed formats" \notin bad
HasEncoder == "no encoder" \notin bad
\* Playback ends in an outage only when stopped or timed out.
SurvivesReconnect == "gave up" \notin bad
\* A finished player has cleaned up its source, once; and nothing is read after that.
Cleaned == /\ \A p \in Players : pl[p].pc = "dead" => srcs[pl[p].src] = "cleaned"
           /\ {"cleaned twice", "used after cleanup"} \cap bad = {}

\* "Speaking" is off when nothing plays, and on when a song's frame is sent.
SpeakingOff ==
    (conn = "up" /\ CallersIdle /\ \A p \in Players : pl[p].pc \in {"unused", "dead", "pwait"}) => ~speaking
SpeakingOn ==
    \A p \in Players :
        (/\ conn = "up" /\ CallersIdle /\ pl[p].pc = "sending" /\ pl[p].seen /\ ~pl[p].end /\ pl[p].res
         /\ \A q \in Players : q < p => pl[q].pc = "dead")
        => speaking

\* Once `after` runs, is_playing() is false, so that `after` or anybody later can play the next song.
FinishedIsNotPlaying == \A p \in Players : pl[p].pc \in {"after", "acted", "clean", "dead"} => pl[p].end

(* Liveness *)

\* A stopped player's thread ends, without the help of a timeout. On its way it calls `after` and cleans up.
StopEnds == \A p \in Players : (Running(p) /\ pl[p].end) ~> (pl[p].pc = "dead")
\* When the connection closes for good, every player ends.
CloseEnds == (conn = "closed") ~> (\A p \in Players : ~Running(p))
\* Every VoiceClient call returns.
CallsReturn == \A c \in Callers : (cl[c].pc # "idle") ~> (cl[c].pc = "idle")
=============================================================================
