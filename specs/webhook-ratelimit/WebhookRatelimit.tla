------------------------- MODULE WebhookRatelimit -------------------------
(***************************************************************************)
(* The two webhook request adapters of discord.py, for ONE webhook:        *)
(*                                                                         *)
(*   "async"  AsyncWebhookAdapter.request (discord/webhook/async_.py). A call*)
(*            is an asyncio task. A host is a thread that runs one event loop*)
(*            after the other.                                             *)
(*   "sync"   WebhookAdapter.request (discord/webhook/sync.py). A host is a*)
(*            thread. Each thread has its own locks. It runs one call at a *)
(*            time, but a call can start another call from inside itself (see*)
(*            Reenter).                                                    *)
(*                                                                         *)
(* NOT COVERED: an async call can also start another one from inside       *)
(* itself. The trace callbacks of an aiohttp session are awaited in the    *)
(* middle of a request. If one of them sends to the same webhook, the two  *)
(* calls wait for each other forever, with or without the fixes. Reenter   *)
(* is for sync mode only, so EveryCallFinishes does not speak about this.  *)
(*                                                                         *)
(* `Fixed` is the set of fixes that are in place. {} is the code as        *)
(* written: commit 6a4a72e4. AllFixes is the fixed design.                 *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Calls,        \* calls of request(), as numbers 1..N
    Hosts,        \* event loops or threads, as numbers 1..H
    Modes,        \* a subset of {"async", "sync"}
    MaxAttempts,  \* the code's range(5)
    MaxCancels,   \* how many cancellations / KeyboardInterrupts may arrive
    Fixed

\* The bugs LeakedLock, ForgottenDelay, RetryBeforeReset, StaleDelay and
\* LateInterrupt have one fix, KeepDeadline: store when the limit resets, not in
\* the call but in one table for all threads, and wait for it before each try.
\* The other fixes have the name of their bug.
AllFixes == {"KeepDeadline", "LimitHeaderLost", "Bad429Body", "FalsyResponse", "ResetErrno",
             "CrossLoopLock", "SelfDeadlock", "EndlessDelay", "OddErrorBody"}

\* Designs that look right but have a problem. Put a name in Fixed to see it.
Careless == {"RetryAnyReset",    \* retry every connection reset
             "UnguardedLog",     \* SelfDeadlock fixed without the "already logging" flag
             "LastDeadline",     \* store the last deadline, not the latest one
             "LateDeadline",     \* store retry_after after logging the warning, not before
             "PerLoopDeadline",  \* store the deadlines in the event loop, as a timer does
             "SleepOnExit",      \* also wait for the deadline before the call returns
             "NoLock"}           \* the stored deadline replaces the lock

ASSUME Fixed \subseteq AllFixes \cup Careless

VARIABLES
    mode,       \* constant during a run
    host,       \* host[c]: where call c runs. Constant during a run
    pc,         \* pc[c]: where call c is
    result,     \* result[c]: what the caller got
    attempt,    \* attempt[c]: 1..MaxAttempts
    resp,       \* resp[c]: the reply being handled
    delta,      \* delta[c]: the deadlines stored in the DeferredLock of c (as written)
    waits,      \* waits[c]: the current sleep lasts until these deadlines have passed
    stored,     \* the deadlines in the shared table (KeepDeadline)
    parent,     \* parent[c]: the call that call c was made from, or 0
    pinned,     \* pinned[c]: the caller still holds the exception of call c
    lockOf,     \* lockOf[c]: the lock object call c refers to, or 0
    locks,      \* locks[k]: the weak dictionary, one per lock domain k. 0 = no entry
    locked,     \* locked[l]
    queue,      \* queue[l]: calls waiting for lock l, oldest first
    slept,      \* slept[c]: call c found the lock taken and went to sleep
    relBy,      \* relBy[l]: the host that last woke the waiters of l
    loopOf,     \* loopOf[l]: the loop an asyncio.Lock is bound to, or 0
    limited,    \* limited[h]: the deadlines that thread h was told about, still ahead
    early,      \* a request was sent although the host knew it was too early
    added,      \* a fix sends a request again that the server already handled
    cancels     \* cancellations so far

vars == <<mode, host, pc, result, attempt, resp, delta, waits, stored, parent, pinned, lockOf,
          locks, locked, queue, slept, relBy, loopOf, limited, early, added, cancels>>

lockVars == <<locked, queue, slept, relBy, loopOf>>
constVars == <<mode, host>>

Locks == 1..Cardinality(Calls)
Async == mode = "async"
Sync == mode = "sync"

Has(bug) == bug \notin Fixed

\* A reply can name two deadlines:
\*   "quota"  the header X-Ratelimit-Reset-After, with "0 requests left": the time
\*            when ALL requests of the limit are free again
\*   "retry"  retry_after in the body of a 429: the time when the NEXT one is
\* A 429 can name both. Then only "retry" counts: from then on, a request is no
\* longer too early. "quota" counts if the body has no usable retry_after, or
\* never arrives. So how long a 429 lasts is known only at the end of its body.
\* Those of different calls are different times. All can pass in any order. Two
\* replies to one call name the same ones: a fixed call sends again only when
\* all that it knows have passed.
Deadlines == Calls \X {"quota", "retry"}

\* A time that is not a finite number, such as 1e999, which Python reads as
\* infinity. It never passes.
Never == <<0, "never">>

(***************************************************************************)
(* Replies. "0" at the end means X-Ratelimit-Remaining is 0.               *)
(***************************************************************************)
Headers == {"final", "final0",      \* handled without a retry: 2xx and 4xx
            "err5xx", "err5xx0",
            "429json", "429json0",  \* a normal rate limit: JSON with retry_after
            "429bad", "429bad0",    \* the same status, but no retry_after in the body,
                                    \* or a body that HTTPException can't handle.
                                    \* With all fixes, a 429 without a Via header (a
                                    \* Cloudflare ban) is the same: not retried
            "finalInf", "429inf"}   \* the reset time or retry_after is not finite
HeadersWithout429 == {"final", "final0", "err5xx", "err5xx0"}
Exhausted(r) == r \in {"final0", "err5xx0", "429json0", "429bad0"}
Is429(r) == r \in {"429json", "429json0", "429bad", "429bad0"}

(***************************************************************************)
(* Lost connections                                                        *)
(*   known    the errno is 54 (macOS) or 10054 (Windows selector loop). If *)
(*            not: 104 (Linux) or 22 (Windows default loop).               *)
(*   handled  the server handled the request, and only the reply was lost. *)
(*            The code can't tell. Not even from an error of a failed      *)
(*            connect: the server may have answered with a redirect, and   *)
(*            the connection to the new address failed.                    *)
(*   safe     the caller asked for anything but a POST.                    *)
(*            Repeating it does no harm, with or without a redirect.       *)
(***************************************************************************)
Resets == [known : BOOLEAN, handled : BOOLEAN, safe : BOOLEAN]

\* The code as written: `if attempt < 4 and e.errno in (54, 10054)`. For any
\* method. requests wraps the error, so its errno is None: sync never retries.
RetriedToday(f) == Async /\ f.known

\* What the fix adds
ShouldRetry(f) == f.safe

Retried(f) ==
    \/ RetriedToday(f)
    \/ ShouldRetry(f) /\ ~Has("ResetErrno")
    \/ "RetryAnyReset" \in Fixed

(***************************************************************************)
(* What the caller gets. "documented" is data, a discord.py exception, a   *)
(* network error, or the caller's own cancellation.                        *)
(***************************************************************************)
Results == {"documented", "TypeError", "RuntimeError", "OverflowError", "resetNotRetried"}

(***************************************************************************)
(* Which calls share a lock, and which locks still exist                   *)
(***************************************************************************)
\* In async mode the adapter is the default value of a ContextVar: one for the
\* whole process.
Domain(c) == IF Async /\ Has("CrossLoopLock") THEN 1 ELSE host[c]

Referenced(l) ==
    \E c \in Calls : lockOf[c] = l /\ (pc[c] # "done" \/ pinned[c])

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
MayStart(c) == Sync => \A d \in Calls : host[d] = host[c] => ~Active(d)

Init ==
    /\ mode \in Modes
    /\ host \in {f \in [Calls -> Hosts] : \* sorted: again only mirror images are dropped
                    \A c, d \in Calls : c < d => f[c] <= f[d]}
    /\ pc = [c \in Calls |-> "idle"]
    /\ result = [c \in Calls |-> "none"]
    /\ attempt = [c \in Calls |-> 0]
    /\ resp = [c \in Calls |-> "none"]
    /\ delta = [c \in Calls |-> {}]
    /\ waits = [c \in Calls |-> {}]
    /\ stored = {}
    /\ parent = [c \in Calls |-> 0]
    /\ pinned = [c \in Calls |-> FALSE]
    /\ lockOf = [c \in Calls |-> 0]
    /\ locks = [k \in Hosts |-> 0]
    /\ locked = [l \in Locks |-> FALSE]
    /\ queue = [l \in Locks |-> <<>>]
    /\ slept = [c \in Calls |-> FALSE]
    /\ relBy = [l \in Locks |-> 0]
    /\ loopOf = [l \in Locks |-> 0]
    /\ limited = [h \in Hosts |-> {}]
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
        mustWait == /\ busy /\ "NoLock" \notin Fixed
                    /\ ~(Sync /\ ~Has("SelfDeadlock"))  \* fixed: threading.RLock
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
    /\ UNCHANGED <<constVars, attempt, resp, delta, waits, stored, parent, pinned, limited, early,
                   added, cancels>>

\* Fixed: before each try, `while delay := remaining(): sleep(delay)`
WaitsForReset(c) == pc[c] = "send" /\ ~Has("KeepDeadline") /\ stored # {}

\* Sync only: while call c runs, other code on its thread sends to the same
\* webhook (call d), and c goes on only when d is done. That code is
\*   at "logging"    a logging handler that got the "rate limited" warning
\*   at "inflight"   a response hook of requests, or a signal handler
\*   at "body" and at the sleeps   a signal handler
\* It may happen again and again. Outside logging, the inner call does not
\* start further calls: such a hook would never end even without this library.
Reenter(c, d) ==
    /\ Sync /\ ~Blocked(c)
    /\ \/ pc[c] = "logging"
       \/ (pc[c] \in {"inflight", "body", "sleep", "exitDelay"} \/ WaitsForReset(c)) /\ parent[c] = 0
    /\ pc[d] = "idle" /\ MyTurn(d) /\ host[d] = host[c]
    /\ parent' = [parent EXCEPT ![d] = c]
    /\ Enter(d)
    /\ UNCHANGED <<constVars, attempt, resp, delta, waits, stored, pinned, limited, early, added,
                   cancels>>

\* A waiting task is woken by future.set_result(), which does NOT wake the
\* event loop of another thread.
WakeArrives(c) == ~slept[c] \/ relBy[lockOf[c]] = host[c]

\* A waiter gets the lock, first in, first out
TakeLock(c) ==
    /\ pc[c] = "wait" /\ ~locked[lockOf[c]] /\ Head(queue[lockOf[c]]) = c
    /\ locked' = [locked EXCEPT ![lockOf[c]] = TRUE]
    /\ queue' = [queue EXCEPT ![lockOf[c]] = Tail(@)]
    /\ pc' = [pc EXCEPT ![c] = "send"]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, waits, stored, parent, pinned, lockOf,
                   locks, slept, relBy, loopOf, limited, early, added, cancels>>

Acquire(c) == TakeLock(c) /\ WakeArrives(c)

\* The other loop happened to run for an unrelated reason. Never guaranteed.
StrayWake(c) == TakeLock(c) /\ ~WakeArrives(c)

(***************************************************************************)
(* Leaving the lock                                                        *)
(***************************************************************************)
\* The `with` body of call c ends with result r. As written, __exit__ and
\* __aexit__ then sleep for the stored delay, counted from now, and release the
\* lock after that. Fixed: the lock is released at once. `new` are deadlines that
\* the code notes in this same step.
LeaveNoting(c, r, new) ==
    LET wait == IF Has("KeepDeadline") THEN delta[c] \cup new # {}
                ELSE "SleepOnExit" \in Fixed /\ stored # {}
        l == lockOf[c]
    IN /\ result' = [result EXCEPT ![c] = r]
       /\ delta' = [delta EXCEPT ![c] = {}]
       /\ attempt' = [attempt EXCEPT ![c] = 0]
       /\ resp' = [resp EXCEPT ![c] = "none"]
       /\ pc' = [pc EXCEPT ![c] = IF wait THEN "exitDelay" ELSE "done"]
       /\ lockOf' = [lockOf EXCEPT ![c] = IF wait THEN l ELSE 0]
       /\ waits' = [waits EXCEPT ![c] =
                       IF ~wait THEN {}
                       ELSE IF Has("KeepDeadline") THEN (delta[c] \cap limited[host[c]]) \cup new
                       ELSE stored]
       /\ IF wait
          THEN UNCHANGED <<relBy, locked>>
          ELSE /\ locked' = FreedBy(c, l)
               /\ relBy' = WokenBy(l, host[c])

Leave(c, r) == LeaveNoting(c, r, {})

ExitDelayDone(c) ==
    /\ pc[c] = "exitDelay" /\ waits[c] = {}
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ locked' = FreedBy(c, lockOf[c])
    /\ relBy' = WokenBy(lockOf[c], host[c])
    /\ lockOf' = [lockOf EXCEPT ![c] = 0]
    /\ UNCHANGED <<constVars, result, attempt, resp, delta, waits, stored, parent, pinned, locks,
                   queue, slept, loopOf, limited, early, added, cancels>>

(***************************************************************************)
(* The retry loop                                                          *)
(***************************************************************************)
\* `session.request(...)` of the next attempt
Send(c) ==
    /\ pc[c] = "send" /\ ~WaitsForReset(c)
    /\ pc' = [pc EXCEPT ![c] = "inflight"]
    /\ attempt' = [attempt EXCEPT ![c] = @ + 1]
    /\ early' = (early \/ limited[host[c]] # {})
    /\ UNCHANGED <<constVars, result, resp, delta, waits, stored, parent, pinned, lockOf, locks,
                   lockVars, limited, added, cancels>>

Tell(c, deadlines) == limited' = [limited EXCEPT ![host[c]] = @ \cup deadlines]
\* The code notes that it has to wait. As written: in the DeferredLock of this
\* call. Fixed: in the shared table, which keeps the latest deadline.
Table(deadlines) ==
    IF Has("KeepDeadline") THEN stored
    ELSE IF "LastDeadline" \in Fixed /\ deadlines # {} THEN deadlines
    ELSE stored \cup deadlines
Keep(c, deadlines) ==
    /\ stored' = Table(deadlines)
    /\ delta' = IF Has("KeepDeadline") THEN [delta EXCEPT ![c] = @ \cup deadlines] ELSE delta

\* What a time that is not finite does without the EndlessDelay fix. As written,
\* time.sleep() in sync code raises OverflowError. Async code waits forever, and so
\* does sync code with the KeepDeadline fix, which sleeps in parts.
EndlessWait == Has("EndlessDelay") /\ (Async \/ ~Has("KeepDeadline"))
SleepRaises == Has("EndlessDelay") /\ ~EndlessWait

\* Fixed (EndlessDelay): a reset time that is not finite is ignored
HeaderLimit(c, r) ==
    IF Exhausted(r) THEN {<<c, "quota">>}
    ELSE IF r = "finalInf" /\ EndlessWait THEN {Never} ELSE {}

\* The status line and headers arrive. The body is a second step: in async code
\* `await json_or_text(response)`, in sync code `response.text`. As written, sync
\* code reads the body inside session.request(), so a broken body hides the headers
\* from it. As written the limit is stored after the body, and never for a 429.
\* Fixed: it is stored before the body, or for a 429 at the end of the body.
Reply(c, r) ==
    LET lim == IF Is429(r) THEN {} ELSE HeaderLimit(c, r) IN
    /\ pc[c] = "inflight"
    /\ resp' = [resp EXCEPT ![c] = r]
    /\ pc' = [pc EXCEPT ![c] = "body"]
    /\ Tell(c, lim)
    /\ Keep(c, IF Has("LimitHeaderLost") THEN {} ELSE lim)
    /\ UNCHANGED <<constVars, result, attempt, waits, parent, pinned, lockOf, locks, lockVars,
                   early, added, cancels>>

\* The limit in the headers of a 429 that turns out to name no retry_after
HeaderLimit429(c) == IF Is429(resp[c]) THEN HeaderLimit(c, resp[c]) ELSE {}
FixedOnly(deadlines) == IF Has("LimitHeaderLost") THEN {} ELSE deadlines

BodyArrives(c) ==
    LET lim == IF resp[c] = "429json0" THEN {} ELSE HeaderLimit429(c)
        late == IF Has("LimitHeaderLost") /\ ~Is429(resp[c]) THEN HeaderLimit(c, resp[c]) ELSE {}
    IN /\ pc[c] = "body"
       /\ pc' = [pc EXCEPT ![c] = "handle"]
       /\ Tell(c, lim)
       /\ Keep(c, FixedOnly(lim) \cup late)
       /\ UNCHANGED <<constVars, result, attempt, resp, waits, parent, pinned, lockOf, locks,
                      lockVars, early, added, cancels>>

\* `await asyncio.sleep(1 + attempt * 2)` / `time.sleep(...)`
Backoff(c) ==
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ waits' = [waits EXCEPT ![c] = {}]

\* The call ends while the body arrives. How long a 429 lasts is only in its headers.
BodyLost(c) ==
    /\ LeaveNoting(c, "documented", FixedOnly(HeaderLimit429(c)))
    /\ Tell(c, HeaderLimit429(c))
    /\ stored' = Table(FixedOnly(HeaderLimit429(c)))

\* The connection breaks while the body arrives (aiohttp.ClientPayloadError, or
\* requests.exceptions.ChunkedEncodingError). Fixed (ResetErrno): a request that is
\* safe to repeat is repeated. The next try waits for the limit in the headers.
BodyFails(c, safe) ==
    LET lim == FixedOnly(HeaderLimit429(c)) IN
    /\ pc[c] = "body"
    /\ IF safe /\ ~Has("ResetErrno") /\ attempt[c] < MaxAttempts
       THEN /\ Backoff(c) /\ Tell(c, HeaderLimit429(c)) /\ Keep(c, lim)
            /\ resp' = [resp EXCEPT ![c] = "none"]
            /\ UNCHANGED <<result, attempt, lockOf, relBy, locked>>
       ELSE BodyLost(c)
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, early, added, cancels>>

\* `if response:` after the loop. requests.Response is falsy for 4xx and 5xx.
OutOfAttempts ==
    IF Sync /\ Has("FalsyResponse") THEN "RuntimeError" ELSE "documented"

\* With the EndlessDelay fix, an endless retry_after is one more body without a
\* usable one.
WaitsForever(r) == r = "429inf" /\ EndlessWait

HandleFinal(c) ==
    LET bad == resp[c] \in {"429bad", "429bad0"}
        inf == resp[c] \in {"finalInf", "429inf"} /\ ~WaitsForever(resp[c])
    IN
    /\ pc[c] = "handle" /\ (bad \/ inf \/ resp[c] \in {"final", "final0"})
    /\ Leave(c, IF bad /\ (Has("Bad429Body") \/ Has("OddErrorBody")) THEN "TypeError"
                ELSE IF inf /\ SleepRaises THEN "OverflowError"
                ELSE "documented")
    /\ UNCHANGED <<constVars, stored, parent, pinned, locks, queue, slept, loopOf, limited, early,
                   added, cancels>>

Handle5xx(c) ==
    /\ pc[c] = "handle" /\ resp[c] \in {"err5xx", "err5xx0"}
    /\ Backoff(c)
    /\ resp' = [resp EXCEPT ![c] = "none"]
    /\ UNCHANGED <<constVars, result, attempt, delta, stored, parent, pinned, lockOf, locks,
                   lockVars, limited, early, added, cancels>>

\* This thread is already inside `_log.warning()` of another call
AlreadyLogging(c) == \E d \in Calls : pc[d] = "logging" /\ host[d] = host[c]

\* As written: `sleep(retry_after)` after a 429.
\* Fixed: go on at once. The next try waits for the stored deadline.
RetryWait(c, lim) == IF ~Has("KeepDeadline") THEN {} ELSE lim \cap {<<c, "retry">>, Never}

\* The end of a sleep between two attempts: `continue`
NextAttempt(c) ==
    IF attempt[c] < MaxAttempts
    THEN /\ pc' = [pc EXCEPT ![c] = "send"]
         /\ UNCHANGED <<result, attempt, resp, delta, waits, lockOf, relBy, locked>>
    ELSE Leave(c, OutOfAttempts)

\* `_log.warning(...)`, then `sleep(retry_after)`. Fixed (KeepDeadline):
\* retry_after is stored first, so it outlives this call, and time spent in a
\* handler counts. Fixed (SelfDeadlock): no warning if this thread is already
\* logging one.
Handle429(c) ==
    LET logs == Sync /\ (Has("SelfDeadlock") \/ "UnguardedLog" \in Fixed \/ ~AlreadyLogging(c))
        until == IF WaitsForever(resp[c]) THEN {Never} ELSE {<<c, "retry">>}
    IN /\ pc[c] = "handle" /\ (resp[c] \in {"429json", "429json0"} \/ WaitsForever(resp[c]))
       /\ Tell(c, until)
       /\ resp' = [resp EXCEPT ![c] = "none"]
       /\ IF Has("KeepDeadline") \/ "LateDeadline" \in Fixed
          THEN UNCHANGED <<delta, stored>> ELSE Keep(c, until)
       /\ pc' = [pc EXCEPT ![c] = IF logs THEN "logging" ELSE "sleep"]
       /\ waits' = [waits EXCEPT ![c] =
                       IF logs THEN {} ELSE RetryWait(c, limited[host[c]] \cup until)]
       /\ UNCHANGED <<constVars, result, attempt, parent, pinned, lockOf, locks, lockVars, early,
                      added, cancels>>

\* The logging handlers are done. As written the full retry_after starts now.
LogDone(c) ==
    /\ pc[c] = "logging"
    /\ pc' = [pc EXCEPT ![c] = "sleep"]
    /\ waits' = [waits EXCEPT ![c] = RetryWait(c, limited[host[c]])]
    /\ IF "LateDeadline" \in Fixed THEN Keep(c, {<<c, "retry">>}) ELSE UNCHANGED <<delta, stored>>
    /\ UNCHANGED <<constVars, result, attempt, resp, parent, pinned, lockOf, locks, lockVars,
                   limited, early, added, cancels>>

\* A logging handler raises, for example because its own request failed
LogRaises(c) ==
    /\ pc[c] = "logging"
    /\ Leave(c, "documented")
    /\ UNCHANGED <<constVars, stored, parent, pinned, locks, queue, slept, loopOf, limited, early,
                   added, cancels>>

\* Any other network error, such as a timeout
RequestFails(c) ==
    /\ pc[c] = "inflight"
    /\ Leave(c, "documented")
    /\ UNCHANGED <<constVars, stored, parent, pinned, locks, queue, slept, loopOf, limited, early,
                   added, cancels>>

ConnectionReset(c, f) ==
    LET again == Retried(f) /\ attempt[c] < MaxAttempts IN
    /\ pc[c] = "inflight"
    /\ added' = (added \/ (again /\ f.handled /\ ~f.safe /\ ~RetriedToday(f)))
    /\ IF again
       THEN Backoff(c) /\ UNCHANGED <<result, attempt, resp, delta, lockOf, relBy, locked>>
       ELSE Leave(c, IF ShouldRetry(f) /\ attempt[c] < MaxAttempts
                     THEN "resetNotRetried" ELSE "documented")
    /\ UNCHANGED <<constVars, stored, parent, pinned, locks, queue, slept, loopOf, limited, early,
                   cancels>>

SleepDone(c) ==
    /\ pc[c] = "sleep" /\ waits[c] = {}
    /\ NextAttempt(c)
    /\ UNCHANGED <<constVars, stored, parent, pinned, locks, queue, slept, loopOf, limited, early,
                   added, cancels>>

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
    /\ UNCHANGED <<constVars, attempt, resp, delta, waits, stored, parent, pinned, locks, locked,
                   slept, loopOf, limited, early, added>>

CancelRunning(c) ==
    /\ pc[c] \in {"inflight", "body", "sleep"} \/ WaitsForReset(c)
    /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ IF pc[c] = "body" THEN BodyLost(c)
                         ELSE Leave(c, "documented") /\ UNCHANGED <<stored, limited>>
    /\ UNCHANGED <<constVars, parent, pinned, locks, queue, slept, loopOf, early, added>>

\* As written the exception leaves __aexit__ / __exit__ before
\* `self.lock.release()`.
CancelExitDelay(c) ==
    /\ pc[c] = "exitDelay" /\ Interruptible(c)
    /\ cancels' = cancels + 1
    /\ result' = [result EXCEPT ![c] = "documented"]
    /\ pc' = [pc EXCEPT ![c] = "done"]
    /\ waits' = [waits EXCEPT ![c] = {}]
    /\ IF Has("KeepDeadline")
       THEN /\ \E p \in BOOLEAN :
                /\ pinned' = [pinned EXCEPT ![c] = p]
                /\ lockOf' = [lockOf EXCEPT ![c] = IF p THEN @ ELSE 0]
            /\ UNCHANGED <<locked, relBy>>
       ELSE /\ locked' = FreedBy(c, lockOf[c])
            /\ relBy' = WokenBy(lockOf[c], host[c])
            /\ lockOf' = [lockOf EXCEPT ![c] = 0]
            /\ UNCHANGED pinned
    /\ UNCHANGED <<constVars, attempt, resp, delta, stored, parent, locks, queue, slept, loopOf,
                   limited, early, added>>

(***************************************************************************)
(* An event loop ends, for example because asyncio.run() returns           *)
(***************************************************************************)
\* Everything that belongs to the loop is gone: its locks and its timers. The
\* next call of this thread runs on a new loop. The thread still knows its
\* limits. As written a call returns only after the delay, so nothing is lost.
LoopEnds(h) ==
    /\ Async /\ ~Has("CrossLoopLock")
    /\ \A c \in Calls : host[c] = h => ~Active(c)
    /\ locks[h] # 0
    /\ locks' = [locks EXCEPT ![h] = 0]
    /\ stored' = IF "PerLoopDeadline" \in Fixed THEN {} ELSE stored
    /\ UNCHANGED <<constVars, pc, result, attempt, resp, delta, waits, parent, pinned, lockOf,
                   lockVars, limited, early, added, cancels>>

(***************************************************************************)
(* A deadline passes, and no wait lasts for it any longer                  *)
(***************************************************************************)
DeadlinePasses(d) ==
    /\ d \in stored \/ \E h \in Hosts : d \in limited[h]
    /\ limited' = [h \in Hosts |-> limited[h] \ {d}]
    /\ stored' = stored \ {d}
    /\ waits' = [c \in Calls |-> waits[c] \ {d}]
    /\ UNCHANGED <<constVars, pc, result, attempt, resp, delta, parent, pinned, lockOf, locks,
                   lockVars, early, added, cancels>>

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
       \/ BodyArrives(c) \/ \E safe \in BOOLEAN : BodyFails(c, safe)
       \/ HandleFinal(c) \/ Handle5xx(c) \/ Handle429(c) \/ LogDone(c) \/ LogRaises(c)
       \/ SleepDone(c) \/ ExitDelayDone(c)

Next ==
    \/ \E c \in Calls :
        \/ Start(c) \/ Progress(c) \/ StrayWake(c)
        \/ CancelWaiting(c) \/ CancelRunning(c) \/ CancelExitDelay(c)
        \/ \E d \in Calls \ {c} : Reenter(c, d)
    \/ \E h \in Hosts : LoopEnds(h)
    \/ \E d \in Deadlines : DeadlinePasses(d)

\* Fair: the code's own steps, a reply or network error for each request,
\* and the passing of deadlines. NOT fair: Start, Reenter, StrayWake, LoopEnds and
\* every cancellation: they may never happen.
Fairness ==
    /\ \A c \in Calls : WF_vars(Progress(c))
    /\ \A d \in Deadlines : WF_vars(DeadlinePasses(d))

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
    /\ stored \in SUBSET (Deadlines \cup {Never})
    /\ limited \in [Hosts -> SUBSET (Deadlines \cup {Never})]
    /\ delta \in [Calls -> SUBSET (Deadlines \cup {Never})]
    /\ waits \in [Calls -> SUBSET (Deadlines \cup {Never})]
    /\ parent \in [Calls -> Calls \cup {0}] /\ lockOf \in [Calls -> Locks \cup {0}]

\* Two tasks on one event loop never send at the same time
OneSenderPerLoop ==
    Async => \A c, d \in Calls : (c # d /\ Holds(c) /\ Holds(d)) => host[c] # host[d]

\* A locked lock that anybody can still reach has somebody who will release it
LockHasOwner ==
    \A l \in Locks : (locked[l] /\ Referenced(l)) =>
        \E c \in Calls : lockOf[c] = l /\ Holds(c)

\* No request is sent while its thread knows that a limit is in force. A limit that
\* a 429 told ends after its retry_after, whatever the headers of the 429 say.
NoEarlySend == ~early

\* A wait starts only for limits that are still in force. As written the waits
\* are the deferred delay, and the one after logging a 429. Fixed: the one before
\* a try, for all stored deadlines.
InForce == UNION {limited[h] : h \in Hosts}
NoStaleDelay == [][\A c \in Calls :
    /\ \/ pc[c] # "exitDelay" /\ pc'[c] = "exitDelay"
       \/ pc[c] = "logging" /\ pc'[c] = "sleep" /\ Has("KeepDeadline")
       => waits'[c] # {}
    /\ pc[c] # "send" /\ WaitsForReset(c)' => stored' \subseteq InForce']_vars

\* An interrupted call ends in the same step. The exception does not wait for a
\* limit before it reaches the caller.
PromptInterrupt == [][\A c \in Calls :
    cancels' # cancels /\ pc'[c] # pc[c] => pc'[c] = "done"]_vars

\* The caller gets data or a documented exception, not an internal error
HonestResult == \A c \in Calls : result[c] \notin {"TypeError", "RuntimeError", "OverflowError"}

\* A request that isn't a POST is repeated after a lost connection while tries are left
HarmlessResetsAreRetried == \A c \in Calls : result[c] # "resetNotRetried"

\* No fix sends a message again that the server already handled, where the
\* code as written would have stopped
NoAddedDuplicates == ~added

\* A thread never logs a "rate limited" warning from inside another one. So
\* a handler that sends to the webhook can't recurse, however many calls run.
NoLogRecursion ==
    \A c, d \in Calls : (c # d /\ host[c] = host[d] /\ pc[c] = "logging") => pc[d] # "logging"

\* Every call that starts ends: nobody waits forever. An async call that is made
\* from inside another one is not covered (see the top).
EveryCallFinishes == \A c \in Calls : (pc[c] # "idle") ~> (pc[c] = "done")

(***************************************************************************)
(* Values of Fixed for the configs. Each leaves out one fix, and any other *)
(* fix that would hide the bug.                                            *)
(***************************************************************************)
Without_KeepDeadline == AllFixes \ {"KeepDeadline"}
Without_KeepDeadlineSync == AllFixes \ {"KeepDeadline", "SelfDeadlock"}
Without_LimitHeaderLost == AllFixes \ {"LimitHeaderLost"}
Without_Bad429Body == AllFixes \ {"Bad429Body"}
Without_FalsyResponse == AllFixes \ {"FalsyResponse"}
Without_ResetErrno == AllFixes \ {"ResetErrno"}
Without_CrossLoopLock == AllFixes \ {"CrossLoopLock"}
Without_SelfDeadlock == AllFixes \ {"SelfDeadlock"}
Without_EndlessDelay == AllFixes \ {"EndlessDelay"}
Without_EndlessDelaySync == AllFixes \ {"EndlessDelay", "KeepDeadline"}
Without_OddErrorBody == AllFixes \ {"OddErrorBody"}
With_RetryAnyReset == AllFixes \cup {"RetryAnyReset"}
With_UnguardedLog == AllFixes \cup {"UnguardedLog"}
With_LastDeadline == AllFixes \cup {"LastDeadline"}
With_LateDeadline == AllFixes \cup {"LateDeadline"}
With_PerLoopDeadline == AllFixes \cup {"PerLoopDeadline"}
With_SleepOnExit == AllFixes \cup {"SleepOnExit"}
With_NoLock == AllFixes \cup {"NoLock"}
=============================================================================
