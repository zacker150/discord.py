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
    Careless,     \* mistakes a fix could make, see AllMistakes; {} is the proposed design
    Fixed

AllBugs == {"GlobalCancel", "GlobalOverlap", "GlobalIgnored", "GlobalRaises",
            "TimeoutIgnored", "TokensRefused", "InFlight", "StaleReset",
            "SleeperOwnsReset", "CancelSleeps",
            "LimitHeaderLost", "RetryBeforeReset", "EndlessDelay", "ResetErrno"}
AllMistakes == {"RetryAnyReset", "KeepToken", "KeepLock", "OneLongWindow", "RoundedIsLate",
                "WakeJudgesDelay"}
ASSUME Fixed \subseteq AllBugs /\ Careless \subseteq AllMistakes

None == -1
Inf  == 99      \* a time that isn't a finite number; it never passes
Fx(bug) == bug \in Fixed
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b

VARIABLES
    b,        \* the Ratelimit object, see Init
    task,     \* task -> its local state, see Idle
    gate,     \* _global_over.is_set()
    known,    \* ticks until the latest global limit the client was told about ends
    until,    \* only with GlobalCancel fixed, instead of the gate: _global_until
    srv,      \* Discord: used = requests counted, left = ticks to the window's end,
              \* win = the window's number, glob = ticks to the end of the global limit,
              \* edge = a window ended in this tick
    budget,   \* faults that may still happen
    excused,  \* something happened that the client can't know about
    seen      \* names of bad events that happened

vars == <<b, task, gate, known, until, srv, budget, excused, seen>>

Idle == [pc |-> "new", tm |-> None, resp |-> <<"none">>, tries |-> 0,
         err |-> FALSE, cancelled |-> FALSE]

(* Task states (pc)
   new      not called yet
   gate     waits for the global limit, before the bucket (the code as it is)
   gate2    waits for the global limit, holding a token (GlobalIgnored fixed)
   *Open    the gate's event was set; about to run (GlobalCancel not fixed)
   wait     in `acquire`, waits for its future or a timeout
   wlock    in `acquire` > `_refresh`, waits for the _sleeping lock
   wref     in `acquire` > `_refresh`, sleeps, holds the lock
   flight   sent, waits for the reply's headers
   body     has the headers, reads the body
   backoff  sleeps before a retry (429 or 5xx)
   gback    sleeps because of a global 429
   xlock    in `__aexit__` > `_refresh`, waits for the lock
   xref     in `__aexit__` > `_refresh`, sleeps, holds the lock
   xsleep   in `__aexit__`, sleeps (SleeperOwnsReset fixed, CancelSleeps not)
   done     finished

   Replies (resp)
   none                      not there yet
   ok, rem, reset, win       rem and reset: the bucket headers.  win: which window they are about.
                             The client compares X-RateLimit-Reset and -Reset-After for that.
                             0 = it can't tell.  Negative: the window began just when the last one
                             ended.  Discord rounds its times, so it can seem to begin earlier.
   429, retry, rem, reset, win   retry: retry_after in the body; rem = None: no bucket headers
   global, retry             a 429 for the whole bot
   5xx, rem, reset, win
   reset, known, safe        connection reset.  known: the errno is 54 or 10054.
                             safe: the method is GET or DELETE
   error                     anything that is never retried *)
HoldsToken == {"gate2", "gate2Open", "flight", "body", "backoff", "gback"}
Waiting    == {"wait", "wlock", "wref"}
Exiting    == {"xlock", "xref", "xsleep"}
Suspended  == {"gate", "gateOpen"} \cup HoldsToken \cup Waiting \cup Exiting

-----------------------------------------------------------------------------
(* The Ratelimit object: pure functions on the record b *)

\* Ratelimit.reset
Reset(x) == [x EXCEPT !.rem = x.limit - x.out, !.exp = None, !.ra = 0, !.dirty = FALSE]

