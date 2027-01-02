----------------------------- MODULE MergedRetry -----------------------------
(***************************************************************************)
(* Several Ratelimit objects turn out to count the same Discord bucket and *)
(* become one, while a refused request sleeps until the next step.  Does   *)
(* anybody wait forever then?                                              *)
(*                                                                         *)
(* HttpBuckets.tla has the merges, but no time.  HttpRatelimit.tla has     *)
(* time, but one object.  This module has both, and leaves out what can't  *)
(* keep a request waiting: wrong times, `max_ratelimit_timeout`, and how   *)
(* the client learns that there are steps.  Replies can be slow, so the    *)
(* window or the step may end while requests are on their way.             *)
(*                                                                         *)
(* A merge happens when a reply names another hash.  Here any reply can do *)
(* that, for any two objects.  They needn't be those of the request: the   *)
(* hash holds for the other channels of its route too.                     *)
(*                                                                         *)
(* Another program may have used up the bucket before the first request.   *)
(* So requests can be refused without using up the tokens first.           *)
(*                                                                         *)
(* The timers are explicit: an object has at most one, and whoever waits   *)
(* in its queue depends on it or on the requests that hold a token.        *)
(***************************************************************************)
EXTENDS Integers, FiniteSets, TLC

CONSTANTS
    N,          \* requests, as numbers 1..N.  A lower number was called earlier.
    Limiters,   \* Ratelimit objects, as numbers 1..
    Limit, Window,
    Steps,      \* TRUE: one request is free after each step.  FALSE: all are when the window ends
    MaxTries,
    Cancels, Faults, Globals,   \* how many of them may happen
    Careless    \* mistakes that the code could make; {} is the library as it is here

(* WakeNobody     a merge doesn't wake the queue that it has moved
   SleeperStays   the request that sleeps takes its token from the object that it had before the merge
   KeepFlag       a request that is cancelled while it sleeps leaves `_is_retrying` set *)
ASSUME Careless \subseteq {"WakeNobody", "SleeperStays", "KeepFlag"}
ASSUME Window % Limit = 0

Requests == 1..N
None == -1
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b
Dec(n) == IF n > 0 THEN n - 1 ELSE n
CeilDiv(a, b) == (a + b - 1) \div b
Step == Window \div Limit

VARIABLES
    s,          \* the client, see Init.  One record, because waking somebody changes requests and objects
    srv,        \* Discord: left = ticks until all requests are free, used (without steps), win = number
                \* of the window, glob = ticks until the global limit ends
    budget
vars == <<s, srv, budget>>

(* s.req[q]: pc     new, done
                    wait    in the queue
                    woken   its future is set, and it runs soon
                    sent    holds a token, on its way to Discord
                    back    its reply is on its way: rep
                    retry   sleeps until the next step, holds no token
                    pause   sleeps with its token: the global limit, a 5xx, or `retry_after` isn't over
             lim    the object that it started with, or the one it had when it was refused
             ra     ticks until its `retry_after` is over
   s.lim[l]: into   the object that has replaced it, 0 = none
             timer  what it does, and in how many ticks.  quota: 1 s, which is short, so 0 ticks
   s.until:  _global_until *)
NoTimer == [what |-> "none", tm |-> None]
NoReply == [kind |-> "none", left |-> 0, retry |-> 0, reset |-> 0, win |-> 0]
Holds == {"sent", "back", "pause"}

RECURSIVE Now(_, _)
Now(st, l) == IF st.lim[l].into = 0 THEN l ELSE Now(st, st.lim[l].into)
Its(st, q) == Now(st, st.req[q].lim)
Queue(st, l) == {q \in Requests : st.req[q].pc = "wait" /\ Its(st, q) = l}

HasSteps(x) == Steps /\ x.exp # None /\ ~x.unsure
Count(x) == IF HasSteps(x) THEN [x EXCEPT !.rem = Limit - CeilDiv(x.exp, Step) - x.out] ELSE x
Available(x) == IF x.quota = None THEN x.rem ELSE Min(x.rem, x.quota)

\* Ratelimit._start_window: when the next step or the window ends
StartWindow(x) ==
    [x EXCEPT !.timer = [what |-> "window",
                         tm |-> IF HasSteps(x) THEN x.exp - Max(CeilDiv(x.exp, Step) - 1, 0) * Step ELSE x.exp]]

\* Ratelimit._wake: whoever was refused most often is next, and then whoever was called first
First(st, set) == CHOOSE q \in set : \A p \in set \ {q} :
    \/ st.req[q].refused > st.req[p].refused
    \/ st.req[q].refused = st.req[p].refused /\ q < p
RECURSIVE WakeN(_, _, _)
WakeN(st, l, n) == IF n <= 0 \/ Queue(st, l) = {} THEN st
                   ELSE WakeN([st EXCEPT !.req[First(st, Queue(st, l))].pc = "woken"], l, n - 1)
Wake(st, l) == WakeN(st, l, Available(st.lim[l]))
Set(st, l, x) == [st EXCEPT !.lim[l] = x]

\* Ratelimit.reset
Reset(st, l) ==
    LET x == st.lim[l]
    IN Wake(Set(st, l, [x EXCEPT !.exp = None, !.left = x.limit, !.rem = x.limit - x.out, !.unsure = FALSE,
                                 !.quota = IF x.unsure THEN 1 ELSE None,
                                 !.timer = IF x.unsure THEN [what |-> "quota", tm |-> 0] ELSE @]), l)

\* Ratelimit.release
Release(st, l, unused) ==
    LET x == [st.lim[l] EXCEPT !.out = @ - 1]
        y == IF HasSteps(x) THEN Count(x) ELSE IF unused /\ x.rem < x.left THEN [x EXCEPT !.rem = @ + 1] ELSE x
        st2 == IF HasSteps(x) \/ (unused /\ x.rem < x.left) THEN Wake(Set(st, l, y), l) ELSE Set(st, l, y)
    IN IF y.rem <= 0 /\ y.exp = None THEN Reset(st2, l) ELSE st2

Done(st, q) == [st EXCEPT !.req[q] = [@ EXCEPT !.pc = "done", !.lim = 1, !.tm = None, !.ra = 0, !.refused = 0, !.tries = 0,
                                               !.rep = NoReply]]
Exit(st, q, unused) == Done(Release(st, Its(st, q), unused), q)
Pause(st, q, ticks) == [st EXCEPT !.req[q].pc = "pause", !.req[q].tm = ticks, !.req[q].rep = NoReply]

\* The top of the loop in HTTPClient.request, with a token
Try(st, q) == IF st.req[q].ra > 0 THEN Pause(st, q, st.req[q].ra)
              ELSE IF st.until > 0 THEN Pause(st, q, st.until)
              ELSE [st EXCEPT !.req[q].pc = "sent", !.req[q].tm = None, !.req[q].rep = NoReply]

\* _RatelimitToken._take
TakeFrom(st, q, l) == Try([st EXCEPT !.lim[l].rem = @ - 1, !.lim[l].left = @ - 1, !.lim[l].out = @ + 1,
                                     !.lim[l].quota = IF @ = None THEN None ELSE @ - 1], q)
Acquire(st, q) == IF Available(st.lim[Its(st, q)]) > 0 THEN TakeFrom(st, q, Its(st, q))
                  ELSE [st EXCEPT !.req[q].pc = "wait", !.req[q].tm = None, !.req[q].rep = NoReply]

NewLimiter(n) == [into |-> 0, limit |-> n, rem |-> n, left |-> n, out |-> 0, exp |-> None, win |-> 0, quota |-> None,
                  unsure |-> FALSE, retry |-> FALSE, timer |-> NoTimer]

\* Ratelimit.merge_into.  Nobody looks at the numbers of a merged object again, so they become those of a new one.
Merge(st, from, to) ==
    LET x == st.lim[from]
        moved == [st EXCEPT !.lim[from] = [NewLimiter(1) EXCEPT !.into = to, !.retry = x.retry],
                            !.lim[to].out = @ + x.out, !.lim[to].rem = @ - x.out]
    IN IF "WakeNobody" \in Careless THEN moved ELSE Wake(moved, to)

\* Ratelimit.update.  A reply about a window that is over is ignored.
IsLate(x, rep) == rep.win < x.win \/ (rep.win = x.win /\ x.exp = None)
Update(st, l, rep) ==
    LET x == st.lim[l]
        next == x.win = 0 \/ x.exp = None \/ rep.win > x.win
        own == IF next THEN Limit - x.out ELSE x.rem + Limit - x.limit
        y == [x EXCEPT !.limit = Limit, !.rem = Min(own, rep.left), !.left = Min(IF next THEN Limit ELSE @, rep.left),
                       !.exp = IF next THEN rep.reset ELSE IF Steps THEN Max(@, rep.reset) ELSE Min(@, rep.reset),
                       !.win = rep.win, !.quota = None,
                       !.unsure = (@ /\ ~next) \/ rep.kind = "429"]
    IN IF IsLate(x, rep) THEN st ELSE Wake(Set(st, l, StartWindow(Count(y))), l)

-----------------------------------------------------------------------------
Step1(st) == s' = st /\ UNCHANGED <<srv, budget>>

\* Objects that nobody has used yet are all alike, so only the first of them is tried
IsNew(l) == /\ s.lim[l] \in {NewLimiter(1), NewLimiter(Limit)}
            /\ \A q \in Requests : s.req[q].pc \in {"new", "done"} \/ s.req[q].lim # l
            /\ \A k \in Limiters : s.lim[k].into # l
Usable(l) == s.lim[l].into = 0 /\ (IsNew(l) => \A k \in Limiters : k < l => ~IsNew(k))

Start(q) ==
    /\ s.req[q].pc = "new" /\ \A p \in Requests : p < q => s.req[p].pc # "new"
    /\ \E l \in Limiters : Usable(l) /\ Step1(Acquire([s EXCEPT !.req[q].lim = l], q))

Woken(q) == s.req[q].pc = "woken" /\ Step1(Acquire(s, q))

\* Discord handles a request
Arrive(q) ==
    /\ s.req[q].pc = "sent"
    /\ LET used == IF Steps THEN CeilDiv(srv.left, Step) ELSE IF srv.left = 0 THEN 0 ELSE srv.used
           left == IF Steps THEN srv.left + Step ELSE IF srv.left = 0 THEN Window ELSE srv.left
           win == IF srv.left = 0 THEN srv.win + 1 ELSE srv.win
           reply(r) == s' = [s EXCEPT !.req[q].pc = "back", !.req[q].rep = r]
       IN \/ /\ srv.glob > 0
             /\ reply([NoReply EXCEPT !.kind = "global", !.retry = srv.glob])
             /\ UNCHANGED <<srv, budget>>
          \/ /\ srv.glob = 0 /\ used < Limit
             /\ srv' = [srv EXCEPT !.used = used + 1, !.left = left, !.win = win]
             /\ \/ /\ reply([kind |-> "ok", left |-> Limit - used - 1, retry |-> 0, reset |-> left, win |-> win])
                   /\ UNCHANGED budget
                \/ /\ budget.faults > 0 /\ budget' = [budget EXCEPT !.faults = @ - 1]
                   /\ \E kind \in {"lost", "5xx"} : reply([NoReply EXCEPT !.kind = kind])
          \/ /\ srv.glob = 0 /\ used >= Limit
             /\ reply([kind |-> "429", left |-> 0, reset |-> srv.left, win |-> srv.win,
                       retry |-> IF Steps THEN srv.left + Step - Window ELSE srv.left])
             /\ UNCHANGED <<srv, budget>>
          \/ /\ srv.glob = 0 /\ budget.globals > 0 /\ budget' = [budget EXCEPT !.globals = @ - 1]
             /\ srv' = [srv EXCEPT !.glob = 2]
             /\ reply([NoReply EXCEPT !.kind = "global", !.retry = 2])

\* HTTPClient.request goes on with a reply, and _RatelimitToken.acquire_again
Handle(st0, q) ==
    LET rep == s.req[q].rep
        l == Its(st0, q)
        late == rep.kind \in {"ok", "429"} /\ IsLate(st0.lim[l], rep)
        st == IF rep.kind \in {"ok", "429"} THEN Update(st0, l, rep) ELSE st0
        last == s.req[q].tries + 1 >= MaxTries
        again == [st EXCEPT !.req[q].tries = @ + 1]
        unused == late \/ rep.kind = "429"
        given == [Release(st, l, unused) EXCEPT !.req[q].tries = @ + 1, !.req[q].refused = @ + 1]
    IN CASE rep.kind = "ok" -> Exit(st, q, late)
         [] rep.kind = "lost" -> Exit(st, q, FALSE)
         [] rep.kind = "5xx" -> Pause(again, q, 1)
         [] rep.kind = "global" -> Pause([again EXCEPT !.until = Max(@, rep.retry)], q, rep.retry)
         [] last -> Pause(again, q, rep.retry)
         [] OTHER ->
              IF Steps /\ Limit > 1 /\ s.req[q].refused = 0 /\ ~given.lim[l].retry
              THEN [given EXCEPT !.lim[l].retry = TRUE, !.req[q].pc = "retry", !.req[q].lim = l,
                                 !.req[q].tm = rep.retry, !.req[q].rep = NoReply]
              ELSE Acquire([given EXCEPT !.req[q].ra = rep.retry], q)

Reply(q) ==
    /\ s.req[q].pc = "back"
    /\ \/ Step1(Handle(s, q))
       \/ \E from, to \in Limiters : /\ from # to /\ Usable(from) /\ Usable(to)
                                     /\ Step1(Handle(Merge(s, from, to), q))

\* The sleeper gives the flag back to the object that it had, and takes a token from the one that there is now
RetryDone(q) ==
    /\ s.req[q].pc = "retry" /\ s.req[q].tm = 0
    /\ LET had == s.req[q].lim
       IN Step1(TakeFrom([s EXCEPT !.lim[had].retry = FALSE], q,
                         IF "SleeperStays" \in Careless THEN had ELSE Its(s, q)))

PauseDone(q) ==
    /\ s.req[q].pc = "pause" /\ s.req[q].tm = 0
    /\ Step1(IF s.req[q].tries >= MaxTries THEN Exit(s, q, FALSE) ELSE Try(s, q))

Timer(l) ==
    /\ s.lim[l].timer.tm = 0
    /\ LET x == [s.lim[l] EXCEPT !.timer = NoTimer]
       IN Step1(IF x.timer # s.lim[l].timer /\ s.lim[l].timer.what = "quota"
                THEN Wake(Set(s, l, [x EXCEPT !.quota = None]), l)
                ELSE IF x.exp \in {None, 0} THEN Reset(Set(s, l, x), l)
                ELSE Wake(Set(s, l, StartWindow(Count(x))), l))

Cancel(q) ==
    /\ budget.cancels > 0 /\ s.req[q].pc \notin {"new", "done"}
    /\ budget' = [budget EXCEPT !.cancels = @ - 1] /\ UNCHANGED srv
    /\ s' = CASE s.req[q].pc = "wait" -> Done(s, q)
              [] s.req[q].pc = "woken" -> Wake(Done(s, q), Its(s, q))
              [] s.req[q].pc = "retry" ->
                    Done(IF "KeepFlag" \in Careless THEN s ELSE [s EXCEPT !.lim[s.req[q].lim].retry = FALSE], q)
              [] OTHER -> Exit(s, q, FALSE)

Due == \/ \E q \in Requests : s.req[q].pc = "woken" \/ s.req[q].tm = 0
       \/ \E l \in Limiters : s.lim[l].timer.tm = 0
Tick ==
    /\ ~Due
    /\ \/ \E q \in Requests : s.req[q].tm > 0 \/ s.req[q].ra > 0
       \/ \E l \in Limiters : s.lim[l].timer.tm > 0
       \/ s.until > 0 \/ srv.left > 0 \/ srv.glob > 0
    /\ s' = [req |-> [q \in Requests |-> [s.req[q] EXCEPT !.tm = Dec(@), !.ra = Dec(@)]],
             lim |-> [l \in Limiters |-> [s.lim[l] EXCEPT !.exp = Dec(@), !.timer.tm = Dec(@)]],
             until |-> Dec(s.until)]
    /\ srv' = [srv EXCEPT !.left = Dec(@), !.glob = Dec(@), !.used = IF srv.left <= 1 THEN 0 ELSE @]
    /\ UNCHANGED budget

Init ==
    \* The limit is known, or this is the first request
    /\ \E cold \in BOOLEAN :
        s = [req |-> [q \in Requests |-> [pc |-> "new", lim |-> 1, tm |-> None, ra |-> 0, tries |-> 0, refused |-> 0,
                                          rep |-> NoReply]],
             lim |-> [l \in Limiters |-> NewLimiter(IF cold THEN 1 ELSE Limit)],
             until |-> 0]
    /\ srv \in {[left |-> 0, used |-> 0, win |-> 0, glob |-> 0], [left |-> Window, used |-> Limit, win |-> 1, glob |-> 0]}
    /\ budget = [cancels |-> Cancels, faults |-> Faults, globals |-> Globals]

Run(q) == Woken(q) \/ Arrive(q) \/ Reply(q) \/ RetryDone(q) \/ PauseDone(q)
Next == \/ \E q \in Requests : Start(q) \/ Run(q) \/ Cancel(q)
        \/ \E l \in Limiters : Timer(l)
        \/ Tick
Spec == /\ Init /\ [][Next]_vars
        /\ \A q \in Requests : WF_vars(Run(q))
        /\ \A l \in Limiters : WF_vars(Timer(l))
        /\ WF_vars(Tick)

-----------------------------------------------------------------------------
Live(l) == s.lim[l].into = 0

TypeOK == \A l \in Limiters : /\ s.lim[l].out \in 0..N /\ s.lim[l].exp \in None..Window
                              /\ s.lim[l].timer.what \in {"none", "window", "quota"}
                              /\ Live(l) \/ s.lim[l].timer = NoTimer

\* `outgoing` is exactly the number of requests that hold a token, also after a merge
TokensAreReturned == \A l \in Limiters : Live(l) =>
    s.lim[l].out = Cardinality({q \in Requests : s.req[q].pc \in Holds /\ Its(s, q) = l})

\* Something will wake whoever waits: the timer of the object, or a request that holds a token or will take one
NobodyIsStranded == \A l \in Limiters : Queue(s, l) # {} =>
    \/ s.lim[l].timer # NoTimer \/ s.lim[l].out > 0
    \/ \E q \in Requests : s.req[q].pc \in {"woken", "retry"} /\ Its(s, q) = l

\* Only a request that sleeps keeps others from using the next step
FlagHasOwner == \A l \in Limiters : s.lim[l].retry => \E q \in Requests : s.req[q].pc = "retry" /\ s.req[q].lim = l

\* Nobody waits forever
EveryRequestEnds == \A q \in Requests : (s.req[q].pc # "new") ~> (s.req[q].pc = "done")

\* Must fail: shows that the case in question is there.  A request sleeps, its object was merged, others
\* wait in the queue, and the global limit is on.
NeverMergedWhileAsleep == ~\E q \in Requests :
    /\ s.req[q].pc = "retry" /\ s.lim[s.req[q].lim].into # 0
    /\ Queue(s, Its(s, q)) # {} /\ s.until > 0
=============================================================================
