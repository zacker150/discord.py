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
    Kinds,        \* which buckets Discord may have: "window", "steps", see `Counted`
    Fallback,     \* the 30 s wait in `acquire` when no window is known
    MaxTimeout,   \* max_ratelimit_timeout; 0 = not set
    MaxTries,     \* attempts per request (5 in the code)
    Cancels,      \* how many cancellations may happen
    Failures,     \* how many replies may be lost or be a 5xx or a sub-limit 429
    Globals,      \* how many times the global limit may be hit
    Wrongs,       \* how many replies may name a wrong end of the window
    WrongKinds,   \* which ones: "far" = far too late, "early" = one tick too early
    Starts,       \* which initial states to use, see Init
    Careless,     \* mistakes a fix could make, see AllMistakes; {} is the proposed design
    Fixed

AllBugs == {"GlobalCancel", "GlobalOverlap", "GlobalIgnored", "GlobalRaises",
            "TimeoutIgnored", "TokensRefused", "InFlight", "StaleReset",
            "SleeperOwnsReset", "CancelSleeps",
            "LimitHeaderLost", "RetryBeforeReset", "EndlessDelay", "ResetErrno"}
AllMistakes == {"RetryAnyReset", "KeepToken", "KeepLock", "OneLongWindow", "RoundedIsLate",
                "WakeJudgesDelay", "KeepLateToken", "RetryAnyWindow", "EdgeForgotten", "TrustForGood", "EverybodyAsks",
                "LastEnd", "EarlierEnd", "IgnoreRetryAfter", "ForgetSent", "NeverLearn", "ReleaseIgnoresSteps",
                "EverybodyCountsSteps", "TakeTellsNobody"}
ASSUME Fixed \subseteq AllBugs /\ Careless \subseteq AllMistakes
ASSUME Kinds # {} /\ Kinds \subseteq {"window", "steps"} /\ ("steps" \in Kinds => Window % Limit = 0)

None == -1
Inf  == 99      \* a time that isn't a finite number; it never passes
Fx(bug) == bug \in Fixed
Min(a, b) == IF a < b THEN a ELSE b
Max(a, b) == IF a > b THEN a ELSE b
CeilDiv(a, b) == IF a <= 0 THEN 0 ELSE (a + b - 1) \div b

\* With steps: how long until one more request is free
Step == Window \div Limit

VARIABLES
    b,        \* the Ratelimit object, see Init
    task,     \* task -> its local state, see Idle
    gate,     \* _global_over.is_set()
    known,    \* ticks until the latest global limit the client was told about ends
    until,    \* only with GlobalCancel fixed, instead of the gate: _global_until
    srv,      \* Discord: kind = which bucket, used = requests that aren't free, left = ticks to
              \* the window's end, win = the number of that end, base = the number of the first end
              \* since the bucket was unused, glob = ticks to the end of the global limit,
              \* edge = a window ended in this tick
    budget,   \* faults that may still happen
    misled,   \* 2: a wrong time arrived.  1: so did a right one that was sent after it, but tokens
              \* used in this window may be forgotten.  0: neither
    excused,  \* something happened that the client can't know about
    seen      \* names of bad events that happened

vars == <<b, task, gate, known, until, srv, budget, misled, excused, seen>>

Idle == [pc |-> "new", tm |-> None, resp |-> <<"none">>, tries |-> 0,
         err |-> FALSE, cancelled |-> FALSE, late |-> FALSE, reset |-> None, news |-> FALSE, refused |-> 0]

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
   retry    was refused for the first time: sleeps until the next step, and holds no token
   gback    sleeps because of a global 429
   xlock    in `__aexit__` > `_refresh`, waits for the lock
   xref     in `__aexit__` > `_refresh`, sleeps, holds the lock
   xsleep   in `__aexit__`, sleeps (SleeperOwnsReset fixed, CancelSleeps not)
   done     finished

   late     the last reply says that Discord didn't count the request in this window: it
            was about a window that is over, or a 429
   refused  how many 429s it got because the bucket was empty.  Such a request goes back into
            the queue, before those that got fewer.
   reset    ticks until the window ends that the last reply calls empty.  A retry waits for that.
            In the queue: ticks until `retry_after` is over, if the request should have gone then.  Only
            with the mistake `IgnoreRetryAfter`, and for `RetryAfterIsEnough`
   news     sent after everything that the client knows about the window arrived.  Only wrong
            replies make a difference here, so it is FALSE in the configs without them.

   Replies (resp)
   none                      not there yet
   ok, rem, reset, win, off, base  rem and reset: the bucket headers.  win: which window they are about.
                             The client compares X-RateLimit-Reset and -Reset-After for that.
                             0 = it can't tell.  Negative: the window began just when the last one
                             ended.  Discord rounds its times, so it can seem to begin earlier.
                             off = 1: the end that it names is one tick too early.
                             base: Discord answered after every end with a lower number.
   429, retry, rem, reset, win, base   retry: retry_after in the body; rem = None: no bucket headers
   global, retry             a 429 for the whole bot
   5xx, rem, reset, win, base
   reset, known, safe        connection reset.  known: the errno is 54 or 10054.
                             safe: the method is GET or DELETE
   error                     anything that is never retried *)
HoldsToken == {"gate2", "gate2Open", "flight", "body", "backoff", "gback"}
Waiting    == {"wait", "wlock", "wref"}
Exiting    == {"xlock", "xref", "xsleep"}
Suspended  == {"gate", "gateOpen", "retry"} \cup HoldsToken \cup Waiting \cup Exiting

-----------------------------------------------------------------------------
(* The Ratelimit object: pure functions on the record b *)

\* Ratelimit.reset
Reset(x) == [x EXCEPT !.rem = x.limit - x.out, !.left = x.limit, !.exp = None, !.ra = 0, !.dirty = FALSE]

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

