------------------------- MODULE WebhookRatelimit -------------------------
(***************************************************************************)
(* The two webhook request adapters of discord.py, for ONE webhook:        *)
(*                                                                         *)
(*   "async"  AsyncWebhookAdapter.request + AsyncDeferredLock              *)
(*            (discord/webhook/async_.py). A call is an asyncio task. A    *)
(*            host is an event loop, each in its own OS thread.            *)
(*   "sync"   WebhookAdapter.request + DeferredLock                        *)
(*            (discord/webhook/sync.py). The adapter is thread-local, so   *)
(*            threads share nothing: one thread (host 1) is enough. It     *)
(*            runs one call at a time, but a call can start another call   *)
(*            from inside itself (see Reenter).                            *)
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
            "LimitHeaderLost", "Bad429Body", "FalsyResponse", "ResetErrno",
            "ResetWrapped", "CrossLoopLock", "SelfDeadlock"}

\* Fixes that look right but add a new problem. Put a name in Fixed to see it.
Careless == {"RetryAnyReset",  \* retry every connection reset
             "UnguardedLog",   \* SelfDeadlock fixed without the "already logging" flag
             "ReleaseTwice"}   \* a release timer AND `finally: release()`

ASSUME Fixed \subseteq AllBugs \cup Careless

VARIABLES
    mode,       \* constant during a run
    host,       \* host[c]: where call c runs. Constant during a run
    pc,         \* pc[c]: where call c is
    result,     \* result[c]: what the caller got
    attempt,    \* attempt[c]: 1..MaxAttempts
    resp,       \* resp[c]: the reply being handled
    delta,      \* delta[c]: DeferredLock.delta is set
    due,        \* due[c]: the current sleep is over
    parent,     \* parent[c]: the call that call c was made from, or 0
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
    added,      \* a fix sends a request again that the server already handled
    cancels     \* cancellations so far

vars == <<mode, host, pc, result, attempt, resp, delta, due, parent, pinned, lockOf, locks,
          locked, queue, slept, relBy, loopOf, timer, limited, excused, early, added, cancels>>

callVars == <<pc, result, attempt, resp, delta, due>>
lockVars == <<locked, queue, slept, relBy, loopOf, timer>>
constVars == <<mode, host>>

Locks == 1..Cardinality(Calls)
Async == mode = "async"
Sync == mode = "sync"

Has(bug) == bug \notin Fixed

(***************************************************************************)
(* Replies. "0" at the end means X-Ratelimit-Remaining is 0.               *)
(***************************************************************************)
Headers == {"final", "final0",      \* handled without a retry: 2xx, 4xx, and 429
                                    \* without a Via header (a Cloudflare ban)
            "err5xx", "err5xx0",
            "429json", "429json0",  \* a normal rate limit: JSON with retry_after
            "429bad", "429bad0"}    \* the same status, but no retry_after in the body
Exhausted(r) == r \in {"final0", "err5xx0", "429json0", "429bad0"}
Is429(r) == r \in {"429json", "429json0", "429bad", "429bad0"}

(***************************************************************************)
(* Connection resets                                                       *)
(*   known   the errno is 54 (macOS) or 10054 (Windows selector loop). If  *)
(*           not: 104 (Linux) or 22 (Windows default loop).                *)
(*   stage   "connect": no part of the request was sent. "sent": it was    *)
(*           sent, but the server did not handle it. "handled": the server *)
(*           handled it, and only the reply was lost.                      *)
(*   safe    repeating the request does no harm: GET or DELETE, not POST   *)
(***************************************************************************)
Resets == [known : BOOLEAN, stage : {"connect", "sent", "handled"}, safe : BOOLEAN]

\* The code as written: `if attempt < 4 and e.errno in (54, 10054)`. For any
\* method. requests wraps the error, so its errno is None.
RetriedToday(f) == Async /\ f.known

\* The code can tell that a retry is harmless. aiohttp has its own exception
\* type for a failed connect (ClientConnectorError). requests has not.
KnownHarmless(f) == f.safe \/ (Async /\ f.stage = "connect")

