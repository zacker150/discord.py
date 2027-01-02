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

(* TRUE in configs with Asks <- Yes: a message can also ask for help, with *)
(* a slash command.  The help command then runs the checks of this command *)
(* to see whether it may list it.                                          *)
Asks == FALSE
Yes == TRUE
(* TRUE in configs with Rebuilds <- Yes: Command.update can take away the  *)
(* slash half of a hybrid command, and build a new one.                    *)
Rebuilds == FALSE

BugNames == {"LastGoesBack", "FactoryRace", "StaleBucket", "ExpiryBoundary",
             "QueryClock", "SharedLimiter", "UpdateDropsLimiter", "KeptAlive",
             "HelpSpends", "RebuiltHalf"}
ASSUME Fixed \subseteq BugNames

Msgs == 1..N
Start == 100     \* any time far from 0.0, the initial _last and _window

VARIABLES
    api, rate, skew, \* never change
    now,         \* Discord's clock
    pc,          \* "unsent", "sent", "key", "factory", "done"
    stamp, use,  \* of messages that are not decided: time sent, <<instance, key>>
    per,         \* what the factory returns for the message
    asks,        \* whether the message asks for help
    bucket,      \* the caches: <<instance, key>> -> [win, tok, last, per] or None
    dropped,     \* instances whose command lost its cooldown
    rebuilt,     \* instances whose command has a new slash half
    open,        \* history: the windows [start, per, n] that each use can be in
    tooMany,     \* history: a use was accepted that should have been refused
    wrong,       \* history: a refusal without a reason happened
    misasked,    \* history: the factory was asked, or not, by mistake
    unlisted     \* history: help did not list the command

vars == <<api, rate, skew, now, pc, stamp, use, per, asks, bucket, dropped, rebuilt, open, tooMany, wrong, misasked, unlisted>>
history == <<open, tooMany, wrong, misasked, unlisted>>

Uses == Instances \X Keys
AnyUse == CHOOSE u \in Uses : TRUE
(* As written all instances share the cache.  Fixed: each has its own.     *)
(* The decorator also has one, for commands without a cog.  As written a   *)
(* new slash half uses that.  Fixed (RebuiltHalf): it uses the one of its  *)
(* instance.                                                               *)
Cache(i) == IF "SharedLimiter" \notin Fixed THEN AnyUse[1]
            ELSE IF i \in rebuilt /\ "RebuiltHalf" \notin Fixed THEN "decorator"
            ELSE i
Slot(u) == <<Cache(u[1]), u[2]>>
Slots == (Instances \cup (IF Rebuilds THEN {"decorator"} ELSE {})) \X Keys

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
    /\ asks = [m \in Msgs |-> FALSE]
    /\ bucket = [u \in Slots |-> None]
    /\ dropped = {} /\ rebuilt = {}
    /\ open = [u \in Uses |-> {Closed}]
    /\ tooMany = FALSE
    /\ wrong = FALSE
    /\ misasked = FALSE
    /\ unlisted = FALSE

Same == UNCHANGED <<api, rate, skew, dropped, rebuilt>>

Tick == /\ now < LastTime /\ now' = now + 1 /\ Same
        /\ UNCHANGED <<pc, stamp, use, per, asks, bucket, history>>

Send(m) ==
    /\ pc[m] = "unsent" /\ \A l \in 1..(m-1) : pc[l] # "unsent"
    /\ pc' = [pc EXCEPT ![m] = "sent"]
    /\ stamp' = [stamp EXCEPT ![m] = now]
    /\ \E u \in Uses, p \in Pers : /\ use' = [use EXCEPT ![m] = u]
                                   /\ per' = [per EXCEPT ![m] = p]
    /\ \E h \in {FALSE, Asks} : asks' = [asks EXCEPT ![m] = h]
    /\ Same /\ UNCHANGED <<now, bucket, history>>