\* Ratelimit._wake: set the futures of the first `count` waiters.  It looks at the
\* count after the first one, so it always wakes one.
RECURSIVE WakeN(_, _, _)
WakeN(x, count, awaken) ==
    IF x.pend = <<>> THEN x
    ELSE LET f    == Head(x.pend)
             live == x.fut[f] = "pending"
             y    == [x EXCEPT !.pend = Tail(x.pend), !.fut[f] = IF live THEN "woken" ELSE "none"]
             n    == IF live THEN awaken + 1 ELSE awaken
         IN IF n >= count THEN y ELSE WakeN(y, count, n)
Wake(x, count) == WakeN(x, count, 0)

\* Ratelimit._wake_next: `_wake(1)`, the same loop
WakeNext(x) == Wake(x, 1)

TooLong(ticks) == MaxTimeout > 0 /\ ticks > MaxTimeout

\* The proposed design: wake one waiter per token.  If the window is too long to
\* wait for, wake everybody: who finds no token raises RateLimited.
\* Mistake: a request needn't wait while a token is left, so it looks like a short wait.
WakeUp(x) == LET long == TooLong(x.exp) /\ ("WakeJudgesDelay" \in Careless => x.rem <= 0)
                 n == IF Fx("TimeoutIgnored") /\ long THEN Len(x.pend) ELSE x.rem
             IN IF n > 0 THEN Wake(x, n) ELSE x

\* The proposed design: one function ends a window, whoever notices first
WindowOver(x) == WakeUp(Reset(x))

\* Only these two fixes use the number of a window.  Without them it stays the same.
Numbers == Fx("InFlight") /\ Fx("StaleReset")

\* The proposed design compares the window of a reply with the last known one.
\* InFlight and StaleReset need that.  Without it (mistake), the tokens used in the
\* last window also count in the next one.
Compares == Numbers /\ "OneLongWindow" \notin Careless

\* Ratelimit.update.  w0: the window that the reply is about, see `win` above
Update(x, hrem, hreset, w0) ==
    LET w == IF w0 < 0 THEN -w0 ELSE w0
        reset == IF Fx("EndlessDelay") /\ hreset = Inf THEN 0 ELSE hreset
        own == x.rem + Limit - x.limit
        knows == Compares /\ w # 0 /\ x.win # 0
        \* the times say that the reply's window began after the known one ended
        after == IF w0 < 0 THEN w > x.win + 1 ELSE w > x.win
        \* The reply's window is over: our timer ended it, or a later one is known.
        \* Mistake: without the timer, a window that seems to begin too early is late.
        over == knows /\ (w < x.win \/ (x.exp = None /\ (w = x.win \/ ("RoundedIsLate" \in Careless /\ ~after))))
        newer == knows /\ (after \/ (x.exp = None /\ w > x.win))
        rem == IF newer THEN Min(hrem, Limit - x.out)
               ELSE IF Fx("InFlight") THEN Min(hrem, own)
               ELSE IF x.dirty THEN Min(hrem, Limit - x.out)
               ELSE hrem
        \* The same window: the fastest reply knows its end best.  If the reply names a
        \* later end, then so much is added to the known one.  That is never less than `reset`.
        exp == IF newer \/ (knows /\ w > x.win) THEN reset
               ELSE IF knows THEN Min(x.exp, reset)
               ELSE IF Fx("StaleReset") THEN Max(x.exp, reset) ELSE reset
        \* If the new window wasn't noticed, the client holds back tokens for once
        kept == IF w = x.win THEN x.kept ELSE IF newer \/ ~Compares THEN 0 ELSE Limit
        y == [x EXCEPT !.limit = Limit, !.rem = rem, !.dirty = TRUE, !.exp = exp, !.ra = exp,
                       !.win = w, !.kept = kept]
    IN IF over THEN [x EXCEPT !.kept = Min(@ + 1, Limit)]
       ELSE IF Fx("SleeperOwnsReset") THEN WakeUp(y) ELSE y

\* The headers of a reply, as HTTPClient.request uses them.  The code as it is
\* skips those of a 429, although they can say that the bucket is empty.
Record(x, resp) ==
    CASE resp[1] = "ok" -> Update(x, resp[2], resp[3], resp[4])
      [] resp[1] = "5xx" /\ resp[2] # None -> Update(x, resp[2], resp[3], resp[4])
      [] resp[1] = "429" /\ resp[3] = 0 /\ Fx("LimitHeaderLost") -> Update(x, 0, resp[4], resp[5])
      [] OTHER -> x

