---------------------------- MODULE HttpRatelimit ----------------------------
(***************************************************************************)
(* One rate limit bucket of discord/http.py, the requests that use it, and *)
(* the global rate limit.  Models `Ratelimit` and `HTTPClient.request`.    *)
(*                                                                         *)
(* A task is one call of `HTTPClient.request`.  Python switches tasks only *)
(* at an `await` that suspends, so each action below is the code between   *)
(* two such points.                                                        *)
(*                                                                         *)
(* Time is counted in ticks.  Every timer is a countdown: 0 means "due",   *)
(* None (-1) means "no timer".  A tick passes only when no task can run:   *)
(* the code between two awaits takes microseconds, a window takes seconds. *)
(* Things that are due in the same tick run in any order.                  *)
(*                                                                         *)
(* `Fixed` is the set of bugs that count as repaired.  {} is the code as   *)
(* it is.                                                                  *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
    Tasks,
    Limit,        \* requests Discord allows per window
    Window,       \* length of a window, in ticks
    Fallback,     \* the 30 s wait in `acquire` when no window is known
    MaxTimeout,   \* max_ratelimit_timeout; 0 = not set
    MaxTries,     \* attempts per request (5 in the code)
    Cancels,      \* how many cancellations may happen
    Failures,     \* how many replies may be lost or be a 5xx or a sub-limit 429
    Globals,      \* how many times the global limit may be hit
    Starts,       \* which initial states to use, see Init
    Fixed

AllBugs == {"GlobalCancel", "GlobalOverlap", "GlobalIgnored", "GlobalRaises",
            "TimeoutIgnored", "TokensRefused", "InFlight", "StaleReset",
            "SleeperOwnsReset", "CancelSleeps", "DeadWaiter"}
ASSUME Fixed \subseteq AllBugs

None == -1
Fx(bug) == bug \in Fixed
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b

VARIABLES
    b,        \* the Ratelimit object, see Init
    task,     \* task -> its local state, see Idle
    gate,     \* _global_over.is_set()
    known,    \* ticks until the latest global limit the client was told about ends
    timers,   \* only with GlobalCancel fixed: the loop timers that open the gate
    srv,      \* Discord: used = requests counted, left = ticks to the window's end,
              \* glob = ticks to the end of the global limit
    budget,   \* faults that may still happen
    excused,  \* something happened that the client can't know about
    seen      \* names of bad events that happened

vars == <<b, task, gate, known, timers, srv, budget, excused, seen>>

Idle == [pc |-> "new", tm |-> None, resp |-> <<"none">>, tries |-> 0,
         err |-> FALSE, cancelled |-> FALSE]

(* Task states (pc)
   new      not called yet
   gate     waits for the global gate, before the bucket (the code as it is)
   gate2    waits for the global gate, holding a token (GlobalIgnored fixed)
   *Open    the gate's event was set; about to run
   wait     in `acquire`, waits for its future or a timeout
   wlock    in `acquire` > `_refresh`, waits for the _sleeping lock
   wref     in `acquire` > `_refresh`, sleeps, holds the lock
   flight   sent, waits for the reply
   backoff  sleeps before a retry (429 or 5xx)
   gback    sleeps because of a global 429
   xlock    in `__aexit__` > `_refresh`, waits for the lock
   xref     in `__aexit__` > `_refresh`, sleeps, holds the lock
   xsleep   in `__aexit__`, sleeps (SleeperOwnsReset fixed)
   done     finished *)
HoldsToken == {"gate2", "gate2Open", "flight", "backoff", "gback"}
Waiting    == {"wait", "wlock", "wref"}
Exiting    == {"xlock", "xref", "xsleep"}
Suspended  == {"gate", "gateOpen"} \cup HoldsToken \cup Waiting \cup Exiting

-----------------------------------------------------------------------------
(* The Ratelimit object: pure functions on the record b *)

\* Ratelimit.reset
Reset(x) == [x EXCEPT !.rem = x.limit - x.out, !.exp = None, !.ra = 0, !.dirty = FALSE]

\* Ratelimit._wake.  `how` is "woken" (set_result) or "raised" (set_exception).
RECURSIVE WakeN(_, _, _, _)
WakeN(x, count, how, awaken) ==
    IF x.pend = <<>> THEN x
    ELSE LET f    == Head(x.pend)
             live == x.fut[f] = "pending"
             y    == [x EXCEPT !.pend = Tail(x.pend), !.fut[f] = IF live THEN how ELSE "none"]
             n    == IF live THEN awaken + 1 ELSE awaken
         IN IF n >= count THEN y ELSE WakeN(y, count, how, n)
Wake(x, count, how) == WakeN(x, count, how, 0)

\* Ratelimit._wake_next: `_wake(1)`, the same loop
WakeNext(x) == Wake(x, 1, "woken")

\* Ratelimit.update
Update(x, h) ==
    LET rem == IF Fx("InFlight") THEN Min(h.rem, x.rem + Limit - x.limit)
               ELSE IF x.dirty THEN Min(h.rem, Limit - x.out)
               ELSE h.rem
        exp == IF Fx("StaleReset") THEN Max(x.exp, h.reset) ELSE h.reset
    IN [x EXCEPT !.limit = Limit, !.rem = rem, !.dirty = TRUE, !.exp = exp, !.ra = exp]

\* The proposed design: one function ends a window, whoever notices first
WindowOver(x) == LET z == Reset(x) IN Wake(z, z.rem, "woken")

TooLong(ticks) == MaxTimeout > 0 /\ ticks > MaxTimeout

-----------------------------------------------------------------------------
(* What one step of a task produces: the new bucket, the task's new local state, *)
(* and bad events.                                                               *)

R(x, k, e) == [b |-> x, k |-> k, e |-> e]
Done(x, k, e) == R(x, [k EXCEPT !.pc = "done", !.tm = None, !.resp = <<"none">>, !.tries = 0, !.err = FALSE], e)

\* The top of the retry loop in HTTPClient.request: send an attempt.
\* With GlobalIgnored fixed the gate is checked here, not before the bucket.
Attempt(x, k, open) ==
    IF Fx("GlobalIgnored") /\ ~open
    THEN R(x, [k EXCEPT !.pc = "gate2", !.tm = None], {})
    ELSE R(x, [k EXCEPT !.pc = "flight", !.tm = None, !.resp = <<"none">>],
           IF known > 0 /\ srv.glob > 0 THEN {"sent during a known global limit"} ELSE {})

\* The timeout of asyncio.wait in Ratelimit.acquire.  With SleeperOwnsReset fixed there is none.
WaitTime(x) == IF Fx("SleeperOwnsReset") THEN None ELSE IF x.exp # None THEN x.exp ELSE Fallback

\* The `while self.remaining <= 0` loop of Ratelimit.acquire, from its top
TryTake(t, x, k) ==
    IF x.rem > 0
    THEN Attempt([x EXCEPT !.rem = @ - 1, !.out = @ + 1, !.fut[t] = "none"], k, gate)
    ELSE IF Fx("TokensRefused") /\ x.exp # None /\ TooLong(x.exp)
    THEN Done([x EXCEPT !.fut[t] = "none"], k, {})
    ELSE R([x EXCEPT !.pend = Append(@, t), !.fut[t] = "pending"],
           [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})

\* Ratelimit.acquire, from the start
Acquire(t, x0, k) ==
    LET x == IF x0.exp # 0 THEN x0
             ELSE IF Fx("SleeperOwnsReset") THEN WindowOver(x0) ELSE Reset(x0)
    IN IF ~Fx("TokensRefused") /\ x.exp # None /\ TooLong(x.exp)
       THEN Done(x, k, IF x.rem > 0 THEN {"refused although tokens were left"} ELSE {})
       ELSE TryTake(t, x, k)

\* The `except` block of Ratelimit.acquire
LeaveQueue(t, x) ==
    IF x.fut[t] = "pending"
    THEN IF Fx("DeadWaiter")
         THEN [x EXCEPT !.fut[t] = "none", !.pend = SelectSeq(@, LAMBDA u : u # t)]
         ELSE [x EXCEPT !.fut[t] = "cancelled"]
    ELSE LET y == [x EXCEPT !.fut[t] = "none"]
         IN IF y.rem > 0 THEN WakeNext(y) ELSE y

\* Ratelimit.acquire, after asyncio.wait or _refresh returned
AfterWait(t, x, k) ==
    CASE x.fut[t] = "pending" -> R(x, [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})
      [] x.fut[t] = "raised" /\ Fx("TimeoutIgnored") -> Done(LeaveQueue(t, x), k, {})
      [] OTHER -> TryTake(t, x, k)

\* Ratelimit._refresh, after `async with self._sleeping`
FinishRefresh(t, x0, k, who, err) ==
    LET x == [x0 EXCEPT !.lock = "free"]
        how == IF err THEN "raised" ELSE "woken"
        y == IF err /\ Fx("TimeoutIgnored") THEN Wake(x, Len(x.pend), "raised")
             ELSE LET z == Reset(x) IN Wake(z, z.rem, how)
    IN IF who = "x" THEN Done(y, k, {}) ELSE AfterWait(t, y, [k EXCEPT !.err = FALSE])

\* Ratelimit._refresh, once it has the lock.  sleep(0) still suspends once.
HaveLock(t, x, k, who, err) ==
    IF err THEN FinishRefresh(t, x, k, who, err)
    ELSE R([x EXCEPT !.lock = t], [k EXCEPT !.pc = who \o "ref", !.tm = x.ra], {})

\* Ratelimit._refresh, from the start
Refresh(t, x, k, who) ==
    LET err == TooLong(x.ra)
    IN IF x.lock = "free" /\ x.lockq = <<>>
       THEN HaveLock(t, x, k, who, err)
       ELSE R([x EXCEPT !.lockq = Append(@, t)],
              [k EXCEPT !.pc = who \o "lock", !.tm = None, !.err = err], {})

\* The last branch of Ratelimit.__aexit__.  The code as it is gives the exception to
\* those who could have a token.  Fixed: the others get it, they'd wait too long.
WakeTokens(x, tokens) ==
    IF ~TooLong(x.ra) THEN Wake(x, tokens, "woken")
    ELSE IF ~Fx("TimeoutIgnored") THEN Wake(x, tokens, "raised")
    ELSE LET y == Wake(x, tokens, "woken") IN Wake(y, Len(y.pend), "raised")

\* Ratelimit.__aexit__.  `cancel`: it runs because of a CancelledError.
Exit(t, x0, k0, cancel, ev) ==
    LET x == [x0 EXCEPT !.out = @ - 1]
        k == [k0 EXCEPT !.resp = <<"none">>, !.tm = None, !.cancelled = cancel]
        tokens == IF Fx("InFlight") THEN x.rem ELSE x.rem - x.out
        E(r) == [r EXCEPT !.e = @ \cup ev]
    IN IF Fx("SleeperOwnsReset")
       THEN \* the proposed design: a loop timer ends the window, see WindowTimer
            IF tokens > 0 THEN Done(WakeTokens(x, tokens), k, ev)
            ELSE IF x.exp = None THEN Done(WindowOver(x), k, ev)
            ELSE IF TooLong(x.exp)
            THEN IF Fx("TimeoutIgnored") THEN Done(Wake(x, Len(x.pend), "raised"), k, ev)
                 ELSE LET z == Reset(x) IN Done(Wake(z, z.rem, "raised"), k, ev)
            ELSE IF cancel /\ Fx("CancelSleeps") THEN Done(x, k, ev)
            ELSE R(x, [k EXCEPT !.pc = "xsleep", !.tm = x.exp], ev)
       ELSE \* the code as it is
            IF x.lock # "free" THEN Done(x, k, ev)
            ELSE IF tokens <= 0
            THEN IF cancel /\ Fx("CancelSleeps") /\ x.exp > 0 THEN Done(x, k, ev)
                 ELSE E(Refresh(t, x, k, "x"))
            ELSE Done(WakeTokens(x, tokens), k, ev)

-----------------------------------------------------------------------------
Put(t, r) == /\ b' = r.b
             /\ task' = [task EXCEPT ![t] = r.k]
             /\ seen' = seen \cup r.e

\* asyncio.Event.set wakes everybody who waits for the gate
OpenGate(tk) == [u \in Tasks |->
    CASE tk[u].pc = "gate"  -> [tk[u] EXCEPT !.pc = "gateOpen"]
      [] tk[u].pc = "gate2" -> [tk[u] EXCEPT !.pc = "gate2Open"]
      [] OTHER -> tk[u]]

\* HTTPClient.request, up to its first real await
Start(t) ==
    /\ task[t].pc = "new"
    /\ IF ~gate /\ ~Fx("GlobalIgnored")
       THEN Put(t, R(b, [task[t] EXCEPT !.pc = "gate"], {}))
       ELSE Put(t, Acquire(t, b, task[t]))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* `await self._global_over.wait()` returns.  The code as it is doesn't look again.
PassGate(t) ==
    /\ \/ task[t].pc = "gateOpen" /\ Put(t, Acquire(t, b, task[t]))
       \/ task[t].pc = "gate2Open" /\ Put(t, Attempt(b, task[t], gate))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* Ratelimit.acquire: the future was set
Woken(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] # "pending"
    /\ Put(t, AfterWait(t, b, task[t]))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* Ratelimit.acquire: asyncio.wait timed out, so call _refresh
WaitTimeout(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] = "pending" /\ task[t].tm = 0
    /\ Put(t, Refresh(t, b, task[t], "w"))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* asyncio.Lock hands _sleeping to the first in its queue
GetLock(t) ==
    /\ b.lock = "free" /\ b.lockq # <<>> /\ Head(b.lockq) = t
    /\ Put(t, HaveLock(t, [b EXCEPT !.lockq = Tail(@)], task[t],
                       IF task[t].pc = "wlock" THEN "w" ELSE "x", task[t].err))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* Ratelimit._refresh: its sleep is over
RefreshDone(t) ==
    /\ task[t].pc \in {"wref", "xref"} /\ task[t].tm = 0
    /\ Put(t, FinishRefresh(t, b, task[t], IF task[t].pc = "wref" THEN "w" ELSE "x", FALSE))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* The proposed design: __aexit__ slept until the window ended.  Nobody depends on it.
ExitSleepDone(t) ==
    /\ task[t].pc = "xsleep" /\ task[t].tm = 0
    /\ Put(t, Done(b, task[t], {}))
    /\ UNCHANGED <<gate, known, timers, srv, budget, excused>>

\* The proposed design: loop.call_at(self.expires, ...), armed by `update`
WindowTimer ==
    /\ Fx("SleeperOwnsReset") /\ b.exp = 0
    /\ b' = WindowOver(b)
    /\ UNCHANGED <<task, gate, known, timers, srv, budget, excused, seen>>

\* HTTPClient.request: a reply arrives, or the attempt fails
Receive(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] # "none"
    /\ LET k == task[t]
           what == k.resp[1]
           again == [k EXCEPT !.resp = <<"none">>, !.tries = @ + 1]
       IN
       CASE what = "ok" ->
              /\ Put(t, Exit(t, Update(b, [rem |-> k.resp[2], reset |-> k.resp[3]]), k, FALSE, {}))
              /\ UNCHANGED <<gate, known, timers>>
         [] what = "error" ->      \* an exception, or a status that isn't retried
              /\ Put(t, Exit(t, b, k, FALSE, {}))
              /\ UNCHANGED <<gate, known, timers>>
         [] what = "retry" ->      \* 5xx or connection reset
              /\ Put(t, R(b, [again EXCEPT !.pc = "backoff", !.tm = 1], {}))
              /\ UNCHANGED <<gate, known, timers>>
         [] what = "429" ->
              /\ IF TooLong(k.resp[2])
                 THEN Put(t, Exit(t, b, k, FALSE, {}))
                 ELSE Put(t, R(b, [again EXCEPT !.pc = "backoff", !.tm = k.resp[2]], {}))
              /\ UNCHANGED <<gate, known, timers>>
         [] what = "global" ->
              IF TooLong(k.resp[2]) /\ ~Fx("GlobalRaises")
              THEN /\ Put(t, Exit(t, b, k, FALSE, {"RateLimited raised for a global limit"}))
                   /\ known' = Max(known, k.resp[2])
                   /\ UNCHANGED <<gate, timers>>
              ELSE /\ Put(t, R(b, [again EXCEPT !.pc = "gback", !.tm = k.resp[2]], {}))
                   /\ gate' = FALSE
                   /\ known' = Max(known, k.resp[2])
                   /\ timers' = IF Fx("GlobalCancel") THEN timers \cup {k.resp[2]} ELSE timers
    /\ UNCHANGED <<srv, budget, excused>>

\* HTTPClient.request: the sleep after a 429 or 5xx is over.
\* After the last attempt the error is raised.
BackoffDone(t) ==
    /\ task[t].pc \in {"backoff", "gback"} /\ task[t].tm = 0
    /\ LET opens == /\ task[t].pc = "gback" /\ ~Fx("GlobalCancel")
                    /\ Fx("GlobalOverlap") => known <= 0
           r == IF task[t].tries >= MaxTries THEN Exit(t, b, task[t], FALSE, {})
                ELSE Attempt(b, task[t], gate \/ opens)
           tk == [task EXCEPT ![t] = r.k]
       IN /\ b' = r.b
          /\ seen' = seen \cup r.e
          /\ gate' = (gate \/ opens)
          /\ task' = IF opens THEN OpenGate(tk) ELSE tk
    /\ UNCHANGED <<known, timers, srv, budget, excused>>

\* The proposed design: loop.call_later(retry_after, ...) opens the gate
GateTimer ==
    /\ 0 \in timers
    /\ timers' = timers \ {0}
    /\ IF Fx("GlobalOverlap") /\ known > 0
       THEN UNCHANGED <<gate, task>>
       ELSE gate' = TRUE /\ task' = OpenGate(task)
    /\ UNCHANGED <<b, known, srv, budget, excused, seen>>

-----------------------------------------------------------------------------
(* Discord and the network *)

\* Discord counts a request in the current window, or opens a new window
Counted == IF srv.left = 0 THEN [srv EXCEPT !.used = 1, !.left = Window]
           ELSE [srv EXCEPT !.used = @ + 1]
HasRoom == srv.left = 0 \/ srv.used < Limit

Reply(t, r) == task' = [task EXCEPT ![t].resp = r]

\* Discord handles a request.  The reply may arrive much later and out of order.
Handle(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ IF srv.glob > 0
       THEN Reply(t, <<"global", srv.glob>>) /\ UNCHANGED <<srv, seen>>
       ELSE IF HasRoom
       THEN /\ srv' = Counted
            /\ Reply(t, <<"ok", Limit - Counted.used, Counted.left>>)
            /\ UNCHANGED seen
       ELSE /\ Reply(t, <<"429", srv.left>>)
            /\ seen' = IF excused THEN seen ELSE seen \cup {"429 the client could foresee"}
            /\ UNCHANGED srv
    /\ UNCHANGED <<b, gate, known, timers, budget, excused>>

\* If Discord counts a request but its headers never arrive, the client can't
\* know when that window ends, unless another reply of the window already told it.
Blind(s) == b.exp < s.left

\* A reply without rate limit headers: lost, 5xx, or a sub-limit 429
Fail(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.failures > 0
    /\ budget' = [budget EXCEPT !.failures = @ - 1]
    /\ \E r \in {<<"error">>, <<"retry">>, <<"429", 1>>} : Reply(t, r)
    /\ \/ UNCHANGED <<srv, excused>>
       \/ /\ HasRoom /\ srv.glob = 0
          /\ srv' = Counted
          \* a retry is a second request on one token: the code retries on purpose
          /\ excused' = (excused \/ Blind(srv') \/ task'[t].resp[1] # "error")
    /\ UNCHANGED <<b, gate, known, timers, seen>>

\* The bot as a whole hits the global limit
GlobalHit(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.globals > 0
    /\ budget' = [budget EXCEPT !.globals = @ - 1]
    /\ \E d \in 1..2 :
        /\ d > srv.glob
        /\ srv' = [srv EXCEPT !.glob = d]
        /\ Reply(t, <<"global", d>>)
    /\ UNCHANGED <<b, gate, known, timers, excused, seen>>

\* task.cancel(), for example by asyncio.wait_for, at any await that suspends
Cancel(t) ==
    /\ task[t].pc \in Suspended
    /\ budget.cancels > 0
    /\ budget' = [budget EXCEPT !.cancels = @ - 1]
    /\ LET k == [task[t] EXCEPT !.cancelled = TRUE]
           pc == k.pc
           free == [b EXCEPT !.lock = IF @ = t THEN "free" ELSE @,
                             !.lockq = SelectSeq(@, LAMBDA u : u # t)]
       IN CASE pc \in {"gate", "gateOpen"} -> Put(t, Done(b, k, {}))
            [] pc \in Waiting -> Put(t, Done(LeaveQueue(t, free), k, {}))
            [] pc \in Exiting -> Put(t, Done(free, k, {}))
            [] OTHER -> Put(t, Exit(t, b, k, TRUE, {}))
    \* a request that is cancelled in flight may have reached Discord: then its
    \* headers are lost
    /\ \/ /\ UNCHANGED srv
          /\ excused' = (excused \/ (Blind(srv) /\ task[t].resp[1] = "ok"))
       \/ /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
          /\ HasRoom /\ srv.glob = 0
          /\ srv' = Counted
          /\ excused' = (excused \/ Blind(srv'))
    /\ UNCHANGED <<gate, known, timers>>

-----------------------------------------------------------------------------
(* Time *)

Due == \/ \E t \in Tasks : \/ task[t].tm = 0
                           \/ task[t].pc \in {"gateOpen", "gate2Open"}
                           \/ task[t].pc = "wait" /\ b.fut[t] # "pending"
       \/ b.lock = "free" /\ b.lockq # <<>>
       \/ 0 \in timers
       \/ Fx("SleeperOwnsReset") /\ b.exp = 0

Dec(n) == IF n > 0 THEN n - 1 ELSE n

\* A request waits for a token although one is there, or could be
Overdue == /\ \E t \in Tasks : task[t].pc \in Waiting
           /\ b.rem > 0 \/ b.exp = 0 \/ (b.exp = None /\ b.out = 0)

Tick ==
    /\ ~Due
    /\ \/ \E t \in Tasks : task[t].tm > 0
       \/ b.exp > 0 \/ known > 0 \/ timers # {} \/ srv.left > 0 \/ srv.glob > 0
    /\ b' = [b EXCEPT !.exp = Dec(@)]
    /\ task' = [t \in Tasks |-> [task[t] EXCEPT !.tm = Dec(@)]]
    /\ known' = Dec(known)
    /\ timers' = {n - 1 : n \in timers}
    /\ srv' = [used |-> IF srv.left <= 1 THEN 0 ELSE srv.used,
               left |-> Dec(srv.left), glob |-> Dec(srv.glob)]
    /\ seen' = seen
         \cup (IF Overdue THEN {"waited although a token was free"} ELSE {})
         \cup (IF \E t \in Tasks : task[t].cancelled /\ task[t].pc # "done"
               THEN {"kept sleeping after cancellation"} ELSE {})
         \cup (IF MaxTimeout > 0 /\ b.exp > MaxTimeout /\ \E t \in Tasks : task[t].pc \in Waiting
               THEN {"waited for longer than the maximum"} ELSE {})
    /\ UNCHANGED <<gate, budget, excused>>

-----------------------------------------------------------------------------
Bucket(limit, rem, exp) ==
    [limit |-> limit, rem |-> rem, out |-> 0, ra |-> Max(exp, 0), exp |-> exp,
     dirty |-> exp # None, pend |-> <<>>, fut |-> [t \in Tasks |-> "none"],
     lock |-> "free", lockq |-> <<>>]

(* cold  the first request ever: the limit isn't known yet
   warm  the limit is known, no window is open
   mid   one earlier request was answered; its window ends in one tick *)
Init ==
    /\ \/ "cold" \in Starts /\ b = Bucket(1, 1, None) /\ srv = [used |-> 0, left |-> 0, glob |-> 0]
       \/ "warm" \in Starts /\ b = Bucket(Limit, Limit, None) /\ srv = [used |-> 0, left |-> 0, glob |-> 0]
       \/ "mid" \in Starts /\ b = Bucket(Limit, Limit - 1, 1) /\ srv = [used |-> 1, left |-> 1, glob |-> 0]
    /\ task = [t \in Tasks |-> Idle]
    /\ gate = TRUE /\ known = 0 /\ timers = {}
    /\ budget = [cancels |-> Cancels, failures |-> Failures, globals |-> Globals]
    /\ excused = FALSE /\ seen = {}

\* What the event loop does for task t
Run(t) == \/ PassGate(t) \/ Woken(t) \/ WaitTimeout(t) \/ GetLock(t)
          \/ RefreshDone(t) \/ ExitSleepDone(t) \/ BackoffDone(t)

Next == \/ \E t \in Tasks : \/ Start(t) \/ Run(t) \/ Receive(t)
                            \/ Handle(t) \/ Fail(t) \/ GlobalHit(t) \/ Cancel(t)
        \/ WindowTimer \/ GateTimer \/ Tick

\* The event loop runs what is due, time passes, and every request sent is
\* answered at some point (aiohttp's own timeout turns silence into an error).
\* Nothing says that a request must be started, fail or be cancelled.
Fairness == /\ \A t \in Tasks : WF_vars(Run(t)) /\ WF_vars(Receive(t)) /\ WF_vars(Handle(t))
            /\ WF_vars(WindowTimer) /\ WF_vars(GateTimer) /\ WF_vars(Tick)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ b.limit \in {1, Limit} /\ b.rem \in -Cardinality(Tasks)..Limit
    /\ b.out \in 0..Cardinality(Tasks) /\ b.exp \in None..Window /\ b.ra \in 0..Window
    /\ \A i \in 1..Len(b.pend) : b.fut[b.pend[i]] \in {"pending", "cancelled"}
    /\ gate \in BOOLEAN /\ known \in 0..2 /\ srv.used \in 0..Limit

\* `outgoing` is exactly the number of requests that hold a token: none leaks
TokensAreReturned == b.out = Cardinality({t \in Tasks : task[t].pc \in HoldsToken})

\* the _sleeping lock is held only by a request that sleeps on it
LockIsHeldBySleeper == b.lock # "free" => task[b.lock].pc \in {"wref", "xref"}

NoForeseeable429       == "429 the client could foresee" \notin seen
NoSendDuringGlobal     == "sent during a known global limit" \notin seen
NoIdleTokens           == "waited although a token was free" \notin seen
CancelIsPrompt         == "kept sleeping after cancellation" \notin seen
GlobalNeverRaises      == "RateLimited raised for a global limit" \notin seen
RefusedOnlyWhenEmpty   == "refused although tokens were left" \notin seen
NoWaitBeyondMaximum    == "waited for longer than the maximum" \notin seen

\* when nobody uses the bucket, its queue is empty, so is_inactive() can be true
IdleBucketIsClean == (\A t \in Tasks : task[t].pc \in {"new", "done"}) => b.pend = <<>>

\* nobody waits forever
EveryRequestEnds == \A t \in Tasks : (task[t].pc # "new") ~> (task[t].pc = "done")

Symmetry == Permutations(Tasks)
=============================================================================