(* The message is decided.  It forgets its data, so equal states look equal. *)
Done(m) ==
    /\ pc' = [pc EXCEPT ![m] = "done"]
    /\ stamp' = [stamp EXCEPT ![m] = 0]
    /\ use' = [use EXCEPT ![m] = AnyUse]
    /\ per' = [per EXCEPT ![m] = 0]
    /\ asks' = [asks EXCEPT ![m] = FALSE]
    /\ Same /\ UNCHANGED now

(***************************************************************************)
(* What a user is promised.  This part never looks at a bucket.            *)
(*                                                                         *)
(* A window lasts from its first use until exactly `per` later, and allows *)
(* `rate` uses.  The next use after that begins a new one, and `per` is    *)
(* what the factory returns for that use.  Which window a message belongs  *)
(* to depends on when it was sent.                                         *)
(*                                                                         *)
(* One exception (SentBefore): a message that was sent before the running  *)
(* window began, but is decided after that, counts in this window, however *)
(* old it is.  It can be refused although no window ran when it was sent,  *)
(* and retry_after is then longer than `per`.                              *)
(*                                                                         *)
(* One thing is left open.  If a message was sent before the end of a      *)
(* window but is decided after it, the window counts or is forgotten       *)
(* already.  So `open` has all windows that explain every decision so far. *)
(* If none is left, a decision was wrong.  In DelayedUse.cfg this is not   *)
(* open: `Forgettable <- EndedBefore` makes the window count for every     *)
(* message that was sent in it.                                            *)
(***************************************************************************)
End(w) == w.start + w.per
Within(w, c) == w # Closed /\ w.start <= c /\ c < End(w)
SentBefore(w, c) == w # Closed /\ c < w.start
Covers(w, c) == Within(w, c) \/ SentBefore(w, c)
Forgettable(w, c) == w = Closed \/ now >= End(w)
EndedBefore(w, c) == w = Closed \/ c >= End(w)

(* The windows after m was accepted in window w.  None: it is a mistake.   *)
IfAccepted(w, m) ==
    LET counted == IF Covers(w, stamp[m]) /\ w.n < rate THEN {[w EXCEPT !.n = @ + 1]} ELSE {}
        begun == [start |-> stamp[m], per |-> per[m], n |-> 1]
    IN  IF per[m] = 0 /\ pc[m] = "factory" THEN {w}
        ELSE counted \cup (IF ~Forgettable(w, stamp[m]) THEN {} ELSE IF per[m] = 0 THEN {w} ELSE {begun})

(* The same if it was refused, and told to come back after some time. *)
IfRefused(w, m, retryAfter) ==
    IF Covers(w, stamp[m]) /\ w.n >= rate /\ retryAfter = End(w) - stamp[m] THEN {w} ELSE {}

(* Who asks for help uses nothing.  Help lists a command whose cooldown    *)
(* runs, as it does with text commands.                                    *)
Judge(m, ok, retryAfter) ==
    LET u == use[m]
        after == UNION {IF ok THEN IfAccepted(w, m) ELSE IfRefused(w, m, retryAfter) : w \in open[u]}
    IN  IF asks[m] THEN unlisted' = (unlisted \/ ~ok) /\ UNCHANGED <<open, tooMany, wrong>>
        ELSE
        /\ UNCHANGED unlisted
        /\ open' = IF after # {} THEN [open EXCEPT ![u] = after]
                   ELSE IF ok THEN [open EXCEPT ![u] = {[w EXCEPT !.n = @ + 1] : w \in @}]
                   ELSE open
        /\ tooMany' = (tooMany \/ (ok /\ after = {}))
        /\ wrong' = (wrong \/ (~ok /\ after = {}))

(* The factory should be asked if no window covers the message, and not    *)
(* while one runs.  Without a factory nobody can tell.                     *)
Factory(m, asked) ==
    misasked' = (misasked \/ (/\ ~asks[m] /\ Cardinality(Pers) > 1
                              /\ IF asked THEN \A w \in open[use[m]] : ~Forgettable(w, stamp[m])
                                 ELSE \A w \in open[use[m]] : ~Covers(w, stamp[m])))

---------------------------------------------------------------------------
(* What the library does. *)

