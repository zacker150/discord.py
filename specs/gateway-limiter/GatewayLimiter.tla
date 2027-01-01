--------------------------- MODULE GatewayLimiter ---------------------------
(***************************************************************************)
(* GatewayRatelimiter in discord/gateway.py: how many messages a client    *)
(* sends to Discord on one connection, and how long each of them waits.    *)
(* See README.md.                                                          *)
(*                                                                         *)
(* Everything runs on one event loop thread, so an action is what one task *)
(* does between two awaits that suspend. Time goes in ticks. Only the last *)
(* Per ticks matter, so the model has ages instead of dates, and a run can *)
(* go on forever.                                                          *)
(***************************************************************************)
EXTENDS Integers, FiniteSets, TLC

CONSTANTS
    Max,      \* How many messages may go out in Per ticks. 110 in the library.
    Per,      \* 60 seconds in the library.
    Senders,  \* Tasks that send one message after the other.
    Beat,     \* A heartbeat every so many ticks. It doesn't ask the limiter.
    Shift,    \* By how many ticks the wall clock can be set, once. 0 for never.
    Fixed     \* The names of the bugs that are fixed.

ASSUME Fixed \subseteq {"FreeAfterWait", "WallClock", "WindowEdge"}
Is(bug) == bug \in Fixed

VARIABLES
    pc,       \* The senders: "idle", "lock" (wait for the lock), "asleep".
    left,     \* How long the sender that is asleep still sleeps.
    lock,     \* The sender that has GatewayRatelimiter.lock, or "nobody".
    sent,     \* Messages by age, as Discord gets them.
    beats,    \* Heartbeats by age.
    beat,     \* The time since the last heartbeat.
    start,    \* How old the limiter takes its window to be.
    rest,     \* How many messages it has left in that window.
    log,      \* With "WindowEdge" fixed: the messages that the limiter remembers, by what it takes for their age.
    shifted,  \* The wall clock has been set.
    inWindow  \* Only for WindowHolds: how many messages went out in the limiter's window.

vars == <<pc, left, lock, sent, beats, beat, start, rest, log, shifted, inWindow>>

Ages == 0..(Per - 1)
\* The ages that the limiter can see. A clock that was set back makes them negative.
Seen == (-Shift)..(Per + 1)
RECURSIVE Sum(_, _)
Sum(f, S) == IF S = {} THEN 0 ELSE LET x == CHOOSE x \in S : TRUE IN f[x] + Sum(f, S \ {x})

Init ==
    /\ pc = [s \in Senders |-> "idle"]
    /\ left = 0
    /\ lock = "nobody"
    /\ sent = [a \in Ages |-> 0]
    /\ beats = [a \in Ages |-> 0]
    /\ beat = 0
    /\ start = Per + 1
    /\ rest = Max
    /\ log = [a \in Seen |-> 0]
    /\ shifted = FALSE
    /\ inWindow = 0

(***************************************************************************)
(* get_delay(): how long to wait, and what the limiter knows after it.     *)
(* As written it counts the messages of a window of Per ticks. The next    *)
(* window begins with the first message after the end of the last one.     *)
(* Fixed, it remembers when the last Max messages went out, and waits      *)
(* until the oldest of them is Per ticks old.                              *)
(***************************************************************************)
Window ==
    LET fresh == IF start > Per \/ (Is("FreeAfterWait") /\ start = Per) THEN Max ELSE rest
        age   == IF fresh = Max THEN 0 ELSE start
    IN  IF fresh = 0 THEN [delay |-> Per - age, start |-> age, rest |-> 0, log |-> log]
        ELSE [delay |-> 0, start |-> age, rest |-> fresh - 1, log |-> log]
Recent == {a \in Seen : a < Per /\ log[a] > 0}
Oldest == CHOOSE a \in Recent : \A b \in Recent : a >= b
Sliding ==
    IF Sum(log, {a \in Seen : a < Per}) >= Max
    THEN [delay |-> Per - Oldest, start |-> start, rest |-> rest, log |-> log]
    ELSE [delay |-> 0, start |-> start, rest |-> rest, log |-> [log EXCEPT ![0] = @ + 1]]
Delay == IF Is("WindowEdge") THEN Sliding ELSE Window

\* One more message in the window, which is a new one if it has its full number. Above Max, the exact number is no matter.
Counts(full) == inWindow' = IF full THEN 1 ELSE IF inWindow > Max THEN inWindow ELSE inWindow + 1
Goes(s) == sent' = [sent EXCEPT ![0] = @ + 1] /\ pc' = [pc EXCEPT ![s] = "idle"] /\ lock' = "nobody" /\ left' = 0
Knows(d) == start' = d.start /\ rest' = d.rest /\ log' = d.log
\* What block() does once it has the lock. Exactly at the end of the window, the wait has no length. As written that is
\* `if delta:`, so the message goes out as if the window had room, and isn't counted. The next one does the same.
Looks(s) ==
    LET d == Delay IN
    /\ Knows(d)
    /\ IF d.delay = 0 THEN Goes(s)
       ELSE /\ pc' = [pc EXCEPT ![s] = "asleep"] /\ lock' = s /\ left' = d.delay
            /\ UNCHANGED sent
    /\ IF d.delay > 0 \/ Is("WindowEdge") THEN UNCHANGED inWindow ELSE Counts(d.rest = Max - 1)

