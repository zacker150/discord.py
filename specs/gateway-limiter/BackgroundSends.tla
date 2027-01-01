-------------------------- MODULE BackgroundSends --------------------------
(***************************************************************************)
(* GatewayRatelimiter.wait_for_room() in discord/gateway.py: messages that *)
(* aren't urgent, such as the requests for all members after an outage,    *)
(* next to those that the bot itself sends. See README.md.                 *)
(*                                                                         *)
(* One of the senders is in the background. Only one of its messages is on *)
(* its way at a time. It waits for room, and then takes its turn in        *)
(* block() like the others. The others send whenever they want, forever.   *)
(***************************************************************************)
EXTENDS GatewayLimiter, Sequences

CONSTANTS
    Back,    \* The sender in the background, one of Senders.
    Rule,    \* When there is room for it: "right", or one of the wrong rules at Room.
    Steady   \* The others send exactly one message in each tick. Otherwise they send whenever they want.

ASSUME Back \in Senders /\ Shift = 0 /\ Fixed = {"FreeAfterWait", "WallClock", "WindowEdge"}
ASSUME Rule \in {"right", "count all", "no half", "no end", "no second", "count early"}
Others == Senders \ {Back}
Half == (Max + 1) \div 2

VARIABLES
    queue,    \* Who waits for the lock. asyncio.Lock serves in turn.
    behind,   \* The background messages by age, as Discord gets them.
    used,     \* The same as the limiter remembers them.
    past,     \* How many messages are exactly Per ticks old.
    waited,   \* How long the background message has waited for room. Above Per, the exact time is no matter.
    passed    \* Only for OvertakenOnce: how many background messages went out while a sender waited for the lock.

more == <<queue, behind, used, past, waited, passed>>
all == <<vars, more>>

InitB ==
    /\ Init
    /\ queue = <<>> /\ behind = [a \in Ages |-> 0] /\ used = [a \in Ages |-> 0]
    /\ past = 0 /\ waited = 0 /\ passed = [s \in Others |-> 0]

(***************************************************************************)
(* The rule. A background message has room if less than half of Max are    *)
(* background messages, and if there is a place that nobody has taken for  *)
(* one tick more than Per. After Per ticks it doesn't look for a place any *)
(* more.                                                                   *)
(***************************************************************************)
HalfIsFree == Sum(used, Ages) < Half
PlaceIsFree == Sum(sent, Ages) + past < Max
Room ==
    CASE Rule \in {"right", "count early"} -> HalfIsFree /\ (PlaceIsFree \/ waited >= Per)
      [] Rule = "count all" -> Sum(sent, Ages) < Half
      [] Rule = "no half" -> PlaceIsFree \/ waited >= Per
      [] Rule = "no end" -> HalfIsFree /\ PlaceIsFree
      [] Rule = "no second" -> HalfIsFree /\ (Sum(sent, Ages) < Max \/ waited >= Per)

One(f) == [f EXCEPT ![0] = @ + 1]
Own == sent[0] - behind[0]

\* Another sender asks, at any time. A steady one does once in each tick.
OtherAsks(s) ==
    /\ Steady => Own = 0 /\ \A t \in Others : pc[t] = "idle"
    /\ Asks(s) /\ queue' = Append(queue, s)
    /\ UNCHANGED <<behind, used, past, waited, passed>>

\* Steady ones have sent for a while already: who starts to send finds the places that the background has taken before.
BackAsks ==
    /\ pc[Back] = "idle"
    /\ Steady => past > 0 /\ \A a \in Ages \ {0} : sent[a] > behind[a]
    /\ pc' = [pc EXCEPT ![Back] = "room"]
    /\ UNCHANGED <<left, lock, sent, beats, beat, start, rest, log, shifted, inWindow, more>>

BackHasRoom ==
    /\ pc[Back] = "room" /\ Room
    /\ pc' = [pc EXCEPT ![Back] = "lock"] /\ queue' = Append(queue, Back) /\ waited' = 0
    /\ used' = IF Rule = "count early" THEN One(used) ELSE used
    /\ UNCHANGED <<left, lock, sent, beats, beat, start, rest, log, shifted, inWindow, behind, past, passed>>

\* What changes here if the message of s goes out in this step.
Notes(s) ==
    LET out == pc'[s] = "idle" IN
    /\ behind' = IF out /\ s = Back THEN One(behind) ELSE behind
    /\ used' = IF out /\ s = Back /\ Rule # "count early" THEN One(used) ELSE used
    /\ passed' = [t \in Others |-> IF ~out THEN passed[t] ELSE IF t = s THEN 0
                                   ELSE IF s = Back /\ pc[t] = "lock" /\ passed[t] < 2 THEN passed[t] + 1 ELSE passed[t]]
    /\ UNCHANGED <<past, waited>>

InTurn(s) == queue # <<>> /\ Head(queue) = s /\ Locks(s) /\ queue' = Tail(queue) /\ Notes(s)
WakesUp(s) == Wakes(s) /\ UNCHANGED queue /\ Notes(s)
Beats == Heartbeat /\ UNCHANGED more

\* No time passes while a task can run.
Busy ==
    \/ lock = "nobody" /\ queue # <<>>
    \/ lock # "nobody" /\ left = 0
    \/ pc[Back] = "room" /\ Room
    \/ Steady /\ Own = 0 /\ \A t \in Others : pc[t] = "idle"
Passes ==
    /\ ~Busy /\ Tick
    /\ behind' = Older(behind) /\ used' = Older(used) /\ past' = sent[Per - 1]
    /\ waited' = IF pc[Back] # "room" THEN 0 ELSE IF waited > Per THEN waited ELSE waited + 1
    /\ UNCHANGED <<queue, passed>>

NextB ==
    \/ \E s \in Others : OtherAsks(s)
    \/ BackAsks \/ BackHasRoom
    \/ \E s \in Senders : InTurn(s) \/ WakesUp(s)
    \/ Beats \/ Passes

\* Time goes on, and tasks that can run do. Nothing makes the others stop. Only the steady ones have to go on.
SpecB == /\ InitB /\ [][NextB]_all
         /\ WF_all(Passes) /\ WF_all(Beats) /\ WF_all(BackHasRoom)
         /\ \A s \in Senders : WF_all(InTurn(s)) /\ WF_all(WakesUp(s))
         /\ \A s \in Others : WF_all(Steady /\ OtherAsks(s))

-----------------------------------------------------------------------------
TypeOKB ==
    /\ pc \in [Senders -> {"idle", "room", "lock", "asleep"}]
    /\ {queue[i] : i \in DOMAIN queue} = {s \in Senders : pc[s] = "lock"}
    /\ behind \in [Ages -> 0..Max] /\ used \in [Ages -> 0..Max] /\ past \in 0..Max
    /\ \A a \in Ages : behind[a] <= sent[a]

\* A message in the background goes out in the end, no matter how much the others send.
BackgroundGoes == pc[Back] = "room" ~> pc[Back] = "idle"
OthersGo == \A s \in Others : pc[s] = "lock" ~> pc[s] = "idle"

\* It waits for room for no longer than Per ticks. Then it takes its turn.
RoomIsBounded == waited <= Per

\* Background messages use at most half of what may go out in Per ticks.
HalfHolds == Sum(behind, Ages) <= Half

\* While another message waits for its turn, at most one background message goes first.
OvertakenOnce == \A s \in Others : passed[s] <= 1

\* A bot that sends regularly, and less than Max, never waits, neither itself nor behind a background message that does.
\* So the background doesn't slow it down.
SteadyNeverWaits == Steady => \A s \in Others : pc[s] # "asleep" /\ (pc[s] = "lock" => left = 0)
=============================================================================