(* Is a time c after the end of what began at `start`?  As written, not    *)
(* yet at exactly `per` after it.  Fixed (ExpiryBoundary): `>=`, not `>`.  *)
Over(c, start, length) ==
    IF "ExpiryBoundary" \in Fixed THEN c >= start + length ELSE c > start + length

(* As written a bucket is used until `per` after its last use, also a      *)
(* refused one.  A use after the window then begins the next one with the  *)
(* old length, and the factory is not asked.  Fixed (KeptAlive): it is     *)
(* used as long as its window lasts.  That also fixes LastGoesBack.        *)
Live(b, c) == b # None /\ ~Over(c, IF "KeptAlive" \in Fixed THEN b.win ELSE b.last, b.per)

(* When the cleanup throws a bucket away.  Fixed (KeptAlive): only when    *)
(* more than `per` has passed since its last use too, because an older     *)
(* message can still come.  `last` is never before `win` then.             *)
Dead(b, c) == IF "KeptAlive" \in Fixed THEN b # None /\ c > b.last + b.per ELSE ~Live(b, c)

(* CooldownMapping._verify_cache_integrity; dead_keys in get_bucket.  It   *)
(* cleans the cache that instance i uses, for all keys.                    *)
Purge(b, c, i) == [u \in Slots |-> IF u[1] = Cache(i) /\ Dead(b[u], c) THEN None ELSE b[u]]

(* CooldownMapping.get_bucket for key u: Purge, and the bucket of this key *)
(* also goes if its window is over.  Then it adds the one that the factory *)
(* returns, if any.  _window and _last of that one are 0.0, so whoever     *)
(* comes next replaces it.  So the model leaves it out until it is used.   *)
Get(b, c, u) ==
    LET P == Purge(b, c, u[1])
    IN  IF Live(P[Slot(u)], c) THEN P ELSE [P EXCEPT ![Slot(u)] = None]

(* Cooldown.update_rate_limit on the bucket of m in b. *)
Use(m, b) ==
    LET s == Slot(use[m])
        c == stamp[m]
        old == b[s]
        tokens == IF Over(c, old.win, old.per) THEN rate ELSE Max(old.tok, 0)
        new == [win |-> IF tokens = rate THEN c ELSE old.win,
                tok |-> tokens - 1,
                last |-> IF "KeptAlive" \in Fixed THEN Max(c, IF tokens = rate THEN c ELSE old.win)
                         ELSE IF "LastGoesBack" \in Fixed THEN Max(old.last, c) ELSE c,
                per |-> old.per]
        retryAfter == old.per - (c - new.win)
        \* _prepare_cooldowns has `if retry_after:`, and 0.0 is false.
        \* Fixed (ExpiryBoundary): `is not None`, like app_commands.
        ok == \/ new.tok >= 0
              \/ api = "ext" /\ "ExpiryBoundary" \notin Fixed /\ retryAfter = 0
    IN  /\ bucket' = [b EXCEPT ![s] = new]
        /\ Judge(m, ok, retryAfter)
        /\ Done(m)

(* The factory returned None: accepted, no bucket is used. *)
Exempt(m, b) ==
    /\ bucket' = b
    /\ Judge(m, TRUE, 0)
    /\ Done(m)

(* The command lost its cooldown: accepted, whatever window runs. *)
Unlimited(m) == Exempt(m, bucket) /\ UNCHANGED misasked

(* Command.update(help=...), or any other argument.  It runs __init__      *)
(* again.  As written, with the cooldown above @command, the command then  *)
(* has none.  Fixed (UpdateDropsLimiter): it keeps it and its buckets.     *)
Update(i) ==
    /\ api = "ext" /\ "UpdateDropsLimiter" \notin Fixed
    /\ dropped' = dropped \cup {i}
    /\ UNCHANGED <<api, rate, skew, rebuilt, now, pc, stamp, use, per, asks, bucket, history>>

