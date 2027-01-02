----------------------------- MODULE HttpReopen -----------------------------
(***************************************************************************)
(* HttpRatelimit.tla, for a client that is closed and started again while  *)
(* requests wait.  Its bucket, tasks and clock are used as they are there. *)
(*                                                                         *)
(* An *opening* lasts from a login until `HTTPClient.close`.               *)
(* `Client.close` has two parts.  First it runs the cleanup: of cogs, of   *)
(* voice clients, of the bot's own code.  That may send requests.  Then it *)
(* closes the HTTP session, and that ends the opening.  After              *)
(* `Client.clear`, the next start makes a new session.  What the client    *)
(* knows about rate limits stays.                                          *)
(*                                                                         *)
(* Left out: a request that is made while the client is closed.  It raises *)
(* before it touches the bucket.                                           *)
(***************************************************************************)
EXTENDS HttpRatelimit

CONSTANTS
    Openings,   \* how many times the client is started, at most
    Turns,      \* whether calls wait before they make their request, see Called
    Slips       \* {} is the library as it is here

(* LookAgain     the code before the fix: no wait ends, and each try takes the session that is there then
   CheckOnly     a request looks before each try whether its opening is over, but its waits don't end
   EndAtOnce     waits end as soon as `Client.close` is called
   HoldToken     a request whose wait ends keeps its token
   ForgetLimits  the next start knows nothing about rate limits
   SkipCheck     closing ends the waits, but a request whose wait is over already doesn't look before it goes on
   LateOpening   a request belongs to the opening in which its call stops waiting, and not to that of the call
   LeaveEntry    a request that is refused after the client was closed stays in the queue, though it doesn't wait *)
ASSUME Slips \subseteq {"LookAgain", "CheckOnly", "EndAtOnce", "HoldToken", "ForgetLimits", "SkipCheck", "LateOpening", "LeaveEntry"}
ASSUME Turns \in BOOLEAN
ASSUME Fixed = AllBugs

VARIABLES
    phase,      \* "open", "closing" = the cleanup runs, "closed" = the session is closed
    opening,    \* the number of this opening
    made,       \* task -> the opening in which the library was called, 0 = not yet
    counted,    \* task -> the opening that the library counts the request to
    session,    \* task -> the opening whose session its last try used
    ending,     \* the task that has just handled a reply after the client was closed, and has to end now
    odd         \* names of bad events that happened

ours  == <<phase, opening, made, counted, session, ending, odd>>
rvars == <<vars, ours>>

Active(t) == task[t].pc \notin {"new", "done"}
IsOver(t) == made[t] # 0 /\ task[t].pc # "done" /\ (made[t] # opening \/ phase = "closed")
IsOld(t)  == Active(t) /\ (counted[t] # opening \/ phase = "closed")  \* what the library knows of it

\* The call has begun, but not its request.  It waits for the edits of the same list that came before it, for the delay of
\* `delete_after`, until the bot wants the next page of a list, or for the reply to another request of the same method.
Called(t) == task[t].pc = "new" /\ made[t] # 0

\* Closing the session closes its connections.  But aiohttp can have a reply already, see LateReply.
Lost(t) == task[t].pc \in {"flight", "body"} /\ (session[t] # opening \/ phase = "closed")

\* The wait has ended, but the request hasn't gone on yet
IsDue(t) == task[t].tm = 0 \/ (task[t].pc = "wait" /\ b.fut[t] # "pending")

\* _Opening: the wait of this request ends, or it looks before it goes on
Wakes(t) ==
    /\ Slips \cap {"LookAgain", "CheckOnly"} = {}
    /\ "SkipCheck" \in Slips => ~IsDue(t)
    /\ IsOld(t) \/ ("EndAtOnce" \in Slips /\ phase = "closing" /\ Active(t) /\ task[t].pc \notin {"flight", "body"})

Ends(t) ==
    /\ Lost(t) \/ Wakes(t)
    /\ LET k == task[t]
       IN Put(t, CASE k.pc \in Waiting /\ t \in ending /\ "LeaveEntry" \in Slips -> Done(b, k, {})
                   [] k.pc \in Waiting -> Done(LeaveQueue(t, b), k, {})
                   [] k.pc = "retry" -> Done([b EXCEPT !.retry = FALSE], k, {})
                   [] OTHER -> IF "HoldToken" \in Slips THEN Done(b, k, {}) ELSE Exit(t, b, k, FALSE, {}))
    \* The client can't know that Discord counted it, as for a request that is cancelled
    /\ excused' = (excused \/ (Blind(srv) /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"ok", "5xx"}))
    /\ odd' = odd \cup (IF IsOver(t) THEN {} ELSE {"ended although the client was still open"})
    /\ ending' = {}
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, phase, opening, made, counted, session>>

-----------------------------------------------------------------------------
(* The steps of HttpRatelimit.tla *)

\* The call looks when its wait ends.  The code that is `LateOpening` only found a client that was still closed.
\* That the wait ends soon is taken for granted here: the edit before it ends, or the code itself ends the delay.
GivesUp(t) ==
    /\ Called(t) /\ (phase = "closed" \/ (made[t] # opening /\ "LateOpening" \notin Slips))
    /\ Put(t, Done(b, task[t], {}))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused, ours>>

CanRun(t) == ~Lost(t) /\ ~Wakes(t) /\ ~ENABLED GivesUp(t)

\* A try takes the session that is there
Track(t) ==
    LET tries == task'[t].pc = "flight" /\ task[t].pc # "flight"
    IN /\ ("CheckOnly" \in Slips /\ IsOver(t)) => ~tries
       /\ session' = IF tries THEN [session EXCEPT ![t] = opening] ELSE session
       /\ odd' = IF ~tries THEN odd
                 ELSE odd \cup (IF phase = "closed" THEN {"tried without a session"}
                                ELSE IF made[t] \notin {0, opening} THEN {"sent in another opening"} ELSE {})
       /\ UNCHANGED <<phase, opening, ending>>

CallNow(t) ==
    /\ Turns /\ phase # "closed" /\ task[t].pc = "new" /\ made[t] = 0
    /\ made' = [made EXCEPT ![t] = opening]
    /\ UNCHANGED <<vars, phase, opening, counted, session, ending, odd>>

StartNow(t) ==
    /\ phase # "closed" /\ ~ENABLED GivesUp(t) /\ (Turns => Called(t))
    /\ Start(t) /\ Track(t)
    /\ made' = [made EXCEPT ![t] = IF Turns THEN @ ELSE opening] /\ counted' = [counted EXCEPT ![t] = opening]

Same == UNCHANGED <<made, counted>>
RunNow(t)    == CanRun(t) /\ Run(t) /\ Track(t) /\ Same
HandleNow(t) == CanRun(t) /\ Handle(t) /\ Track(t) /\ Same
ReplyNow(t)  == CanRun(t) /\ (Headers(t) \/ Body(t) \/ Raises(t)) /\ Track(t) /\ Same

\* The request handles the reply as always, which can say when the limit ends.  If it goes on, then to its next wait, or to
\* its next try.  Both begin with a look at the opening, so it ends before anything else runs.
LateReply(t) ==
    /\ Lost(t) /\ (Headers(t) \/ Body(t) \/ Raises(t))
    /\ ending' = IF task'[t].pc \in {"body", "done"} THEN {} ELSE {t}
    /\ UNCHANGED <<phase, opening, made, counted, session, odd>>

FaultNow(t)  == CanRun(t) /\ (Fail(t) \/ Wrong(t) \/ GlobalHit(t) \/ Cancel(t)) /\ Track(t) /\ Same
TimerNow     == (WindowTimer \/ StepTimer \/ QuotaTimer) /\ UNCHANGED ours

\* Time passes only when no task can run.  Nobody may wait for an opening that is over.
TickNow ==
    /\ \A t \in Tasks : CanRun(t)
    /\ Tick
    /\ odd' = odd \cup (IF \E t \in Tasks : IsOver(t) THEN {"waited after the client was closed"} ELSE {})
    /\ UNCHANGED <<phase, opening, made, counted, session, ending>>

-----------------------------------------------------------------------------
(* The client *)

Close == /\ phase = "open" /\ phase' = "closing"
         /\ UNCHANGED <<vars, opening, made, counted, session, ending, odd>>

CloseSession == /\ phase = "closing" /\ phase' = "closed"
                /\ UNCHANGED <<vars, opening, made, counted, session, ending, odd>>

\* clear() and start().  Requests whose wait has ended may still have to run.
Reopen ==
    /\ phase = "closed" /\ opening < Openings
    /\ phase' = "open" /\ opening' = opening + 1
    /\ IF "ForgetLimits" \in Slips
       THEN (\A t \in Tasks : ~Active(t)) /\ b' = Bucket(Limit, Limit, None, 1)
       ELSE UNCHANGED b
    /\ UNCHANGED <<task, gate, known, until, srv, budget, misled, excused, seen, made, counted, session, ending, odd>>

InitReopen ==
    /\ Init
    /\ phase = "open" /\ opening = 1 /\ ending = {} /\ odd = {}
    /\ made = [t \in Tasks |-> 0] /\ counted = [t \in Tasks |-> 0] /\ session = [t \in Tasks |-> 0]

NextReopen ==
    IF ending # {} THEN \E t \in ending : Ends(t)
    ELSE \/ \E t \in Tasks : CallNow(t) \/ GivesUp(t) \/ StartNow(t) \/ RunNow(t) \/ HandleNow(t) \/ ReplyNow(t)
                               \/ LateReply(t) \/ FaultNow(t) \/ Ends(t)
         \/ TimerNow \/ TickNow
         \/ Close \/ CloseSession \/ Reopen

\* As in HttpRatelimit.tla.  Nothing says that the client is ever closed, that its cleanup ends, or that it starts again.
SpecReopen ==
    /\ InitReopen /\ [][NextReopen]_rvars
    /\ \A t \in Tasks : WF_rvars(RunNow(t)) /\ WF_rvars(HandleNow(t)) /\ WF_rvars(ReplyNow(t)) /\ WF_rvars(Ends(t))
                        /\ WF_rvars(Called(t) /\ StartNow(t)) /\ WF_rvars(GivesUp(t))
    /\ WF_rvars(TimerNow) /\ WF_rvars(TickNow)

-----------------------------------------------------------------------------
(* Properties, besides those of HttpRatelimit.tla *)

TypeOKReopen ==
    /\ phase \in {"open", "closing", "closed"} /\ opening \in 1..Openings /\ \A t \in ending : IsOver(t)
    /\ \A t \in Tasks : made[t] \in 0..opening /\ session[t] \in 0..opening
                          /\ counted[t] \in {0, made[t]} /\ (task[t].pc = "new" => counted[t] = 0)
                          /\ (made[t] = 0 => task[t].pc = "new") /\ (Called(t) => Turns)

\* A request is sent only in the opening in which the library was called
OwnOpening == "sent in another opening" \notin odd

\* No request looks for a session when there is none: that raised an AttributeError
HasSession == "tried without a session" \notin odd

\* Whoever waits for a request learns at once that the client was closed
EndsWithClient == "waited after the client was closed" \notin odd

\* What the cleanup sends, and what was under way when it began, goes on until the session is closed
CleanupWorks == "ended although the client was still open" \notin odd

\* Nobody waits forever for a call.  EveryRequestEnds begins only with the request.
EveryCallEnds == \A t \in Tasks : (made[t] # 0) ~> (task[t].pc = "done")
=============================================================================
