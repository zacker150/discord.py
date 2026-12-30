------------------------ MODULE CommandConcurrency ------------------------
(***************************************************************************)
(* How discord.ext.commands limits how many invocations of one command run *)
(* at the same time (the max_concurrency decorator).                       *)
(*                                                                         *)
(* Python modeled:                                                         *)
(*   discord/ext/commands/cooldowns.py  _Semaphore, MaxConcurrency         *)
(*   discord/ext/commands/core.py       Command.prepare, Command.invoke,   *)
(*                                      hooked_wrapped_callback, Group     *)
(*   discord/ext/commands/hybrid.py     HybridAppCommand                   *)
(*                                      ._invoke_with_namespace            *)
(*                                                                         *)
(* Everything runs on one event loop thread, so an action is one stretch   *)
(* of Python between two awaits that really suspend.  Awaiting             *)
(* MaxConcurrency.release never suspends.                                  *)
(*                                                                         *)
(* Fixed is the set of bugs treated as fixed.  {} is the code "as written" *)
(* at commit 6a4a72e4.                                                     *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS
    Tasks,       \* asyncio tasks.  Each one invokes the command again and again
    Instances,   \* instances of the cog that has the command, for example
                 \* one in each of two bots.  Each has its own Command object
    Keys,        \* bucket keys: guild ids, role ids, category ids, ...
    Limits,      \* values of `number` to check
    Waits,       \* values of `wait` to check
    Routes,      \* "text" = Command.invoke, "slash" = HybridAppCommand
    KeyChanges,  \* TRUE: the key may be different (or raise) at release
    Fixed,
    Wrong        \* mistakes that a fix can make; {} except in three configs

BugNames == {"DeletedWhileWoken", "WaiterStarves", "CancelledWaiterLeaks",
             "KeyRecomputed", "ExtraRelease", "SharedLimiter",
             "OverrideLeaks", "UpdateDropsLimiter"}
ASSUME Fixed \subseteq BugNames
ASSUME Wrong \subseteq {"PendingCancelReleases", "SharedRecord", "ClaimAfterChecks"}
ASSUME Limits \subseteq (Nat \ {0})

VARIABLES
    limit, wait, \* MaxConcurrency.number and .wait; never change
    pc,          \* where each task is, see TypeOK
    key,         \* <<instance, key>> when the invocation started
    sem,         \* semaphore the task uses or waits for; 0 = none
    mapping,     \* MaxConcurrency._mapping, for all instances together:
                 \* <<instance, key>> -> semaphore, 0 = no entry
    value,       \* _Semaphore.value
    waiters,     \* _Semaphore._waiters: task = the future it waits for, 0 =
                 \* one or more futures of waiters that are gone
    dropped,     \* instances whose command lost its limiter
    lost         \* tasks whose record was taken away: at the end of the
                 \* invocation nobody knows which slot it holds

vars == <<limit, wait, pc, key, sem, mapping, value, waiters, dropped, lost>>

Uses == Instances \X Keys
AnyUse == CHOOSE u \in Uses : TRUE
(* Where the limiter keeps the semaphore for a use.  As written, with      *)
(* max_concurrency below @command, all instances share one MaxConcurrency. *)
(* Fixed (SharedLimiter): copying a command copies its limiter.            *)
Slot(u) == IF "SharedLimiter" \in Fixed THEN u ELSE <<AnyUse[1], u[2]>>

(* One semaphore per entry in the mapping and one per task is enough. *)
Sems == 1 .. (Cardinality(Tasks) + Cardinality(Uses))
Gone == <<"gone", "gone">>    \* computing the key raises (Thread.category does)

HandOff == "WaiterStarves" \in Fixed   \* release gives the slot to the waiter

InAcquire(t) == pc[t] \in {"waiting", "woken", "cancelled"}
Running(t) == pc[t] \in {"prep", "body", "errHold"}
Holds(t) == Running(t) \/ (HandOff /\ pc[t] = "woken")

TypeOK ==
    /\ limit \in Limits /\ wait \in Waits
    /\ pc \in [Tasks -> {
         "idle",      \* no invocation
         "checks",    \* before acquire: global checks, can_run
         "waiting",   \* in _Semaphore.acquire, future pending
         "woken",     \* future has a result, coroutine has not run yet
         "cancelled", \* future cancelled, coroutine has not run yet
         "prep",      \* in prepare's try: cooldown, converters, before hooks
         "body",      \* Command.prepare is done: the rest of an override of
                      \* prepare, if there is one, and then the callback
         "errHold",   \* slash: error handler runs, the slot is still held
         "errFree",   \* slash: error handler runs, no slot is held
         "after"}]    \* after_invoke hooks, the slot is already released
    /\ key \in [Tasks -> Uses]
    /\ sem \in [Tasks -> Sems \cup {0}]
    /\ mapping \in [Uses -> Sems \cup {0}]
    /\ \A s \in Sems : value[s] \in Nat
    /\ \A s \in Sems : waiters[s] \in Seq(Tasks \cup {0})
    /\ dropped \subseteq Instances
    /\ lost \subseteq Tasks

Init ==
    /\ limit \in Limits /\ wait \in Waits
    /\ pc = [t \in Tasks |-> "idle"]
    /\ key = [t \in Tasks |-> AnyUse]
    /\ sem = [t \in Tasks |-> 0]
    /\ mapping = [u \in Uses |-> 0]
    /\ value = [s \in Sems |-> limit]
    /\ waiters = [s \in Sems |-> <<>>]
    /\ dropped = {}
    /\ lost = {}

---------------------------------------------------------------------------
(* Helpers.  M is a record [pc, sem, map, val, wtr] of proposed new values. *)

Now == [pc |-> pc, sem |-> sem, map |-> mapping, val |-> value, wtr |-> waiters]

(* Install M.  Semaphores nobody refers to are reset (garbage collected),  *)
(* and an idle task forgets its key, so equal states look equal.          *)
Commit(M) ==
    LET Used(s) == (\E u \in Uses : M.map[u] = s) \/ (\E t \in Tasks : M.sem[t] = s)
    IN  /\ pc' = M.pc
        /\ sem' = M.sem
        /\ mapping' = M.map
        /\ value' = [s \in Sems |-> IF Used(s) THEN M.val[s] ELSE limit]
        /\ waiters' = [s \in Sems |-> IF Used(s) THEN M.wtr[s] ELSE <<>>]
        /\ key' = [t \in Tasks |-> IF M.pc[t] = "idle" THEN AnyUse ELSE key[t]]
        /\ lost' = {t \in lost : M.pc[t] # "idle"}
        /\ UNCHANGED <<limit, wait, dropped>>

Leave(M, t, where) == [M EXCEPT !.pc[t] = where, !.sem[t] = 0]

(* Where a failed prepare leads.  Text: the invocation ends (bot.invoke    *)
(* only reports the error).  Slash: dispatch_error is awaited inside       *)
(* _invoke_with_namespace.  An invocation needs its route at most once,    *)
(* when it fails, so the model picks it there and does not store it.       *)
FailTo == (IF "text" \in Routes THEN {"idle"} ELSE {})
          \cup (IF "slash" \in Routes THEN {"errFree"} ELSE {})

(* _Semaphore.wake_up: pop futures until one was still pending. *)
WakeUp(M, s) ==
    LET q == M.wtr[s]
        live == {i \in 1..Len(q) : q[i] # 0 /\ M.pc[q[i]] = "waiting"}
        i == CHOOSE i \in live : \A j \in live : i <= j
    IN  IF live = {} THEN [M EXCEPT !.wtr[s] = <<>>]
        ELSE [M EXCEPT !.wtr[s] = SubSeq(q, i + 1, Len(q)), !.pc[q[i]] = "woken"]

(* _Semaphore.release.  As written: value += 1, then wake_up().            *)
(* Fixed (WaiterStarves): a pending waiter gets the slot; value stays.        *)
SemRelease(M, s) ==
    IF HandOff
    THEN LET W == WakeUp(M, s)
         IN  IF W.pc # M.pc THEN W ELSE [W EXCEPT !.val[s] = @ + 1]
    ELSE WakeUp([M EXCEPT !.val[s] = @ + 1], s)

(* May the mapping entry of s be deleted?  As written: no future in the    *)
(* deque.  Fixed (DeletedWhileWoken): nobody is inside _Semaphore.acquire, *)
(* also not a waiter that was woken but has not run yet.                   *)
Unused(M, s) ==
    /\ M.val[s] >= limit
    /\ IF HandOff THEN TRUE
       ELSE IF "DeletedWhileWoken" \in Fixed
            THEN ~ \E t \in Tasks : M.sem[t] = s /\ M.pc[t] \in {"waiting", "woken", "cancelled"}
            ELSE M.wtr[s] = <<>>

(* The invocation of t releases, and the key is k.  Without a limiter it   *)
(* does nothing.                                                           *)
McRelease(M, t, k) ==
    IF key[t][1] \in dropped THEN M
    ELSE IF k = Gone \/ (k # Gone /\ M.map[Slot(k)] = 0) THEN M    \* raises, or "...? peculiar"
    ELSE LET s == M.map[Slot(k)]
             R == SemRelease(M, s)
         IN  IF Unused(R, s) THEN [R EXCEPT !.map[Slot(k)] = 0] ELSE R

(* The same after prepare.  Then it needs the record.  A prepare that       *)
(* fails knows itself what it acquired.                                    *)
RecordRelease(M, t, k) == IF t \in lost THEN M ELSE McRelease(M, t, k)

(* The keys a release may compute.  Fixed: acquire remembers the key in    *)
(* the context, and release uses it.                                       *)
ReleaseKeys(t) ==
    IF KeyChanges /\ "KeyRecomputed" \notin Fixed
    THEN ({key[t][1]} \X Keys) \cup {Gone} ELSE {key[t]}

---------------------------------------------------------------------------
(* bot.invoke / tree._call: a message or an interaction arrives.  Not fair. *)
Arrive(t) ==
    /\ pc[t] = "idle"
    /\ \E u \in Uses : key' = [key EXCEPT ![t] = u]
    /\ pc' = [pc EXCEPT ![t] = "checks"]
    /\ UNCHANGED <<limit, wait, sem, mapping, value, waiters, dropped, lost>>

(* A check fails, raises or is cancelled, or get_key raises in acquire. *)
ChecksFail(t) ==
    /\ pc[t] = "checks"
    /\ \E f \in FailTo : Commit(Leave(Now, t, f))

(* Command.prepare after can_run: MaxConcurrency.acquire up to its first   *)
(* suspension.  A command without a limiter goes on at once.               *)
TryAcquire(t) ==
    /\ pc[t] = "checks"
    /\ IF key[t][1] \in dropped THEN Commit([Now EXCEPT !.pc[t] = "prep"]) ELSE
       LET k == Slot(key[t])
           free == {s \in Sems : (\A j \in Uses : mapping[j] # s) /\ (\A u \in Tasks : sem[u] # s)}
           s == IF mapping[k] # 0 THEN mapping[k]
                ELSE CHOOSE x \in free : \A y \in free : x <= y
           M == [Now EXCEPT !.map[k] = s]
       IN  IF value[s] > 0
           THEN Commit([M EXCEPT !.val[s] = @ - 1, !.sem[t] = s, !.pc[t] = "prep"])
           ELSE IF ~wait
           THEN \E f \in FailTo : Commit(Leave(M, t, f))   \* MaxConcurrencyReached
           ELSE Commit([M EXCEPT !.wtr[s] = Append(@, t), !.sem[t] = s, !.pc[t] = "waiting"])

(* task.cancel() while the future is pending cancels the future at once.   *)
(* It stays in the queue, and wake_up skips it.                            *)
CancelWaiting(t) ==
    /\ pc[t] = "waiting"
    /\ Commit([Now EXCEPT !.pc[t] = "cancelled"])

(* What the queue q is after the cancelled waiter t ran.  As written its   *)
(* future stays there until a release pops it.  Neighboring ones behave as *)
(* one; keep one.  Fixed (CancelledWaiterLeaks): t removes its future.     *)
Without(q, t) ==
    LET z == [i \in 1..Len(q) |-> IF q[i] = t THEN 0 ELSE q[i]]
        Keep(i) == ~(z[i] = 0 /\ i > 1 /\ z[i-1] = 0)
        idx == {i \in 1..Len(z) : Keep(i)}
        NotT(x) == x # t
    IN  IF "CancelledWaiterLeaks" \in Fixed THEN SelectSeq(q, NotT)
        ELSE [n \in 1..Cardinality(idx) |->
                z[CHOOSE i \in idx : Cardinality({j \in idx : j <= i}) = n]]

(* Fixed (CancelledWaiterLeaks): MaxConcurrency.acquire drops an entry     *)
(* that nobody uses when waiting ends with an exception.                   *)
Forget(M, t, s) ==
    IF "CancelledWaiterLeaks" \in Fixed /\ M.map[Slot(key[t])] = s /\ Unused(M, s)
    THEN [M EXCEPT !.map[Slot(key[t])] = 0] ELSE M

(* _Semaphore.acquire's except block, future cancelled: this waiter never  *)
(* had a slot, so it only cleans up and raises.                            *)
(* Wrong (PendingCancelReleases): it passes on a slot.  Future.cancel()    *)
(* returns False for a future that is cancelled already, which looks like  *)
(* a future that has a result.                                             *)
CancelledRuns(t) ==
    /\ pc[t] = "cancelled"
    /\ \E f \in FailTo :
       LET s == sem[t]
           L == [Leave(Now, t, f) EXCEPT !.wtr[s] = Without(@, t)]
           M == IF "PendingCancelReleases" \in Wrong THEN SemRelease(L, s) ELSE L
       IN  Commit(Forget(M, t, s))

(* _Semaphore.acquire continues after `await future`. *)
WokenRuns(t) ==
    /\ pc[t] = "woken"
    /\ LET s == sem[t]
       IN  IF HandOff THEN Commit([Now EXCEPT !.pc[t] = "prep"])
           ELSE IF value[s] > 0
           THEN Commit([Now EXCEPT !.val[s] = @ - 1, !.pc[t] = "prep"])
           ELSE Commit([Now EXCEPT !.wtr[s] = Append(@, t), !.pc[t] = "waiting"])

(* Cancelled after being woken, before running: the except block passes    *)
(* the wake-up (Fixed: the slot) on.                                       *)
WokenCancelled(t) ==
    /\ pc[t] = "woken"
    /\ \E f \in FailTo :
       LET s == sem[t]
           L == Leave(Now, t, f)
           M == IF HandOff THEN SemRelease(L, s)
                ELSE IF value[s] > 0 THEN WakeUp(L, s) ELSE L
       IN  Commit(Forget(M, t, s))

(* Command.prepare: cooldown, a converter or before_invoke raises or is cancelled. *)
PrepFails(t) ==
    /\ pc[t] = "prep"
    /\ \E k \in ReleaseKeys(t), f \in FailTo : Commit(McRelease(Leave(Now, t, f), t, k))

PrepDone(t) ==
    /\ pc[t] = "prep"
    /\ Commit([Now EXCEPT !.pc[t] = "body"])

(* Text only: an override of prepare awaits something after                *)
(* super().prepare(ctx), and that raises or is cancelled.  As written only *)
(* hooked_wrapped_callback would release, and it never starts.  Fixed      *)
(* (OverrideLeaks): invoke releases whatever happened since the acquire.   *)
(* (For slash, `finally` covers this already; see SlashBodyFails.)  The    *)
(* model does not store whether the callback has started.                  *)
OverrideFails(t) ==
    /\ pc[t] = "body" /\ "text" \in Routes
    /\ IF "OverrideLeaks" \in Fixed
       THEN \E k \in ReleaseKeys(t) : Commit(RecordRelease(Leave(Now, t, "idle"), t, k))
       ELSE Commit(Leave(Now, t, "idle"))

(* User code inside of an invocation invokes or prepares a command.  That  *)
(* changes nothing here: each invocation has its own record of what it     *)
(* holds.  Wrong (SharedRecord): the record is in the context, and an      *)
(* invocation with the same context takes it, from an override of prepare, *)
(* a hook or the callback.  Wrong (ClaimAfterChecks): Command.prepare      *)
(* claims the record after the checks, so a check, or a task that it       *)
(* started, can call prepare and claim it first.                           *)
NestedInvoke(t) ==
    /\ \/ pc[t] = "body" /\ "SharedRecord" \in Wrong
       \/ pc[t] = "checks" /\ "ClaimAfterChecks" \in Wrong
    /\ lost' = lost \cup {t}
    /\ UNCHANGED <<limit, wait, pc, key, sem, mapping, value, waiters, dropped>>

(* Command.update(help=...), or any other argument.  It runs __init__      *)
(* again.  As written, with max_concurrency above @command, the command    *)
(* then has no limiter.  Fixed (UpdateDropsLimiter): it keeps it.          *)
Update(i) ==
    /\ "UpdateDropsLimiter" \notin Fixed
    /\ dropped' = dropped \cup {i}
    /\ UNCHANGED <<limit, wait, pc, key, sem, mapping, value, waiters, lost>>

(* The callback returns; for text also: raises or is cancelled.  Then      *)
(* `finally` in hooked_wrapped_callback or _invoke_with_namespace releases *)
(* and calls the after hooks.                                              *)
BodyEnds(t) ==
    /\ pc[t] = "body"
    /\ \E k \in ReleaseKeys(t) : Commit(RecordRelease(Leave(Now, t, "after"), t, k))

(* Slash only: the callback raises, or an override of prepare after        *)
(* super().prepare.  dispatch_error is awaited before the `finally` block  *)
(* releases.                                                               *)
SlashBodyFails(t) ==
    /\ pc[t] = "body" /\ "slash" \in Routes
    /\ Commit([Now EXCEPT !.pc[t] = "errHold"])

(* Slash only: `finally` in _invoke_with_namespace after an error.  As     *)
(* written it releases even if prepare raised, although prepare then never *)
(* acquired or has released already.  Fixed (ExtraRelease): it releases    *)
(* what the invocation still holds.  Cancellation skips the handler; that is this *)
(* step directly after the failing one.                                    *)
ErrorHandled(t) ==
    /\ pc[t] \in {"errHold", "errFree"}
    /\ IF pc[t] = "errFree" /\ "ExtraRelease" \in Fixed
       THEN Commit(Leave(Now, t, "idle"))
       ELSE \E k \in ReleaseKeys(t) : Commit(RecordRelease(Leave(Now, t, "idle"), t, k))

(* after_invoke hooks return, raise or are cancelled. *)
AfterDone(t) ==
    /\ pc[t] = "after"
    /\ Commit(Leave(Now, t, "idle"))

(* Steps that must happen in the end if user code ends. *)
Progress(t) ==
    \/ TryAcquire(t) \/ WokenRuns(t) \/ CancelledRuns(t) \/ PrepDone(t)
    \/ BodyEnds(t) \/ ErrorHandled(t) \/ AfterDone(t)

Next ==
    \/ \E t \in Tasks :
        \/ Arrive(t) \/ ChecksFail(t) \/ TryAcquire(t) \/ CancelWaiting(t)
        \/ CancelledRuns(t) \/ WokenRuns(t) \/ WokenCancelled(t) \/ PrepFails(t)
        \/ PrepDone(t) \/ OverrideFails(t) \/ NestedInvoke(t) \/ BodyEnds(t)
        \/ SlashBodyFails(t) \/ ErrorHandled(t) \/ AfterDone(t)
    \/ \E i \in Instances : Update(i)

Spec == Init /\ [][Next]_vars /\ \A t \in Tasks : WF_vars(Progress(t))

---------------------------------------------------------------------------
(* Safety *)

(* Never more than `number` invocations of a command with one key run at   *)
(* once.                                                                   *)
LimitRespected ==
    \A k \in Uses : Cardinality({t \in Tasks : Running(t) /\ key[t] = k}) <= limit

(* Each acquired slot is given back exactly once. *)
SlotsAccounted ==
    \A k \in Uses : mapping[k] # 0 =>
        value[mapping[k]]
          + Cardinality({t \in Tasks : sem[t] = mapping[k] /\ Holds(t)}) = limit

(* With wait=False, "full" is true: a newcomer is refused only while       *)
(* `number` invocations of the same command with its key are running.      *)
RefusedOnlyWhenFull ==
    \A k \in Uses : (~wait /\ mapping[Slot(k)] # 0 /\ value[mapping[Slot(k)]] = 0) =>
        Cardinality({t \in Tasks : Running(t) /\ key[t] = k}) >= limit

(* A free slot is never left lying while someone waits and nobody was woken. *)
NoLostWakeup ==
    \A t \in Tasks : pc[t] = "waiting" =>
        value[sem[t]] <= Cardinality({u \in Tasks : pc[u] = "woken" /\ sem[u] = sem[t]})

(* The mapping keeps an entry only while some invocation uses it. *)
NoIdleEntry ==
    \A k \in Uses : mapping[k] # 0 => \E t \in Tasks : sem[t] = mapping[k]

(* A waiter that is gone leaves nothing in the queue. *)
NoDeadFutures ==
    \A s \in Sems : \A i \in 1..Len(waiters[s]) :
        waiters[s][i] # 0 /\ sem[waiters[s][i]] = s

(* A waiter whose turn has come never goes back to the end of the queue.   *)
(* The documentation does not promise any order.  This is only a property  *)
(* of the fix for WaiterStarves; the bug is that a waiter can wait forever *)
(* (EveryInvocationEnds).                                                  *)
WokenWaiterRuns ==
    [][\A t \in Tasks : pc[t] = "woken" => pc'[t] # "waiting"]_vars

(* Liveness: whoever invokes the command is done in the end.  Cancellation *)
(* is never guaranteed, so a waiter must get a slot.  All tasks behave the *)
(* same, so watching one of them is enough.                                *)
Watched == CHOOSE t \in Tasks : TRUE
EveryInvocationEnds == (pc[Watched] # "idle") ~> (pc[Watched] = "idle")
============================================================================