\* The proposed design: does the client send again as each step ends?  Not after a 429: then only the
\* refused request uses the next step, see `GoBack`.
HasSteps(x) == x.step > 0 /\ x.exp # None /\ x.exp # Inf /\ ~x.unsure
Free(x) == x.limit - CeilDiv(x.exp, x.step) - (IF "ForgetSent" \in Careless THEN 0 ELSE x.out)
CountSteps(x) == IF HasSteps(x) THEN [x EXCEPT !.rem = Free(x)] ELSE x

\* Ratelimit.time_left: when is one request free?
TimeLeft(x) == IF HasSteps(x) THEN x.exp - Max(x.limit - x.out - 1, 0) * x.step ELSE x.exp
\* Mistake: after a 429, everybody expects to go at the next step
Expected(x) == IF "EverybodyCountsSteps" \in Careless THEN TimeLeft([x EXCEPT !.unsure = FALSE]) ELSE TimeLeft(x)

\* The proposed design: how many requests may be sent now?
Available(x) == IF x.quota = None THEN x.rem ELSE Min(x.rem, x.quota)

\* The proposed design: wake one waiter per token.  If the window is too long to
\* wait for, wake everybody: who finds no token raises RateLimited.
\* Mistake: a request needn't wait while a token is left, so it looks like a short wait.
WakeUp(x) == LET long == TooLong(Expected(x)) /\ ("WakeJudgesDelay" \in Careless => x.rem <= 0)
                 n == IF Fx("TimeoutIgnored") /\ long THEN Len(x.pend) ELSE Available(x)
             IN IF n > 0 THEN Wake(x, n) ELSE x

\* A request takes a token.  With steps, the others then have to wait for one more step, and that can be too long.
Take(x) == LET y == [x EXCEPT !.rem = @ - 1, !.left = @ - 1, !.out = @ + 1]
           IN IF HasSteps(y) /\ "TakeTellsNobody" \notin Careless THEN WakeUp(y) ELSE y

\* The proposed design: one function ends a window, whoever notices first.  If a reply
\* contradicted what the client knew, then a single request finds out.  Mistake: all do.
WindowOver(x) == WakeUp([Reset(x) EXCEPT !.quota = IF x.unsure /\ "EverybodyAsks" \notin Careless THEN 1 ELSE None,
                                         !.unsure = FALSE, !.doubt = IF x.unsure THEN 1 ELSE 0])

\* The proposed design: a request that gets a 429 because the bucket is empty goes back into the queue
GoesBack == Fx("SleeperOwnsReset") /\ Fx("LimitHeaderLost")

\* Puts t into the queue, behind all who were refused more often.  `again`: it was woken but found
\* no token, so it is older than the rest.  Everybody else is younger.
Enqueue(x, t, refused, again) ==
    LET ahead == {i \in 1..Len(x.pend) : /\ x.fut[x.pend[i]] = "pending"
                                         /\ task[x.pend[i]].refused > refused
                                            \/ (~again /\ task[x.pend[i]].refused = refused)}
        n == IF ~GoesBack THEN Len(x.pend) ELSE IF ahead = {} THEN 0 ELSE CHOOSE i \in ahead : \A j \in ahead : j <= i
    IN [x EXCEPT !.pend = SubSeq(@, 1, n) \o <<t>> \o SubSeq(@, n + 1, Len(@)), !.fut[t] = "pending"]

\* Only these two fixes use the number of a window.  Without them it stays the same.
Numbers == Fx("InFlight") /\ Fx("StaleReset")

\* The proposed design compares the window of a reply with the last known one.
\* InFlight and StaleReset need that.  Without it (mistake), the tokens used in the
\* last window also count in the next one.
Compares == Numbers /\ "OneLongWindow" \notin Careless

\* A wrong time: the reply seems to be about a window far in the future
Far == 50

\* Ratelimit._judge: what is a reply about, compared with the last known window?
\* w0, off, base: the window of the reply, see `win` above.  news: see the task states.
Judge(x, w0, off, base, news) ==
    LET w == IF w0 < 0 THEN -w0 ELSE w0
        \* the times say that the reply was made after the known window ended.  They are rounded,
        \* and the client allows for that.
        after == base > x.win
        seemsEarly == w0 < 0 /\ w = x.win + 1
        \* Mistakes: believe a stored time although a later reply contradicts it.
        \* Without the timer, a window that seems to begin too early is late.
        trusts == news /\ "TrustForGood" \notin Careless
        \* If the known end was too early, a reply with the right one seems to be about the next window
        older == \/ w < x.base
                 \/ /\ x.exp = None
                    /\ \/ w < x.win
                       \/ w = x.win /\ off >= x.off
                       \/ "RoundedIsLate" \in Careless /\ (seemsEarly \/ ~after)
    IN IF ~Compares \/ w = 0 \/ x.win = 0 THEN "unknown"
       ELSE IF "EdgeForgotten" \in Careless /\ x.edge /\ x.exp # None /\ w = x.win - 1 THEN "same"
       ELSE IF older /\ ~trusts THEN "late"
       ELSE IF x.exp = None THEN "next"
       ELSE IF w < x.win /\ news THEN "unknown"    \* sent after the known one and answered before it: one is wrong
       ELSE IF after THEN "next"
       ELSE "same"

