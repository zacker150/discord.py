----------------------------- MODULE TwoLimiters -----------------------------
(***************************************************************************)
(* Two Ratelimit objects count the same Discord bucket and never learn it: *)
(* two processes of one bot, or two routes whose replies name no hash.     *)
(* Each hands out the whole bucket, so some requests get a 429.  Does each *)
(* of them get through before its tries run out?                           *)
(*                                                                         *)
(* This is the proposed design of discord/http.py only.  The limit is      *)
(* known from the start, and no reply is lost or late: HttpRatelimit.tla   *)
(* has those.  A request needs far less time than a window or a step       *)
(* lasts, so that ends only when nothing is on its way.                    *)
(***************************************************************************)
EXTENDS Integers, FiniteSets, TLC

CONSTANTS
    A, B,       \* the requests of the first limiter, and of the second one
    Limit,      \* requests Discord allows per window
    Steps,      \* FALSE: all requests are free again when the window ends.  TRUE: one is free
                \* after each step, and each request moves the end by one step.  Both know that.
    MaxTries,   \* tries per request
    Careless    \* mistakes a fix could make; {} is the proposed design

AllMistakes == {"RetryBeside", "AllRetry", "NoHeadStart", "EveryStep"}
ASSUME Careless \subseteq AllMistakes

None == -1    \* a 429 instead of a number of tokens, no quota, or no window
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b
Requests == A \cup B
Limiters == {1, 2}
Of(l) == IF l = 1 THEN A ELSE B
Its(q) == IF q \in A THEN 1 ELSE 2

VARIABLES
    req,    \* request -> pc and
            \*   refused  how many 429s it got
            \*   left     what its reply says: tokens left, or None for a 429
    lim,    \* limiter -> rem     `remaining`
            \*            exp     steps until the known window ends (`expires`).  A window without
            \*                    steps lasts for one.  None = no window is known
            \*            unsure  a request was refused in it
            \*            retry   whether a refused request sleeps until the next step
            \*            quota   how many requests may be sent before a reply comes, None = all
    used,   \* requests that Discord has counted in its window, or that aren't free yet
    due     \* limiters for which a step or the window is over at Discord, but whose timer hasn't fired yet
vars == <<req, lim, used, due>>

(* pc: new       not called yet
       wait      in the queue
       sent      holds a token, is on its way to Discord
       answered  its reply is on its way back
       retry     was refused for the first time, and sleeps until the next step.  Holds no token
       go        the same, and that step is over
       beside    only with RetryBeside: got a 429 and sleeps, with its token in hand
       ok, failed *)
OnItsWay == {"sent", "answered"}
Holds == OnItsWay \cup {"beside"}
Out(rq, l) == Cardinality({q \in Of(l) : rq[q].pc \in Holds})
Waiting(l) == {q \in Of(l) : req[q].pc = "wait"}
\* Does the limiter send again as each step ends?
HasSteps(x) == Steps /\ x.exp # None /\ (~x.unsure \/ "EveryStep" \in Careless)
\* Ratelimit._count_steps.  `out`: requests that hold a token
Count(x, out) == IF HasSteps(x) THEN [x EXCEPT !.rem = Limit - x.exp - out] ELSE x
Available(x) == IF x.quota = None THEN x.rem ELSE Min(x.rem, x.quota)

\* HTTPClient.request is called.  `Take` gives it a token.
Start(q) ==
    /\ req[q].pc = "new"
    /\ req' = [req EXCEPT ![q].pc = "wait"]
    /\ UNCHANGED <<lim, used, due>>

\* Whoever was refused most often is next.  Which one of several is left open.
Take(q) ==
    /\ req[q].pc = "wait" /\ Available(lim[Its(q)]) > 0
    /\ "RetryBeside" \in Careless \/ \A p \in Waiting(Its(q)) : req[p].refused <= req[q].refused
    /\ req' = [req EXCEPT ![q].pc = "sent"]
    /\ lim' = [lim EXCEPT ![Its(q)].rem = @ - 1, ![Its(q)].quota = IF @ = None THEN None ELSE @ - 1]
    /\ UNCHANGED <<used, due>>

\* _RatelimitToken.acquire_again: a refused request goes after its retry_after, whatever its limiter knows
Go(q) ==
    /\ req[q].pc = "go"
    /\ req' = [req EXCEPT ![q].pc = "sent"]
    /\ lim' = [lim EXCEPT ![Its(q)].rem = @ - 1, ![Its(q)].retry = FALSE,
                          ![Its(q)].quota = IF @ = None THEN None ELSE Max(@ - 1, 0)]
    /\ UNCHANGED <<used, due>>

\* Requests reach Discord in any order
Arrive(q) ==
    /\ req[q].pc = "sent"
    /\ used' = Min(used + 1, Limit)
    /\ req' = [req EXCEPT ![q].pc = "answered", ![q].left = IF used < Limit THEN Limit - used - 1 ELSE None]
    /\ UNCHANGED <<lim, due>>