-----------------------------------------------------------------------------
(* What one step of a task produces: the new bucket, the task's new local state, *)
(* and bad events.                                                               *)

R(x, k, e) == [b |-> x, k |-> k, e |-> e]
Done(x, k, e) == R(x, [k EXCEPT !.pc = "done", !.tm = None, !.resp = <<"none">>, !.tries = 0, !.err = FALSE], e)

\* Is the global limit over, as far as the client knows?  With GlobalCancel fixed it
\* compares the time.  Whoever has to wait sleeps, and then looks again.
IsOpen == IF Fx("GlobalCancel") THEN until <= 0 ELSE gate
GateSleep == IF Fx("GlobalCancel") THEN until ELSE None

\* The top of the retry loop in HTTPClient.request: send an attempt.
\* With GlobalIgnored fixed the gate is checked here, not before the bucket.
Attempt(x, k, open) ==
    IF Fx("GlobalIgnored") /\ ~open
    THEN R(x, [k EXCEPT !.pc = "gate2", !.tm = GateSleep], {})
    ELSE R(x, [k EXCEPT !.pc = "flight", !.tm = None, !.resp = <<"none">>],
           IF known > 0 /\ srv.glob > 0 THEN {"sent during a known global limit"} ELSE {})

\* The timeout of asyncio.wait in Ratelimit.acquire.  With SleeperOwnsReset fixed there is none.
WaitTime(x) == IF Fx("SleeperOwnsReset") THEN None ELSE IF x.exp # None THEN x.exp ELSE Fallback

\* The `while self.remaining <= 0` loop of Ratelimit.acquire, from its top
TryTake(t, x, k) ==
    IF x.rem > 0
    THEN Attempt([x EXCEPT !.rem = @ - 1, !.out = @ + 1, !.fut[t] = "none"], k, IsOpen)
    ELSE IF Fx("TokensRefused") /\ x.exp # None /\ TooLong(x.exp)
    THEN Done([x EXCEPT !.fut[t] = "none"], k, {})
    ELSE R([x EXCEPT !.pend = Append(@, t), !.fut[t] = "pending"],
           [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})

\* Ratelimit.acquire, from the start
Acquire(t, x0, k) ==
    LET x == IF x0.exp # 0 \/ Fx("SleeperOwnsReset") THEN x0 ELSE Reset(x0)
    IN IF ~Fx("TokensRefused") /\ x.exp # None /\ TooLong(x.exp)
       THEN Done(x, k, IF x.rem > 0 THEN {"refused although tokens were left"} ELSE {})
       ELSE TryTake(t, x, k)

\* The `except` block of Ratelimit.acquire
LeaveQueue(t, x) ==
    IF x.fut[t] = "pending"
    THEN [x EXCEPT !.fut[t] = "cancelled"]    \* it stays in the queue until the next _wake
    ELSE LET y == [x EXCEPT !.fut[t] = "none"]
         IN IF y.rem > 0 THEN WakeNext(y) ELSE y

\* Ratelimit.acquire, after asyncio.wait or _refresh returned
AfterWait(t, x, k) ==
    CASE x.fut[t] = "pending" -> R(x, [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})
      [] OTHER -> TryTake(t, x, k)

\* Ratelimit._refresh, after `async with self._sleeping`
\* If `err`, it gives the waiters an exception, but `acquire` never looks at it.
FinishRefresh(t, x0, k, who, err) ==
    LET x == [x0 EXCEPT !.lock = "free"]
        y == IF err /\ Fx("TimeoutIgnored") THEN Wake(x, Len(x.pend))
             ELSE LET z == Reset(x) IN Wake(z, z.rem)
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

\* Ratelimit.__aexit__.  `cancel`: it runs because of a CancelledError.
Exit(t, x0, k0, cancel, ev) ==
    LET y == IF cancel /\ "KeepToken" \in Careless THEN x0 ELSE [x0 EXCEPT !.out = @ - 1]
        \* the client knows that Discord counted this request in the current window
        told == k0.resp[1] = "ok" /\ k0.pc = "body" /\ k0.resp[4] \in {x0.win, -x0.win}
        x == IF told \/ ~Numbers THEN y ELSE [y EXCEPT !.kept = Min(@ + 1, Limit)]
        k == [k0 EXCEPT !.resp = <<"none">>, !.tm = None, !.cancelled = cancel]
        tokens == IF Fx("InFlight") THEN x.rem ELSE x.rem - x.out
        E(r) == [r EXCEPT !.e = @ \cup ev]
    IN IF Fx("SleeperOwnsReset")
       THEN \* the proposed design: `update` arms a timer that ends the window
            IF x.rem > 0 THEN Done(x, k, ev)
            ELSE IF x.exp = None \/ (TooLong(x.exp) /\ ~Fx("TimeoutIgnored"))
            THEN Done(WindowOver(x), k, ev)
            ELSE IF Fx("CancelSleeps") \/ TooLong(x.exp) THEN Done(x, k, ev)
            ELSE R(x, [k EXCEPT !.pc = "xsleep", !.tm = x.exp], ev)
       ELSE \* the code as it is
            IF x.lock # "free" THEN Done(x, k, ev)
            ELSE IF tokens <= 0
            THEN IF Fx("CancelSleeps") /\ x.exp > 0 THEN Done(x, k, ev)
                 ELSE E(Refresh(t, x, k, "x"))
            ELSE Done(Wake(x, tokens), k, ev)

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
    /\ IF ~IsOpen /\ ~Fx("GlobalIgnored")
       THEN Put(t, R(b, [task[t] EXCEPT !.pc = "gate", !.tm = GateSleep], {}))
       ELSE Put(t, Acquire(t, b, task[t]))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* `await self._global_over.wait()` returns, or the sleep that replaces it.
\* The code as it is doesn't look again.
PassGate(t) ==
    /\ \/ task[t].pc = "gateOpen" /\ Put(t, Acquire(t, b, task[t]))
       \/ task[t].pc = "gate2Open" /\ Put(t, Attempt(b, task[t], IsOpen))
       \/ /\ task[t].pc = "gate" /\ task[t].tm = 0
          /\ IF IsOpen THEN Put(t, Acquire(t, b, [task[t] EXCEPT !.tm = None]))
             ELSE Put(t, R(b, [task[t] EXCEPT !.tm = GateSleep], {}))
       \/ task[t].pc = "gate2" /\ task[t].tm = 0 /\ Put(t, Attempt(b, task[t], IsOpen))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* Ratelimit.acquire: the future was set
Woken(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] # "pending"
    /\ Put(t, AfterWait(t, b, task[t]))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* Ratelimit.acquire: asyncio.wait timed out, so call _refresh
WaitTimeout(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] = "pending" /\ task[t].tm = 0
    /\ Put(t, Refresh(t, b, task[t], "w"))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* asyncio.Lock hands _sleeping to the first in its queue
GetLock(t) ==
    /\ b.lock = "free" /\ b.lockq # <<>> /\ Head(b.lockq) = t
    /\ Put(t, HaveLock(t, [b EXCEPT !.lockq = Tail(@)], task[t],
                       IF task[t].pc = "wlock" THEN "w" ELSE "x", task[t].err))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* Ratelimit._refresh: its sleep is over
SleepDone(t) ==
    /\ task[t].pc \in {"wref", "xref", "xsleep"} /\ task[t].tm = 0
    /\ Put(t, IF task[t].pc = "xsleep" THEN Done(b, task[t], {})
              ELSE FinishRefresh(t, b, task[t], IF task[t].pc = "wref" THEN "w" ELSE "x", FALSE))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* The proposed design: loop.call_at(self.expires, ...), armed by `update`
WindowTimer ==
    /\ Fx("SleeperOwnsReset") /\ b.exp = 0
    /\ b' = WindowOver(b)
    /\ UNCHANGED <<task, gate, known, until, srv, budget, excused, seen>>

\* HTTPClient.request: the headers of a reply arrive.  Reading the body suspends.
\* With LimitHeaderLost fixed the headers are used before that.
Headers(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"ok", "429", "global", "5xx"}
    /\ Put(t, R(IF Fx("LimitHeaderLost") THEN Record(b, task[t].resp) ELSE b,
                [task[t] EXCEPT !.pc = "body"], {}))
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* Sleep before the next try.  `d`: how long; `empty`: the headers said "0 left".
\* With a fix, the request also waits for its bucket, unless that takes too long or
\* there is no next try.
Backoff(t, x, d, empty) ==
    LET wait == IF empty /\ x.rem <= 0 /\ task[t].tries + 1 < MaxTries THEN Max(d, x.exp) ELSE d
        k == [task[t] EXCEPT !.resp = <<"none">>, !.tries = @ + 1]
    IN IF wait # Inf /\ TooLong(wait) THEN Exit(t, x, k, FALSE, {})
       ELSE R(x, [k EXCEPT !.pc = "backoff", !.tm = wait], {})

\* HTTPClient.request: the body arrived too
Body(t) ==
    /\ task[t].pc = "body"
    /\ LET k == task[t]
           what == k.resp[1]
           x == IF Fx("LimitHeaderLost") THEN b ELSE Record(b, k.resp)
       IN
       CASE what = "ok" ->
              /\ Put(t, Exit(t, x, k, FALSE, {}))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "5xx" ->
              /\ Put(t, Backoff(t, x, 1, k.resp[2] = 0 /\ Fx("RetryBeforeReset")))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "429" ->
              /\ IF k.resp[2] = Inf /\ Fx("EndlessDelay")
                 THEN Put(t, Exit(t, x, k, FALSE, {}))
                 ELSE Put(t, Backoff(t, x, k.resp[2], k.resp[3] = 0 /\ Fx("LimitHeaderLost")))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "global" ->
              IF TooLong(k.resp[2]) /\ ~Fx("GlobalRaises")
              THEN /\ Put(t, Exit(t, x, k, FALSE, {"RateLimited raised for a global limit"}))
                   /\ known' = Max(known, k.resp[2])
                   /\ UNCHANGED <<gate, until>>
              ELSE /\ Put(t, R(x, [k EXCEPT !.resp = <<"none">>, !.tries = @ + 1,
                                            !.pc = "gback", !.tm = k.resp[2]], {}))
                   /\ gate' = Fx("GlobalCancel")    \* the event is used only without the fix
                   /\ known' = Max(known, k.resp[2])
                   /\ until' = IF ~Fx("GlobalCancel") THEN until
                               ELSE IF Fx("GlobalOverlap") THEN Max(until, k.resp[2]) ELSE k.resp[2]
    /\ UNCHANGED <<srv, budget, excused>>

\* HTTPClient.request: the attempt raises an exception.  A reset connection is
\* retried if the errno is known and it isn't the last try.
Raises(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"error", "reset"}
    /\ LET k == task[t]
           left == k.tries + 1 < MaxTries
           retry == /\ k.resp[1] = "reset" /\ left
                    /\ \/ k.resp[2]
                       \/ Fx("ResetErrno") /\ k.resp[3]
                       \/ "RetryAnyReset" \in Careless
           ev == (IF k.resp[1] = "reset" /\ k.resp[3] /\ left /\ ~retry
                  THEN {"harmless reset not retried"} ELSE {})
                 \cup (IF retry /\ ~k.resp[2] /\ ~k.resp[3]
                       THEN {"repeated a request that may have worked"} ELSE {})
           next == IF retry THEN Backoff(t, b, 1, FALSE) ELSE Exit(t, b, k, FALSE, {})
       IN Put(t, [next EXCEPT !.e = @ \cup ev])
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* HTTPClient.request: the sleep after a 429 or 5xx is over.
\* After the last attempt the error is raised.
BackoffDone(t) ==
    /\ task[t].pc \in {"backoff", "gback"} /\ task[t].tm = 0
    /\ LET opens == /\ task[t].pc = "gback" /\ ~Fx("GlobalCancel")
                    /\ Fx("GlobalOverlap") => known <= 0
           r == IF task[t].tries >= MaxTries THEN Exit(t, b, task[t], FALSE, {})
                ELSE Attempt(b, task[t], IsOpen \/ opens)
           tk == [task EXCEPT ![t] = r.k]
       IN /\ b' = r.b
          /\ seen' = seen \cup r.e
          /\ gate' = (gate \/ opens)
          /\ task' = IF opens THEN OpenGate(tk) ELSE tk
    /\ UNCHANGED <<known, until, srv, budget, excused>>

-----------------------------------------------------------------------------
(* Discord and the network *)

\* Discord counts a request in the current window, or opens a new window
Counted == IF srv.left = 0 THEN [srv EXCEPT !.used = 1, !.left = Window, !.win = IF Numbers THEN @ + 1 ELSE 1]
           ELSE [srv EXCEPT !.used = @ + 1]
HasRoom == srv.left = 0 \/ srv.used < Limit

\* The window that a reply made now is about, as the client sees it
Win(s) == IF srv.edge THEN -s.win ELSE s.win

Reply(t, r) == task' = [task EXCEPT ![t].resp = r]

\* Discord handles a request.  The reply may arrive much later and out of order.
Handle(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ IF srv.glob > 0
       THEN Reply(t, <<"global", srv.glob>>) /\ UNCHANGED <<srv, seen>>
       ELSE IF HasRoom
       THEN /\ srv' = Counted
            /\ Reply(t, <<"ok", Limit - Counted.used, Counted.left, Win(Counted)>>)
            /\ UNCHANGED seen
       ELSE /\ Reply(t, <<"429", srv.left, 0, srv.left, Win(srv)>>)
            /\ seen' = IF excused THEN seen ELSE seen \cup {"429 the client could foresee"}
            /\ UNCHANGED srv
    /\ UNCHANGED <<b, gate, known, until, budget, excused>>

\* If Discord counts a request but its headers never arrive, the client can't
\* know that this window has one token less, unless another reply of the same window
\* has already arrived: from then on the client counts by itself until the window ends.
Blind(s) == b.exp < s.left \/ (Numbers /\ b.win # s.win)

\* Anything but a normal reply
Fail(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.failures > 0 /\ srv.glob = 0
    /\ budget' = [budget EXCEPT !.failures = @ - 1]
    /\ \/ \* no headers.  Discord may have counted the request or not.  If it did, a
          \* retry is a second request on one token: the code retries on purpose.
          \E r \in {<<"error">>, <<"5xx", None, None, 0>>} \cup {<<"reset", n, s>> : n, s \in BOOLEAN} :
            /\ Reply(t, r)
            /\ \/ UNCHANGED <<srv, excused>>
               \/ /\ HasRoom /\ srv' = Counted
                  /\ excused' = (excused \/ Blind(srv') \/ r[1] # "error")
       \/ \* a 5xx that was counted and has headers
          /\ HasRoom /\ srv' = Counted
          /\ Reply(t, <<"5xx", Limit - Counted.used, Counted.left, Win(Counted)>>)
          /\ excused' = (excused \/ Counted.used < Limit)
       \/ \* a 429 for a limit that the headers don't name.  They describe the bucket.
          /\ Reply(t, IF srv.left = 0 THEN <<"429", 1, None, None, 0>>
                      ELSE <<"429", 1, Limit - srv.used, srv.left, Win(srv)>>)
          /\ UNCHANGED <<srv, excused>>
       \/ \* a time that isn't a finite number, in the body or in the headers
          /\ Reply(t, <<"429", Inf, None, None, 0>>)
          /\ UNCHANGED <<srv, excused>>
       \/ /\ HasRoom /\ srv' = Counted
          /\ Reply(t, <<"ok", Limit - Counted.used, Inf, 0>>)
          /\ excused' = TRUE
    /\ UNCHANGED <<b, gate, known, until, seen>>

\* The bot as a whole hits the global limit
GlobalHit(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.globals > 0
    /\ budget' = [budget EXCEPT !.globals = @ - 1]
    /\ \E d \in 1..2 :
        /\ d > srv.glob
        /\ srv' = [srv EXCEPT !.glob = d]
        /\ Reply(t, <<"global", d>>)
    /\ UNCHANGED <<b, gate, known, until, excused, seen>>

\* task.cancel(), for example by asyncio.wait_for, at any await that suspends
Cancel(t) ==
    /\ task[t].pc \in Suspended
    /\ budget.cancels > 0
    /\ budget' = [budget EXCEPT !.cancels = @ - 1]
    /\ LET k == [task[t] EXCEPT !.cancelled = TRUE]
           pc == k.pc
           free == [b EXCEPT !.lock = IF @ = t /\ "KeepLock" \notin Careless THEN "free" ELSE @,
                             !.lockq = SelectSeq(@, LAMBDA u : u # t)]
       IN CASE pc \in {"gate", "gateOpen"} -> Put(t, Done(b, k, {}))
            [] pc \in Waiting -> Put(t, Done(LeaveQueue(t, free), k, {}))
            [] pc \in Exiting -> Put(t, Done(free, k, {}))
            [] OTHER -> Put(t, Exit(t, b, k, TRUE, {}))
    \* A request that is cancelled in flight may have reached Discord.  Then its
    \* headers never arrive.  In the state "body" they have arrived.
    /\ \/ /\ UNCHANGED srv
          /\ excused' = (excused \/ (Blind(srv) /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"ok", "5xx"}))
       \/ /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
          /\ HasRoom /\ srv.glob = 0
          /\ srv' = Counted
          /\ excused' = (excused \/ Blind(srv'))
    /\ UNCHANGED <<gate, known, until>>

-----------------------------------------------------------------------------
(* Time *)

Due == \/ \E t \in Tasks : \/ task[t].tm = 0
                           \/ task[t].pc \in {"gateOpen", "gate2Open"}
                           \/ task[t].pc = "wait" /\ b.fut[t] # "pending"
       \/ b.lock = "free" /\ b.lockq # <<>>
       \/ Fx("SleeperOwnsReset") /\ b.exp = 0

Dec(n) == IF n > 0 /\ n # Inf THEN n - 1 ELSE n
Runs(n) == n > 0 /\ n # Inf

\* A request waits for a token although one is there, or could be
Overdue == /\ \E t \in Tasks : task[t].pc \in Waiting
           /\ b.rem > 0 \/ b.exp = 0 \/ (b.exp = None /\ b.out = 0)

\* A request waits for a token, although Discord has one and has told the client so:
\* a reply about Discord's current window has arrived.  Requests that hold a token may
\* still use up the window.  `kept` are tokens that the client held back for requests
\* which weren't finished when the window began, but turned out not to use it.
Pointless == /\ \E t \in Tasks : task[t].pc \in Waiting
             /\ srv.left > 0 /\ b.win = srv.win
             /\ srv.used + b.kept + Cardinality({t \in Tasks : task[t].pc \in HoldsToken}) < Limit

Tick ==
    /\ ~Due
    /\ \/ \E t \in Tasks : Runs(task[t].tm)
       \/ Runs(b.exp) \/ known > 0 \/ srv.left > 0 \/ srv.glob > 0
    /\ b' = [b EXCEPT !.exp = Dec(@)]
    /\ task' = [t \in Tasks |-> [task[t] EXCEPT !.tm = Dec(@)]]
    /\ known' = Dec(known)
    /\ until' = Dec(until)
    /\ srv' = [used |-> IF srv.left <= 1 THEN 0 ELSE srv.used,
               left |-> Dec(srv.left), win |-> srv.win, glob |-> Dec(srv.glob),
               edge |-> Numbers /\ srv.left = 1]
    /\ seen' = seen
         \cup (IF Overdue THEN {"waited although a token was free"} ELSE {})
         \cup (IF Pointless THEN {"waited although Discord said that a token was free"} ELSE {})
         \cup (IF \E t \in Tasks : task[t].cancelled /\ task[t].pc # "done"
               THEN {"slept after it was cancelled"} ELSE {})
         \cup (IF MaxTimeout > 0 /\ b.exp > MaxTimeout /\ \E t \in Tasks : task[t].pc \in Waiting
               THEN {"waited for longer than the maximum"} ELSE {})
    /\ UNCHANGED <<gate, budget, excused>>

-----------------------------------------------------------------------------
Bucket(limit, rem, exp, win) ==
    [limit |-> limit, rem |-> rem, out |-> 0, ra |-> Max(exp, 0), exp |-> exp,
     dirty |-> exp # None, pend |-> <<>>, fut |-> [t \in Tasks |-> "none"],
     lock |-> "free", lockq |-> <<>>, win |-> win, kept |-> 0]

(* cold  the first request ever: the limit isn't known yet
   warm  the limit is known, no window is open
   mid   one earlier request was answered; its window ends in one tick *)
Init ==
    /\ \/ "cold" \in Starts /\ b = Bucket(1, 1, None, 0) /\ srv = [used |-> 0, left |-> 0, win |-> 0, glob |-> 0, edge |-> FALSE]
       \/ "warm" \in Starts /\ b = Bucket(Limit, Limit, None, 1) /\ srv = [used |-> 0, left |-> 0, win |-> 1, glob |-> 0, edge |-> FALSE]
       \/ "mid" \in Starts /\ b = Bucket(Limit, Limit - 1, 1, 1) /\ srv = [used |-> 1, left |-> 1, win |-> 1, glob |-> 0, edge |-> FALSE]
    /\ task = [t \in Tasks |-> Idle]
    /\ gate = TRUE /\ known = 0 /\ until = 0
    /\ budget = [cancels |-> Cancels, failures |-> Failures, globals |-> Globals]
    /\ excused = FALSE /\ seen = {}

\* What the event loop does for task t
Run(t) == \/ PassGate(t) \/ Woken(t) \/ WaitTimeout(t) \/ GetLock(t)
          \/ SleepDone(t) \/ BackoffDone(t)

Next == \/ \E t \in Tasks : \/ Start(t) \/ Run(t) \/ Headers(t) \/ Body(t) \/ Raises(t)
                            \/ Handle(t) \/ Fail(t) \/ GlobalHit(t) \/ Cancel(t)
        \/ WindowTimer \/ Tick

\* The event loop runs what is due, time passes, and every request sent is
\* answered at some point (aiohttp's own timeout turns silence into an error).
\* Nothing says that a request must be started, fail or be cancelled.
Fairness == /\ \A t \in Tasks : WF_vars(Run(t)) /\ WF_vars(Handle(t))
                             /\ WF_vars(Headers(t) \/ Body(t) \/ Raises(t))
            /\ WF_vars(WindowTimer) /\ WF_vars(Tick)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ b.limit \in {1, Limit} /\ b.rem \in -Cardinality(Tasks)..Limit
    /\ b.out \in 0..Cardinality(Tasks)
    /\ b.exp \in (None..Window) \cup {Inf} /\ b.ra \in (0..Window) \cup {Inf}
    /\ \A i \in 1..Len(b.pend) : b.fut[b.pend[i]] \in {"pending", "cancelled"}
    /\ gate \in BOOLEAN /\ known \in 0..2 /\ until \in 0..2 /\ srv.used \in 0..Limit

\* `outgoing` is exactly the number of requests that hold a token: none leaks
TokensAreReturned == b.out = Cardinality({t \in Tasks : task[t].pc \in HoldsToken})

\* the _sleeping lock is held only by a request that sleeps on it
LockIsHeldBySleeper == b.lock # "free" => task[b.lock].pc \in {"wref", "xref"}

NoForeseeable429       == "429 the client could foresee" \notin seen
NoSendDuringGlobal     == "sent during a known global limit" \notin seen
NoIdleTokens           == "waited although a token was free" \notin seen
NoPointlessWait        == "waited although Discord said that a token was free" \notin seen
CancelIsPrompt         == "slept after it was cancelled" \notin seen
GlobalNeverRaises      == "RateLimited raised for a global limit" \notin seen
RefusedOnlyWhenEmpty   == "refused although tokens were left" \notin seen
HarmlessResetsAreRetried == "harmless reset not retried" \notin seen
NoAddedDuplicates      == "repeated a request that may have worked" \notin seen
NoWaitBeyondMaximum    == "waited for longer than the maximum" \notin seen

\* when nobody uses the bucket and its window is over, its queue is empty, so
\* is_inactive() can be true
IdleBucketIsClean ==
    (/\ \A t \in Tasks : task[t].pc \in {"new", "done"}
     /\ b.exp = None \/ (b.exp = 0 /\ ~Due)) => b.pend = <<>>

\* nobody waits forever
EveryRequestEnds == \A t \in Tasks : (task[t].pc # "new") ~> (task[t].pc = "done")

Symmetry == Permutations(Tasks)
=============================================================================