(* Command.update(with_app_command=False), then True.  An interaction that *)
(* waits has the old half, and its cache.  So without the fix this only    *)
(* happens while none waits; with it both halves have the same cache.      *)
Rebuild(i) ==
    /\ Rebuilds /\ api = "app"
    /\ "RebuiltHalf" \in Fixed \/ \A m \in Msgs : pc[m] \in {"key", "factory"} => use[m][1] # i
    /\ rebuilt' = rebuilt \cup {i}
    /\ UNCHANGED <<api, rate, skew, dropped, now, pc, stamp, use, per, asks, bucket, history>>

(* HelpCommand.filter_commands calls Command.can_run.  Cooldowns of        *)
(* ext.commands are not part of that.  Those of app_commands are checks.   *)
(* As written they run like for a use.  Fixed (HelpSpends): they let       *)
(* everybody through, and look at nothing.                                 *)
List(m) == Done(m) /\ UNCHANGED <<bucket, history>>

(* ext.commands: Command._prepare_cooldowns has no await, and neither has  *)
(* the factory.  Checks, waiting for max_concurrency and converters run    *)
(* before it and take any time.                                            *)
ExtUse(m) ==
    /\ api = "ext" /\ pc[m] = "sent"
    /\ IF asks[m] THEN List(m) ELSE
       IF use[m][1] \in dropped THEN Unlimited(m) ELSE
       LET b == Get(bucket, stamp[m], use[m])
           s == Slot(use[m])
       IN  /\ Factory(m, b[s] = None)
           /\ IF b[s] # None THEN Use(m, b)
              ELSE IF per[m] = 0 THEN Exempt(m, b)
              ELSE Use(m, [b EXCEPT ![s] = Fresh(per[m])])

(* app_commands: purge, then `await maybe_coroutine(key, ...)`. *)
AppStart(m) ==
    /\ api = "app" /\ pc[m] = "sent"
    /\ IF asks[m] /\ "HelpSpends" \in Fixed THEN List(m) ELSE
       /\ bucket' = Purge(bucket, stamp[m], use[m][1])
       /\ pc' = [pc EXCEPT ![m] = "key"]
       /\ Same /\ UNCHANGED <<now, stamp, use, per, asks, history>>

(* May the entry in the cache be used after an await?  As written: if      *)
(* there is one.  Fixed (StaleBucket): if it is not expired.               *)
Usable(m) ==
    IF "StaleBucket" \in Fixed THEN Live(bucket[Slot(use[m])], stamp[m])
    ELSE bucket[Slot(use[m])] # None

(* The key is known.  With an entry: use it.  Without: await the factory. *)
AppKeyKnown(m) ==
    /\ pc[m] = "key"
    /\ Factory(m, ~Usable(m))
    /\ IF Usable(m) THEN Use(m, bucket)
       ELSE /\ pc' = [pc EXCEPT ![m] = "factory"]
            /\ Same /\ UNCHANGED <<now, stamp, use, per, asks, bucket, open, tooMany, wrong, unlisted>>

(* The factory returned a new Cooldown or None.  As written a new one      *)
(* replaces an entry that another interaction made meanwhile.  Fixed       *)
(* (FactoryRace): that entry is used instead, if it is usable.             *)
AppFactoryDone(m) ==
    /\ pc[m] = "factory"
    /\ IF per[m] = 0 THEN Exempt(m, bucket)
       ELSE IF "FactoryRace" \in Fixed /\ Usable(m) THEN Use(m, bucket)
       ELSE Use(m, [bucket EXCEPT ![Slot(use[m])] = Fresh(per[m])])
    /\ UNCHANGED misasked

(* is_on_cooldown and get_cooldown_retry_after for some message.  As       *)
(* written get_bucket cleans up with the local clock, and may replace the  *)
(* bucket of the key.  Fixed (QueryClock): they look at a copy of the      *)
(* cache, with the time of the message.  So they change nothing, and only  *)
(* QueriesAnswered is about them.                                          *)
Query ==
    /\ api = "ext" /\ "QueryClock" \notin Fixed
    /\ \E u \in Uses : bucket' = Get(bucket, now + skew, u)
    /\ Same /\ UNCHANGED <<now, pc, stamp, use, per, asks, history>>