\* Ratelimit.update
Update(x, hrem, hreset, w0, off, base, news, refused) ==
    LET w == IF w0 < 0 THEN -w0 ELSE w0
        reset == IF Fx("EndlessDelay") /\ hreset = Inf THEN 0 ELSE hreset
        own == x.rem + Limit - x.limit
        what == Judge(x, w0, off, base, news)
        \* Two replies of one window name different ends.  In the model, only steps do that.
        moved == what = "same" /\ w # x.win
        \* Ratelimit._learn_step.  Each request has moved the end by one step, so the end is known on
        \* the client's clock from both replies.  `shortest`: no step is shorter than that.
        shortest == IF reset = 0 THEN 0 ELSE reset \div Max(Limit - hrem, 1)
        step == IF ~Compares \/ w = 0 \/ "NeverLearn" \in Careless THEN x.step
                ELSE IF moved THEN Max(shortest, 1)
                ELSE IF what = "same" /\ hrem # x.said THEN 0
                ELSE IF what # "same" /\ shortest > x.step THEN 0    \* what the client knows is wrong
                ELSE x.step
        rem == IF what = "next" THEN Min(hrem, Limit - x.out)
               ELSE IF Fx("InFlight") THEN Min(hrem, own)
               ELSE IF x.dirty THEN Min(hrem, Limit - x.out)
               ELSE hrem
        \* The same window: the fastest reply knows its end best.  If the reply names a
        \* later end, then so much is added to the known one.  That is never less than `reset`.
        \* If the two ends differ, the earlier one counts.
        exp == IF what = "next" THEN reset
               ELSE IF moved /\ "LastEnd" \in Careless THEN reset
               ELSE IF moved /\ "EarlierEnd" \in Careless THEN Min(x.exp, reset)
               ELSE IF what = "same" THEN Min(x.exp + Max(w - x.win, 0) * Step, reset + Max(x.win - w, 0) * Step)
               ELSE IF news /\ reset > 0 THEN reset
               ELSE IF Fx("StaleReset") THEN Max(x.exp, reset) ELSE reset
        \* If the new window wasn't noticed, the client holds back tokens for once
        kept == IF srv.kind = "steps" THEN 0 ELSE IF what = "same" \/ (w = x.win /\ x.exp # None) THEN x.kept
                ELSE IF what = "next" \/ ~Compares THEN 0 ELSE Limit
        y == [x EXCEPT !.limit = Limit, !.rem = rem, !.dirty = TRUE, !.exp = exp, !.ra = exp,
                       !.left = Min(hrem, IF what = "next" THEN Limit ELSE @),
                       !.win = IF w = 0 /\ Compares /\ x.exp # None THEN @ ELSE IF what = "same" THEN Max(@, w) ELSE w,
                       !.base = IF w = 0 /\ Compares /\ x.exp # None THEN @
                                ELSE IF what = "same" THEN Max(@, base) ELSE base,
                       !.said = IF "steps" \notin Kinds \/ (what = "same" /\ w < x.win)
                                   \/ (w = 0 /\ Compares /\ x.exp # None) THEN @ ELSE hrem,
                       !.step = IF "steps" \in Kinds THEN step ELSE 0,
                       !.proof = @ \/ (moved /\ srv.kind = "steps"),
                       !.kept = kept,
                       !.off = IF what = "same" THEN Max(@, off) ELSE off, !.quota = None, !.doubt = 0,
                       !.unsure = refused \/ (what = "same" /\ off # x.off) \/ (what # "next" /\ @),
                       !.edge = "EdgeForgotten" \in Careless /\ (IF what = "same" THEN @ ELSE w0 < 0 /\ x.exp = None)]
    IN IF what = "late" THEN x
       ELSE IF Fx("SleeperOwnsReset") THEN WakeUp(CountSteps(y)) ELSE y

\* The headers of a reply, as HTTPClient.request uses them.  The code as it is
\* skips those of a 429, although they can say that the bucket is empty.
\* <<tokens left, reset, window, off, base>>, or <<>> if they aren't used
Used(resp) ==
    CASE resp[1] = "ok" -> <<resp[2], resp[3], resp[4], resp[5], resp[6]>>
      [] resp[1] = "5xx" /\ resp[2] # None -> <<resp[2], resp[3], resp[4], 0, resp[5]>>
      [] resp[1] = "429" /\ resp[3] = 0 /\ Fx("LimitHeaderLost") -> <<0, resp[4], resp[5], 0, resp[6]>>
      [] OTHER -> <<>>

\* Uses them: the new bucket, and what the request remembers about the reply
Record(x, k) ==
    LET h == Used(k.resp)
        late == h # <<>> /\ Judge(x, h[3], h[4], h[5], k.news) = "late"
        refused == h # <<>> /\ k.resp[1] = "429"
        y == IF h = <<>> THEN x ELSE Update(x, h[1], h[2], h[3], h[4], h[5], k.news, refused)
    IN [b |-> y,
        k |-> [k EXCEPT !.late = late \/ (refused /\ GoesBack),
                        !.reset = IF h # <<>> /\ h[1] = 0 /\ ~late /\ k.tries + 1 < MaxTries THEN y.exp ELSE None]]

-----------------------------------------------------------------------------
(* What one step of a task produces: the new bucket, the task's new local state, *)
(* and bad events.                                                               *)

R(x, k, e) == [b |-> x, k |-> k, e |-> e]
Done(x, k, e) == R(x, [k EXCEPT !.pc = "done", !.tm = None, !.resp = <<"none">>, !.tries = 0, !.err = FALSE,
                                !.late = FALSE, !.reset = None, !.news = FALSE, !.refused = 0], e)

\* Is the global limit over, as far as the client knows?  With GlobalCancel fixed it
\* compares the time.  Whoever has to wait sleeps, and then looks again.
IsOpen == IF Fx("GlobalCancel") THEN until <= 0 ELSE gate
GateSleep == IF Fx("GlobalCancel") THEN until ELSE None

\* The top of the retry loop in HTTPClient.request: send an attempt.
\* With GlobalIgnored fixed the gate is checked here, not before the bucket.
Attempt(x, k, open) ==
    IF Fx("GlobalIgnored") /\ ~open
    THEN R(x, [k EXCEPT !.pc = "gate2", !.tm = GateSleep], {})
    ELSE R(x, [k EXCEPT !.pc = "flight", !.tm = None, !.resp = <<"none">>, !.late = FALSE, !.reset = None,
                        !.news = Wrongs > 0],
           IF known > 0 /\ srv.glob > 0 THEN {"sent during a known global limit"} ELSE {})

\* The timeout of asyncio.wait in Ratelimit.acquire.  With SleeperOwnsReset fixed there is none.
WaitTime(x) == IF Fx("SleeperOwnsReset") THEN None ELSE IF x.exp # None THEN x.exp ELSE Fallback

\* The `while self.remaining <= 0` loop of Ratelimit.acquire, from its top
TryTake(t, x, k, again) ==
    IF Available(x) > 0
    THEN LET sent == Attempt(Take([x EXCEPT !.fut[t] = "none", !.quota = IF @ = None THEN None ELSE @ - 1,
                                            !.doubt = IF @ = 1 THEN 2 ELSE @]), k, IsOpen)
         IN IF x.doubt = 2 THEN [sent EXCEPT !.e = @ \cup {"several requests asked although one is enough"}] ELSE sent
    ELSE IF Fx("TokensRefused") /\ x.exp # None /\ TooLong(Expected(x))
    THEN Done([x EXCEPT !.fut[t] = "none"], k, {})
    ELSE R(Enqueue(x, t, k.refused, again),
           [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})

\* Ratelimit.acquire, from the start
Acquire(t, x0, k) ==
    LET x == IF x0.exp # 0 \/ Fx("SleeperOwnsReset") THEN x0 ELSE Reset(x0)
    IN IF ~Fx("TokensRefused") /\ x.exp # None /\ TooLong(x.exp)
       THEN Done(x, k, IF x.rem > 0 THEN {"refused although tokens were left"} ELSE {})
       ELSE TryTake(t, x, k, FALSE)

\* The `except` block of Ratelimit.acquire
LeaveQueue(t, x) ==
    IF x.fut[t] = "pending"
    THEN [x EXCEPT !.fut[t] = "cancelled"]    \* it stays in the queue until the next _wake
    ELSE LET y == [x EXCEPT !.fut[t] = "none"]
         IN IF Fx("SleeperOwnsReset") THEN WakeUp(y) ELSE IF y.rem > 0 THEN WakeNext(y) ELSE y

\* Ratelimit.acquire, after asyncio.wait or _refresh returned
AfterWait(t, x, k) ==
    CASE x.fut[t] = "pending" -> R(x, [k EXCEPT !.pc = "wait", !.tm = WaitTime(x)], {})
      [] OTHER -> TryTake(t, x, k, TRUE)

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
        \* the proposed design: the client counts a token for this request, but Discord didn't
        back == k0.late /\ "KeepLateToken" \notin Careless
        x == IF HasSteps(y) THEN (IF "ReleaseIgnoresSteps" \in Careless THEN y ELSE WakeUp(CountSteps(y)))
             ELSE IF back THEN (IF y.rem < y.left THEN WakeUp([y EXCEPT !.rem = @ + 1]) ELSE y)
             ELSE IF told \/ k0.late \/ ~Numbers \/ srv.kind = "steps" THEN y
             ELSE [y EXCEPT !.kept = Min(@ + 1, Limit)]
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
\* If the client learned something about the window, then requests that are on their way were
\* sent before that
Put(t, r) == /\ b' = r.b
             /\ task' = LET old == r.b.win # b.win \/ r.b.exp # b.exp
                        IN [u \in Tasks |-> IF u = t THEN r.k ELSE [task[u] EXCEPT !.news = @ /\ ~old]]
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
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* `await self._global_over.wait()` returns, or the sleep that replaces it.
\* The code as it is doesn't look again.
PassGate(t) ==
    /\ \/ task[t].pc = "gateOpen" /\ Put(t, Acquire(t, b, task[t]))
       \/ task[t].pc = "gate2Open" /\ Put(t, Attempt(b, task[t], IsOpen))
       \/ /\ task[t].pc = "gate" /\ task[t].tm = 0
          /\ IF IsOpen THEN Put(t, Acquire(t, b, [task[t] EXCEPT !.tm = None]))
             ELSE Put(t, R(b, [task[t] EXCEPT !.tm = GateSleep], {}))
       \/ task[t].pc = "gate2" /\ task[t].tm = 0 /\ Put(t, Attempt(b, task[t], IsOpen))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* Ratelimit.acquire: the future was set
Woken(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] # "pending"
    /\ Put(t, AfterWait(t, b, task[t]))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* Ratelimit.acquire: asyncio.wait timed out, so call _refresh
WaitTimeout(t) ==
    /\ task[t].pc = "wait" /\ b.fut[t] = "pending" /\ task[t].tm = 0
    /\ Put(t, Refresh(t, b, task[t], "w"))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* asyncio.Lock hands _sleeping to the first in its queue
GetLock(t) ==
    /\ b.lock = "free" /\ b.lockq # <<>> /\ Head(b.lockq) = t
    /\ Put(t, HaveLock(t, [b EXCEPT !.lockq = Tail(@)], task[t],
                       IF task[t].pc = "wlock" THEN "w" ELSE "x", task[t].err))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* Ratelimit._refresh: its sleep is over
SleepDone(t) ==
    /\ task[t].pc \in {"wref", "xref", "xsleep"} /\ task[t].tm = 0
    /\ Put(t, IF task[t].pc = "xsleep" THEN Done(b, task[t], {})
              ELSE FinishRefresh(t, b, task[t], IF task[t].pc = "wref" THEN "w" ELSE "x", FALSE))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* The proposed design: loop.call_at(self.expires, ...), armed by `update`
WindowTimer ==
    /\ Fx("SleeperOwnsReset") /\ b.exp = 0
    /\ b' = WindowOver(b)
    /\ task' = [t \in Tasks |-> [task[t] EXCEPT !.news = FALSE, !.reset = IF task[t].pc = "wait" THEN None ELSE @]]
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused, seen>>

\* The proposed design: the same timer, at the end of a step
StepOver == b.stepped /\ HasSteps(b) /\ b.exp > 0
StepTimer ==
    /\ StepOver
    /\ b' = WakeUp([CountSteps(b) EXCEPT !.stepped = FALSE])
    /\ UNCHANGED <<task, gate, known, until, srv, budget, misled, excused, seen>>

\* The proposed design: the request that asks takes too long.  The others needn't wait for it.
QuotaTimer ==
    /\ b.quota # None
    /\ b' = WakeUp([b EXCEPT !.quota = None, !.doubt = 0])
    /\ UNCHANGED <<task, gate, known, until, srv, budget, misled, excused, seen>>

\* HTTPClient.request: the headers of a reply arrive.  Reading the body suspends.
\* With LimitHeaderLost fixed the headers are used before that.
Headers(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"ok", "429", "global", "5xx"}
    /\ LET r == IF Fx("LimitHeaderLost") THEN Record(b, task[t]) ELSE [b |-> b, k |-> task[t]]
           h == Used(task[t].resp)
       IN /\ Put(t, R(r.b, [r.k EXCEPT !.pc = "body"], {}))
          /\ misled' = IF h = <<>> \/ h[3] = 0 THEN misled
                       ELSE IF h[3] > Far \/ h[4] # 0 THEN 2
                       ELSE IF misled = 2 /\ task[t].news THEN 1 ELSE misled
    /\ UNCHANGED <<gate, known, until, srv, budget, excused>>

\* Sleep before the next try.  `d`: how long; `empty`: the headers said "0 left".
\* With a fix, the request also waits until the window ends that they are about, unless that
\* takes too long or there is no next try.  Mistake: wait whenever the bucket is empty.
Backoff(t, x, k0, d, empty) ==
    LET reset == IF ~empty THEN None
                 ELSE IF "RetryAnyWindow" \in Careless
                 THEN (IF x.rem <= 0 /\ k0.tries + 1 < MaxTries THEN x.exp ELSE None)
                 ELSE k0.reset
        wait == Max(d, reset)
        k == [k0 EXCEPT !.resp = <<"none">>, !.tries = @ + 1, !.reset = None]
        ev == IF wait > Max(d, k0.reset) THEN {"a retry waited for a window that its reply doesn't name"} ELSE {}
    IN IF wait # Inf /\ TooLong(wait) THEN Exit(t, x, k, FALSE, ev)
       ELSE R(x, [k EXCEPT !.pc = "backoff", !.tm = wait], ev)

\* The proposed design: a 429 says "0 left".  The request gives its token back and waits for
\* another one, before those that were never sent.  `retry_after` is never longer than the window here.
\* Ratelimit.refuse: if it is shorter, then the bucket has steps.  (The code also checks that it isn't longer
\* than a step.  With the sizes used here that makes no difference.)  A request that was refused for the first
\* time sleeps until the next step, unless another one does that already.  If it is refused again then others
\* were faster, and it waits until all are free.
GoBack(t, x0, k0) ==
    LET k == [k0 EXCEPT !.resp = <<"none">>, !.tries = @ + 1, !.reset = None]
        steps == "steps" \in Kinds /\ Limit > 1 /\ k0.resp[2] < k0.resp[4]
        x == IF "steps" \notin Kinds \/ Limit = 1 \/ "NeverLearn" \in Careless THEN x0
             ELSE [x0 EXCEPT !.step = (k0.resp[4] - k0.resp[2]) \div (Limit - 1),
                             !.proof = @ \/ (steps /\ srv.kind = "steps")]
        out == Exit(t, x, k, FALSE, {})
        next == steps /\ k0.refused = 0 /\ ~x0.retry
    IN IF TooLong(k0.resp[2]) THEN out
       ELSE IF next /\ "IgnoreRetryAfter" \notin Careless
       THEN R([out.b EXCEPT !.retry = TRUE], [k EXCEPT !.pc = "retry", !.tm = k0.resp[2], !.refused = @ + 1], {})
       ELSE TryTake(t, out.b, [k EXCEPT !.refused = @ + 1, !.reset = IF next THEN k0.resp[2] ELSE None], FALSE)

\* _RatelimitToken.acquire_again: that sleep is over.  Whatever the client knows, Discord said that the
\* request can go now.
RetryDone(t) ==
    /\ task[t].pc = "retry" /\ task[t].tm = 0
    /\ Put(t, Attempt(Take([b EXCEPT !.retry = FALSE, !.quota = IF @ \in {None, 0} THEN @ ELSE @ - 1]), task[t], IsOpen))
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

\* HTTPClient.request: the body arrived too
Body(t) ==
    /\ task[t].pc = "body"
    /\ LET r == IF Fx("LimitHeaderLost") THEN [b |-> b, k |-> task[t]] ELSE Record(b, task[t])
           k == r.k
           x == r.b
           what == k.resp[1]
       IN
       CASE what = "ok" ->
              /\ Put(t, Exit(t, x, k, FALSE, {}))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "5xx" ->
              /\ Put(t, Backoff(t, x, k, 1, k.resp[2] = 0 /\ Fx("RetryBeforeReset")))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "429" ->
              /\ IF k.resp[2] = Inf /\ Fx("EndlessDelay")
                 THEN Put(t, Exit(t, x, k, FALSE, {}))
                 ELSE IF GoesBack /\ k.resp[3] = 0 /\ k.tries + 1 < MaxTries
                 THEN Put(t, GoBack(t, x, k))
                 ELSE Put(t, Backoff(t, x, k, k.resp[2], k.resp[3] = 0 /\ Fx("LimitHeaderLost")))
              /\ UNCHANGED <<gate, known, until>>
         [] what = "global" ->
              IF TooLong(k.resp[2]) /\ ~Fx("GlobalRaises")
              THEN /\ Put(t, Exit(t, x, k, FALSE, {"RateLimited raised for a global limit"}))
                   /\ known' = Max(known, k.resp[2])
                   /\ UNCHANGED <<gate, until>>
              ELSE /\ Put(t, R(x, [k EXCEPT !.resp = <<"none">>, !.tries = @ + 1,
                                            !.reset = None, !.pc = "gback", !.tm = k.resp[2]], {}))
                   /\ gate' = Fx("GlobalCancel")    \* the event is used only without the fix
                   /\ known' = Max(known, k.resp[2])
                   /\ until' = IF ~Fx("GlobalCancel") THEN until
                               ELSE IF Fx("GlobalOverlap") THEN Max(until, k.resp[2]) ELSE k.resp[2]
    /\ UNCHANGED <<srv, budget, misled, excused>>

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
           next == IF retry THEN Backoff(t, b, k, 1, FALSE) ELSE Exit(t, b, k, FALSE, {})
       IN Put(t, [next EXCEPT !.e = @ \cup ev])
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused>>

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
    /\ UNCHANGED <<known, until, srv, budget, misled, excused>>

-----------------------------------------------------------------------------
(* Discord and the network *)

\* Discord counts a request.  "window": in the current window, or it opens a new one, and all
\* requests are free again when it ends.  "steps": each request moves the end by one step, and one
\* is free again after each step.
Counted ==
    IF srv.kind = "steps"
    THEN [srv EXCEPT !.left = @ + Step, !.used = CeilDiv(srv.left + Step, Step), !.win = @ + 1,
                     !.base = IF srv.left = 0 THEN srv.win + 1 ELSE @]
    ELSE IF srv.left = 0 THEN LET n == IF Numbers THEN srv.win + 1 ELSE 1
                              IN [srv EXCEPT !.used = 1, !.left = Window, !.win = n, !.base = n]
    ELSE [srv EXCEPT !.used = @ + 1]
HasRoom == srv.left = 0 \/ srv.used < Limit
\* `retry_after` in the body of a 429: when is one request free?
RetryAfter == IF srv.kind = "steps" THEN srv.left + Step - Window ELSE srv.left

\* The window that a reply made now is about, as the client sees it
Win(s) == IF srv.edge THEN -s.win ELSE s.win

Reply(t, r) == task' = [task EXCEPT ![t].resp = r]

\* With Discord's next window, nothing is left of a wrong time that a later reply corrected
Settles == misled' = IF misled = 1 /\ srv'.win # srv.win THEN 0 ELSE misled

\* Discord handles a request.  The reply may arrive much later and out of order.
Handle(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ IF srv.glob > 0
       THEN Reply(t, <<"global", srv.glob>>) /\ UNCHANGED <<b, srv, seen>>
       ELSE IF HasRoom
       THEN /\ srv' = Counted
            /\ Reply(t, <<"ok", Limit - Counted.used, Counted.left, Win(Counted), 0, Counted.base>>)
            /\ UNCHANGED <<b, seen>>
       ELSE /\ Reply(t, <<"429", RetryAfter, 0, srv.left, Win(srv), srv.base>>)
            /\ seen' = seen \cup (IF excused \/ misled # 0 THEN {} ELSE {"429 the client could foresee"})
            /\ UNCHANGED <<b, srv>>
    /\ Settles
    /\ UNCHANGED <<gate, known, until, budget, excused>>

\* If Discord counts a request but its headers never arrive, the client can't
\* know that this window has one token less, unless another reply of the same window
\* has already arrived: from then on the client counts by itself until the window ends.
\* With steps no other reply tells: the end that the request has moved is news to the client.
Blind(s) == s.kind = "steps" \/ b.exp < s.left \/ (Numbers /\ b.win # s.win)

\* Anything but a normal reply
Fail(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.failures > 0 /\ srv.glob = 0
    /\ budget' = [budget EXCEPT !.failures = @ - 1]
    /\ \/ \* no headers.  Discord may have counted the request or not.  If it did, a
          \* retry is a second request on one token: the code retries on purpose.
          \E r \in {<<"error">>, <<"5xx", None, None, 0, 0>>} \cup {<<"reset", n, s>> : n, s \in BOOLEAN} :
            /\ Reply(t, r)
            /\ \/ UNCHANGED <<srv, excused>>
               \/ /\ HasRoom /\ srv' = Counted
                  /\ excused' = (excused \/ Blind(srv') \/ r[1] # "error")
       \/ \* a 5xx that was counted and has headers
          /\ HasRoom /\ srv' = Counted
          /\ Reply(t, <<"5xx", Limit - Counted.used, Counted.left, Win(Counted), Counted.base>>)
          /\ excused' = (excused \/ Counted.used < Limit)
       \/ \* a 429 for a limit that the headers don't name.  They describe the bucket.
          \* If they say "0 left" too, then the client takes `retry_after` for the end of a step.
          /\ Reply(t, IF srv.left = 0 THEN <<"429", 1, None, None, 0, 0>>
                      ELSE <<"429", 1, Limit - srv.used, srv.left, Win(srv), srv.base>>)
          /\ excused' = (excused \/ ("steps" \in Kinds /\ srv.used = Limit /\ RetryAfter > 1))
          /\ UNCHANGED srv
       \/ \* a time that isn't a finite number, in the body or in the headers
          /\ Reply(t, <<"429", Inf, None, None, 0, 0>>)
          /\ UNCHANGED <<srv, excused>>
       \/ /\ HasRoom /\ srv' = Counted
          /\ Reply(t, <<"ok", Limit - Counted.used, Inf, 0, 0, 0>>)
          /\ excused' = TRUE
    /\ Settles
    /\ UNCHANGED <<b, gate, known, until, seen>>

\* A normal reply, but X-RateLimit-Reset is far too late, or both of its times are a bit too early
Wrong(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.wrongs > 0 /\ srv.glob = 0 /\ HasRoom
    /\ budget' = [budget EXCEPT !.wrongs = @ - 1]
    /\ srv' = Counted
    /\ \/ /\ "far" \in WrongKinds
          /\ Reply(t, <<"ok", Limit - Counted.used, Counted.left, Far + Counted.win, 0, Far + Counted.win>>)
       \/ /\ "early" \in WrongKinds /\ Counted.left > 1
          /\ Reply(t, <<"ok", Limit - Counted.used, Counted.left - 1, Win(Counted), 1, Counted.base>>)
    /\ Settles
    /\ UNCHANGED <<b, gate, known, until, excused, seen>>

\* The bot as a whole hits the global limit
GlobalHit(t) ==
    /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
    /\ budget.globals > 0
    /\ budget' = [budget EXCEPT !.globals = @ - 1]
    /\ \E d \in 1..2 :
        /\ d > srv.glob
        /\ srv' = [srv EXCEPT !.glob = d]
        /\ Reply(t, <<"global", d>>)
    /\ UNCHANGED <<b, gate, known, until, misled, excused, seen>>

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
            [] pc = "retry" -> Put(t, Done([free EXCEPT !.retry = FALSE], k, {}))
            [] OTHER -> Put(t, Exit(t, b, k, TRUE, {}))
    \* A request that is cancelled in flight may have reached Discord.  Then its
    \* headers never arrive.  In the state "body" they have arrived.
    /\ \/ /\ UNCHANGED srv
          /\ excused' = (excused \/ (Blind(srv) /\ task[t].pc = "flight" /\ task[t].resp[1] \in {"ok", "5xx"}))
       \/ /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"
          /\ HasRoom /\ srv.glob = 0
          /\ srv' = Counted
          /\ excused' = (excused \/ Blind(srv'))
    /\ Settles
    /\ UNCHANGED <<gate, known, until>>

-----------------------------------------------------------------------------
(* Time *)

Due == \/ \E t \in Tasks : \/ task[t].tm = 0
                           \/ task[t].pc \in {"gateOpen", "gate2Open"}
                           \/ task[t].pc = "wait" /\ b.fut[t] # "pending"
       \/ b.lock = "free" /\ b.lockq # <<>>
       \/ Fx("SleeperOwnsReset") /\ b.exp = 0
       \/ StepOver
       \/ b.quota # None    \* 1 s is short, compared with a tick

Dec(n) == IF n > 0 /\ n # Inf THEN n - 1 ELSE n
Runs(n) == n > 0 /\ n # Inf

\* A request waits for a token although one is there, or could be
Overdue == /\ \E t \in Tasks : task[t].pc \in Waiting
           /\ b.rem > 0 \/ b.exp = 0 \/ (b.exp = None /\ b.out = 0)

\* A request waits for a token, although Discord has one and has told the client so:
\* a reply about Discord's current window has arrived.  Requests that hold a token may
\* still use up the window.  `kept` are tokens that the client held back for requests
\* which weren't finished when the window began, but turned out not to use it.
\* With steps, replies must have shown that there are steps (`proof`), and what the client knows depends on
\* time too: if every reply was slow, then it believes that the end is later.  After a 429 it waits on purpose.
Pointless == /\ \E t \in Tasks : task[t].pc \in Waiting
             /\ srv.left > 0 /\ b.win = srv.win
             /\ srv.used + b.kept + Cardinality({t \in Tasks : task[t].pc \in HoldsToken}) < Limit
             /\ srv.kind = "steps" => b.proof /\ ~b.unsure /\ b.exp = srv.left
             \* a 429 for a hidden limit can look like proof of steps, see `Fail`.  The client then counts
             \* too few tokens until the window ends, even if it learns before that there are no steps.
             /\ srv.kind = "window" => "steps" \notin Kinds \/ ~excused

\* A request that was refused for the first time waits longer than Discord told it to
RetryLate == \E t \in Tasks : task[t].pc = "wait" /\ task[t].reset = 0

Tick ==
    /\ ~Due
    /\ \/ \E t \in Tasks : Runs(task[t].tm)
       \/ Runs(b.exp) \/ known > 0 \/ srv.left > 0 \/ srv.glob > 0
    /\ b' = [b EXCEPT !.exp = Dec(@), !.stepped = HasSteps(b) /\ (b.exp - 1) % b.step = 0]
    /\ task' = [t \in Tasks |-> [task[t] EXCEPT !.tm = Dec(@), !.reset = Dec(@)]]
    /\ known' = Dec(known)
    /\ until' = Dec(until)
    /\ srv' = [kind |-> srv.kind, used |-> IF srv.left <= 1 THEN 0 ELSE
                                           IF srv.kind = "steps" THEN CeilDiv(srv.left - 1, Step) ELSE srv.used,
               left |-> Dec(srv.left), win |-> srv.win, base |-> srv.base, glob |-> Dec(srv.glob),
               edge |-> Numbers /\ srv.left = 1]
    /\ seen' = seen
         \cup (IF Overdue THEN {"waited although a token was free"} ELSE {})
         \cup (IF Pointless THEN {"waited although Discord said that a token was free"} ELSE {})
         \cup (IF RetryLate THEN {"a refused request waited for longer than it was told to"} ELSE {})
         \cup (IF \E t \in Tasks : task[t].cancelled /\ task[t].pc # "done"
               THEN {"slept after it was cancelled"} ELSE {})
         \cup (IF MaxTimeout > 0 /\ TimeLeft(b) > MaxTimeout /\ \E t \in Tasks : task[t].pc \in Waiting
               THEN {"waited for longer than the maximum"} ELSE {})
    /\ UNCHANGED <<gate, budget, misled, excused>>

-----------------------------------------------------------------------------
Bucket(limit, rem, exp, win) ==
    [limit |-> limit, rem |-> rem, left |-> rem, out |-> 0, ra |-> Max(exp, 0), exp |-> exp,
     dirty |-> exp # None, pend |-> <<>>, fut |-> [t \in Tasks |-> "none"],
     lock |-> "free", lockq |-> <<>>, win |-> win, kept |-> 0, edge |-> FALSE,
     \* unsure: a reply contradicted what the client knew.  quota: how many requests may be sent
     \* before a reply comes, None = all.  off: the known end is that much too early.  doubt, only
     \* for `OneAsks`: 1 = the last window ended with a contradiction and no reply came since,
     \* 2 = and a request has got a token since
     unsure |-> FALSE, quota |-> None, off |-> 0, doubt |-> 0,
     \* base: like in `srv`, for the last known window.  step: length of a step, 0 = none or not known.
     \* said: `Remaining` in the reply that named the known end.  retry: a refused request sleeps until
     \* the next step.  stepped: a step ends in this tick.  proof: replies have shown that there are steps
     base |-> win, step |-> 0, said |-> rem, retry |-> FALSE, stepped |-> FALSE, proof |-> FALSE]
Discord(kind, used, left, win) ==
    [kind |-> kind, used |-> used, left |-> left, win |-> win, base |-> win, glob |-> 0, edge |-> FALSE]

(* cold  the first request ever: the limit isn't known yet
   warm  the limit is known, no window is open
   mid   one earlier request was answered; its window ends in one tick
   steps like warm, and the client knows the steps already
   full  another program has used up the bucket, and the client doesn't know it *)
Init ==
    /\ \E kind \in Kinds :
        \/ "cold" \in Starts /\ b = Bucket(1, 1, None, 0) /\ srv = Discord(kind, 0, 0, 0)
        \/ "warm" \in Starts /\ b = Bucket(Limit, Limit, None, 1) /\ srv = Discord(kind, 0, 0, 1)
        \/ "mid" \in Starts /\ b = Bucket(Limit, Limit - 1, 1, 1) /\ srv = Discord(kind, 1, 1, 1)
        \/ "steps" \in Starts /\ kind = "steps"
           /\ b = [Bucket(Limit, Limit, None, 1) EXCEPT !.step = Step, !.proof = TRUE] /\ srv = Discord(kind, 0, 0, 1)
        \/ "full" \in Starts /\ b = Bucket(Limit, Limit, None, 1) /\ srv = Discord(kind, Limit, Window, 2)
    /\ task = [t \in Tasks |-> Idle]
    /\ gate = TRUE /\ known = 0 /\ until = 0
    /\ budget = [cancels |-> Cancels, failures |-> Failures, globals |-> Globals, wrongs |-> Wrongs]
    /\ misled = 0 /\ excused = (srv.used = Limit) /\ seen = {}

\* What the event loop does for task t
Run(t) == \/ PassGate(t) \/ Woken(t) \/ WaitTimeout(t) \/ GetLock(t)
          \/ SleepDone(t) \/ BackoffDone(t) \/ RetryDone(t)

Next == \/ \E t \in Tasks : \/ Start(t) \/ Run(t) \/ Headers(t) \/ Body(t) \/ Raises(t)
                            \/ Handle(t) \/ Fail(t) \/ Wrong(t) \/ GlobalHit(t) \/ Cancel(t)
        \/ WindowTimer \/ StepTimer \/ QuotaTimer \/ Tick

\* The event loop runs what is due, time passes, and every request sent is
\* answered at some point (aiohttp's own timeout turns silence into an error).
\* Nothing says that a request must be started, fail or be cancelled.
Fairness == /\ \A t \in Tasks : WF_vars(Run(t)) /\ WF_vars(Handle(t))
                             /\ WF_vars(Headers(t) \/ Body(t) \/ Raises(t))
            /\ WF_vars(WindowTimer) /\ WF_vars(StepTimer) /\ WF_vars(QuotaTimer) /\ WF_vars(Tick)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ b.limit \in {1, Limit} /\ b.rem \in -(Window + Cardinality(Tasks))..Limit /\ b.left \in (-MaxTries * Cardinality(Tasks))..Limit
    /\ b.out \in 0..Cardinality(Tasks)
    /\ b.exp \in (None..Window) \cup {Inf} /\ b.ra \in (0..Window) \cup {Inf}
    /\ \A i \in 1..Len(b.pend) : b.fut[b.pend[i]] \in {"pending", "cancelled"}
    /\ b.step \in 0..Window /\ (Kinds = {"window"} => b.step = 0 /\ ~b.retry)
    /\ b.quota \in {None, 0, 1} /\ b.off \in {0, 1}
    /\ gate \in BOOLEAN /\ known \in 0..2 /\ until \in 0..2 /\ srv.used \in 0..Limit

\* `outgoing` is exactly the number of requests that hold a token: none leaks
TokensAreReturned == b.out = Cardinality({t \in Tasks : task[t].pc \in HoldsToken})

\* the _sleeping lock is held only by a request that sleeps on it
LockIsHeldBySleeper == b.lock # "free" => task[b.lock].pc \in {"wref", "xref"}

NoForeseeable429       == "429 the client could foresee" \notin seen
OneAsks                == "several requests asked although one is enough" \notin seen
NoSendDuringGlobal     == "sent during a known global limit" \notin seen
NoIdleTokens           == "waited although a token was free" \notin seen
NoPointlessWait        == "waited although Discord said that a token was free" \notin seen
CancelIsPrompt         == "slept after it was cancelled" \notin seen
GlobalNeverRaises      == "RateLimited raised for a global limit" \notin seen
RefusedOnlyWhenEmpty   == "refused although tokens were left" \notin seen
HarmlessResetsAreRetried == "harmless reset not retried" \notin seen
NoAddedDuplicates      == "repeated a request that may have worked" \notin seen
RetryAfterIsEnough     == "a refused request waited for longer than it was told to" \notin seen
RetryWaitsForItsWindow == "a retry waited for a window that its reply doesn't name" \notin seen
NoWaitBeyondMaximum    == "waited for longer than the maximum" \notin seen

\* when nobody uses the bucket and its window is over, its queue is empty, so
\* is_inactive() can be true
IdleBucketIsClean ==
    (/\ \A t \in Tasks : task[t].pc \in {"new", "done"}
     /\ b.quota = None    \* else `QuotaTimer` clears the queue, at most 1 s later
     /\ b.exp = None \/ (b.exp = 0 /\ ~Due)) => b.pend = <<>>

\* nobody waits forever
EveryRequestEnds == \A t \in Tasks : (task[t].pc # "new") ~> (task[t].pc = "done")

Symmetry == Permutations(Tasks)
=============================================================================