Asks(s) ==
    /\ pc[s] = "idle"
    /\ pc' = [pc EXCEPT ![s] = "lock"]
    /\ UNCHANGED <<left, lock, sent, beats, beat, start, rest, log, shifted, inWindow>>

Locks(s) ==
    /\ pc[s] = "lock" /\ lock = "nobody"
    /\ Looks(s)
    /\ UNCHANGED <<beats, beat, shifted>>

\* asyncio.sleep() is over. As written the message goes out, and nobody counts it.
Wakes(s) ==
    /\ pc[s] = "asleep" /\ left = 0
    /\ IF Is("FreeAfterWait") THEN Looks(s) ELSE Goes(s) /\ Counts(FALSE) /\ UNCHANGED <<start, rest, log>>
    /\ UNCHANGED <<beats, beat, shifted>>

\* A timeout around the send, for example.
Cancelled(s) ==
    /\ pc[s] \in {"lock", "asleep"}
    /\ pc' = [pc EXCEPT ![s] = "idle"]
    /\ lock' = IF lock = s THEN "nobody" ELSE lock
    /\ left' = IF lock = s THEN 0 ELSE left
    /\ UNCHANGED <<sent, beats, beat, start, rest, log, shifted, inWindow>>

Heartbeat ==
    /\ beat = Beat
    /\ beat' = 0
    /\ beats' = [beats EXCEPT ![0] = @ + 1]
    /\ UNCHANGED <<pc, left, lock, sent, start, rest, log, shifted, inWindow>>

Older(f) == [a \in DOMAIN f |-> IF a - 1 \in DOMAIN f THEN f[a - 1] ELSE 0]
\* What the limiter remembers never gets too old to be seen: Per + 1 stands for everything above it, and is forgotten.
Tick ==
    /\ beat < Beat
    /\ beat' = beat + 1
    /\ left' = IF left = 0 THEN 0 ELSE left - 1
    /\ sent' = Older(sent) /\ beats' = Older(beats)
    /\ start' = IF start = Per + 1 THEN start ELSE start + 1
    /\ log' = [a \in Seen |-> IF a >= Per \/ a - 1 \notin Seen THEN 0 ELSE log[a - 1]]
    /\ UNCHANGED <<pc, lock, rest, shifted, inWindow>>

\* The wall clock is set by d ticks. asyncio.sleep() has a clock that can't be set.
Moved(age, d) == IF age + d > Per + 1 THEN Per + 1 ELSE age + d
ClockIsSet(d) ==
    /\ ~shifted /\ shifted' = TRUE
    /\ IF Is("WallClock") THEN UNCHANGED <<start, log>>
       ELSE /\ start' = IF start = Per + 1 THEN start ELSE Moved(start, d)
            /\ log' = [a \in Seen |-> IF a < Per /\ a - d \in Seen THEN log[a - d] ELSE 0]
    /\ UNCHANGED <<pc, left, lock, sent, beats, beat, rest, inWindow>>

Steps(s) == Locks(s) \/ Wakes(s)

Next ==
    \/ \E s \in Senders : Asks(s) \/ Steps(s) \/ Cancelled(s)
    \/ Heartbeat \/ Tick
    \/ Shift > 0 /\ \E d \in {-Shift, Shift} : ClockIsSet(d)

(* Time goes on, tasks that can run do, and asyncio.Lock serves in turn.   *)
Spec == /\ Init /\ [][Next]_vars
        /\ WF_vars(Tick) /\ WF_vars(Heartbeat)
        /\ \A s \in Senders : WF_vars(Wakes(s)) /\ SF_vars(Locks(s))

\* A wrong world, which shows that EverybodyGoes can fail.
SpecLockNeverComes == Init /\ [][Next]_vars /\ WF_vars(Tick) /\ WF_vars(Heartbeat) /\ \A s \in Senders : WF_vars(Wakes(s))

Symmetry == Permutations(Senders)
\* As written there is no limit to what goes out at the very end of a window.
Bounded == Sum(sent, Ages) <= 2 * Max

-----------------------------------------------------------------------------
TypeOK ==
    /\ pc \in [Senders -> {"idle", "lock", "asleep"}]
    /\ left \in 0..(Per + Shift) /\ lock \in Senders \cup {"nobody"}
    /\ \A s \in Senders : pc[s] = "asleep" <=> lock = s
    /\ sent \in [Ages -> Nat] /\ beats \in [Ages -> 0..1]
    /\ start \in Seen /\ rest \in 0..Max /\ log \in [Seen -> 0..Max]
    /\ inWindow \in 0..(Max + 1)

\* The limiter keeps to its own windows.
WindowHolds == inWindow <= Max

\* Never more than Max messages within Per ticks, wherever those ticks begin. `sent` has exactly the last Per ticks.
LimitHolds == Sum(sent, Ages) <= Max

\* With the heartbeats it stays below what Discord allows, if that leaves room for the heartbeats of Per ticks.
DiscordAccepts == Sum(sent, Ages) + Sum(beats, Ages) <= Max + (Per + Beat - 1) \div Beat

\* A message that is the next one waits for no longer than Per ticks.
WaitIsBounded == left <= Per

\* The limiter never makes a message wait if the last Per ticks had fewer than Max.
NoNeedlessWait == \A s \in Senders : pc[s] = "asleep" => Sum(sent, Ages) >= Max \/ left <= 0

\* A message that wants to go out does, unless its sender is cancelled.
EverybodyGoes == \A s \in Senders : pc[s] = "lock" ~> pc[s] = "idle"
=============================================================================