Retried(f) ==
    \/ RetriedToday(f)
    \/ KnownHarmless(f) /\ ~Has(IF Async THEN "ResetErrno" ELSE "ResetWrapped")
    \/ "RetryAnyReset" \in Fixed

(***************************************************************************)
(* What the caller gets. "documented" is data, a discord.py exception, a   *)
(* network error, or the caller's own cancellation.                        *)
(***************************************************************************)
Results == {"documented", "TypeError", "RuntimeError", "resetNotRetried"}

(***************************************************************************)
(* Which calls share a lock, and which locks still exist                   *)
(***************************************************************************)
\* In async mode the adapter is the default value of a ContextVar: one for the
\* whole process.
Domain(c) == IF Async /\ Has("CrossLoopLock") THEN 1 ELSE host[c]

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
Holds(c) == pc[c] \in {"send", "inflight", "body", "handle", "sleep", "logging", "exitDelay"}

\* c made another call from inside itself, and that call is not done
Blocked(c) == \E d \in Calls : parent[d] = c /\ Active(d)

\* Calls on one host are interchangeable until they start, so they start in
\* number order. This drops only mirror images of the same run.
MyTurn(c) == \A d \in Calls : (d < c /\ host[d] = host[c]) => pc[d] # "idle"

\* A thread starts an unrelated call only when the last one is done
MayStart(c) == Sync => \A d \in Calls : ~Active(d)

Init ==
    /\ mode \in Modes
    /\ host \in {f \in [Calls -> Hosts] : \* sorted: again only mirror images are dropped
                    \A c, d \in Calls : c < d => f[c] <= f[d]}
    /\ Sync => \A c \in Calls : host[c] = 1
    /\ pc = [c \in Calls |-> "idle"]
    /\ result = [c \in Calls |-> "none"]
    /\ attempt = [c \in Calls |-> 0]
    /\ resp = [c \in Calls |-> "none"]
    /\ delta = [c \in Calls |-> FALSE]
    /\ due = [c \in Calls |-> FALSE]
    /\ parent = [c \in Calls |-> 0]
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
    /\ added = FALSE
    /\ cancels = 0

\* slept, relBy and loopOf matter only if two event loops can share a lock.
\* Elsewhere they keep their initial values, to save states.
LoopsShare == Async /\ Has("CrossLoopLock")
WokenBy(l, h) == IF LoopsShare THEN [relBy EXCEPT ![l] = h] ELSE relBy

\* The lock after call c lets go of it. In sync mode the call around c, if
\* any, still holds a re-entrant lock.
FreedBy(c, l) == [locked EXCEPT ![l] = \E d \in Calls \ {c} : Sync /\ lockOf[d] = l /\ Holds(d)]

(***************************************************************************)
(* Getting the lock                                                        *)
(***************************************************************************)
\* request(), from the dictionary lookup to __aenter__ / __enter__. It has no
\* suspension point if the lock is free: asyncio.Lock.acquire() then returns
\* without suspending. In sync mode only the thread itself can hold the lock.
Enter(c) ==
    LET k == Domain(c)
        found == Lookup(k)
        l == IF found # 0 THEN found ELSE NewLock
        busy == found # 0 /\ (locked[l] \/ queue[l] # <<>>)
        mustWait == busy /\ ~(Sync /\ ~Has("SelfDeadlock"))  \* fixed: threading.RLock
        boundTo == IF found # 0 THEN loopOf[l] ELSE 0
    IN /\ locks' = [j \in Hosts |-> IF j = k THEN l
                     \* A dead lock's number is used again: drop dead entries that show it
                     ELSE IF found = 0 /\ locks[j] = l THEN 0 ELSE locks[j]]
       /\ relBy' = IF found = 0 THEN [relBy EXCEPT ![l] = 0] ELSE relBy
       /\ IF ~mustWait
          THEN /\ pc' = [pc EXCEPT ![c] = "send"]
               /\ locked' = [locked EXCEPT ![l] = TRUE]
               /\ queue' = [queue EXCEPT ![l] = <<>>]
               /\ loopOf' = [loopOf EXCEPT ![l] = boundTo]
               /\ lockOf' = [lockOf EXCEPT ![c] = l]
               /\ UNCHANGED <<result, slept>>
          ELSE IF LoopsShare /\ boundTo \notin {0, host[c]}
          THEN \* asyncio.Lock: "is bound to a different event loop"
               /\ pc' = [pc EXCEPT ![c] = "done"]
               /\ result' = [result EXCEPT ![c] = "RuntimeError"]
               /\ UNCHANGED <<locked, queue, loopOf, lockOf, slept>>
          ELSE /\ pc' = [pc EXCEPT ![c] = "wait"]
               /\ queue' = [queue EXCEPT ![l] = Append(@, c)]
               /\ slept' = [slept EXCEPT ![c] = LoopsShare]
               /\ loopOf' = IF LoopsShare THEN [loopOf EXCEPT ![l] = host[c]] ELSE loopOf
               /\ lockOf' = [lockOf EXCEPT ![c] = l]
               /\ UNCHANGED <<locked, result>>