\* The reply arrives: Ratelimit.update and Ratelimit.release.  Discord didn't count a request
\* that it refused, so the client's count gets that token back.  The reply can be the first one
\* of a new window, before the timer of the last one has fired.  With steps, a request that is
\* refused for the first time goes after the next step, unless another one does that already.  Otherwise it
\* waits until all requests are free.
Reply(q) ==
    /\ req[q].pc = "answered"
    /\ LET l == Its(q)
           x == lim[l]
           refused == req[q].left = None
           beside == "RetryBeside" \in Careless
           last == req[q].refused + 1 = MaxTries
           retry == refused /\ ~last /\ Steps /\ Limit > 1 /\ req[q].refused = 0 /\ ~x.retry
                    /\ Careless \cap {"RetryBeside", "EveryStep"} = {}
           next == l \in due /\ x.exp = 0
           own == IF next THEN Limit - Out(req, l) ELSE x.rem
           rem == Min(own, IF refused THEN 0 ELSE req[q].left)
           end == IF ~Steps THEN 1 ELSE IF refused THEN Limit ELSE Limit - req[q].left
           y == [rem |-> IF refused /\ ~beside /\ rem < 0 THEN rem + 1 ELSE rem, exp |-> Max(x.exp, end),
                 unsure |-> (x.unsure /\ ~next) \/ (refused /\ ~beside),
                 retry |-> x.retry \/ retry, quota |-> None]
       IN /\ req' = [req EXCEPT ![q] =
                [pc |-> IF ~refused THEN "ok" ELSE IF last THEN "failed" ELSE IF beside THEN "beside"
                       ELSE IF retry THEN "retry" ELSE "wait",
                 refused |-> IF refused THEN @.refused + 1 ELSE 0, left |-> 0]]
          /\ lim' = [lim EXCEPT ![l] = Count(y, Out(req, l) - 1)]
          /\ due' = due \ {l}
    /\ UNCHANGED used

\* The window or the step ends at Discord, once nobody can do anything else in it
Quiet == \A q \in Requests : /\ req[q].pc \notin OnItsWay \cup {"go"}
                             /\ req[q].pc = "wait" => Available(lim[Its(q)]) <= 0
WindowEnds ==
    /\ used > 0 /\ due = {} /\ Quiet
    /\ used' = IF Steps THEN used - 1 ELSE 0
    /\ lim' = [l \in Limiters |-> [lim[l] EXCEPT !.exp = IF @ = None THEN None ELSE @ - 1]]
    /\ due' = {l \in Limiters : lim[l].exp = 1 \/ HasSteps(lim[l])}
    /\ req' = [q \in Requests |-> IF req[q].pc = "retry" THEN [req[q] EXCEPT !.pc = "go"] ELSE req[q]]

\* The timer of a limiter fires: Ratelimit.reset, or only a step is over.  If one of its requests was refused, then only
\* one is sent at first.  If not, the timer fires 10 ms later, so that the requests that others
\* try again reach Discord before its new ones.  That they do is an assumption: a request can
\* take over 10 ms longer than another one.  NoHeadStart shows what happens then.
Timer(l) ==
    /\ l \in due
    /\ \/ lim[l].unsure \/ Careless \cap {"RetryBeside", "NoHeadStart"} # {}
       \/ /\ \A m \in due : ~lim[m].unsure
          /\ \A q \in Requests : req[q].refused > 0 =>
                 ~(req[q].pc \in {"go", "sent"} \/ (req[q].pc = "wait" /\ Available(lim[Its(q)]) > 0))
    /\ req' = [q \in Requests |-> IF q \in Of(l) /\ req[q].pc = "beside" THEN [req[q] EXCEPT !.pc = "sent"] ELSE req[q]]
    /\ lim' = [lim EXCEPT ![l] =
          IF @.exp > 0 THEN Count(@, Out(req, l))
          ELSE [rem |-> Limit - Out(req, l), exp |-> None, unsure |-> FALSE, retry |-> @.retry,
                quota |-> IF @.unsure /\ "AllRetry" \notin Careless THEN 1 ELSE None]]
    /\ due' = due \ {l}
    /\ UNCHANGED used

Init ==
    /\ req = [q \in Requests |-> [pc |-> "new", refused |-> 0, left |-> 0]]
    /\ lim = [l \in Limiters |-> [rem |-> Limit, exp |-> None, unsure |-> FALSE,
                                  retry |-> FALSE, quota |-> None]]
    /\ used = 0 /\ due = {}

Run(q) == Take(q) \/ Go(q) \/ Arrive(q) \/ Reply(q)
Next == \/ \E q \in Requests : Start(q) \/ Run(q)
        \/ \E l \in Limiters : Timer(l)
        \/ WindowEnds

\* Nothing says that a request must be started
Fairness == /\ \A q \in Requests : WF_vars(Run(q))
            /\ \A l \in Limiters : WF_vars(Timer(l))
            /\ WF_vars(WindowEnds)
Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ used \in 0..Limit /\ due \subseteq {l \in Limiters : lim[l].exp # None}
    /\ \A q \in Requests : req[q].refused \in 0..MaxTries /\ req[q].left \in None..(Limit - 1)
    /\ \A l \in Limiters : lim[l].rem \in -Limit..Limit /\ lim[l].exp \in None..Limit /\ lim[l].quota \in {None, 0, 1}

\* Every call gets through before its tries run out, also if new requests never stop coming
NoCallFails == \A q \in Requests : req[q].pc # "failed"

\* Nobody waits forever: requests that were refused go first, but the others get their turn
EveryRequestEnds == \A q \in Requests : (req[q].pc # "new") ~> (req[q].pc \in {"ok", "failed"})

Symmetry == Permutations(A) \cup Permutations(B)
=============================================================================
