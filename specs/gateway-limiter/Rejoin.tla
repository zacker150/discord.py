------------------------------- MODULE Rejoin -------------------------------
(***************************************************************************)
(* A voice client that joins again after a new session or a lost voice     *)
(* connection, on a gateway connection on which others send all the time.  *)
(* GatewayLimiter takes for granted that everything that wants to send     *)
(* waits in its line. This client didn't: it looked every half a second    *)
(* whether there is room. See README.md.                                   *)
(*                                                                         *)
(* It may only send if that is still right when its turn comes, and its    *)
(* timeout may only start then. So it waits in line before there is a      *)
(* message: the limiter counts a message that goes out later.              *)
(***************************************************************************)
EXTENDS GatewayLimiter

CONSTANTS
    Waits,    \* How the client waits for its turn: "looks" (as written), or "in line" (the fix).
    Recounts, \* TRUE: the limiter counts the message from when it goes out. FALSE: from when the client got its turn.
    Lag       \* How many ticks there can be between the two.

VARIABLES
    call,     \* "waits" (the client wants to join), "line" (it has a place), "asleep" (it has the lock), "turn", "joined"
    wakes,    \* How long the client still sleeps while it is "asleep".
    turn,     \* How long ago it got its turn, if it has one.
    away      \* The guild isn't there any more, or the session isn't. A join would be wrong.

rejoin == <<call, wakes, turn, away>>
all == <<vars, rejoin>>
TheCall == "the call"

RejoinInit == Init /\ call = "waits" /\ wakes = 0 /\ turn = 0 /\ away = FALSE

Full == Sum(log, {a \in Seen : a < Per}) >= Max
\* `turn` is the age of a message in `log`. Ages of Per and more are forgotten.
Recounted == [[log EXCEPT ![turn] = IF @ > 0 THEN @ - 1 ELSE 0] EXCEPT ![0] = @ + 1]
Out == sent' = [sent EXCEPT ![0] = @ + 1]
Rest == UNCHANGED <<pc, left, beats, beat, start, rest, shifted, inWindow>>

\* As written: a task that is ready to run when there is room is faster if it waits in line for it. The client comes by later.
SeesRoom ==
    /\ Waits = "looks" /\ call = "waits" /\ ~away /\ lock = "nobody" /\ ~Full
    /\ call' = "joined" /\ Out /\ log' = [log EXCEPT ![0] = @ + 1]
    /\ Rest /\ UNCHANGED <<lock, wakes, turn, away>>

GetsInLine ==
    /\ Waits = "in line" /\ call = "waits" /\ ~away /\ call' = "line"
    /\ UNCHANGED <<vars, wakes, turn, away>>
\* block(), for the client.
CallLooks ==
    /\ \/ call = "line" /\ lock = "nobody"
       \/ call = "asleep" /\ wakes = 0
    /\ IF Full THEN call' = "asleep" /\ lock' = TheCall /\ wakes' = Per - Oldest /\ UNCHANGED <<log, turn>>
       ELSE call' = "turn" /\ lock' = "nobody" /\ wakes' = 0 /\ turn' = 0 /\ log' = [log EXCEPT ![0] = @ + 1]
    /\ Rest /\ UNCHANGED <<sent, away>>
\* It looks again whether it may join, and sends. If not, its turn is lost.
Joins ==
    /\ call = "turn" /\ turn <= Lag
    /\ IF away THEN call' = "waits" /\ UNCHANGED <<sent, log>>
       ELSE call' = "joined" /\ Out /\ log' = IF Recounts THEN Recounted ELSE log
    /\ turn' = 0 /\ Rest /\ UNCHANGED <<lock, wakes, away>>
\* The guild or the session goes away, and comes back. The client gives up its place.
GoesAway ==
    /\ call # "joined" /\ away' = ~away
    /\ call' = IF call \in {"line", "asleep"} THEN "waits" ELSE call
    /\ wakes' = 0 /\ lock' = IF lock = TheCall THEN "nobody" ELSE lock
    /\ UNCHANGED <<pc, left, sent, beats, beat, start, rest, log, shifted, inWindow, turn>>

Passes ==
    /\ Tick
    /\ call = "turn" => turn < Lag  \* It goes out after Lag ticks at the latest.
    /\ wakes' = IF wakes = 0 THEN 0 ELSE wakes - 1
    /\ turn' = IF call = "turn" THEN turn + 1 ELSE 0
    /\ UNCHANGED <<call, away>>

Others == (\E s \in Senders : Asks(s) \/ Steps(s) \/ Cancelled(s)) \/ Heartbeat
RejoinNext ==
    \/ Others /\ UNCHANGED rejoin
    \/ SeesRoom \/ GetsInLine \/ CallLooks \/ Joins \/ GoesAway \/ Passes

\* The client waits for room without a place, so nobody promises it more than that it looks again and again.
RejoinSpec ==
    /\ RejoinInit /\ [][RejoinNext]_all
    /\ WF_all(Passes) /\ WF_all(Heartbeat /\ UNCHANGED rejoin)
    /\ \A s \in Senders : WF_all(Wakes(s) /\ UNCHANGED rejoin) /\ SF_all(Locks(s) /\ UNCHANGED rejoin)
    /\ WF_all(SeesRoom) /\ WF_all(GetsInLine) /\ WF_all(Joins)
    /\ WF_all(call = "asleep" /\ CallLooks) /\ SF_all(call = "line" /\ CallLooks)

-----------------------------------------------------------------------------
RejoinTypeOK ==
    /\ call \in {"waits", "line", "asleep", "turn", "joined"}
    /\ wakes \in 0..Per /\ turn \in 0..Lag /\ away \in BOOLEAN
    /\ lock \in Senders \cup {"nobody", TheCall} /\ (lock = TheCall) = (call = "asleep")
    /\ \A a \in Seen : log[a] \in 0..Max

\* Once the guild stays, the client joins, whatever the others send.
ItJoins == <>[]~away => <>(call = "joined")
\* No join while the guild is away.
JoinsInTime == [][call' = "joined" /\ call # "joined" => ~away]_all
\* The other messages still go out.
OthersGo == \A s \in Senders : pc[s] = "lock" ~> pc[s] = "idle"
=============================================================================