Start(c) ==
    /\ pc[c] = "idle" /\ MyTurn(c) /\ MayStart(c)
    /\ Enter(c)
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, parent, pinned, timer, limited,
                   excused, early, added, cancels>>

\* Sync only: while call c runs, other code on its thread sends to the same
\* webhook (call d), and c goes on only when d is done. That code is
\*   at "logging"    a logging handler that got the "rate limited" warning
\*   at "inflight"   a response hook of requests, or a signal handler
\*   at the sleeps   a signal handler
\* It may happen again and again. Outside logging, the inner call does not
\* start further calls: such a hook would never end even without this library.
Reenter(c, d) ==
    /\ Sync /\ ~Blocked(c)
    /\ pc[c] = "logging" \/ (pc[c] \in {"inflight", "sleep", "exitDelay"} /\ parent[c] = 0)
    /\ pc[d] = "idle" /\ MyTurn(d)
    /\ parent' = [parent EXCEPT ![d] = c]
    /\ Enter(d)
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, pinned, timer, limited, excused,
                   early, added, cancels>>

\* A waiting task is woken by future.set_result(), which does NOT wake the
\* event loop of another thread.
WakeArrives(c) == ~slept[c] \/ relBy[lockOf[c]] = host[c]

\* A waiter gets the lock, first in, first out
TakeLock(c) ==
    /\ pc[c] = "wait" /\ ~locked[lockOf[c]] /\ Head(queue[lockOf[c]]) = c
    /\ locked' = [locked EXCEPT ![lockOf[c]] = TRUE]
    /\ queue' = [queue EXCEPT ![lockOf[c]] = Tail(@)]
    /\ pc' = [pc EXCEPT ![c] = "send"]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, due, parent, pinned, lockOf, locks,
                   slept, relBy, loopOf, timer, limited, excused, early, added, cancels>>

Acquire(c) == TakeLock(c) /\ WakeArrives(c)

\* The other loop happened to run for an unrelated reason. Never guaranteed.
StrayWake(c) == TakeLock(c) /\ ~WakeArrives(c)

