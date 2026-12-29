------------------------- MODULE WebhookRatelimit -------------------------
(***************************************************************************)
(* The two webhook request adapters of discord.py, for ONE webhook:        *)
(*                                                                         *)
(*   "async"  AsyncWebhookAdapter.request + AsyncDeferredLock              *)
(*            (discord/webhook/async_.py). A call is an asyncio task. A    *)
(*            host is an event loop, each in its own OS thread.            *)
(*   "sync"   WebhookAdapter.request + DeferredLock                        *)
(*            (discord/webhook/sync.py). A host is an OS thread. It runs   *)
(*            one call at a time, and host 1 is the main thread.           *)
(*                                                                         *)
(* `Fixed` is the set of bug names treated as fixed. {} is the code as     *)
(* written. AllBugs is the proposed design.                                *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Calls,        \* calls of request(), as numbers 1..N
    Hosts,        \* event loops or threads, as numbers 1..H
    Modes,        \* a subset of {"async", "sync"}
    MaxAttempts,  \* the code's range(5)
    MaxCancels,   \* how many cancellations / KeyboardInterrupts may arrive
    Fixed

AllBugs == {"LeakedLock", "ForgottenDelay", "RetryBeforeReset", "StaleDelay",
            "HeadersAfterBody", "Text429", "FalsyResponse", "ResetErrno",
            "ResetWrapped", "CrossLoopLock", "PerThreadLocks", "LogUnderLock"}

\* Not a bug today: what goes wrong if PerThreadLocks is fixed carelessly.
\* Put this name in Fixed to share one adapter WITHOUT guarding lock creation.
Careless == "UnguardedCreation"

ASSUME Fixed \subseteq AllBugs \cup {Careless}

VARIABLES
    mode,       \* constant during a run
    host,       \* host[c]: where call c runs. Constant during a run
    pc,         \* pc[c]: where call c is
    result,     \* result[c]: what the caller got
    attempt,    \* attempt[c]: 1..MaxAttempts
    resp,       \* resp[c]: the reply being handled
    delta,      \* delta[c]: DeferredLock.delta is set
    due,        \* due[c]: the current sleep is over
    parent,     \* parent[c]: the call whose log record started call c, or 0
    warned,     \* warned[c]: a "rate limited" warning is waiting to be logged
    pinned,     \* pinned[c]: the caller still holds the exception of call c
    lockOf,     \* lockOf[c]: the lock object call c refers to, or 0
    locks,      \* locks[k]: the weak dictionary, one per lock domain k. 0 = no entry
    locked,     \* locked[l]
    queue,      \* queue[l]: calls waiting for lock l, oldest first
    slept,      \* slept[c]: call c found the lock taken and went to sleep
    relBy,      \* relBy[l]: the host that last woke the waiters of l
    loopOf,     \* loopOf[l]: the loop an asyncio.Lock is bound to, or 0
    timer,      \* timer[l]: a scheduled release (only in the fixed design)
    limited,    \* limited[h]: host h was told the quota is used up, not yet reset
    excused,    \* a sync wait was interrupted: the next early send is expected
    early,      \* a request was sent although the host knew it was too early
    cancels     \* cancellations so far

vars == <<mode, host, pc, result, attempt, resp, delta, due, parent, warned, pinned,
          lockOf, locks, locked, queue, slept, relBy, loopOf, timer, limited,
          excused, early, cancels>>

callVars == <<pc, result, attempt, resp, delta, due>>
lockVars == <<locked, queue, slept, relBy, loopOf, timer>>
constVars == <<mode, host>>

Locks == 1..Cardinality(Calls)
Async == mode = "async"
Sync == mode = "sync"

Has(bug) == bug \notin Fixed

(***************************************************************************)
(* Replies. "0" means X-Ratelimit-Remaining is 0.                          *)
(***************************************************************************)
Headers == {"final", "final0",      \* handled without a retry: 2xx, 4xx, and 429
                                    \* without a Via header (a Cloudflare ban)
            "err5xx", "err5xx0",
            "429json",      \* a normal rate limit: JSON with retry_after
            "429text"}      \* the same status, but the body is not a JSON object
Failures == {"reset",       \* connection reset, errno 54 (macOS) or 10054
             "resetOther",  \* connection reset, errno 104 (Linux) or 22 (Windows)
             "neterror"}    \* any other network error
Exhausted(r) == r \in {"final0", "err5xx0"}

(***************************************************************************)
(* What the caller gets. "documented" is data, a discord.py exception, a   *)
(* network error, or the caller's own cancellation.                        *)
(***************************************************************************)
Results == {"documented", "TypeError", "RuntimeError", "resetNotRetried"}

(***************************************************************************)
(* Which calls share a lock, and which locks still exist                   *)
(***************************************************************************)
\* The adapter is a default ContextVar value in async mode (one for the whole
\* process) and thread-local in sync mode (one per thread).
Domain(c) ==
    IF Async THEN IF Has("CrossLoopLock") THEN 1 ELSE host[c]
    ELSE IF Has("PerThreadLocks") /\ Careless \notin Fixed THEN host[c] ELSE 1

\* Who should respect a limit reported to host h. Threads can share a
\* threading.Lock. Event loops can't share an asyncio.Lock, so each learns alone.
Told(h) == IF Async THEN {h} ELSE Hosts

Referenced(l) ==
    \/ \E c \in Calls : lockOf[c] = l /\ (pc[c] # "done" \/ pinned[c])
    \/ timer[l] # "none"

Lookup(k) == IF locks[k] # 0 /\ Referenced(locks[k]) THEN locks[k] ELSE 0

FreeLocks == {l \in Locks : ~Referenced(l)}
NewLock == CHOOSE l \in FreeLocks : \A m \in FreeLocks : l <= m

(***************************************************************************)
(* Scheduling                                                              *)
(***************************************************************************)
Active(c) == pc[c] \notin {"idle", "done"}

\* One thread runs one call at a time, except a call made by a logging handler
\* inside another call. One event loop runs no other task between two
\* statements without an await ("create" is such a gap).
\*
\* Calls on one host are interchangeable until they start, so they start in
\* number order. This drops only mirror images of the same run.
MyTurn(c) == \A d \in Calls : (d < c /\ host[d] = host[c]) => pc[d] # "idle"

MayStart(c) ==
    IF Sync THEN \A d \in Calls : host[d] = host[c] => ~Active(d)
    ELSE \A d \in Calls : host[d] = host[c] => pc[d] # "create"

Undisturbed(c) ==
    Async => \A d \in Calls \ {c} : host[d] = host[c] => pc[d] # "create"

Init ==
    /\ mode \in Modes
    /\ host \in {f \in [Calls -> Hosts] : \* sorted: again only mirror images are dropped
                    \A c, d \in Calls : c < d => f[c] <= f[d]}
    /\ pc = [c \in Calls |-> "idle"]
    /\ result = [c \in Calls |-> "none"]
    /\ attempt = [c \in Calls |-> 0]
    /\ resp = [c \in Calls |-> "none"]
    /\ delta = [c \in Calls |-> FALSE]
    /\ due = [c \in Calls |-> FALSE]
    /\ parent = [c \in Calls |-> 0]
    /\ warned = [c \in Calls |-> FALSE]
    /\ pinned = [c \in Calls |-> FALSE]
    /\ lockOf = [c \in Calls |-> 0]
    /\ locks = [k \in Hosts |-> 0]
    /\ locked = [l \in Locks |-> FALSE]
    /\ queue = [l \in Locks |-> <<>>]
    /\ slept = [c \in Calls |-> FALSE]
    /\ relBy = [l \in Locks |-> 0]
    /\ loopOf = [l \in Locks |-> 0]
    /\ timer = [l \in Locks |-> "none"]
    /\ limited = [h \in Hosts |-> FALSE]
    /\ excused = FALSE
    /\ early = FALSE
    /\ cancels = 0

\* slept, relBy and loopOf matter only if two event loops can share a lock.
\* Elsewhere they keep their initial values, to save states.
LoopsShare == Async /\ Has("CrossLoopLock")
Released(l, h) == IF LoopsShare THEN [relBy EXCEPT ![l] = h] ELSE relBy

(***************************************************************************)
(* Getting the lock                                                        *)
(***************************************************************************)
\* Call c now refers to lock l and calls acquire().
\* `lk` is the lock state to start from (a new lock is reset first).
Arrive(c, l, lk) ==
    LET mustWait == lk.locked[l] \/ lk.queue[l] # <<>>
        wrongLoop == LoopsShare /\ mustWait /\ lk.loopOf[l] \notin {0, host[c]}
    IN IF wrongLoop
       THEN \* asyncio.Lock: "is bound to a different event loop"
            /\ pc' = [pc EXCEPT ![c] = "done"]
            /\ result' = [result EXCEPT ![c] = "RuntimeError"]
            /\ locked' = lk.locked /\ queue' = lk.queue /\ loopOf' = lk.loopOf
            /\ relBy' = lk.relBy
            /\ UNCHANGED <<slept, lockOf>>
       ELSE /\ pc' = [pc EXCEPT ![c] = "wait"]
            /\ queue' = [lk.queue EXCEPT ![l] = Append(@, c)]
            /\ slept' = [slept EXCEPT ![c] = LoopsShare /\ mustWait]
            /\ loopOf' = IF LoopsShare /\ mustWait THEN [lk.loopOf EXCEPT ![l] = host[c]] ELSE lk.loopOf
            /\ locked' = lk.locked /\ relBy' = lk.relBy
            /\ lockOf' = [lockOf EXCEPT ![c] = l]
            /\ UNCHANGED result

Current == [locked |-> locked, queue |-> queue, loopOf |-> loopOf, relBy |-> relBy]
Fresh(l) == [locked |-> [locked EXCEPT ![l] = FALSE], queue |-> [queue EXCEPT ![l] = <<>>],
             loopOf |-> [loopOf EXCEPT ![l] = 0], relBy |-> [relBy EXCEPT ![l] = 0]]

CreateAndArrive(c) ==
    LET l == NewLock IN
    \* A dead lock's number is used again, so drop dead entries that show it
    /\ locks' = [k \in Hosts |-> IF k = Domain(c) THEN l
                                ELSE IF locks[k] = l THEN 0 ELSE locks[k]]
    /\ Arrive(c, l, Fresh(l))

\* request(): `try: lock = self._locks[bucket] except KeyError:`. Shared by
\* Start and by a call made from a logging handler.
Enter(c) ==
    LET k == Domain(c) IN
    IF Lookup(k) # 0
    THEN Arrive(c, Lookup(k), Current) /\ UNCHANGED locks
    ELSE IF Sync /\ ~Has("PerThreadLocks") /\ Careless \notin Fixed
         THEN CreateAndArrive(c)  \* fixed design: lookup and creation under one guard
         ELSE /\ pc' = [pc EXCEPT ![c] = "create"]
              /\ UNCHANGED <<result, locks, locked, queue, loopOf, relBy, lockOf, slept>>

Start(c) ==
    /\ pc[c] = "idle" /\ MyTurn(c) /\ MayStart(c)
    /\ Enter(c)
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, parent, warned, pinned, timer,
                   limited, excused, early, cancels>>

\* request(): `self._locks[bucket] = lock = Lock()`. It overwrites any entry
\* that another thread made since the lookup.
Create(c) ==
    /\ pc[c] = "create"
    /\ CreateAndArrive(c)
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, parent, warned, pinned, timer,
                   limited, excused, early, cancels>>

\* Whether call c, waiting on lock l, may take it. asyncio.Lock is first in,
\* first out. threading.Lock wakes any waiter.
Takeable(c) ==
    /\ pc[c] = "wait" /\ ~locked[lockOf[c]] /\ Undisturbed(c)
    /\ Async => Head(queue[lockOf[c]]) = c

\* A waiting task is woken by future.set_result(), which does NOT wake the
\* event loop of another thread.
WakeArrives(c) == ~slept[c] \/ relBy[lockOf[c]] = host[c]

TakeLock(c) ==
    /\ Takeable(c)
    /\ locked' = [locked EXCEPT ![lockOf[c]] = TRUE]
    /\ queue' = [queue EXCEPT ![lockOf[c]] = SelectSeq(@, LAMBDA d : d # c)]
    /\ pc' = [pc EXCEPT ![c] = "send"]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, due, parent, warned, pinned, lockOf,
                   locks, slept, relBy, loopOf, timer, limited, excused, early, cancels>>

\* __aenter__ / __enter__ returns
Acquire(c) == TakeLock(c) /\ WakeArrives(c)

\* The other loop happened to run for an unrelated reason. Never guaranteed.
StrayWake(c) == TakeLock(c) /\ ~WakeArrives(c)

(***************************************************************************)
(* Leaving the lock: DeferredLock.__exit__ / AsyncDeferredLock.__aexit__   *)
(***************************************************************************)
\* What follows the release: the caller gets the result, unless the fixed
\* design still has a warning to log.
AfterRelease(c, warn) == IF warn /\ ~Has("LogUnderLock") THEN "logAfter" ELSE "done"

\* The `async with` body ends with result r. `d` is DeferredLock.delta and
\* `lim` says whether the reported reset is still ahead.
Leave(c, r, d, lim, warn) ==
    LET wait == d /\ (Has("StaleDelay") \/ lim)
        byTimer == wait /\ Async /\ ~Has("ForgottenDelay")
        l == lockOf[c]
        gone == ~wait \/ byTimer
    IN /\ result' = [result EXCEPT ![c] = r]
       /\ delta' = [delta EXCEPT ![c] = FALSE]
       /\ attempt' = [attempt EXCEPT ![c] = 0]
       /\ resp' = [resp EXCEPT ![c] = "none"]
       /\ warned' = [warned EXCEPT ![c] = warn /\ ~gone]
       /\ pc' = [pc EXCEPT ![c] = IF gone THEN AfterRelease(c, warn) ELSE "exitDelay"]
       /\ lockOf' = [lockOf EXCEPT ![c] = IF gone THEN 0 ELSE l]
       /\ due' = [due EXCEPT ![c] = ~gone /\ ~lim]
       /\ IF byTimer
          THEN \* fixed: loop.call_later(rest, lock.release), then return at once
               /\ timer' = [timer EXCEPT ![l] = IF lim THEN "set" ELSE "due"]
               /\ relBy' = Released(l, host[c])
               /\ UNCHANGED locked
          ELSE IF wait
          THEN \* as written: `await asyncio.sleep(self.delta)` / `time.sleep`
               UNCHANGED <<timer, relBy, locked>>
          ELSE /\ locked' = [locked EXCEPT ![l] = FALSE]
               /\ relBy' = Released(l, host[c])
               /\ UNCHANGED timer

ExitDelayDone(c) ==
    /\ pc[c] = "exitDelay" /\ due[c] /\ Undisturbed(c)
    /\ pc' = [pc EXCEPT ![c] = AfterRelease(c, warned[c])]
    /\ warned' = [warned EXCEPT ![c] = FALSE]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ locked' = [locked EXCEPT ![lockOf[c]] = FALSE]
    /\ relBy' = Released(lockOf[c], host[c])
    /\ lockOf' = [lockOf EXCEPT ![c] = 0]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, parent, pinned, locks, queue, slept,
                   loopOf, timer, limited, excused, early, cancels>>

TimerFires(l) ==
    /\ timer[l] = "due"
    /\ timer' = [timer EXCEPT ![l] = "none"]
    /\ locked' = [locked EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<constVars, callVars, parent, warned, pinned, lockOf, locks, queue, slept,
                   relBy, loopOf, limited, excused, early, cancels>>

(***************************************************************************)
(* The retry loop                                                          *)
(***************************************************************************)
\* `session.request(...)` of the next attempt
Send(c) ==
    /\ pc[c] = "send" /\ Undisturbed(c)
    /\ pc' = [pc EXCEPT ![c] = "inflight"]
    /\ attempt' = [attempt EXCEPT ![c] = @ + 1]
    /\ early' = (early \/ (limited[host[c]] /\ ~excused))
    /\ UNCHANGED <<constVars, result, resp, delta, due, parent, warned, pinned, lockOf, locks,
                   lockVars, limited, excused, cancels>>

Tell(c, yes) ==
    IF yes THEN limited' = [h \in Hosts |-> limited[h] \/ h \in Told(host[c])]
    ELSE UNCHANGED limited

\* The status line and headers arrive. async: the body is a second await
\* (`await json_or_text(response)`). sync: requests has read the body already.
Reply(c, r) ==
    /\ pc[c] = "inflight" /\ Undisturbed(c)
    /\ resp' = [resp EXCEPT ![c] = r]
    /\ pc' = [pc EXCEPT ![c] = IF Async THEN "body" ELSE "handle"]
    /\ Tell(c, Exhausted(r))
    /\ delta' = [delta EXCEPT ![c] = @ \/ (Exhausted(r) /\ (Sync \/ ~Has("HeadersAfterBody")))]
    /\ UNCHANGED <<constVars, result, attempt, due, parent, warned, pinned, lockOf, locks,
                   lockVars, excused, early, cancels>>

BodyArrives(c) ==
    /\ pc[c] = "body" /\ Undisturbed(c)
    /\ pc' = [pc EXCEPT ![c] = "handle"]
    /\ delta' = [delta EXCEPT ![c] = @ \/ Exhausted(resp[c])]
    /\ UNCHANGED <<constVars, result, attempt, resp, due, parent, warned, pinned, lockOf, locks,
                   lockVars, limited, excused, early, cancels>>

\* The connection breaks while the body arrives (aiohttp.ClientPayloadError)
BodyFails(c) ==
    /\ pc[c] = "body" /\ Undisturbed(c)
    /\ Leave(c, "documented", delta[c], limited[host[c]], warned[c])
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, cancels>>

\* `if response:` after the loop. requests.Response is falsy for 4xx and 5xx.
OutOfAttempts ==
    IF Sync /\ Has("FalsyResponse") THEN "RuntimeError" ELSE "documented"

\* `await asyncio.sleep(1 + attempt * 2)` / `time.sleep(...)`
Backoff(c) ==
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ due' = [due EXCEPT ![c] = Has("RetryBeforeReset") \/ ~delta[c] \/ ~limited[host[c]]]

HandleFinal(c) ==
    LET r == resp[c]
        res == IF r = "429text" /\ Has("Text429") THEN "TypeError" ELSE "documented"
    IN /\ pc[c] = "handle" /\ Undisturbed(c)
       /\ r \in {"final", "final0", "429text"}
       /\ Leave(c, res, delta[c], limited[host[c]], warned[c])
       /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                      early, cancels>>

Handle5xx(c) ==
    /\ pc[c] = "handle" /\ resp[c] \in {"err5xx", "err5xx0"} /\ Undisturbed(c)
    /\ Backoff(c)
    /\ resp' = [resp EXCEPT ![c] = "none"]
    /\ UNCHANGED <<constVars, result, attempt, delta, parent, warned, pinned, lockOf,
                   locks, lockVars, limited, excused, early, cancels>>

\* The wait for `retry_after`. Fixed: the limit is also recorded in the
\* deferred lock, so that it outlives this call.
SleepRetryAfter(c) ==
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ delta' = [delta EXCEPT ![c] = @ \/ (Async /\ ~Has("ForgottenDelay"))]

Handle429(c) ==
    /\ pc[c] = "handle" /\ resp[c] = "429json" /\ Undisturbed(c)
    /\ Tell(c, TRUE)
    /\ resp' = [resp EXCEPT ![c] = "none"]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ IF Sync /\ Has("LogUnderLock")
       THEN pc' = [pc EXCEPT ![c] = "logInside"] /\ UNCHANGED <<warned, delta>>
       ELSE warned' = [warned EXCEPT ![c] = Sync] /\ SleepRetryAfter(c)
    /\ UNCHANGED <<constVars, result, attempt, parent, pinned, lockOf, locks, lockVars, excused,
                   early, cancels>>

\* `except OSError as e: if attempt < 4 and e.errno in (54, 10054)`.
\* requests wraps the OSError, so its errno is None.
Retried(r) ==
    CASE r = "neterror" -> FALSE
      [] r = "reset"    -> Async \/ ~Has("ResetWrapped")
      [] r = "resetOther" -> ~Has("ResetErrno") /\ (Async \/ ~Has("ResetWrapped"))

RequestFails(c, r) ==
    /\ pc[c] = "inflight" /\ Undisturbed(c)
    /\ IF Retried(r) /\ attempt[c] < MaxAttempts
       THEN Backoff(c) /\ UNCHANGED <<result, attempt, resp, delta, warned, lockOf, timer, relBy, locked>>
       ELSE Leave(c, IF r # "neterror" /\ attempt[c] < MaxAttempts THEN "resetNotRetried" ELSE "documented", delta[c], limited[host[c]], warned[c])
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused, early,
                   cancels>>

\* The sleep between two attempts ends: `continue`
SleepDone(c) ==
    /\ pc[c] = "sleep" /\ due[c] /\ Undisturbed(c)
    /\ IF attempt[c] < MaxAttempts
       THEN /\ pc' = [pc EXCEPT ![c] = "send"]
            /\ due' = [due EXCEPT ![c] = FALSE]
            /\ UNCHANGED <<result, attempt, resp, delta, warned, lockOf, timer, relBy, locked>>
       ELSE Leave(c, OutOfAttempts, delta[c], limited[host[c]], warned[c])
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused, early,
                   cancels>>

(***************************************************************************)
(* The warning about a 429, and a logging handler that sends it through    *)
(* the same webhook. Sync only: the handler runs inside _log.warning().    *)
(***************************************************************************)
LogPlain(c) ==
    /\ pc[c] \in {"logInside", "logAfter"}
    /\ IF pc[c] = "logInside" THEN SleepRetryAfter(c)
       ELSE pc' = [pc EXCEPT ![c] = "done"] /\ UNCHANGED delta
    /\ due' = [due EXCEPT ![c] = pc[c] = "logInside" /\ ~limited[host[c]]]
    /\ UNCHANGED <<constVars, result, attempt, resp, parent, warned, pinned, lockOf, locks,
                   lockVars, limited, excused, early, cancels>>

\* The handler calls webhook.send(): call d, on the same thread
LogToWebhook(c, d) ==
    /\ pc[c] \in {"logInside", "logAfter"}
    /\ pc[d] = "idle" /\ host[d] = host[c] /\ MyTurn(d)
    /\ \A e \in Calls : parent[e] # c
    /\ parent' = [parent EXCEPT ![d] = c]
    /\ Enter(d)
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, warned, pinned, timer, limited, excused,
                   early, cancels>>

\* c is inside the handler, blocked until the handler's own call is done
InHandler(c) == \E d \in Calls : parent[d] = c /\ Active(d)

(***************************************************************************)
(* task.cancel() / asyncio.wait_for() timeout, or KeyboardInterrupt        *)
(***************************************************************************)
Interruptible(c) ==
    /\ cancels < MaxCancels
    /\ ~InHandler(c)
    /\ Sync => host[c] = 1 /\ parent[c] = 0  \* Python delivers Ctrl-C to the main thread
    /\ Undisturbed(c)

CancelWaiting(c) ==
    /\ pc[c] = "wait" /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ result' = [result EXCEPT ![c] = "documented"]
    /\ queue' = [queue EXCEPT ![lockOf[c]] = SelectSeq(@, LAMBDA d : d # c)]
    \* asyncio.Lock.acquire passes a wakeup on when a woken waiter is cancelled
    /\ relBy' = IF locked[lockOf[c]] THEN relBy ELSE Released(lockOf[c], host[c])
    /\ lockOf' = [lockOf EXCEPT ![c] = 0]
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, parent, warned, pinned, locks, locked, slept,
                   loopOf, timer, limited, excused, early>>

\* An interrupted sync wait can't be handed to a timer. The next send may be
\* early. The server then answers 429 and the retry loop waits again.
CancelRunning(c) ==
    /\ pc[c] \in {"inflight", "body", "sleep"} /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ Leave(c, "documented", delta[c], limited[host[c]], warned[c])
    /\ excused' = (excused \/ (Sync /\ limited[host[c]]))
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, early>>

\* The exception leaves __aexit__ / __exit__ before `self.lock.release()`.
\* Fixed: `finally: self.lock.release()`.
CancelExitDelay(c) ==
    /\ pc[c] = "exitDelay" /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ result' = [result EXCEPT ![c] = "documented"]
    /\ excused' = (excused \/ Sync)
    /\ IF Has("LeakedLock")
       THEN /\ pc' = [pc EXCEPT ![c] = "done"]
            /\ \E p \in BOOLEAN :
                /\ pinned' = [pinned EXCEPT ![c] = p]
                /\ lockOf' = [lockOf EXCEPT ![c] = IF p THEN @ ELSE 0]
            /\ UNCHANGED <<locked, relBy>>
       ELSE /\ pc' = [pc EXCEPT ![c] = AfterRelease(c, warned[c])]
            /\ locked' = [locked EXCEPT ![lockOf[c]] = FALSE]
            /\ relBy' = Released(lockOf[c], host[c])
            /\ lockOf' = [lockOf EXCEPT ![c] = 0]
            /\ UNCHANGED pinned
    /\ warned' = [warned EXCEPT ![c] = FALSE]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<constVars, attempt, resp, delta, parent, locks, queue, slept, loopOf, timer,
                   limited, early>>

(***************************************************************************)
(* Discord's window resets, and every wait for that reset is over          *)
(***************************************************************************)
WindowResets ==
    /\ \E h \in Hosts : limited[h]
    /\ limited' = [h \in Hosts |-> FALSE]
    /\ excused' = FALSE
    /\ due' = [c \in Calls |-> due[c] \/ pc[c] \in {"sleep", "exitDelay"}]
    /\ timer' = [l \in Locks |-> IF timer[l] = "set" THEN "due" ELSE timer[l]]
    /\ UNCHANGED <<constVars, pc, result, attempt, resp, delta, parent, warned, pinned, lockOf,
                   locks, locked, queue, slept, relBy, loopOf, early, cancels>>

(***************************************************************************)
(* The whole system                                                        *)
(***************************************************************************)
\* Steps the code takes by itself, plus Discord's answer (the HTTP client
\* always ends a request at some point) and the logging handler.
Progress(c) ==
    \/ Create(c) \/ Acquire(c) \/ Send(c)
    \/ \E r \in Headers : Reply(c, r)
    \/ \E r \in Failures : RequestFails(c, r)
    \/ BodyArrives(c) \/ BodyFails(c)
    \/ HandleFinal(c) \/ Handle5xx(c) \/ Handle429(c)
    \/ SleepDone(c) \/ ExitDelayDone(c)
    \/ ~InHandler(c) /\ LogPlain(c)

Done == \A c \in Calls : pc[c] = "done"

Next ==
    \/ \E c \in Calls :
        \/ Start(c) \/ Progress(c) \/ StrayWake(c)
        \/ CancelWaiting(c) \/ CancelRunning(c) \/ CancelExitDelay(c)
        \/ \E d \in Calls \ {c} : LogToWebhook(c, d)
    \/ \E l \in Locks : TimerFires(l)
    \/ WindowResets

\* Fair: the code's own steps, a reply or network error for each request,
\* timers, and the window reset. NOT fair: Start, LogToWebhook, StrayWake and
\* every cancellation: they may never happen.
Fairness ==
    /\ \A c \in Calls : WF_vars(Progress(c))
    /\ \A l \in Locks : WF_vars(TimerFires(l))
    /\ WF_vars(WindowResets)

Spec == Init /\ [][Next]_vars /\ Fairness

(***************************************************************************)
(* Properties                                                              *)
(***************************************************************************)
TypeOK ==
    /\ mode \in {"async", "sync"} /\ host \in [Calls -> Hosts]
    /\ pc \in [Calls -> {"idle", "create", "wait", "send", "inflight", "body", "handle", "sleep",
                         "logInside", "logAfter", "exitDelay", "done"}]
    /\ result \in [Calls -> Results \cup {"none"}]
    /\ attempt \in [Calls -> 0..MaxAttempts]
    /\ resp \in [Calls -> Headers \cup Failures \cup {"none"}]
    /\ timer \in [Locks -> {"none", "set", "due"}]
    /\ parent \in [Calls -> Calls \cup {0}] /\ lockOf \in [Calls -> Locks \cup {0}]

Holds(c) == pc[c] \in {"send", "inflight", "body", "handle", "sleep", "logInside", "exitDelay"}

\* Calls that share a webhook and could share a lock never send at the same time
OneSenderAtATime ==
    \A c, d \in Calls :
        (c # d /\ Holds(c) /\ Holds(d)) => (Async /\ host[c] # host[d])

\* A locked lock that anybody can still reach has somebody who will release it
LockHasOwner ==
    \A l \in Locks : (locked[l] /\ Referenced(l)) =>
        \/ timer[l] # "none"
        \/ \E c \in Calls : lockOf[c] = l /\ Holds(c)

\* No request is sent while a reported limit is known to be still in force
NoEarlySend == ~early

\* A deferred delay starts only while a reported limit is still in force
NoStaleDelay == [][\A c \in Calls :
    \/ pc[c] # "exitDelay" /\ pc'[c] = "exitDelay"
    \/ Holds(c) /\ timer'[lockOf[c]] # "none"
    => limited[host[c]]]_vars

\* The caller gets data or a documented exception, not an internal error
HonestResult == \A c \in Calls : result[c] \notin {"TypeError", "RuntimeError"}

\* A connection reset reaches the caller only when no attempts are left
ResetsAreRetried == \A c \in Calls : result[c] # "resetNotRetried"

\* Every call that starts ends: nobody waits forever
EveryCallFinishes == \A c \in Calls : (pc[c] # "idle") ~> (pc[c] = "done")

(***************************************************************************)
(* Values of Fixed for the configs. Each leaves out one fix, and any other *)
(* fix that would hide the bug.                                            *)
(***************************************************************************)
Without_LeakedLock == AllBugs \ {"LeakedLock", "ForgottenDelay"}
Without_LeakedLockSync == AllBugs \ {"LeakedLock"}
Without_ForgottenDelay == AllBugs \ {"ForgottenDelay"}
Without_RetryBeforeReset == AllBugs \ {"RetryBeforeReset"}
Without_StaleDelay == AllBugs \ {"StaleDelay"}
Without_HeadersAfterBody == AllBugs \ {"HeadersAfterBody"}
Without_Text429 == AllBugs \ {"Text429"}
Without_FalsyResponse == AllBugs \ {"FalsyResponse"}
Without_ResetErrno == AllBugs \ {"ResetErrno"}
Without_ResetWrapped == AllBugs \ {"ResetWrapped"}
Without_CrossLoopLock == AllBugs \ {"CrossLoopLock"}
Without_PerThreadLocks == AllBugs \ {"PerThreadLocks"}
Without_LogUnderLock == AllBugs \ {"LogUnderLock"}
With_UnguardedCreation == AllBugs \cup {Careless}
=============================================================================
