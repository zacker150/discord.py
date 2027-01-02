---------------------------- MODULE WebhookReopen ----------------------------
(***************************************************************************)
(* WebhookRatelimit.tla, for calls that use the HTTP session of a client,  *)
(* while that client is closed.  Interactions, and webhooks that the       *)
(* client has fetched, do that.  Other calls for the same webhook go on:   *)
(* their session belongs to the user, or to the next start of the client.  *)
(*                                                                         *)
(* Left out: a call that is made on the closed session.  It raises before  *)
(* it looks for a lock.                                                    *)
(***************************************************************************)
EXTENDS WebhookRatelimit

CONSTANTS
    Others,     \* the calls that use another session
    Slips       \* {} is the library as it is here.  "LookAgain": the code before the fix, in which
                \* closing ends no wait
ASSUME Others \subseteq Calls /\ Slips \subseteq {"LookAgain"} /\ Modes = {"async"}

VARIABLES
    closed,     \* the session is closed
    late        \* a limit has passed while a call of the closed client waited
rvars == <<vars, closed, late>>

Old(c) == closed /\ c \notin Others /\ Active(c)
Runs(c) == pc[c] \in {"send", "inflight", "body", "handle", "sleep"}

\* Closing the session closes its connections, and ends the waits of the call that has the lock
Wakes(c) == /\ Old(c) /\ Runs(c)
            /\ "LookAgain" \in Slips => pc[c] \in {"inflight", "body"} \/ (pc[c] = "send" /\ ~WaitsForReset(c))

Ends(c) ==
    /\ Wakes(c)
    /\ IF pc[c] = "body" THEN BodyLost(c) ELSE Leave(c, "documented") /\ UNCHANGED <<stored, limited>>
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, early, added, cancels, closed, late>>

StartNow(c)    == ~(closed /\ c \notin Others) /\ Start(c) /\ UNCHANGED <<closed, late>>
ProgressNow(c) == ~Wakes(c) /\ Progress(c) /\ UNCHANGED <<closed, late>>
CancelNow(c)   == (CancelWaiting(c) \/ CancelRunning(c)) /\ UNCHANGED <<closed, late>>
LoopEndsNow(h) == LoopEnds(h) /\ UNCHANGED <<closed, late>>

\* A limit lasts longer than it takes to run what can run
Settled == \A c \in Calls : ~Wakes(c) /\ ~(Old(c) /\ ENABLED Acquire(c))
PassesNow(d) == /\ Settled /\ DeadlinePasses(d)
                /\ late' = (late \/ \E c \in Calls : Old(c)) /\ UNCHANGED closed

CloseSession == ~closed /\ closed' = TRUE /\ UNCHANGED <<vars, late>>

NextReopen ==
    \/ \E c \in Calls : StartNow(c) \/ ProgressNow(c) \/ CancelNow(c) \/ Ends(c)
    \/ \E h \in Hosts : LoopEndsNow(h)
    \/ \E d \in Deadlines : PassesNow(d)
    \/ CloseSession

SpecReopen ==
    /\ Init /\ closed = FALSE /\ late = FALSE /\ [][NextReopen]_rvars
    /\ \A c \in Calls : WF_rvars(ProgressNow(c)) /\ WF_rvars(Ends(c))
    /\ \A d \in Deadlines : WF_rvars(PassesNow(d))

\* Whoever waits for a call of a closed client gets the error at once, and not after the limit
EndsWithClient == ~late

\* A call on the closed session sends nothing
SentByOwnClient == [][\A c \in Calls : Old(c) => ~(pc[c] # "inflight" /\ pc'[c] = "inflight")]_rvars
=============================================================================