(***************************************************************************)
(* Leaving the lock: DeferredLock.__exit__ / AsyncDeferredLock.__aexit__   *)
(***************************************************************************)
\* The `with` body of call c ends with result r. `delta[c]` is
\* DeferredLock.delta, and `limited` says if the reported reset is still ahead.
Leave(c, r) ==
    LET lim == limited[host[c]]
        wait == delta[c] /\ (Has("StaleDelay") \/ lim)
        byTimer == wait /\ Async /\ ~Has("ForgottenDelay")
        l == lockOf[c]
        gone == ~wait \/ byTimer
    IN /\ result' = [result EXCEPT ![c] = r]
       /\ delta' = [delta EXCEPT ![c] = FALSE]
       /\ attempt' = [attempt EXCEPT ![c] = 0]
       /\ resp' = [resp EXCEPT ![c] = "none"]
       /\ pc' = [pc EXCEPT ![c] = IF gone THEN "done" ELSE "exitDelay"]
       /\ lockOf' = [lockOf EXCEPT ![c] = IF gone THEN 0 ELSE l]
       /\ due' = [due EXCEPT ![c] = ~gone /\ ~lim]
       /\ IF byTimer
          THEN \* fixed: loop.call_later(rest, lock.release), then return at once
               /\ timer' = [timer EXCEPT ![l] = IF lim THEN "set" ELSE "due"]
               /\ relBy' = WokenBy(l, host[c])
               /\ locked' = IF "ReleaseTwice" \in Fixed THEN FreedBy(c, l) ELSE locked
          ELSE IF wait
          THEN \* as written: `await asyncio.sleep(self.delta)` / `time.sleep`
               UNCHANGED <<timer, relBy, locked>>
          ELSE /\ locked' = FreedBy(c, l)
               /\ relBy' = WokenBy(l, host[c])
               /\ UNCHANGED timer

ExitDelayDone(c) ==
    /\ pc[c] = "exitDelay" /\ due[c]
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ locked' = FreedBy(c, lockOf[c])
    /\ relBy' = WokenBy(lockOf[c], host[c])
    /\ lockOf' = [lockOf EXCEPT ![c] = 0]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, parent, pinned, locks, queue, slept,
                   loopOf, timer, limited, excused, early, added, cancels>>

TimerFires(l) ==
    /\ timer[l] = "due"
    /\ timer' = [timer EXCEPT ![l] = "none"]
    /\ locked' = [locked EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<constVars, callVars, parent, pinned, lockOf, locks, queue, slept, relBy,
                   loopOf, limited, excused, early, added, cancels>>

(***************************************************************************)
(* The retry loop                                                          *)
(***************************************************************************)
\* `session.request(...)` of the next attempt. A call made from inside
\* another one does not know about its limit. It gets a 429 and waits then.
Send(c) ==
    /\ pc[c] = "send"
    /\ pc' = [pc EXCEPT ![c] = "inflight"]
    /\ attempt' = [attempt EXCEPT ![c] = @ + 1]
    /\ early' = (early \/ (limited[host[c]] /\ ~excused /\ parent[c] = 0))
    /\ UNCHANGED <<constVars, result, resp, delta, due, parent, pinned, lockOf, locks, lockVars,
                   limited, excused, added, cancels>>

Tell(c, yes) == limited' = [limited EXCEPT ![host[c]] = @ \/ yes]

\* The status line and headers arrive. async: the body is a second await
\* (`await json_or_text(response)`). sync: requests has read the body already.
\* As written the limit is stored after the body, and never for a 429. Fixed:
\* it is stored before the body, for every status.
Reply(c, r) ==
    /\ pc[c] = "inflight"
    /\ resp' = [resp EXCEPT ![c] = r]
    /\ pc' = [pc EXCEPT ![c] = IF Async THEN "body" ELSE "handle"]
    /\ Tell(c, Exhausted(r))
    /\ delta' = [delta EXCEPT ![c] =
                    @ \/ (Exhausted(r) /\ (~Has("LimitHeaderLost") \/ (Sync /\ ~Is429(r))))]
    /\ UNCHANGED <<constVars, result, attempt, due, parent, pinned, lockOf, locks, lockVars,
                   excused, early, added, cancels>>

BodyArrives(c) ==
    /\ pc[c] = "body"
    /\ pc' = [pc EXCEPT ![c] = "handle"]
    /\ delta' = [delta EXCEPT ![c] = @ \/ (Exhausted(resp[c]) /\ ~Is429(resp[c]))]
    /\ UNCHANGED <<constVars, result, attempt, resp, due, parent, pinned, lockOf, locks,
                   lockVars, limited, excused, early, added, cancels>>

\* The connection breaks while the body arrives (aiohttp.ClientPayloadError)
BodyFails(c) ==
    /\ pc[c] = "body"
    /\ Leave(c, "documented")
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, added, cancels>>

