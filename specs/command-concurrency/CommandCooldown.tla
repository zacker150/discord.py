-------------------------- MODULE CommandCooldown --------------------------
(***************************************************************************)
(* Cooldown buckets: "at most Rate tooMany, then wait Per seconds".           *)
(*                                                                         *)
(* Python modeled:                                                         *)
(*   discord/app_commands/checks.py     Cooldown,                          *)
(*                                      _create_cooldown_decorator         *)
(*   discord/ext/commands/cooldowns.py  CooldownMapping,                   *)
(*                                      DynamicCooldownMapping             *)
(*   discord/ext/commands/core.py       Command._prepare_cooldowns,        *)
(*                                      is_on_cooldown, reset_cooldown     *)
(*                                                                         *)
(* A cooldown is measured with the time a message was SENT (its stamp),    *)
(* but messages are handled later, and not always in the order they were   *)
(* sent.                                                                   *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS
    N,           \* number of messages (or interactions), sent in the order 1..N
    Keys,
    Rates,       \* values of `rate` to check
    Per,         \* `per`
    LastTime,    \* the clock stops here
    Apis,        \* "ext" = ext.commands, "app" = app_commands
    Fixed

BugNames == {"LastGoesBack", "FactoryRace"}
ASSUME Fixed \subseteq BugNames

Msgs == 1..N
Start == 100     \* any time far from 0.0, the initial _last and _window

VARIABLES
    api, rate,   \* never change
    now,         \* wall clock
    pc,          \* "unsent", "sent", "key", "factory", then "accepted", "refused",
                 \* "aborted", or "forgiven" (accepted, then reset_cooldown)
    stamp, key,
    bucket,      \* the cache: key -> [win, tok, last] or None
    tooMany,     \* history: a use was accepted that should have been refused
    wrong        \* history: a refusal without a reason happened

vars == <<api, rate, now, pc, stamp, key, bucket, tooMany, wrong>>

None == [win |-> -1, tok |-> -1, last |-> -1]
AnyKey == CHOOSE k \in Keys : TRUE
Fresh == [win |-> 0, tok |-> rate, last |-> 0]
Max(a, b) == IF a > b THEN a ELSE b

Init ==
    /\ api \in Apis /\ rate \in Rates
    /\ now = Start
    /\ pc = [m \in Msgs |-> "unsent"]
    /\ stamp = [m \in Msgs |-> 0]
    /\ key = [m \in Msgs |-> AnyKey]
    /\ bucket = [k \in Keys |-> None]
    /\ tooMany = FALSE
    /\ wrong = FALSE

Tick == now < LastTime /\ now' = now + 1
        /\ UNCHANGED <<api, rate, pc, stamp, key, bucket, tooMany, wrong>>

Send(m) ==
    /\ pc[m] = "unsent" /\ \A l \in 1..(m-1) : pc[l] # "unsent"
    /\ pc' = [pc EXCEPT ![m] = "sent"]
    /\ stamp' = [stamp EXCEPT ![m] = now]
    /\ \E k \in Keys : key' = [key EXCEPT ![m] = k]
    /\ UNCHANGED <<api, rate, now, bucket, tooMany, wrong>>

(* CooldownMapping._verify_cache_integrity; dead_keys in get_bucket. *)
Purge(b, current) ==
    [k \in Keys |-> IF b[k] # None /\ current > b[k].last + Per THEN None ELSE b[k]]

(* Accepted uses of key k that still count (not reset). *)
Uses(k) == {m \in Msgs : pc[m] = "accepted" /\ key[m] = k}

(* A decided message that does not count any more forgets its data, so     *)
(* equal states look equal.                                                *)
Forget(who) ==
    /\ stamp' = [m \in Msgs |-> IF m \in who THEN 0 ELSE stamp[m]]
    /\ key' = [m \in Msgs |-> IF m \in who THEN AnyKey ELSE key[m]]

(* Cooldown.update_rate_limit on b[key[m]]; then the message is decided.   *)
(* tooMany: when a use is accepted, count the earlier accepted uses with   *)
(* its key that were sent at most Per before now.  For rate 1 there may be *)
(* none.  In general there may be 2*rate - 2: the window is fixed, not     *)
(* sliding, so the end of one window and the start of the next can meet.   *)
(* wrong: refused, but no use with its key was accepted that was sent less *)
(* than Per before the refused message (or after it).                      *)
Use(m, b) ==
    LET k == key[m]
        c == stamp[m]
        old == b[k]
        tokens == IF c > old.win + Per THEN rate ELSE Max(old.tok, 0)
        new == [win |-> IF tokens = rate THEN c ELSE old.win,
                tok |-> tokens - 1,
                last |-> IF "LastGoesBack" \in Fixed THEN Max(old.last, c) ELSE c]
        ok == new.tok >= 0
    IN  /\ bucket' = [b EXCEPT ![k] = new]
        /\ pc' = [pc EXCEPT ![m] = IF ok THEN "accepted" ELSE "refused"]
        /\ tooMany' = (tooMany \/ (ok /\ Cardinality({v \in Uses(k) : now <= stamp[v] + Per}) > 2 * rate - 2))
        /\ wrong' = (wrong \/ (~ok /\ ~ \E v \in Uses(k) : c <= stamp[v] + Per))
        /\ Forget(IF ok THEN {} ELSE {m})
        /\ UNCHANGED <<api, rate, now>>

(* ext.commands: Command._prepare_cooldowns has no await.  Checks, waiting *)
(* for max_concurrency and converters run before it and take any time.     *)
ExtUse(m) ==
    /\ api = "ext" /\ pc[m] = "sent"
    /\ LET b == Purge(bucket, stamp[m])
       IN  Use(m, IF b[key[m]] = None THEN [b EXCEPT ![key[m]] = Fresh] ELSE b)

(* app_commands: purge, then `await maybe_coroutine(key, ...)`. *)
AppStart(m) ==
    /\ api = "app" /\ pc[m] = "sent"
    /\ bucket' = Purge(bucket, stamp[m])
    /\ pc' = [pc EXCEPT ![m] = "key"]
    /\ UNCHANGED <<api, rate, now, stamp, key, tooMany, wrong>>

(* The key is known.  With an entry: use it.  Without: await the factory. *)
AppKeyKnown(m) ==
    /\ pc[m] = "key"
    /\ IF bucket[key[m]] # None THEN Use(m, bucket)
       ELSE /\ pc' = [pc EXCEPT ![m] = "factory"]
            /\ UNCHANGED <<api, rate, now, stamp, key, bucket, tooMany, wrong>>

(* The factory returned a new Cooldown.  As written it replaces an entry   *)
(* that another interaction made meanwhile.  Fixed (FactoryRace):          *)
(* mapping.setdefault keeps that entry.                                    *)
AppFactoryDone(m) ==
    /\ pc[m] = "factory"
    /\ Use(m, IF "FactoryRace" \in Fixed /\ bucket[key[m]] # None THEN bucket
              ELSE [bucket EXCEPT ![key[m]] = Fresh])

(* is_on_cooldown / get_cooldown_retry_after: get_bucket(ctx) purges with  *)
(* the wall clock and may add an unused bucket.                            *)
Query(k) ==
    /\ api = "ext"
    /\ LET b == Purge(bucket, now)
       IN  bucket' = IF b[k] = None THEN [b EXCEPT ![k] = Fresh] ELSE b
    /\ UNCHANGED <<api, rate, now, pc, stamp, key, tooMany, wrong>>

(* reset_cooldown: get_bucket(ctx), then Cooldown.reset.  Earlier uses no  *)
(* longer count.                                                           *)
Reset(k) ==
    /\ api = "ext"
    /\ LET b == Purge(bucket, now)
           old == IF b[k] = None THEN Fresh ELSE b[k]
       IN  bucket' = [b EXCEPT ![k] = [old EXCEPT !.tok = rate, !.last = 0]]
    /\ pc' = [m \in Msgs |-> IF m \in Uses(k) THEN "forgiven" ELSE pc[m]]
    /\ Forget(Uses(k))
    /\ UNCHANGED <<api, rate, now, tooMany, wrong>>

(* A check, converter or cooldown coroutine raises, or the task is         *)
(* cancelled: the message is never decided and uses no token.              *)
Abort(m) ==
    /\ pc[m] \in {"sent", "key", "factory"}
    /\ pc' = [pc EXCEPT ![m] = "aborted"]
    /\ Forget({m})
    /\ UNCHANGED <<api, rate, now, bucket, tooMany, wrong>>

Handle(m) == ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m) \/ AppFactoryDone(m)

Next ==
    \/ Tick
    \/ \E m \in Msgs : Send(m) \/ ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m)
                       \/ AppFactoryDone(m) \/ Abort(m)
    \/ \E k \in Keys : Query(k) \/ Reset(k)

Spec == Init /\ [][Next]_vars /\ \A m \in Msgs : WF_vars(Handle(m))

---------------------------------------------------------------------------
TypeOK ==
    /\ now \in Start..LastTime
    /\ \A m \in Msgs : pc[m] \in {"unsent", "sent", "key", "factory",
                                  "accepted", "forgiven", "refused", "aborted"}
    /\ \A k \in Keys : bucket[k] = None \/ bucket[k].tok \in -1..rate

(* No use is accepted beyond the limit; see tooMany in Use. *)
CooldownRespected == ~tooMany

(* Nobody is refused without a reason; see wrong in Use. *)
RefusedForAReason == ~wrong

(* Every message is decided in the end. *)
EveryMessageDecided ==
    \A m \in Msgs : (pc[m] = "sent") ~> (pc[m] \notin {"sent", "key", "factory"})
============================================================================
