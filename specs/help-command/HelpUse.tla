------------------------------- MODULE HelpUse -------------------------------
(***************************************************************************)
(* Uses of one help command that overlap: `_HelpCommandImpl` and           *)
(* `HelpCommand` in discord/ext/commands/help.py, `Context.send_help`, and  *)
(* the parts of `Bot.invoke` and `Command` that they go through.           *)
(*                                                                         *)
(* One event-loop thread. An action is the end of one wait and all the     *)
(* code up to the next wait. Code of the user can wait in every place that *)
(* has a pc here. `sh` is what the one registered command holds, and       *)
(* `use[i]` is what belongs to one use. Each use makes a copy of the help  *)
(* command; copy i is that of use i, and 0 is the original.                *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Uses,        \* 1..n
    Kinds,       \* How a use can start: "prefix" (!help), "send" (Context.send_help), "direct" (Context.invoke),
                 \* "again" (Context.reinvoke after the use was refused before Command.prepare)
    Cogs,        \* Cogs that the help command can be put in, one after the other.
    MaxMoves,    \* How many times the help command is put in a cog, taken out of it, or replaced.
    MaxFaults,   \* How many waits end with an error or a cancel.
    Limit,       \* TRUE: max_concurrency(1, wait=True)
    Hearing,     \* The sets of cogs that can have a cog_command_error. Each run has one of them.
    Fixed,       \* Names of the bugs treated as fixed.
    Wrong        \* Mistakes made on purpose, to see a property fail.

Fix(b) == b \in Fixed

VARIABLES sh, use, moves, faults
vars == <<sh, use, moves, faults>>

NoHandler == [shape |-> "none", by |-> 0]

Init ==
    /\ \E c \in {0} \cup Cogs, o \in BOOLEAN, h \in Hearing :
        sh = [cog |-> c,                \* `_HelpCommandImpl.cog`
              want |-> c,               \* the cog that the bot's owner put it in
              copy |-> 0,               \* `_injected`, whose command_callback is `callback`
              handler |-> NoHandler,    \* `on_error`. "plain" takes (ctx, error), "cogged" takes (cog, ctx, error)
              overridden |-> o,         \* the class overrides on_help_command_error
              hear |-> h,               \* the cogs that have a cog_command_error
              flipped |-> FALSE,        \* the order of the checks that decorate command_callback
              holders |-> {},           \* who has the max_concurrency slot
              pages |-> [i \in {0} \cup Uses |-> {}],  \* whose lines are in the paginator of a copy, 0: the one passed to __init__
              gone |-> FALSE]           \* bot.help_command is another one now
    /\ use = [i \in Uses |->
             [kind |-> "none", pc |-> "idle",
              cog |-> 0,        \* the cog that the bot's owner had put it in when the use started
              pinned |-> 0,     \* `_HelpCommandImpl.cog` at that time, which the fix of CogHooks keeps
              saved |-> 0,      \* `original_cog` in _parse_arguments
              cogcheck |-> 0,   \* the cog whose cog_check ran
              checks |-> {},    \* which of the two own checks ran
              entered |-> FALSE,\* the callback was called
              by |-> i,         \* the copy whose callback ran
              pages |-> {},     \* whose lines were sent
              before |-> 0, after |-> 0, ended |-> FALSE,  \* whose cog hooks ran, and whether the after hooks were due
              failed |-> FALSE,
              handled |-> {},   \* whose copies got the error in on_help_command_error
              logged |-> FALSE, \* neither the command nor the cog had an error handler at the end, so that the bot logs the error
              errcog |-> 0,     \* whose cog_command_error is due or got the error
              cancelled |-> FALSE,
              out |-> "none"]]  \* "ok", "raised", "cancelled", "crash" (an error of the library itself)
    /\ moves = 0 /\ faults = 0

(***************************************************************************)
(* Pieces of code. They take and give the pair [s |-> sh, u |-> use[i]].   *)
(***************************************************************************)
Go(x, pc) == [x EXCEPT !.u.pc = pc]
End(x, out) == [x EXCEPT !.u.pc = "done", !.u.out = out]

\* HelpCommand.copy. It creates a command, which reverses the one list of checks that decorate command_callback.
Copied(x) == IF Fix("CheckOrder") THEN x ELSE [x EXCEPT !.s.flipped = ~@]
\* Without prepare, only the fixed library makes a copy
Fresh(x) == IF Fix("OwnCopy") THEN Copied(x) ELSE x

\* _HelpCommandImpl.prepare, up to super().prepare
Bind(i, x) ==
    LET y == [Copied(x) EXCEPT !.s.copy = i, !.u.cog = x.s.want, !.u.pinned = x.s.cog] IN
    IF x.s.overridden
    THEN [y EXCEPT !.s.handler = [shape |-> IF x.s.cog # 0 THEN "cogged" ELSE "plain", by |-> i]]
    ELSE y

\* command_callback of copy c: prepare_help_command clears the paginator, and then the filter waits for checks
Book(c) == IF Fix("OwnPages") THEN c ELSE 0
Body(i, c, x) ==
    IF c = 0 THEN End(x, "crash")     \* the original has no context
    ELSE Go([x EXCEPT !.u.entered = TRUE, !.u.by = c, !.s.pages[Book(c)] = {i}], "body")

Callback(i, x) == IF Fix("OwnCopy") THEN i ELSE x.s.copy

Release(i, x) == IF "LeaksSlot" \in Wrong /\ x.u.failed THEN x ELSE [x EXCEPT !.s.holders = @ \ {i}]

\* A use belongs to a cog from prepare on
CogOf(x) == IF Fix("CogHooks") /\ x.u.pc # "once" THEN x.u.pinned ELSE x.s.cog

\* Command.dispatch_error, and then the default Bot.on_command_error. That one looks at Context.cog
Finish(x) ==
    LET own == IF Fix("OwnHandler") THEN x.s.overridden ELSE x.s.handler.shape # "none"
        cog == IF Fix("LoggedCog") THEN CogOf(x) ELSE x.s.cog
    IN End([x EXCEPT !.u.logged = ~own /\ cog \notin x.s.hear], "raised")
CogError(x) == IF x.u.errcog # 0 THEN Go(x, "cogerror") ELSE Finish(x)
Heard(x) == IF CogOf(x) \in x.s.hear THEN CogOf(x) ELSE 0
Handled(x, h) ==
    LET y == [x EXCEPT !.u.failed = TRUE, !.u.errcog = Heard(x)]
    IN IF x.s.overridden THEN Go([y EXCEPT !.u.handled = h], "handler") ELSE CogError(y)
Report(i, x0) ==
    LET \* A use that was refused before prepare belongs to a cog from here on
        x == IF Fix("LoggedCog") /\ x0.u.pc = "once" THEN [x0 EXCEPT !.u.pinned = x0.s.cog] ELSE x0
        h == x.s.handler
        \* A use that was refused before prepare has no copy yet
        y == IF x.u.pc = "once" /\ x.s.overridden THEN Fresh(x) ELSE x
    IN IF Fix("OwnHandler") THEN Handled(y, {i})
       ELSE CASE h.shape = "none" -> CogError([x EXCEPT !.u.failed = TRUE, !.u.errcog = Heard(x)])
              [] h.shape = "cogged" /\ CogOf(x) # 0 -> Handled(x, {x.s.copy})
              [] h.shape = "plain" /\ CogOf(x) = 0 -> Handled(x, {h.by})
              [] OTHER -> End([x EXCEPT !.u.failed = TRUE], "crash")  \* TypeError: wrong number of arguments

Hooks(x) == Go([x EXCEPT !.u.after = CogOf(x), !.u.ended = TRUE], "after")

\* The next of the two own checks. The iteration goes by position
OwnCheck(n, x) == [x EXCEPT !.u.checks = @ \cup {IF x.s.flipped THEN 3 - n ELSE n}, !.u.pc = IF n = 1 THEN "own1" ELSE "own2"]

Parse(x) ==
    LET y == Go([x EXCEPT !.u.saved = x.s.cog], "parse")
    IN IF Fix("CogStays") THEN y ELSE [y EXCEPT !.s.cog = 0]
Parsed(x) == IF Fix("CogStays") THEN x ELSE [x EXCEPT !.s.cog = x.u.saved]

\* MaxConcurrency.acquire
Acquire(i, x) ==
    IF Limit /\ x.s.holders # {} /\ "OwnLimiter" \notin Wrong THEN Go(x, "slot")
    ELSE Parse([x EXCEPT !.s.holders = @ \cup {i}])

(***************************************************************************)
(* What a use does next                                                    *)
(***************************************************************************)
Start(i, kind, x0) ==
    LET x == [x0 EXCEPT !.u.kind = kind] IN
    CASE kind = "prefix" -> Go(x, "once")
      [] kind = "send" -> Body(i, i, Copied(x))
      \* Command.__call__ passes the cog, which command_callback does not take
      [] kind = "direct" -> IF Fix("DirectUse") THEN Body(i, i, Copied(x))
                            ELSE IF x.s.cog # 0 THEN End(x, "crash")
                            ELSE Body(i, Callback(i, x), Fresh(x))
      [] kind = "again" -> Parse(Fresh(x))

\* A use that was cancelled in its callback, and whose after hooks run
Ending(x) == x.u.cancelled /\ Fix("HidesCancel")

\* The wait ends well
Next_(i, x) ==
    CASE x.u.pc = "once" -> Go(Bind(i, x), "global")
      [] x.u.pc = "global" -> IF CogOf(x) # 0 THEN Go([x EXCEPT !.u.cogcheck = CogOf(x)], "cog") ELSE OwnCheck(1, x)
      [] x.u.pc = "cog" -> OwnCheck(1, x)
      [] x.u.pc = "own1" -> OwnCheck(2, x)
      [] x.u.pc = "own2" -> Acquire(i, x)
      [] x.u.pc = "slot" -> Acquire(i, x)
      [] x.u.pc = "parse" ->
            LET y == Parsed(x) IN
            IF x.u.kind = "again" THEN Body(i, Callback(i, y), y)
            ELSE Go([y EXCEPT !.u.before = CogOf(y)], "before")
      [] x.u.pc = "before" -> Body(i, Callback(i, x), x)
      [] x.u.pc = "body" ->    \* the rest of the lines, and send_pages
            LET b == Book(x.u.by)
                y == [x EXCEPT !.s.pages[b] = @ \cup {i}]
            IN Go([y EXCEPT !.u.pages = y.s.pages[b]], "send")
      [] x.u.pc = "send" -> IF x.u.kind = "prefix" THEN Hooks(Release(i, x)) ELSE End(x, "ok")
      [] x.u.pc = "after" -> IF Ending(x) THEN End(x, "cancelled") ELSE IF x.u.failed THEN Report(i, x) ELSE End(x, "ok")
      [] x.u.pc = "handler" -> IF x.u.kind = "send" THEN End(x, "raised") ELSE CogError(x)
      [] x.u.pc = "cogerror" -> Finish(x)

\* The wait ends with an error
Fail(i, x) ==
    LET y == [x EXCEPT !.u.failed = TRUE] IN
    CASE x.u.pc = "after" /\ Ending(x) -> End(x, "cancelled")           \* the error is logged
      [] x.u.pc \in {"once", "global", "cog", "own1", "own2", "after"} -> Report(i, y)
      [] x.u.pc = "parse" /\ x.u.kind = "again" -> End(Parsed(y), "raised")
      [] x.u.pc = "parse" -> Report(i, Release(i, Parsed(y)))
      [] x.u.pc = "before" -> Report(i, Release(i, y))
      [] x.u.kind = "prefix" -> Hooks(Release(i, y))                     \* body, send
      [] x.u.kind = "send" -> IF x.s.overridden THEN Go([y EXCEPT !.u.handled = {i}], "handler") ELSE End(y, "raised")
      [] OTHER -> End(y, "raised")

\* The task is cancelled while it waits
Cancel(i, x) ==
    LET y == [x EXCEPT !.u.cancelled = TRUE] IN
    CASE x.u.pc \in {"body", "send"} /\ x.u.kind = "prefix" -> Hooks(Release(i, y))   \* hooked_wrapped_callback. It ended quietly
      [] x.u.pc \in {"body", "send"} /\ x.u.kind = "send" /\ ~Fix("SendCancel") -> End(y, "ok")  \* wrap_callback does too
      [] x.u.pc = "parse" -> End(Release(i, Parsed(y)), "cancelled")
      [] x.u.pc \in {"handler", "cogerror"} /\ x.u.kind = "prefix" ->
            IF ~Fix("HidesCancel") THEN Next_(i, y)        \* wrap_callback in dispatch_error hides it, too
            \* The bot learns of the error, but no other handler does
            ELSE End([Finish(y) EXCEPT !.u.errcog = IF x.u.pc = "handler" THEN 0 ELSE @], "cancelled")
      [] OTHER -> End(Release(i, y), "cancelled")

Apply(i, x) == sh' = x.s /\ use' = [use EXCEPT ![i] = x.u]
Now(i) == [s |-> sh, u |-> use[i]]
Waiting(i) == use[i].pc \notin {"idle", "done"}

\* The slot is free. Only waits that end by themselves are left out of this
CanStep(i) == Waiting(i) /\ (use[i].pc = "slot" => sh.holders = {})

Begin(i, kind) ==
    /\ use[i].pc = "idle" /\ ~sh.gone /\ kind \in Kinds
    /\ \A j \in Uses : j < i => use[j].pc # "idle"     \* uses are alike
    /\ Apply(i, Start(i, kind, Now(i)))
    /\ UNCHANGED <<moves, faults>>
Step(i) == CanStep(i) /\ Apply(i, Next_(i, Now(i))) /\ UNCHANGED <<moves, faults>>
StepFails(i) ==
    /\ Waiting(i) /\ use[i].pc \notin {"handler", "cogerror", "slot"} /\ faults < MaxFaults /\ faults' = faults + 1
    /\ Apply(i, Fail(i, Now(i))) /\ UNCHANGED moves
StepCancelled(i) ==
    /\ Waiting(i) /\ faults < MaxFaults /\ faults' = faults + 1
    /\ Apply(i, Cancel(i, Now(i))) /\ UNCHANGED moves

(***************************************************************************)
(* What the bot's owner does meanwhile                                     *)
(***************************************************************************)
\* _eject_cog. It does nothing without a cog, and gives `on_error` back to what `_injected` is now
Ejected(s) ==
    IF s.cog = 0 THEN s
    ELSE [s EXCEPT !.cog = 0, !.handler = IF Fix("OwnHandler") THEN @ ELSE [shape |-> "plain", by |-> s.copy]]

Move(s) ==
    /\ moves < MaxMoves /\ moves' = moves + 1 /\ ~sh.gone
    /\ sh' = s
    /\ UNCHANGED <<use, faults>>

PutInCog(c) == sh.want # c /\ Move([Ejected(sh) EXCEPT !.cog = c, !.want = c])   \* help_command.cog = cog
TakeOut == sh.want # 0 /\ Move([Ejected(sh) EXCEPT !.want = 0])                  \* help_command.cog = None, remove_cog
Replace == Move([Ejected(sh) EXCEPT !.want = 0, !.gone = TRUE])                  \* bot.help_command = ...

Labels ==
    (Uses \X Kinds) \cup (Uses \X {"step", "fail", "cancel"}) \cup (Cogs \X {"cog"}) \cup {<<0, "nocog">>, <<0, "replace">>}
Do(l) ==
    CASE l[2] = "step" -> Step(l[1])
      [] l[2] = "fail" -> StepFails(l[1])
      [] l[2] = "cancel" -> StepCancelled(l[1])
      [] l[2] = "cog" -> PutInCog(l[1])
      [] l[2] = "nocog" -> TakeOut
      [] l[2] = "replace" -> Replace
      [] OTHER -> Begin(l[1], l[2])
Next == \E l \in Labels : Do(l)

\* Whatever a use waits for ends at some point. Nobody has to use the command, and nothing has to fail
Spec == Init /\ [][Next]_vars /\ \A i \in Uses : WF_vars(Step(i))

(***************************************************************************)
(* Properties                                                              *)
(***************************************************************************)
\* Each use answers with its own copy, so in its own channel with its own state
AnswersItsOwnUser == \A i \in Uses : use[i].entered => use[i].by = i
\* An answer has the lines of its own use only
OwnLines == \A i \in Uses : use[i].pages \subseteq {i}
\* An error goes to on_help_command_error of the use's own copy
ErrorsReachOwnHandler ==
    \A i \in Uses : LET u == use[i] IN
        u.kind = "prefix" /\ u.out \in {"raised", "crash"} => u.handled = IF sh.overridden THEN {i} ELSE {}
\* An error that no handler got is logged, and no other one is
ErrorsAreSeen ==
    \A i \in Uses : LET u == use[i] IN
        u.kind = "prefix" /\ u.out = "raised" => u.logged = (u.handled = {} /\ u.errcog = 0)
\* No use ends with a TypeError or AttributeError of the library
NoCrash == \A i \in Uses : use[i].out # "crash"
\* A use belongs to the cog that the help command was in when it began: the cog's check runs before the callback does
CogCheckRuns == \A i \in Uses : use[i].kind = "prefix" /\ use[i].entered => use[i].cogcheck = use[i].cog
OwnChecksRun == \A i \in Uses : use[i].kind = "prefix" /\ use[i].entered => use[i].checks = {1, 2}
\* The help command is in the cog that it was put in
StaysInCog == sh.cog = sh.want
\* The same, but only while no use parses its arguments
StaysInCogAtRest == (\A i \in Uses : use[i].pc # "parse") => sh.cog = sh.want
\* The after hook of a cog runs if and only if its before hook ran
HooksPaired == \A i \in Uses : use[i].ended => use[i].before = use[i].after
\* Who runs a use that is cancelled learns of it, and a cancelled send_help does not let its caller go on
CancelReachesCaller == \A i \in Uses : use[i].cancelled /\ use[i].pc = "done" => use[i].out = "cancelled"
LimitHolds == Limit => Cardinality({i \in Uses : use[i].kind = "prefix" /\ use[i].pc \in {"parse", "before", "body", "send"}}) <= 1
\* Nobody waits forever, also not for the slot
UsesEnd == \A i \in Uses : (use[i].pc # "idle") ~> (use[i].pc = "done")
SlotComesBack == (\A i \in Uses : use[i].pc \in {"idle", "done"}) => sh.holders = {}
=============================================================================