\* `if response:` after the loop. requests.Response is falsy for 4xx and 5xx.
OutOfAttempts ==
    IF Sync /\ Has("FalsyResponse") THEN "RuntimeError" ELSE "documented"

\* `await asyncio.sleep(1 + attempt * 2)` / `time.sleep(...)`
Backoff(c) ==
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ due' = [due EXCEPT ![c] = Has("RetryBeforeReset") \/ ~delta[c] \/ ~limited[host[c]]]

HandleFinal(c) ==
    LET bad == resp[c] \in {"429bad", "429bad0"} IN
    /\ pc[c] = "handle" /\ (bad \/ resp[c] \in {"final", "final0"})
    /\ Leave(c, IF bad /\ Has("Bad429Body") THEN "TypeError" ELSE "documented")
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, added, cancels>>

Handle5xx(c) ==
    /\ pc[c] = "handle" /\ resp[c] \in {"err5xx", "err5xx0"}
    /\ Backoff(c)
    /\ resp' = [resp EXCEPT ![c] = "none"]
    /\ UNCHANGED <<constVars, result, attempt, delta, parent, pinned, lockOf, locks, lockVars,
                   limited, excused, early, added, cancels>>

\* This thread is already inside `_log.warning()` of another call
AlreadyLogging == \E d \in Calls : pc[d] = "logging"

\* `_log.warning(...)`, then `sleep(retry_after)`. Fixed (ForgottenDelay): the
\* limit is also stored in the deferred lock, so that it outlives this call.
\* Fixed (SelfDeadlock): no warning if this thread is already logging one.
Handle429(c) ==
    /\ pc[c] = "handle" /\ resp[c] \in {"429json", "429json0"}
    /\ Tell(c, TRUE)
    /\ resp' = [resp EXCEPT ![c] = "none"]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ delta' = [delta EXCEPT ![c] = @ \/ (Async /\ ~Has("ForgottenDelay"))]
    /\ pc' = [pc EXCEPT ![c] =
                IF Sync /\ (Has("SelfDeadlock") \/ "UnguardedLog" \in Fixed \/ ~AlreadyLogging)
                THEN "logging" ELSE "sleep"]
    /\ UNCHANGED <<constVars, result, attempt, parent, pinned, lockOf, locks, lockVars, excused,
                   early, added, cancels>>

\* The logging handlers are done
LogDone(c) ==
    /\ pc[c] = "logging"
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ due' = [due EXCEPT ![c] = ~limited[host[c]]]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, parent, pinned, lockOf, locks,
                   lockVars, limited, excused, early, added, cancels>>

\* Any network error that is not a reset
RequestFails(c) ==
    /\ pc[c] = "inflight"
    /\ Leave(c, "documented")
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, added, cancels>>

ConnectionReset(c, f) ==
    LET again == Retried(f) /\ attempt[c] < MaxAttempts IN
    /\ pc[c] = "inflight"
    /\ added' = (added \/ (again /\ f.stage = "handled" /\ ~f.safe /\ ~RetriedToday(f)))
    /\ IF again
       THEN Backoff(c) /\ UNCHANGED <<result, attempt, resp, delta, lockOf, timer, relBy, locked>>
       ELSE Leave(c, IF KnownHarmless(f) /\ attempt[c] < MaxAttempts
                     THEN "resetNotRetried" ELSE "documented")
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, cancels>>

\* The sleep between two attempts ends: `continue`
SleepDone(c) ==
    /\ pc[c] = "sleep" /\ due[c]
    /\ IF attempt[c] < MaxAttempts
       THEN /\ pc' = [pc EXCEPT ![c] = "send"]
            /\ due' = [due EXCEPT ![c] = FALSE]
            /\ UNCHANGED <<result, attempt, resp, delta, lockOf, timer, relBy, locked>>
       ELSE Leave(c, OutOfAttempts)
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, excused,
                   early, added, cancels>>