(* reset_cooldown: get_bucket cleans up here too, with the time of the     *)
(* message if QueryClock is fixed, which is now or earlier.  Then          *)
(* Cooldown.reset sets _last and with the fix also _window to 0.0: that    *)
(* bucket is replaced by whoever comes next.  Earlier uses no longer count. *)
ResetTimes == IF "QueryClock" \in Fixed THEN Start..now ELSE {now + skew}
Reset(u) ==
    /\ api = "ext"
    /\ \E c \in ResetTimes : bucket' = [Get(bucket, c, u) EXCEPT ![Slot(u)] = None]
    /\ open' = [open EXCEPT ![u] = {Closed}]
    /\ Same /\ UNCHANGED <<now, pc, stamp, use, per, asks, tooMany, wrong, misasked, unlisted>>

(* A check, converter or cooldown coroutine raises, or the task is         *)
(* cancelled: the message is never decided and uses no token.              *)
Abort(m) ==
    /\ pc[m] \in {"sent", "key", "factory"}
    /\ Done(m)
    /\ UNCHANGED <<bucket, history>>

Handle(m) == ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m) \/ AppFactoryDone(m)

Next ==
    \/ Tick
    \/ \E m \in Msgs : Send(m) \/ ExtUse(m) \/ AppStart(m) \/ AppKeyKnown(m)
                       \/ AppFactoryDone(m) \/ Abort(m)
    \/ Query
    \/ \E u \in Uses : Reset(u)
    \/ \E i \in Instances : Update(i) \/ Rebuild(i)

Spec == Init /\ [][Next]_vars /\ \A m \in Msgs : WF_vars(Handle(m))

---------------------------------------------------------------------------
TypeOK ==
    /\ now \in Start..LastTime
    /\ \A m \in Msgs : pc[m] \in {"unsent", "sent", "key", "factory", "done"}
    /\ \A u \in Slots : bucket[u] = None \/ bucket[u].tok \in -1..rate

(* While a window runs, at most `rate` uses are accepted. *)
CooldownRespected == ~tooMany

(* Nobody is refused unless `rate` uses were accepted in the window of the *)
(* same command and key that covers the message, and the error says when   *)
(* it ends.  `Covers` has the one exception, SentBefore.                   *)
RefusedForAReason == ~wrong

(* The factory is asked for the length of each new window, and only then.  *)
FactoryDecides == ~misasked

(* Help lists the command to everybody who asks, also during a cooldown.   *)
(* As written the error of the check ends the whole help command instead.  *)
HelpListsIt == ~unlisted

(* get_cooldown_retry_after for a message that user u sent at time c, and  *)
(* is_on_cooldown, which is whether that is more than 0.                   *)
Answer(u, c) ==
    LET b == Get(bucket, c, u)[Slot(u)]
    IN  IF b = None \/ Over(c, b.win, b.per) \/ b.tok > 0 THEN 0 ELSE b.per - (c - b.win)

QueriesAnswered ==
    api = "ext" => \A u \in Uses, c \in Start..now : \E w \in open[u] :
        \/ Answer(u, c) = IF Covers(w, c) /\ w.n >= rate THEN End(w) - c ELSE 0
        \/ Answer(u, c) = 0 /\ Forgettable(w, c)

(* This one is about memory, not about decisions: each use removes the     *)
(* buckets of its command that are over, and that nobody used for `per`.   *)
CacheIsCleaned ==
    [][\A m \in Msgs : ~asks[m] /\ (ExtUse(m) \/ AppStart(m)) =>
        \A u \in Slots : u[1] = Cache(use[m][1]) /\ use[m][1] \notin dropped =>
            bucket'[u] = None \/ ~Dead(bucket'[u], stamp[m])]_vars

(* Every message is decided in the end. *)
EveryMessageDecided == \A m \in Msgs : (pc[m] = "sent") ~> (pc[m] = "done")
============================================================================
