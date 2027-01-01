-------------------------- MODULE ExtensionLifecycle --------------------------
(* Loading, unloading and hot-reloading extensions.                         *)
(*   discord/ext/commands/bot.py: load_extension, unload_extension,         *)
(*   reload_extension, _load_from_module_spec, _remove_module_references,   *)
(*   _call_module_finalizers, close.                                        *)
(* A cog is either registered or not; CogRegistration.tla has its parts.    *)
(*                                                                          *)
(* One event loop thread runs all tasks. A task gives it up only when a     *)
(* user hook suspends: setup, teardown, cog_load or cog_unload. So one      *)
(* action here is what Python runs from the end of one hook to the start of *)
(* the next. The operators below compute that: each takes the whole state   *)
(* S and returns the next one, and is named after the code it stands for.   *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
  Tasks,       \* each task does one operation
  Ops,         \* the operations to choose from: <<kind, extension>>
  InitLoaded,  \* the possible sets of extensions that are loaded at the start
  MaxFaults,   \* how many hooks and imports may raise, in total
  MaxCancels,  \* how many times Task.cancel() lands, in total
  Fixed,       \* names of the bugs treated as fixed
  Design,      \* with Overlap fixed, an operation on a busy name: "reject" or "wait"
  AfterCancel, \* what a cancelled operation still does, with CancelLoad and CancelUnload fixed:
               \*   "interrupt": the clean-up. A second cancellation also ends the hooks that are left
               \*   "finish":    the clean-up. Each cancellation ends one hook
               \*   "rollback":  like "finish", and a cancelled reload still rolls back
  Groups,      \* with GroupEmptied fixed, the command groups of an extension that is unloaded:
               \*   "put back": they are emptied, and a roll-back puts back what its setup didn't add
               \*   "keep":     they keep their subcommands
  Others,      \* what the main program does meanwhile:
               \*   "command": it gives a subcommand of an extension other aliases, and then removes it
               \*   "rename": it gives the one that setup added another name
               \*   "uses": people use the command of cog c1, which allows one use at a time
  Hang,        \* a task whose hooks may never return, or 0
  HangIn       \* which hooks of it

(* The extensions whose setup sets bot.help_command, and those whose setup  *)
(* sets it to None. Those in Borrows take a class of extension A for it if  *)
(* A is there, and else one of the library. Some configs have some of       *)
(* these, as in Helps <- OnlyA                                              *)
Helps   == {}
Clears  == {}
Borrows == {}
OnlyA  == {"A"}
OnlyB  == {"B"}
AandB  == {"A", "B"}
Main   == <<"main program", 0, 1>>    \* it has set the help command that the bot starts with

F(bug) == bug \in Fixed
None   == <<>>
Exts   == {"A", "B", "N"}      \* N is nested: its module is a submodule of A
Cogs   == {"c1", "c2", "n"}
CogsOf(e) == CASE e = "A" -> <<"c1", "c2">>
               [] e = "B" -> <<"c2">>     \* added with override=True
               [] e = "N" -> <<"n">>
Range(q) == {q[j] : j \in 1..Len(q)}
First(cs) == IF "c1" \in cs THEN "c1" ELSE IF "c2" \in cs THEN "c2" ELSE "n"
Worst(a, b) == IF "cancel" \in {a, b} THEN "cancel" ELSE IF "err" \in {a, b} THEN "err" ELSE "ok"

(* Operation sets for the configurations, since a .cfg can't spell tuples   *)
OpsOn(e) == {<<"load", e>>, <<"unload", e>>, <<"reload", e>>}
AllOps   == OpsOn("A") \cup OpsOn("B") \cup OpsOn("N") \cup {<<"close", "-">>}
Loads    == {<<"load", e>> : e \in {"A", "B", "N"}}
OpsOnA   == OpsOn("A") \cup {<<"close", "-">>}
SetupHooks   == {"setup", "cog_load", "replace"}           \* replace: cog_unload of a cog that is replaced
CleanUpHooks == {"cog_unload", "teardown", "close_cog"}
AllHooks     == SetupHooks \cup CleanUpHooks

VARIABLES s, faults, cancels
vars == <<s, faults, cancels>>
(* s is a record. The registries:                                           *)
(*   ext   bot.extensions: name -> module object                            *)
(*   mods  sys.modules for the extension itself                             *)
(*   sub   sys.modules for one submodule of it (tagged with its version)    *)
(*   cogs  bot.cogs: name -> <<run of setup that added it, name>>           *)
(*   lis   the runs of setup whose own listener is registered               *)
(* A run is <<extension, task, slot>>. A module object has the name of the  *)
(* run that executed it. Slot 1 is a load, slot 2 the setup of a roll-back. *)
(*   subs  what is in the command group of each module object. A decorator  *)
(*         adds "own" and its alias "alias" while the module runs, and      *)
(*         setup adds "added". "names": the group knows under which names   *)
(*         it has "own" (GroupMixin._added_names). "renamed": "added" has   *)
(*         another name now, but the group still has it under the old one   *)
(*   lim   the limiter of the command of cog c1, as <<identity, module      *)
(*         object of the cog>>. Only with "uses"                            *)
(*   held  the limiters whose slot a use has                                *)
(*   help  the run of setup that has set bot.help_command, Main or None     *)
(*   record  those that have set it, in this order (_help_record), each as  *)
(*         [r: the run, own: the extensions it goes with, away: those of    *)
(*         them whose version is unloaded by a reload that can still fail]. *)
(*         "turn" is the place of a module object: where its setup set one  *)
(*   t     what each task is doing; at says which hook it is suspended in   *)
(* History, only read by the properties:                                    *)
(*   want       what the last successful operation promised per extension   *)
(*   gone       cogs that close or override=True took away on purpose       *)
(*   cancelled  how often each task was cancelled. The code reads this too, *)
(*              from Task.cancelling()                                      *)
(*   removed    modules whose subcommand "own" the main program removed      *)
(*   otherCode  a module or a setup used a submodule of another version     *)
(*   sets       all runs that have set the help command, in this order. One *)
(*              that is gone stays here while a reload can bring it back    *)
(*   borrowed   <<run, module object of A>> for each that took a class of A *)

Task0(o) == [op |-> o[1], e |-> "-", next |-> o[2], at |-> "start", stage |-> "-", j |-> 0, run |-> None,
             lib |-> None, old |-> None, oldSub |-> None, todo |-> {}, snap |-> None, kept |-> None, before |-> None, sweep |-> "ok", saved |-> {}, was |-> None,
             err |-> "ok", queue |-> {}, result |-> "-"]
Last(q)   == q[Len(q)]
FirstSets(loaded) ==
  LET Of(e) == IF e \in loaded \cap (Helps \cup Clears) THEN << <<e, 0, 1>> >> ELSE <<>> IN <<Main>> \o Of("A") \o Of("B")
Turn(lib) == [r |-> <<"turn", lib>>, own |-> {}, away |-> {}]
Entry(run, lib) == [r |-> run, own |-> ({run[1]} \cap Exts) \cup (IF lib = None THEN {} ELSE {"A"}), away |-> {}]
FirstRecord(loaded) ==
  LET lib(e) == IF e \in Borrows /\ "A" \in loaded THEN <<"A", 0, 1>> ELSE None
      Of(e) == IF e \in loaded \cap (Helps \cup Clears) THEN <<Turn(<<e, 0, 1>>), Entry(<<e, 0, 1>>, lib(e))>> ELSE <<>>
  IN <<Entry(Main, None)>> \o Of("A") \o Of("B")
Own(lib)  == {<<lib, "own">>, <<lib, "alias">>}
Full(lib) == Own(lib) \cup {<<lib, "added">>}
Init ==
  /\ \E loaded \in InitLoaded, ops \in [Tasks -> Ops] :
       LET lib == [e \in Exts |-> IF e \in loaded THEN <<e, 0, 1>> ELSE None]
           OwnerOf(c) == IF c = "c2" /\ "B" \in loaded THEN "B" ELSE CHOOSE e \in loaded : c \in Range(CogsOf(e))
       IN
       s = [ext |-> lib, mods |-> lib, sub |-> lib,
            cogs |-> [c \in Cogs |-> IF \E e \in loaded : c \in Range(CogsOf(e))
                                     THEN << <<OwnerOf(c), 0, 1>>, c >> ELSE None],
            lis |-> {<<e, 0, 1>> : e \in loaded},
            help |-> Last(FirstSets(loaded)), record |-> FirstRecord(loaded), sets |-> FirstSets(loaded),
            borrowed |-> IF "A" \in loaded THEN {<< <<e, 0, 1>>, <<"A", 0, 1>> >> : e \in loaded \cap Borrows} ELSE {},
            t |-> [p \in Tasks |-> Task0(ops[p])],
            want |-> lib, gone |-> IF {"A", "B"} \subseteq loaded THEN {<< <<"A", 0, 1>>, "c2">>} ELSE {}, subs |-> UNION {Full(<<e, 0, 1>>) \cup {<< <<e, 0, 1>>, "names">>} : e \in loaded}, removed |-> {},
            lim |-> <<lib["A"], lib["A"]>>, held |-> {},
            cancelled |-> [p \in Tasks |-> 0], otherCode |-> FALSE, imports |-> 0]
  /\ faults = MaxFaults /\ cancels = MaxCancels

Active(S)  == {p \in Tasks : S.t[p].at \notin {"start", "done"}}
Busy(S)    == {S.t[p].e : p \in {q \in Tasks : S.t[q].at \notin {"start", "wait", "done"}}} \ {"-"}
Adding(S)  == {S.t[p].snap : p \in {q \in Active(S) : S.t[q].at \in {"cog_load", "replace"}}}
Owner(i)   == i[1][1]
(* _is_submodule(e, m). With NestedStrip fixed, an extension owns itself.   *)
Under(S, e, m) == \/ m = e
                  \/ e = "A" /\ m = "N" /\ ~(F("NestedStrip") /\ (S.ext["N"] # None \/ "N" \in Busy(S)))
Set(S, p, r) == [S EXCEPT !.t[p] = r]
Await(S, p, hook) == [S EXCEPT !.t[p].at = hook]

RECURSIVE CloseNext(_, _), SetupEnds(_, _, _), LoadEnds(_, _, _), RollBack(_, _, _)

(* The module object of A, from when its setup begins to when its parts are *)
(* removed. A roll-back brings the old one back.                            *)
LibOfA(S) == IF \A r \in S.lis : r[1] # "A" THEN None
             ELSE IF S.ext["A"] # None THEN S.ext["A"]
             ELSE S.t[CHOOSE p \in Tasks : S.t[p].e = "A"].lib
ThereIs(S, r) == r = Main \/ (r \in S.lis /\ \A x \in S.borrowed : x[1] = r => x[2] = LibOfA(S))
Needed(S, r)  == r = Main \/ r \in S.lis \/ \E q \in Tasks : S.t[q].was = r

(* ---- the end of an operation                                             *)
Forget(S, e) ==                                            \* _forget_help_entries
  IF e \notin Exts THEN S
  ELSE [S EXCEPT !.record = SelectSeq(@, LAMBDA h :
         /\ e \notin h.away /\ (S.ext[e] = None => e \notin h.own)
         /\ ~(h.r[1] = "turn" /\ h.r[2][1] = e /\ h.r[2] # S.ext[e]))]
End(S, p, out) ==
  IF S.t[p].op = "close" /\ out # "cancel" THEN CloseNext([Forget(S, S.t[p].e) EXCEPT !.t[p].e = "-"], p)
  ELSE LET T == [Forget(S, S.t[p].e) EXCEPT
                   !.t[p].at = "done", !.t[p].e = "-", !.t[p].before = None, !.t[p].was = None, !.t[p].result = out]
       IN [T EXCEPT !.sets = SelectSeq(@, LAMBDA r : Needed(T, r)), !.borrowed = {x \in @ : Needed(T, x[1])}]

(* ---- the help command                                                    *)
Top(record)  ==                                            \* _use_last_help_entry
  Last(SelectSeq(record, LAMBDA h : h.r[1] # "turn" /\ h.away = {})).r
Value(r)     == IF r # None /\ r[1] \in Clears THEN None ELSE r           \* what bot.help_command is
MoveAfter(q, place, new) ==                                \* new is in q already
  LET rest == SelectSeq(q, LAMBDA x : x # new) IN
  IF \A k \in 1..Len(rest) : rest[k] # place THEN q
  ELSE LET k == CHOOSE j \in 1..Len(rest) : rest[j] = place IN SubSeq(rest, 1, k) \o <<new>> \o SubSeq(rest, k + 1, Len(rest))
SetHelp(S, p, run) ==                                      \* setup begins, and sets bot.help_command if it does that
  LET T == [S EXCEPT !.t[p].before = IF F("HelpSnapshot") THEN None ELSE S.help]
      e == run[1]
      lib == IF e \in Borrows THEN LibOfA(S) ELSE None
      back == run[3] = 2                                   \* then it replaces what it had set before
      record == SelectSeq(S.record, LAMBDA h : ~(back /\ h.r[1] = e /\ e \in h.away))
  IN IF Helps \cup Clears = {} THEN S
     ELSE IF e \notin Helps \cup Clears THEN T
     ELSE [T EXCEPT !.help = run, !.sets = Append(@, run),
                    !.record = record \o (IF back THEN <<>> ELSE <<Turn(run)>>) \o <<Entry(run, lib)>>,
                    !.borrowed = IF lib = None THEN @ ELSE @ \cup {<<run, lib>>}]
RemoveHelp(S, p) ==                                        \* _remove_help_entries
  LET r == S.t[p]
      Mine(h) == h # None /\ Under(S, r.e, h[1])
      swap == r.stage = "swap"
      Away(h) == IF r.e \in h.own THEN [h EXCEPT !.own = @ \ {r.e}, !.away = @ \cup {r.e}] ELSE h
      \* Without HelpHeld, a roll-back holds its entries, and nobody else can remove them
      Stays(h) == r.e \notin h.own \/ (~F("HelpHeld") /\ h.away # {})
      record == IF swap THEN [k \in 1..Len(S.record) |-> Away(S.record[k])] ELSE SelectSeq(S.record, Stays)
      old == {x \in S.lis : x[1] = r.e /\ r.e \in Helps \cup Clears}
  IN IF ~F("HelpStays") THEN S
     ELSE [S EXCEPT !.record = record,
                    !.help = IF F("HelpSnapshot") THEN Top(record) ELSE IF Mine(@) THEN None ELSE @,
                    !.t = [q \in Tasks |->
                             IF q = p THEN [S.t[q] EXCEPT !.was = IF swap /\ old # {} THEN CHOOSE x \in old : TRUE ELSE @]
                             ELSE [S.t[q] EXCEPT !.before = IF Mine(@) THEN None ELSE @]]]
GiveBack(S, p) ==                                          \* without the record: what the bot had before this setup
  IF F("HelpSnapshot") \/ ~F("HelpLost") \/ S.t[p].stage \notin {"undo", "wipe"} \/ Value(S.help) # None THEN S
  ELSE [S EXCEPT !.help = S.t[p].before]
RolledBack(S, p) ==                                        \* _put_back_help_entries
  LET r == S.t[p]
      Back(h) == IF r.e \in h.away THEN [h EXCEPT !.own = @ \cup {r.e}, !.away = @ \ {r.e}] ELSE h
      all == [k \in 1..Len(S.record) |-> Back(S.record[k])]
      new == {all[k] : k \in {j \in 1..Len(all) : all[j].r = r.run}}   \* it can be gone with A already
      record == IF new = {} THEN all ELSE MoveAfter(all, Turn(r.lib), CHOOSE h \in new : TRUE)
  IN IF Helps \cup Clears = {} THEN S
     ELSE [S EXCEPT !.record = record, !.sets = MoveAfter(@, r.was, r.run), !.help = IF F("HelpSnapshot") THEN Top(record) ELSE @]

(* ---- _remove_module_references: remove the cogs one by one, then the rest*)
SweepDone(S, p) ==
  LET e == S.t[p].e
      libs == {S.t[p].lib} \cup {S.ext[x] : x \in {y \in Exts : Under(S, e, y)}}
      kept == IF F("RenamedKept") THEN {} ELSE {x \in S.subs : x[2] = "added" /\ <<x[1], "renamed">> \in S.subs}
      mine == {x \in S.subs : x[1] \in libs} \ kept
      T == [RemoveHelp(S, p) EXCEPT
                     !.lis = {r \in S.lis : ~Under(S, e, r[1])},
                     !.subs = IF F("GroupEmptied") /\ Groups = "keep" THEN @ ELSE @ \ mine,
                     !.t[p].saved = IF F("GroupEmptied") /\ Groups = "put back" /\ S.t[p].stage = "swap" THEN mine ELSE @]
  IN IF S.t[p].stage = "undo" /\ S.t[p].sweep = "cancel" /\ ~F("CancelLoad")
     THEN LoadEnds(T, p, "cancel")                         \* the finalizers are skipped
     ELSE Await(T, p, "teardown")
SweepNext(S, p) ==
  LET r == S.t[p]
      left == {c \in r.todo : S.cogs[c] # None /\ (F("StaleSnapshot") => S.cogs[c] = r.snap[c])}
      c == First(left)
  IN IF left = {} THEN SweepDone(S, p)
     ELSE Await([S EXCEPT !.cogs[c] = None, !.t[p].todo = left \ {c}], p, "cog_unload")
SweepStart(S, p, stage) ==
  SweepNext([S EXCEPT !.t[p].stage = stage, !.t[p].sweep = "ok", !.t[p].snap = S.cogs,
                      !.t[p].kept = IF stage = "swap" /\ "uses" \in Others /\ S.cogs["c1"] # None THEN S.lim[1] ELSE @,
                      !.t[p].todo = {c \in Cogs : S.cogs[c] # None /\ Under(S, S.t[p].e, Owner(S.cogs[c]))}], p)

(* ---- setup: a listener, the help command, a subcommand for the group of  *)
(* the module, the cogs, and an await of its own at the end                 *)
AddCog(S, p) ==
  LET r == S.t[p]
      c == CogsOf(r.e)[r.j]
  IN IF F("AddCogRace") /\ c \in Adding(S) THEN SetupEnds(S, p, "err")
     ELSE IF S.cogs[c] = None THEN Await([S EXCEPT !.t[p].snap = c], p, "cog_load")
     ELSE IF r.e = "B"
     THEN Await([S EXCEPT !.t[p].snap = c, !.cogs[c] = None, !.gone = @ \cup {S.cogs[c]}], p, "replace")
     ELSE SetupEnds(S, p, "err")
AddNext(S, p) ==
  IF S.t[p].j < Len(CogsOf(S.t[p].e)) THEN AddCog([S EXCEPT !.t[p].j = @ + 1], p) ELSE Await(S, p, "setup")
SetupStart(S, p, stage, run, lib) ==
  LET e == S.t[p].e
      sub == IF S.sub[e] = None THEN <<e, p, "again">> ELSE S.sub[e]    \* setup imports the submodule
      T == [SetHelp(S, p, run) EXCEPT
                     !.sub[e] = sub, !.otherCode = @ \/ sub # lib, !.lis = @ \cup {run},
                     !.t[p].stage = stage, !.t[p].run = run, !.t[p].lib = lib, !.t[p].j = 0]
  IN IF <<lib, "added">> \in S.subs
     THEN [SetupEnds(T, p, "err") EXCEPT !.want[e] = S.want[e]]   \* CommandRegistrationError. No hook failed,
     ELSE AddNext([T EXCEPT !.subs = @ \cup {<<lib, "added">>}], p) \* so the extension may not be lost

(* ---- _load_from_module_spec                                              *)
LoadStart(S, p) ==
  LET e == S.t[p].e
      lib == <<e, p, 1>>
      sub == IF S.sub[e] = None THEN lib ELSE S.sub[e]     \* the module imports its submodule
  IN IF S.ext[e] # None THEN LoadEnds(S, p, "err")         \* ExtensionAlreadyLoaded
     ELSE IF S.imports = 1
     THEN SetupStart([S EXCEPT !.mods[e] = lib, !.sub[e] = sub, !.subs = @ \cup Own(lib) \cup {<<lib, "names">>}, !.imports = 0],
                     p, "load", lib, lib)
     ELSE \* the module raises, or it has no setup
          LoadEnds([S EXCEPT !.mods[e] = None, !.sub[e] = IF F("SubmodulesKept") THEN @ ELSE sub, !.imports = 0], p, "err")

SetupEnds(S, p, out) ==
  LET r == S.t[p]
      e == r.e
  IN IF r.stage = "load"
     THEN IF out = "ok" THEN LoadEnds([S EXCEPT !.ext[e] = r.lib], p, "ok")
          ELSE IF out = "cancel" /\ ~F("CancelLoad") THEN LoadEnds(S, p, out)   \* not an Exception
          ELSE IF S.mods[e] = None THEN LoadEnds(S, p, "err")                   \* del sys.modules[key]: KeyError
          ELSE SweepStart([S EXCEPT !.t[p].err = out, !.mods[e] = None], p, "undo")
     ELSE \* the roll-back of reload_extension
          IF out = "ok" THEN End([RolledBack(S, p) EXCEPT !.ext[e] = r.lib, !.mods[e] = r.lib, !.sub[e] = r.oldSub,
                                           !.subs = @ \cup (IF F("RollbackNames") THEN r.saved
                                                             ELSE r.saved \ {<<r.lib, "names">>})], p, r.err)
          ELSE LET T == [S EXCEPT !.t[p].err = Worst(@, out), !.want[e] = None]
               IN IF F("RollbackRemnants") THEN SweepStart(T, p, "wipe") ELSE End(T, p, T.t[p].err)

LoadEnds(S, p, out) ==
  IF out = "ok" THEN End([S EXCEPT !.want[S.t[p].e] = S.t[p].lib], p, "ok")
  ELSE IF S.t[p].op = "reload" THEN RollBack(S, p, out) ELSE End(S, p, out)

(* ---- the except clause of reload_extension                               *)
RollBack(S, p, out) ==
  LET r == S.t[p] IN
  IF out = "cancel" /\ AfterCancel # "rollback" THEN End([S EXCEPT !.want[r.e] = None], p, out)
  ELSE SetupStart([S EXCEPT !.t[p].err = out,
                            !.mods[r.e] = IF F("RollbackNewCode") THEN r.old ELSE @,
                            !.sub[r.e] = IF F("RollbackNewCode") THEN r.oldSub ELSE @],
                  p, "back", <<r.e, p, 2>>, r.old)

(* ---- _call_module_finalizers after teardown, and what follows it         *)
TeardownEnds(S, p, out) ==
  LET r == S.t[p]
      gone == {e \in Exts : Under(S, r.e, e)}
      err == Worst(Worst(r.err, r.sweep), out)
      T == [GiveBack(S, p) EXCEPT
                     !.ext[r.e] = None, !.t[p].err = err,
                     !.mods = [e \in Exts |-> IF e \in gone THEN None ELSE S.mods[e]],
                     !.sub = [e \in Exts |-> IF e \in gone THEN None ELSE S.sub[e]]]
  IN CASE r.stage = "unload" -> End([T EXCEPT !.want[r.e] = None], p, err)
       [] r.stage = "swap"   -> IF err = "ok" THEN LoadStart(T, p) ELSE RollBack(T, p, err)
       [] r.stage = "undo"   -> LoadEnds(T, p, err)
       [] r.stage = "wipe"   -> End(T, p, err)

(* ---- load_extension, unload_extension and reload_extension, with the name*)
(* already reserved if Overlap is fixed                                     *)
Run(S, p, e) ==
  LET T == [S EXCEPT !.t[p].e = e]
      loaded == S.ext[e] # None
  IN CASE S.t[p].op = "load" -> LoadStart(T, p)
       [] S.t[p].op \in {"unload", "close"} -> IF loaded THEN SweepStart(T, p, "unload") ELSE End(T, p, "err")
       [] S.t[p].op = "reload" ->
            IF loaded THEN SweepStart([T EXCEPT !.t[p].old = S.ext[e], !.t[p].oldSub = S.sub[e]], p, "swap")
            ELSE End(T, p, "err")
Reserve(S, p, e) ==
  IF F("Overlap") /\ e \in Busy(S)
  THEN IF Design = "wait" THEN [S EXCEPT !.t[p].at = "wait", !.t[p].next = e] ELSE End(S, p, "refused")
  ELSE Run(S, p, e)

(* ---- close: unload every extension, then remove every cog that is left   *)
CloseNext(S, p) ==
  LET q == S.t[p].queue
      left == {c \in Cogs : S.cogs[c] # None}
  IN IF q # {} THEN LET e == CHOOSE x \in q : TRUE IN
                    Reserve([S EXCEPT !.t[p].queue = q \ {e}, !.t[p].err = "ok"], p, e)
     ELSE IF left # {}
     THEN LET c == First(left) IN Await([S EXCEPT !.cogs[c] = None, !.gone = @ \cup {S.cogs[c]}], p, "close_cog")
     ELSE [S EXCEPT !.t[p].at = "done", !.t[p].result = "ok"]

-----------------------------------------------------------------------------
(* The actions. S.imports says if the next import works; Step sees to it    *)
(* that an import that fails costs a fault, and only happens if there is one*)
Step(T(_), cost) ==
  \/ s' = [T([s EXCEPT !.imports = 1]) EXCEPT !.imports = 0] /\ faults >= cost /\ faults' = faults - cost
  \/ LET N == T([s EXCEPT !.imports = 2]) IN
     N.imports = 0 /\ T([s EXCEPT !.imports = 1]) # N /\ faults > cost /\ faults' = faults - cost - 1 /\ s' = N
Calm(T(_))  == Step(T, 0) /\ UNCHANGED cancels
Raise(T(_)) == Step(T, 1) /\ UNCHANGED cancels
Cancel(p, T(_)) ==
  /\ cancels > 0 /\ cancels' = cancels - 1
  /\ Step(LAMBDA S : T([S EXCEPT !.cancelled[p] = @ + 1]), 0)
In(p, hook) == s.t[p].at = hook

Start(p) ==
  /\ In(p, "start")
  /\ Calm(LAMBDA S : IF S.t[p].op = "close"
                     THEN CloseNext([S EXCEPT !.t[p].queue = {e \in Exts : S.ext[e] # None}, !.t[p].at = "-"], p)
                     ELSE Reserve(S, p, S.t[p].next))
StopWaiting(p) ==                                          \* only with Design = "wait"
  In(p, "wait") /\ s.t[p].next \notin Busy(s) /\ Calm(LAMBDA S : Run(S, p, S.t[p].next))

(* A cog makes its own limiters, or with RollbackLimits fixed, one that a   *)
(* roll-back adds goes on with those of the old cog.                        *)
Limiter(r) == IF r.stage = "back" /\ r.kept # None /\ F("RollbackLimits") THEN r.kept ELSE r.run
Register(S, p) ==                                          \* the end of add_cog, after cog_load
  LET c == S.t[p].snap IN
  IF S.cogs[c] # None THEN SetupEnds(S, p, "err")          \* its commands are registered already
  ELSE AddNext([S EXCEPT !.cogs[c] = <<S.t[p].run, c>>,
                         !.lim = IF c = "c1" /\ "uses" \in Others THEN <<Limiter(S.t[p]), S.t[p].lib>> ELSE @], p)
CogLoadReturns(p)   == In(p, "cog_load") /\ Calm(LAMBDA S : Register(S, p))
CogLoadRaises(p)    == In(p, "cog_load") /\ Raise(LAMBDA S : SetupEnds(S, p, "err"))
CogLoadCancelled(p) == In(p, "cog_load") /\ Cancel(p, LAMBDA S : SetupEnds(S, p, "cancel"))
ReplaceReturns(p)   == In(p, "replace") /\ Calm(LAMBDA S : Await(S, p, "cog_load"))
ReplaceCancelled(p) == In(p, "replace") /\ Cancel(p, LAMBDA S : SetupEnds(S, p, "cancel"))
SetupReturns(p)     == In(p, "setup") /\ Calm(LAMBDA S : SetupEnds(S, p, "ok"))
SetupRaises(p)      == In(p, "setup") /\ Raise(LAMBDA S : SetupEnds(S, p, "err"))
SetupCancelled(p)   == In(p, "setup") /\ Cancel(p, LAMBDA S : SetupEnds(S, p, "cancel"))

CogUnloadReturns(p) == In(p, "cog_unload") /\ Calm(LAMBDA S : SweepNext(S, p))
SweepCancelled(S, p) ==
  LET r == S.t[p] IN
  IF F("CancelUnload") THEN SweepNext([S EXCEPT !.t[p].sweep = "cancel"], p)
  ELSE CASE r.stage = "swap" -> RollBack(S, p, "cancel")
         [] r.stage = "undo" -> LoadEnds(S, p, "cancel")
         [] OTHER -> End(S, p, "cancel")
CogUnloadCancelled(p) == In(p, "cog_unload") /\ Cancel(p, LAMBDA S : SweepCancelled(S, p))
TeardownReturns(p)   == In(p, "teardown") /\ Calm(LAMBDA S : TeardownEnds(S, p, "ok"))
TeardownCancelled(p) == In(p, "teardown") /\ Cancel(p, LAMBDA S : TeardownEnds(S, p, "cancel"))
Interrupted(p) ==                                          \* cancelled by _CleanUp.run where it waits
  /\ F("CancelUnload") /\ AfterCancel = "interrupt" /\ s.cancelled[p] > 1
  /\ \/ In(p, "cog_unload") /\ Calm(LAMBDA S : SweepCancelled(S, p))
     \/ In(p, "teardown") /\ Calm(LAMBDA S : TeardownEnds(S, p, "cancel"))
CloseCogReturns(p)   == In(p, "close_cog") /\ Calm(LAMBDA S : CloseNext(S, p))
CloseCogCancelled(p) == In(p, "close_cog") /\ Cancel(p, LAMBDA S : End(S, p, "cancel"))

(* command.update(aliases=[...]) and then group.remove_command(name). That  *)
(* removes the names that the group knows, or else those that the command   *)
(* has now.                                                                 *)
EditCommand ==
  /\ "command" \in Others
  /\ \E lib \in {s.ext[e] : e \in Exts} \ {None} :
       /\ <<lib, "own">> \in s.subs
       /\ s' = [s EXCEPT !.removed = @ \cup {lib},
                         !.subs = @ \ ({<<lib, "own">>, <<lib, "names">>}
                                       \cup (IF <<lib, "names">> \in @ THEN {<<lib, "alias">>} ELSE {}))]
  /\ UNCHANGED <<faults, cancels>>

RenameCommand ==                                           \* command.update(name=...)
  /\ "rename" \in Others
  /\ \E lib \in {s.ext[e] : e \in Exts} \ {None} :
       <<lib, "added">> \in s.subs /\ s' = [s EXCEPT !.subs = @ \cup {<<lib, "renamed">>}]
  /\ UNCHANGED <<faults, cancels>>

UseCommand ==                                              \* a use of the command begins or ends
  /\ "uses" \in Others
  /\ \/ /\ s.cogs["c1"] # None /\ \A h \in s.held : h[1] # s.lim[1]
        /\ s' = [s EXCEPT !.held = @ \cup {s.lim}]
     \/ \E h \in s.held : s' = [s EXCEPT !.held = @ \ {h}]
  /\ UNCHANGED <<faults, cancels>>

Resume(p) ==
  \/ CogLoadReturns(p) \/ CogLoadRaises(p) \/ CogLoadCancelled(p) \/ ReplaceReturns(p) \/ ReplaceCancelled(p)
  \/ SetupReturns(p) \/ SetupRaises(p) \/ SetupCancelled(p) \/ CogUnloadReturns(p) \/ CogUnloadCancelled(p)
  \/ TeardownReturns(p) \/ TeardownCancelled(p) \/ CloseCogReturns(p) \/ CloseCogCancelled(p)
Next == EditCommand \/ RenameCommand \/ UseCommand \/ \E p \in Tasks : Start(p) \/ StopWaiting(p) \/ Resume(p) \/ Interrupted(p)
(* A started task runs. Every hook ends, except those in HangIn of the task *)
(* Hang. Nobody has to cancel anything.                                     *)
MustEnd(p) == p # Hang \/ s.t[p].at \notin HangIn
Spec == /\ Init /\ [][Next]_vars
        /\ \A p \in Tasks : /\ WF_vars(Start(p) \/ StopWaiting(p) \/ Interrupted(p))
                            /\ WF_vars(MustEnd(p) /\ Resume(p))

-----------------------------------------------------------------------------
Idle(e) == \A p \in Active(s) : s.t[p].e # e
Registered == {s.cogs[c] : c \in Cogs} \ {None}
(* An extension that no operation works on is there completely, or gone.    *)
AllOrNothing == \A e \in Exts : Idle(e) =>
  LET runs == {r \in s.lis : r[1] = e}
      mine == {i \in Registered : Owner(i) = e}
  IN IF s.ext[e] = None
     THEN runs = {} /\ mine = {} /\ s.mods[e] = None /\ s.sub[e] = None
     ELSE /\ s.mods[e] = s.ext[e] /\ s.sub[e] = s.ext[e]
          /\ \E r \in runs : /\ runs = {r} /\ \A i \in mine : i[1] = r
                             /\ \A c \in Range(CogsOf(e)) : <<r, c>> \in mine \cup s.gone
(* It is what the last successful operation left. A failed load or reload   *)
(* changes nothing, unless the old setup fails in the roll-back too. A      *)
(* cancelled reload leaves the extension unloaded.                          *)
LastSuccessWins == \A e \in Exts : Idle(e) => s.ext[e] = s.want[e]
(* A module and its setup always use the submodule of their own version.    *)
OwnCode == ~s.otherCode
(* The command groups of a loaded extension have their subcommands, except  *)
(* those that the main program removed.                                     *)
GroupsIntact == \A e \in Exts : Idle(e) /\ s.ext[e] # None =>
  Full(s.ext[e]) \ (IF s.ext[e] \in s.removed THEN Own(s.ext[e]) ELSE {}) \subseteq s.subs
(* A subcommand that was removed has no alias left.                         *)
RemovedForGood == \A lib \in s.removed : Own(lib) \cap s.subs = {}
(* One version of a command never has more uses at a time than it allows. A *)
(* successful reload makes a new version, whose uses are counted anew.      *)
LimitRespected == \A a, b \in s.held : a[2] = b[2] => a = b
(* The bot has the help command that was set last, without those that had   *)
(* to go with their extension. Also while operations are in progress.       *)
LastHelp == Value(s.help) = Value(Last(SelectSeq(s.sets, LAMBDA r : ThereIs(s, r))))
LastHelpAtRest == Active(s) = {} => LastHelp
(* A task that was cancelled ends as cancelled.                             *)
CancelIsRaised == \A p \in Tasks : s.t[p].at = "done" /\ s.cancelled[p] > 0 => s.t[p].result = "cancel"
(* Nobody waits forever, not even if a hook of another task never returns.  *)
EveryoneFinishes == \A p \in Tasks \ {Hang} : <>(s.t[p].at = "done")
(* A cancelled operation ends, no matter which hooks never return.          *)
CancelEnds       == \A p \in Tasks : (s.cancelled[p] > 0) ~> (s.t[p].at = "done")
SecondCancelEnds == \A p \in Tasks : (s.cancelled[p] > 1) ~> (s.t[p].at = "done")
=============================================================================