(***************************************************************************)
(* task.cancel() / asyncio.wait_for() timeout, or KeyboardInterrupt        *)
(***************************************************************************)
Interruptible(c) == cancels < MaxCancels /\ ~Blocked(c) /\ parent[c] = 0

CancelWaiting(c) ==
    /\ pc[c] = "wait" /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ result' = [result EXCEPT ![c] = "documented"]
    /\ queue' = [queue EXCEPT ![lockOf[c]] = SelectSeq(@, LAMBDA d : d # c)]
    \* asyncio.Lock.acquire passes a wakeup on when a woken waiter is cancelled
    /\ relBy' = IF locked[lockOf[c]] THEN relBy ELSE WokenBy(lockOf[c], host[c])
    /\ lockOf' = [lockOf EXCEPT ![c] = 0]
    /\ UNCHANGED <<constVars, attempt, resp, delta, due, parent, pinned, locks, locked, slept,
                   loopOf, timer, limited, excused, early, added>>

\* An interrupted sync wait can't be handed to a timer. The next send may be
\* early. The server then answers 429 and the retry loop waits again.
CancelRunning(c) ==
    /\ pc[c] \in {"inflight", "body", "sleep"} /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ Leave(c, "documented")
    /\ excused' = (excused \/ (Sync /\ limited[host[c]]))
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, limited, early, added>>

\* The exception leaves __aexit__ / __exit__ before `self.lock.release()`.
\* Fixed: `finally: self.lock.release()`.
CancelExitDelay(c) ==
    /\ pc[c] = "exitDelay" /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ result' = [result EXCEPT ![c] = "documented"]
    /\ excused' = (excused \/ Sync)
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ due' = [due EXCEPT ![c] = FALSE]
    /\ IF Has("LeakedLock")
       THEN /\ \E p \in BOOLEAN :
                /\ pinned' = [pinned EXCEPT ![c] = p]
                /\ lockOf' = [lockOf EXCEPT ![c] = IF p THEN @ ELSE 0]
            /\ UNCHANGED <<locked, relBy>>
       ELSE /\ locked' = FreedBy(c, lockOf[c])
            /\ relBy' = WokenBy(lockOf[c], host[c])
            /\ lockOf' = [lockOf EXCEPT ![c] = 0]
            /\ UNCHANGED pinned
    /\ UNCHANGED <<constVars, attempt, resp, delta, parent, locks, queue, slept, loopOf, timer,
                   limited, early, added>>

(***************************************************************************)
(* Discord's window resets, and every wait for that reset is over          *)
(***************************************************************************)
WindowResets ==
    /\ \E h \in Hosts : limited[h]
    /\ limited' = [h \in Hosts |-> FALSE]
    /\ excused' = FALSE
    /\ due' = [c \in Calls |-> due[c] \/ pc[c] \in {"sleep", "exitDelay"}]
    /\ timer' = [l \in Locks |-> IF timer[l] = "set" THEN "due" ELSE timer[l]]
    /\ UNCHANGED <<constVars, pc, result, attempt, resp, delta, parent, pinned, lockOf, locks,
                   locked, queue, slept, relBy, loopOf, early, added, cancels>>

(***************************************************************************)
(* The whole system                                                        *)
(***************************************************************************)
\* Steps the code takes by itself, plus Discord's answer (the HTTP client
\* always ends a request at some point)
Progress(c) ==
    /\ ~Blocked(c)
    /\ \/ Acquire(c) \/ Send(c)
       \/ \E r \in Headers : Reply(c, r)
       \/ RequestFails(c)
       \/ \E f \in Resets : ConnectionReset(c, f)
       \/ BodyArrives(c) \/ BodyFails(c)
       \/ HandleFinal(c) \/ Handle5xx(c) \/ Handle429(c) \/ LogDone(c)
       \/ SleepDone(c) \/ ExitDelayDone(c)

Next ==
    \/ \E c \in Calls :
        \/ Start(c) \/ Progress(c) \/ StrayWake(c)
        \/ CancelWaiting(c) \/ CancelRunning(c) \/ CancelExitDelay(c)
        \/ \E d \in Calls \ {c} : Reenter(c, d)
    \/ \E l \in Locks : TimerFires(l)
    \/ WindowResets

