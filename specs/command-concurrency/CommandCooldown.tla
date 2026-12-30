-------------------------- MODULE CommandCooldown --------------------------
(***************************************************************************)
(* Cooldown buckets: "at most rate uses, then wait until per seconds after *)
(* the first of them".                                                     *)
(*                                                                         *)
(* Python modeled:                                                         *)
(*   discord/app_commands/checks.py     Cooldown,                          *)
(*                                      _create_cooldown_decorator         *)
(*   discord/ext/commands/cooldowns.py  CooldownMapping,                   *)
(*                                      DynamicCooldownMapping             *)
(*   discord/ext/commands/core.py       Command._prepare_cooldowns,        *)
(*                                      is_on_cooldown,                    *)
(*                                      get_cooldown_retry_after,          *)
(*                                      reset_cooldown                     *)
(*                                                                         *)
(* A cooldown is measured with the time a message was SENT (its stamp),    *)
(* but messages are handled later, and not always in the order they were   *)
(* sent.  Stamps come from Discord's clock.                                *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS
    N,           \* number of messages (or interactions), sent in the order 1..N
    Instances,   \* instances of the cog that has the command
    Keys,
    Rates,       \* values of `rate` to check
    Pers,        \* values of `per` that the cooldown factory can return for a
                 \* message; 0 = None, no cooldown.  One value = a fixed cooldown
    Skews,       \* how far the local clock is ahead of Discord's
    LastTime,    \* the clock stops here
    Apis,        \* "ext" = ext.commands, "app" = app_commands
    Fixed

BugNames == {"LastGoesBack", "FactoryRace", "StaleBucket", "ExpiryBoundary",
             "QueryClock", "SharedLimiter", "UpdateDropsLimiter"}
ASSUME Fixed \subseteq BugNames

Msgs == 1..N
Start == 100     \* any time far from 0.0, the initial _last and _window

VARIABLES
    api, rate, skew, \* never change
    now,         \* Discord's clock
    pc,          \* "unsent", "sent", "key", "factory", "done"
    stamp, use,  \* of messages that are not decided: time sent, <<instance, key>>
    per,         \* what the factory returns for the message
    bucket,      \* the cache: <<instance, key>> -> [win, tok, last, per] or None
    dropped,     \* instances whose command lost its cooldown
    open,        \* history: the running window [start, per, n] of each use
    tooMany,     \* history: a use was accepted that should have been refused
    wrong        \* history: a refusal without a reason happened

vars == <<api, rate, skew, now, pc, stamp, use, per, bucket, dropped, open, tooMany, wrong>>

Uses == Instances \X Keys
AnyUse == CHOOSE u \in Uses : TRUE
(* As written all instances share the cache.  Fixed: each has its own. *)
Slot(u) == IF "SharedLimiter" \in Fixed THEN u ELSE <<AnyUse[1], u[2]>>

None == [win |-> -1, tok |-> -1, last |-> -1, per |-> -1]
Closed == [start |-> -1, per |-> -1, n |-> 0]
Fresh(p) == [win |-> 0, tok |-> rate, last |-> 0, per |-> p]
Max(a, b) == IF a > b THEN a ELSE b

Init ==
    /\ api \in Apis /\ rate \in Rates /\ skew \in Skews
    /\ now = Start
    /\ pc = [m \in Msgs |-> "unsent"]
    /\ stamp = [m \in Msgs |-> 0]
    /\ use = [m \in Msgs |-> AnyUse]
    /\ per = [m \in Msgs |-> 0]
    /\ bucket = [u \in Uses |-> None]
    /\ dropped = {}
    /\ open = [u \in Uses |-> Closed]
    /\ tooMany = FALSE
    /\ wrong = FALSE

Same == UNCHANGED <<api, rate, skew, dropped>>

Tick == /\ now < LastTime /\ now' = now + 1 /\ Same
        /\ UNCHANGED <<pc, stamp, use, per, bucket, open, tooMany, wrong>>

Send(m) ==
    /\ pc[m] = "unsent" /\ \A l \in 1..(m-1) : pc[l] # "unsent"
    /\ pc' = [pc EXCEPT ![m] = "sent"]
    /\ stamp' = [stamp EXCEPT ![m] = now]
    /\ \E u \in Uses, p \in Pers : /\ use' = [use EXCEPT ![m] = u]
                                   /\ per' = [per EXCEPT ![m] = p]
    /\ Same /\ UNCHANGED <<now, bucket, open, tooMany, wrong>>

(* The message is decided.  It forgets its data, so equal states look equal. *)
Done(m) ==
    /\ pc' = [pc EXCEPT ![m] = "done"]
    /\ stamp' = [stamp EXCEPT ![m] = 0]
    /\ use' = [use EXCEPT ![m] = AnyUse]
    /\ per' = [per EXCEPT ![m] = 0]
    /\ Same /\ UNCHANGED now

(* Is a time c after the end of what began at `start`?  As written, not    *)
(* yet at exactly `per` after it.  Fixed (ExpiryBoundary): `>=`, not `>`.  *)
Over(c, start, length) ==
    IF "ExpiryBoundary" \in Fixed THEN c >= start + length ELSE c > start + length

Live(b, c) == b # None /\ ~Over(c, b.last, b.per)

(* CooldownMapping._verify_cache_integrity; dead_keys in get_bucket. *)
Purge(b, c) == [u \in Uses |-> IF Live(b[u], c) THEN b[u] ELSE None]

(* Cooldown.update_rate_limit on the bucket of m in b.  `length` is the    *)
(* cooldown that should apply: that of the live bucket, or else what the   *)
(* factory says.  (0: none.  Only a stale bucket is ever used then.)       *)
(*                                                                         *)
(* A window lasts from its first use until exactly `per` later.  The next  *)
(* use then begins a new one.                                              *)
(* tooMany: count the accepted uses of each window.  If the code begins    *)
(* one while the previous one still runs by the clock, the count goes on.  *)
(* wrong: refused, though the window (if any) ended before the message was *)
(* sent.                                                                   *)
Use(m, b, length) ==
    LET u == use[m]
        c == stamp[m]
        old == b[Slot(u)]
        tokens == IF Over(c, old.win, old.per) THEN rate ELSE Max(old.tok, 0)
        new == [win |-> IF tokens = rate THEN c ELSE old.win,
                tok |-> tokens - 1,
                last |-> IF "LastGoesBack" \in Fixed THEN Max(old.last, c) ELSE c,
                per |-> old.per]
        retryAfter == old.per - (c - new.win)
        \* _prepare_cooldowns has `if retry_after:`, and 0.0 is false.
        \* Fixed (ExpiryBoundary): `is not None`, like app_commands.
        ok == \/ new.tok >= 0
              \/ api = "ext" /\ "ExpiryBoundary" \notin Fixed /\ retryAfter = 0
        w == open[u]
        end == w.start + w.per
        running == w # Closed /\ now < end
        begins == w = Closed \/ c >= end \/ (tokens = rate /\ ~running)
    IN  /\ bucket' = [b EXCEPT ![Slot(u)] = new]
        /\ open' = IF ~ok \/ length = 0 THEN open
                   ELSE IF begins
                   THEN [open EXCEPT ![u] = [start |-> c, per |-> length, n |-> 1]]
                   ELSE [open EXCEPT ![u].n = @ + 1]
        /\ tooMany' = (tooMany \/ (/\ ok /\ length # 0 /\ ~begins
                                   /\ w.n >= rate /\ (running \/ new.tok < 0)))
        /\ wrong' = (wrong \/ (~ok /\ (length = 0 \/ w = Closed \/ c >= end)))
        /\ Done(m)

(* The factory returned None: accepted, no bucket is used. *)
Exempt(m, b) ==
    /\ bucket' = b
    /\ Done(m)
    /\ UNCHANGED <<open, tooMany, wrong>>

(* The command lost its cooldown: accepted, whatever window runs. *)
Unlimited(m) ==
    LET w == open[use[m]]
    IN  /\ tooMany' = (tooMany \/ (w # Closed /\ now < w.start + w.per /\ w.n >= rate))
        /\ Done(m)
        /\ UNCHANGED <<bucket, open, wrong>>

(* Command.update(help=...), or any other argument.  It runs __init__      *)
(* again.  As written, with the cooldown above @command, the command then  *)
(* has none.  Fixed (UpdateDropsLimiter): it keeps it and its buckets.     *)
Update(i) ==
    /\ api = "ext" /\ "UpdateDropsLimiter" \notin Fixed
    /\ dropped' = dropped \cup {i}
    /\ UNCHANGED <<api, rate, skew, now, pc, stamp, use, per, bucket, open, tooMany, wrong>>

(* ext.commands: Command._prepare_cooldowns has no await, and neither has  *)
(* the factory.  Checks, waiting for max_concurrency and converters run    *)
(* before it and take any time.                                            *)
ExtUse(m) ==
    /\ api = "ext" /\ pc[m] = "sent"
    /\ IF use[m][1] \in dropped THEN Unlimited(m) ELSE
       LET b == Purge(bucket, stamp[m])
           s == Slot(use[m])
       IN  IF b[s] # None THEN Use(m, b, b[s].per)
           ELSE IF per[m] = 0 THEN Exempt(m, b)
           ELSE Use(m, [b EXCEPT ![s] = Fresh(per[m])], per[m])

(* app_commands: purge, then `await maybe_coroutine(key, ...)`. *)
AppStart(m) ==
    /\ api = "app" /\ pc[m] = "sent"
    /\ bucket' = Purge(bucket, stamp[m])
    /\ pc' = [pc EXCEPT ![m] = "key"]
    /\ Same /\ UNCHANGED <<now, stamp, use, per, open, tooMany, wrong>>

(* May the entry in the cache be used after an await?  As written: if      *)
(* there is one.  Fixed (StaleBucket): if it is not expired.               *)
Usable(m) ==
    IF "StaleBucket" \in Fixed THEN Live(bucket[Slot(use[m])], stamp[m])
    ELSE bucket[Slot(use[m])] # None

UseCached(m) ==
    LET b == bucket[Slot(use[m])]
    IN  Use(m, bucket, IF Live(b, stamp[m]) THEN b.per ELSE per[m])

(* The key is known.  With an entry: use it.  Without: await the factory. *)
AppKeyKnown(m) ==
    /\ pc[m] = "key"
    /\ IF Usable(m) THEN UseCached(m)
       ELSE /\ pc' = [pc EXCEPT ![m] = "factory"]
            /\ Same /\ UNCHANGED <<now, stamp, use, per, bucket, open, tooMany, wrong>>

(* The factory returned a new Cooldown or None.  As written a new one      *)
(* replaces an entry that another interaction made meanwhile.  Fixed       *)
(* (FactoryRace): that entry is used instead, if it is usable.             *)
AppFactoryDone(m) ==
    /\ pc[m] = "factory"
    /\ IF per[m] = 0 THEN Exempt(m, bucket)
       ELSE IF "FactoryRace" \in Fixed /\ Usable(m) THEN UseCached(m)
       ELSE Use(m, [bucket EXCEPT ![Slot(use[m])] = Fresh(per[m])], per[m])

(* is_on_cooldown and get_cooldown_retry_after for some message: get_bucket *)
(* cleans up.  As written it uses the local clock.  Fixed (QueryClock): it *)
(* uses the time of the message, which is now or earlier.  get_bucket may  *)
(* also add an unused bucket.  Its _last is 0.0, so the next cleanup drops *)
(* it before anyone uses it.  So the model leaves it out.                  *)
QueryTimes == IF "QueryClock" \in Fixed THEN Start..now ELSE {now + skew}
Query ==
    /\ api = "ext"
    /\ \E c \in QueryTimes : bucket' = Purge(bucket, c)
    /\ Same /\ UNCHANGED <<now, pc, stamp, use, per, open, tooMany, wrong>>

(* reset_cooldown: the same cleanup, then Cooldown.reset, which sets _last *)
(* to 0.0: that bucket too is dropped before anyone uses it.  Earlier uses *)
(* no longer count.                                                        *)
Reset(u) ==
    /\ api = "ext"
    /\ \E c \in QueryTimes : bucket' = [Purge(bucket, c) EXCEPT ![Slot(u)] = None]
    /\ open' = [v \in Uses |-> IF Slot(v) = Slot(u) THEN Closed ELSE open[v]]
    /\ Same /\ UNCHANGED <<now, pc, stamp, use, per, tooMany, wrong>>

(* A check, converter or cooldown coroutine raises, or the task is         *)
(* cancelled: the message is never decided and uses no token.              *)
Abort(m) ==
    /\ pc[m] \in {"sent", "key", "factory"}
    /\ Done(m)
    /\ UNCHANGED <<bucket, open, tooMany, wrong>>

Handle(m) == ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m) \/ AppFactoryDone(m)

Next ==
    \/ Tick
    \/ \E m \in Msgs : Send(m) \/ ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m)
                       \/ AppFactoryDone(m) \/ Abort(m)
    \/ Query
    \/ \E u \in Uses : Reset(u)
    \/ \E i \in Instances : Update(i)

Spec == Init /\ [][Next]_vars /\ \A m \in Msgs : WF_vars(Handle(m))

---------------------------------------------------------------------------
TypeOK ==
    /\ now \in Start..LastTime
    /\ \A m \in Msgs : pc[m] \in {"unsent", "sent", "key", "factory", "done"}
    /\ \A u \in Uses : bucket[u] = None \/ bucket[u].tok \in -1..rate

(* While a window runs, at most `rate` uses are accepted; see Use. *)
CooldownRespected == ~tooMany

(* Nobody is refused without a running cooldown of the same command and    *)
(* key; see Use.                                                           *)
RefusedForAReason == ~wrong

(* Every message is decided in the end. *)
EveryMessageDecided == \A m \in Msgs : (pc[m] = "sent") ~> (pc[m] = "done")
============================================================================