\* Fair: the code's own steps, a reply or network error for each request,
\* timers, and the window reset. NOT fair: Start, Reenter, StrayWake and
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
    /\ pc \in [Calls -> {"idle", "wait", "send", "inflight", "body", "handle", "sleep",
                         "logging", "exitDelay", "done"}]
    /\ result \in [Calls -> Results \cup {"none"}]
    /\ attempt \in [Calls -> 0..MaxAttempts]
    /\ resp \in [Calls -> Headers \cup {"none"}]
    /\ timer \in [Locks -> {"none", "set", "due"}]
    /\ parent \in [Calls -> Calls \cup {0}] /\ lockOf \in [Calls -> Locks \cup {0}]

\* Two tasks on one event loop never send at the same time
OneSenderPerLoop ==
    Async => \A c, d \in Calls : (c # d /\ Holds(c) /\ Holds(d)) => host[c] # host[d]

\* A locked lock that anybody can still reach has somebody who will release it
LockHasOwner ==
    \A l \in Locks : (locked[l] /\ Referenced(l)) =>
        \/ timer[l] # "none"
        \/ \E c \in Calls : lockOf[c] = l /\ Holds(c)

\* No request is sent while a limit reported to its host is known to be in force
NoEarlySend == ~early

\* A deferred delay starts only while a reported limit is still in force
NoStaleDelay == [][\A c \in Calls :
    \/ pc[c] # "exitDelay" /\ pc'[c] = "exitDelay"
    \/ Holds(c) /\ timer'[lockOf[c]] # "none"
    => limited[host[c]]]_vars

\* The caller gets data or a documented exception, not an internal error
HonestResult == \A c \in Calls : result[c] \notin {"TypeError", "RuntimeError"}

\* A reset that is known to be harmless to retry is retried while tries are left
HarmlessResetsAreRetried == \A c \in Calls : result[c] # "resetNotRetried"

\* No fix sends a message again that the server already handled, where the
\* code as written would have stopped
NoAddedDuplicates == ~added

\* A thread never logs a "rate limited" warning from inside another one. So
\* a handler that sends to the webhook can't recurse, however many calls run.
NoLogRecursion ==
    \A c, d \in Calls : (c # d /\ pc[c] = "logging") => pc[d] # "logging"

\* Every call that starts ends: nobody waits forever
EveryCallFinishes == \A c \in Calls : (pc[c] # "idle") ~> (pc[c] = "done")

(***************************************************************************)
(* Values of Fixed for the configs. Each leaves out one fix, and any other *)
(* fix that would hide the bug.                                            *)
(***************************************************************************)
Without_LeakedLock == AllBugs \ {"LeakedLock", "ForgottenDelay"}
Without_LeakedLockSync == AllBugs \ {"LeakedLock", "SelfDeadlock"}
Without_ForgottenDelay == AllBugs \ {"ForgottenDelay"}
Without_RetryBeforeReset == AllBugs \ {"RetryBeforeReset"}
Without_StaleDelay == AllBugs \ {"StaleDelay"}
Without_LimitHeaderLost == AllBugs \ {"LimitHeaderLost"}
Without_Bad429Body == AllBugs \ {"Bad429Body"}
Without_FalsyResponse == AllBugs \ {"FalsyResponse"}
Without_ResetErrno == AllBugs \ {"ResetErrno"}
Without_ResetWrapped == AllBugs \ {"ResetWrapped"}
Without_CrossLoopLock == AllBugs \ {"CrossLoopLock"}
Without_SelfDeadlock == AllBugs \ {"SelfDeadlock"}
With_RetryAnyReset == AllBugs \cup {"RetryAnyReset"}
With_UnguardedLog == AllBugs \cup {"UnguardedLog"}
With_ReleaseTwice == AllBugs \cup {"ReleaseTwice"}
=============================================================================
