------------------------- MODULE ExtensionLifecycle -------------------------
(* Loading, unloading and hot-reloading parts of a bot.                     *)
(*   discord/ext/commands/bot.py, discord/ext/commands/cog.py,              *)
(*   discord/app_commands/tree.py. See README.md for the plain description. *)
(*                                                                          *)
(* One event loop thread runs everything. `loop` says which task has it:    *)
(* 0 means every task is suspended at an await. A task keeps the loop from  *)
(* one real suspension to the next, so the labels in between do NOT let     *)
(* other tasks in. Properties are checked only when loop = 0.               *)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
  Tasks,       \* task ids, 1..n; each performs one operation
  Ops,         \* the operations a task may pick
  InitLoaded,  \* the possible sets of extensions loaded at the start
  InitForeign, \* slash commands the main program registered: subset of {"no","hyb","app2"}
  MaxFaults,   \* how many user hooks may raise, in total
  MaxCancels,  \* how many times Task.cancel() lands, in total
  Fixed,       \* names of the bugs treated as fixed
  Design,      \* "reject" or "wait": what an overlapping operation does when Overlap is fixed
  Hang         \* a task whose hooks may never return, or 0

F(bug) == bug \in Fixed

(* Operation sets for the configurations; a .cfg file cannot spell tuples.  *)
OpsOn(e)  == {<<"load", e>>, <<"unload", e>>, <<"reload", e>>}
ExtOps    == OpsOn("A") \cup OpsOn("B") \cup OpsOn("N")
CogOps    == {<<"add", c, FALSE>> : c \in {"g", "k", "n"}} \cup {<<"add", "k", TRUE>>}
             \cup {<<"remove", c>> : c \in {"g", "k", "n"}}
AllOps    == ExtOps \cup CogOps
OpsOnA    == OpsOn("A")
OpsOnAB   == OpsOn("A") \cup OpsOn("B")
OpsOnAN   == OpsOn("A") \cup OpsOn("N")
None   == <<>>
Probe  == 99
Exts   == {"A", "B", "N"}   \* N is a nested extension: its module is a submodule of A
Cogs   == {"g", "k", "n"}   \* g: GroupCog. k: text, hybrid and slash commands, check. n: listener, check
Keys   == {"grp", "hyb", "app1", "app2"}   \* slash command names in the tree; app1 is guild-only
CogsOf(e) == CASE e = "A" -> {"g", "k"} [] e = "B" -> {"k"} [] e = "N" -> {"n"}
IsExtOp(o) == o[1] \in {"load", "unload", "reload"}

(* A run is one execution of a setup function: <<extension, task, slot>>.   *)
(* A lib (module object) is named after the run that first executed it.     *)
(* A cog instance is <<run, cog name>>; <<run, "raw">> is a listener that   *)
(* setup registers itself. Direct add_cog calls use the extension "main".   *)
Owner(inst) == inst[1][1]
Foreign     == << <<"main", 98, 0>>, "foreign" >>
KeysOf(c)   == CASE c = "g" -> {"grp"} [] c = "k" -> {"hyb", "app1", "app2"} [] c = "n" -> {}
HasCheck(c) == c \in {"k", "n"}
First(S)    == IF "g" \in S THEN "g" ELSE IF "k" \in S THEN "k" ELSE "n"
Worst(a, b) == IF "cancel" \in {a, b} THEN "cancel" ELSE IF "err" \in {a, b} THEN "err" ELSE "ok"

(* --algorithm ExtensionLifecycle {
variables
  loaded \in InitLoaded, foreign \in InitForeign,
  loop = 0,
  \* ---- the registries
  ext    = [e \in Exts |-> IF e \in loaded THEN <<e, 0, 1>> ELSE None],   \* bot.extensions
  sysmod = ext,                                                         \* sys.modules[name]
  submod = ext,                                                         \* sys.modules[name + '.sub']
  cogs   = [c \in Cogs |-> IF \E e \in loaded : c \in CogsOf(e)
                           THEN << <<CHOOSE e \in loaded : c \in CogsOf(e), 0, 1>>, c >> ELSE None],
  cmd    = cogs["k"],                                                   \* bot.all_commands (cog k's command)
  tree   = [x \in Keys |-> IF x = foreign THEN Foreign
                           ELSE IF x = "grp" THEN cogs["g"] ELSE cogs["k"]],   \* bot.tree
  lis    = ({cogs[c] : c \in Cogs} \ {None}) \cup {<< <<e, 0, 1>>, "raw" >> : e \in loaded}, \* extra_events
  chk    = {cogs[c] : c \in {"k", "n"}} \ {None},                       \* bot._checks
  \* ---- state the fixes add
  active = [p \in Tasks \cup {Probe} |-> "-"],   \* extension each task is operating on
  adding = {},                                   \* cog instances inside add_cog
  \* ---- environment
  faults = MaxFaults, cancels = MaxCancels,
  exc    = [p \in Tasks \cup {Probe} |-> "ok"],  \* how the last await ended: ok, err, cancel
  op     = [p \in Tasks \cup {Probe} |-> <<"-", "-">>],
  result = [p \in Tasks \cup {Probe} |-> "-"],
  \* ---- history, read only by the properties
  want      = ext,         \* what the last successful operation promised for each extension
  gone      = {},          \* cogs taken away on purpose, by remove_cog or override=True
  started   = {cogs[c] : c \in Cogs} \ {None},   \* cog_load finished
  ended     = {},          \* cog_unload was called
  cancelled = {},          \* tasks that received a cancellation
  norestore = {},          \* tasks whose rollback setup failed or was cancelled
  otherCode = FALSE,       \* a setup ran with a submodule that isn't its own version
  foreignOverridden = FALSE;

define {
  Busy == {active[p] : p \in DOMAIN active}
  AddingNames == {i[2] : i \in adding}
  \* utils._is_submodule(e, m), and with NestedStrip fixed, not if m is an extension of its own
  Under(e, m) == \/ m = e
                 \/ /\ e = "A" /\ m = "N"
                    /\ ~(F("NestedStrip") /\ (ext["N"] # None \/ "N" \in Busy))
  DropTree(t, inst) == [x \in Keys |-> IF t[x] = inst THEN None ELSE t[x]]
  \* removing the slash half of text command `inst`: by name, or only if it is really its own
  DropHybrid(t, inst) == IF F("RemoveByName") /\ t["hyb"] # inst THEN t ELSE [t EXCEPT !["hyb"] = None]
}

macro run() { await loop = self; }
macro suspend() { loop := 0; }
\* A user hook ends: it returns, raises, or the task is cancelled while suspended in it.
macro resume(mayFail) {
  await loop = 0;
  loop := self;
  either { exc[self] := "ok" }
  or { await mayFail /\ faults > 0 /\ self # Probe; faults := faults - 1; exc[self] := "err" }
  or { await cancels > 0 /\ self # Probe; cancels := cancels - 1; exc[self] := "cancel";
       cancelled := cancelled \cup {self} }
}

(* BotBase.add_cog and Cog._inject *)
procedure AddCog(aRun, aCog, aOver)
  variables aInst = None, aBad = FALSE; {
 AC1: run();
      if (F("AddCogRace") /\ aCog \in AddingNames) {       \* fix: the name is reserved
        exc[self] := "err"; return
      } else if (cogs[aCog] # None /\ ~aOver) {              \* ClientException: already loaded
        exc[self] := "err"; return
      } else {
        aInst := <<aRun, aCog>>;
        exc[self] := "ok";
        adding := adding \cup {<<aRun, aCog>>};
        if (cogs[aCog] # None) {
          gone := gone \cup {cogs[aCog]};
          call RemoveCog(aCog)
        }
      };
 AC2: run();
      if (exc[self] # "ok") { adding := adding \ {aInst}; return }
      else if (aCog = "g" /\ tree["grp"] # None) {          \* CommandAlreadyRegistered
        exc[self] := "err"; adding := adding \ {aInst}; return
      } else {
        if (aCog = "g") { tree["grp"] := aInst };          \* the group is added before cog_load
        suspend()                                          \* await cog_load()
      };
 AC3: resume(TRUE);
      if (exc[self] = "ok") { started := started \cup {aInst} }
      else {
        if (F("GroupLeak")) { tree := DropTree(tree, aInst) };
        adding := adding \ {aInst};
        return
      };
 AC4: run();                                               \* bot.add_command for each command
      if (aCog = "k") {
        either {
          if (cmd # None) { aBad := TRUE }                 \* CommandRegistrationError
          else if (tree["hyb"] # None) {                   \* text half added, slash half refused
            aBad := TRUE;
            if (~F("InjectNoUndo")) { cmd := aInst }
          } else { cmd := aInst; tree["hyb"] := aInst }
        } or {                                             \* an alias is taken: the command is removed again
          await faults > 0 /\ cmd = None /\ self # Probe;
          faults := faults - 1; aBad := TRUE; tree := DropHybrid(tree, aInst)
        }
      };
 AC5: run();
      if (aBad) { ended := ended \cup {aInst}; suspend(); goto AC7 }   \* await cog_unload()
      else {
        lis := lis \cup {aInst};
        if (HasCheck(aCog)) { chk := chk \cup {aInst} };
        if (aCog = "k") {                                  \* bot.tree.add_command for app1, app2
          if (tree["app1"] # None /\ ~aOver) { aBad := TRUE }
          else if (tree["app2"] # None /\ ~aOver) { aBad := TRUE; tree["app1"] := aInst }
          else {
            if (tree["app2"] = Foreign) { foreignOverridden := TRUE };
            tree := [tree EXCEPT !["app1"] = aInst, !["app2"] = aInst]
          }
        }
      };
 AC6: run();
      if (~aBad) { cogs[aCog] := aInst; adding := adding \ {aInst}; exc[self] := "ok"; return }
      else if (~F("InjectNoUndo")) { adding := adding \ {aInst}; exc[self] := "err"; return }
      else {                                               \* fix: undo everything, then cog_unload
        tree := DropTree(tree, aInst); lis := lis \ {aInst}; chk := chk \ {aInst};
        if (cmd = aInst) { cmd := None };
        ended := ended \cup {aInst}; suspend()
      };
 AC7: resume(FALSE);
 AC8: run();                                               \* `finally: raise e` drops a cancellation
      if (~(exc[self] = "cancel" /\ F("SwallowedCancel"))) { exc[self] := "err" };
      adding := adding \ {aInst};
      return
}

(* BotBase.remove_cog and Cog._eject. Everything up to cog_unload is synchronous. *)
procedure RemoveCog(rCog) {
 RC1: run();
      if (cogs[rCog] = None) { exc[self] := "ok"; return }
      else {
        with (inst = cogs[rCog]) {
          cogs[rCog] := None;
          lis := lis \ {inst}; chk := chk \ {inst};
          if (rCog = "g") {                                \* as written: looks for the cog's name in the tree
            if (F("GroupNotRemoved")) { tree := DropTree(tree, inst) }
          } else if (rCog = "k") {
            tree := [x \in Keys |->
                      IF F("RemoveByName") /\ tree[x] # inst THEN tree[x]
                      ELSE IF x = "app1" \/ (x = "hyb" /\ cmd # None) \/ (x = "app2" /\ F("StickyGuild"))
                           THEN None ELSE tree[x]];
            cmd := None
          };
          ended := ended \cup {inst}
        };
        suspend()                                          \* await cog_unload(); its exceptions are ignored
      };
 RC2: resume(FALSE);
      return
}

(* BotBase._remove_module_references *)
procedure Sweep(sExt) variables sTodo = {}, sSnap = None, sPend = "ok"; {
 SW1: run();
      sSnap := cogs;                                       \* self.__cogs.copy()
      sTodo := {c \in Cogs : cogs[c] # None /\ Under(sExt, Owner(cogs[c]))};
 SW2: run();
      exc[self] := "ok";
      if (sTodo = {}) { goto SW4 }
      else {
        with (c = First(sTodo)) {
          sTodo := sTodo \ {c};
          if (F("StaleSnapshot") /\ cogs[c] # sSnap[c]) { goto SW2 }
          else { call RemoveCog(c) }
        }
      };
 SW3: run();
      if (exc[self] = "cancel" /\ ~F("CancelUnload")) { return }
      else { sPend := Worst(sPend, exc[self]); goto SW2 }; \* fix: remember it and go on
 SW4: run();                                               \* commands, listeners, then the tree
      if (cmd # None /\ Under(sExt, Owner(cmd))) { tree := DropHybrid(tree, cmd); cmd := None };
      lis := {i \in lis : ~Under(sExt, Owner(i))};
 SW5: run();
      tree := [x \in Keys |-> IF tree[x] # None /\ Under(sExt, Owner(tree[x])) THEN None ELSE tree[x]];
      exc[self] := sPend;
      return
}

(* BotBase._call_module_finalizers *)
procedure Finalize(fExt) {
 FI1: run(); suspend();                                    \* await teardown(bot); its exceptions are ignored
 FI2: resume(FALSE);
      ext[fExt] := None;
      sysmod := [e \in Exts |-> IF Under(fExt, e) THEN None ELSE sysmod[e]];
      submod := [e \in Exts |-> IF Under(fExt, e) THEN None ELSE submod[e]];
      return
}

(* The extension's own setup(bot): imports its submodule, registers a listener, adds cogs, awaits. *)
procedure Setup(uExt, uRun, uLib) {
 SE1: run();
      if (submod[uExt] = None) { submod[uExt] := <<uExt, self, "disk">>; otherCode := TRUE }
      else if (submod[uExt] # uLib) { otherCode := TRUE };
      lis := lis \cup {<<uRun, "raw">>};
      call AddCog(uRun, First(CogsOf(uExt)), uExt = "B");  \* B uses override=True
 SE2: run();
      if (exc[self] # "ok") { return }
      else if (uExt = "A") { call AddCog(uRun, "k", FALSE) };
 SE3: run();
      if (exc[self] # "ok") { return } else { suspend() };
 SE4: resume(TRUE);
      return
}

(* BotBase.load_extension and _load_from_module_spec *)
procedure Load(lExt, lRun) variables lErr = "ok"; {
 LO1: run();
      if (ext[lExt] # None) { exc[self] := "err"; return } \* ExtensionAlreadyLoaded
      else {
        either {
          sysmod[lExt] := lRun;
          if (submod[lExt] = None) { submod[lExt] := lRun };
          call Setup(lExt, lRun, lRun)
        } or {                                             \* executing the module raises, or it has no setup
          await faults > 0 /\ self # Probe;
          faults := faults - 1; exc[self] := "err";
          sysmod[lExt] := None;
          submod[lExt] := IF F("SubmodulesKept") THEN None
                          ELSE IF submod[lExt] = None THEN lRun ELSE submod[lExt];
          return
        }
      };
 LO2: run();
      if (exc[self] = "ok") { ext[lExt] := lRun; return }
      else if (exc[self] = "cancel" /\ ~F("CancelLoad")) { return }    \* `except Exception` doesn't match
      else if (sysmod[lExt] = None) { exc[self] := "err"; return }     \* del sys.modules[key]: KeyError
      else { lErr := exc[self]; sysmod[lExt] := None; call Sweep(lExt) };
 LO3: run();
      if (exc[self] = "cancel" /\ ~F("CancelLoad")) { return }
      else { lErr := Worst(lErr, exc[self]); call Finalize(lExt) };
 LO4: run();
      exc[self] := Worst(lErr, exc[self]);
      return
}

(* BotBase.unload_extension *)
procedure Unload(nExt) variables nErr = "ok"; {
 UN1: run();
      if (ext[nExt] = None) { exc[self] := "err"; return } \* ExtensionNotLoaded
      else { call Sweep(nExt) };
 UN2: run();
      if (exc[self] = "cancel" /\ ~F("CancelUnload")) { return }
      else { nErr := exc[self]; call Finalize(nExt) };
 UN3: run();
      exc[self] := Worst(nErr, exc[self]);
      return
}

(* BotBase.reload_extension *)
procedure Reload(eExt) variables eOld = None, eSub = None, eErr = "ok"; {
 RE1: run();
      if (ext[eExt] = None) { exc[self] := "err"; return } \* ExtensionNotLoaded
      else { eOld := ext[eExt]; eSub := submod[eExt]; call Sweep(eExt) };
 RE2: run();
      if (exc[self] = "cancel" /\ ~F("CancelUnload")) { goto RE5 }
      else { eErr := exc[self]; call Finalize(eExt) };
 RE3: run();
      exc[self] := Worst(eErr, exc[self]);
      if (exc[self] # "ok") { goto RE5 }
      else { call Load(eExt, <<eExt, self, 1>>) };
 RE4: run();
      if (exc[self] = "ok") { return };
 RE5: run();                                               \* the except clause: roll back
      if (exc[self] = "cancel" /\ ~F("CancelReload")) { return }
      else {
        eErr := exc[self];
        if (F("RollbackNewCode")) { sysmod[eExt] := eOld; submod[eExt] := eSub };
        call Setup(eExt, <<eExt, self, 2>>, eOld)          \* await lib.setup(self)
      };
 RE6: run();
      if (exc[self] = "ok") {
        ext[eExt] := eOld; sysmod[eExt] := eOld; submod[eExt] := eSub;
        exc[self] := eErr;
        return
      } else {
        norestore := norestore \cup {self};
        if (~F("RollbackRemnants")) { return }
        else { eErr := Worst(eErr, exc[self]); sysmod[eExt] := None; call Sweep(eExt) }
      };
 RE7: run();
      eErr := Worst(eErr, exc[self]); call Finalize(eExt);
 RE8: run();
      exc[self] := Worst(eErr, exc[self]);
      return
}

process (T \in Tasks) {
 T0: await loop = 0;
     with (o \in Ops) {
       op[self] := o;
       if (F("Overlap") /\ IsExtOp(o) /\ o[2] \in Busy) {
         if (Design = "reject") { result[self] := "rejected"; goto TE }
       } else {
         loop := self;
         if (IsExtOp(o)) { active[self] := o[2] };
         goto T1
       }
     };
 TW: await loop = 0 /\ op[self][2] \notin Busy;            \* only with Design = "wait"
     loop := self; active[self] := op[self][2];
 T1: run();
     if (op[self][1] = "load") { call Load(op[self][2], <<op[self][2], self, 1>>) }
     else if (op[self][1] = "unload") { call Unload(op[self][2]) }
     else if (op[self][1] = "reload") { call Reload(op[self][2]) }
     else if (op[self][1] = "add") { call AddCog(<<"main", self, 0>>, op[self][2], op[self][3]) }
     else {
       if (cogs[op[self][2]] # None) { gone := gone \cup {cogs[op[self][2]]} };
       call RemoveCog(op[self][2])
     };
 T2: run();
     result[self] := exc[self];
     if (op[self][1] \in {"load", "reload"} /\ exc[self] = "ok") {
       want[op[self][2]] := <<op[self][2], self, 1>>
     } else if (\/ op[self][1] = "unload" /\ exc[self] # "err"
                \/ op[self][1] = "reload" /\ self \in norestore) {
       want[op[self][2]] := None
     };
     active[self] := "-";
     loop := 0;
 TE: skip;
}

\* When everything is over, a careful user unloads all, removes all cogs, and loads A. That must work.
process (P \in {Probe}) {
 P0: await loop = 0 /\ \A t \in Tasks : pc[t] = "Done" ;
     loop := self;
     tree := [x \in Keys |-> IF tree[x] = Foreign THEN None ELSE tree[x]];
     foreignOverridden := TRUE;
 P1: while (\E e \in Exts : ext[e] # None) {
       run();
       with (e = CHOOSE e \in Exts : ext[e] # None) {
         active[self] := e; want[e] := None; call Unload(e)
       }
     };
 P2: while (\E c \in Cogs : cogs[c] # None) {
       run();
       with (c = CHOOSE c \in Cogs : cogs[c] # None) { gone := gone \cup {cogs[c]}; call RemoveCog(c) }
     };
 P3: run(); active[self] := "A"; call Load("A", <<"A", self, 1>>);
 P4: run();
     result[self] := exc[self];
     if (exc[self] = "ok") { want["A"] := <<"A", self, 1>> };
     active[self] := "-"; loop := 0;
}
} *)
\* BEGIN TRANSLATION
CONSTANT defaultInitValue
VARIABLES pc, loaded, foreign, loop, ext, sysmod, submod, cogs, cmd, tree, 
          lis, chk, active, adding, faults, cancels, exc, op, result, want, 
          gone, started, ended, cancelled, norestore, otherCode, 
          foreignOverridden, stack

(* define statement *)
Busy == {active[p] : p \in DOMAIN active}
AddingNames == {i[2] : i \in adding}

Under(e, m) == \/ m = e
               \/ /\ e = "A" /\ m = "N"
                  /\ ~(F("NestedStrip") /\ (ext["N"] # None \/ "N" \in Busy))
DropTree(t, inst) == [x \in Keys |-> IF t[x] = inst THEN None ELSE t[x]]

DropHybrid(t, inst) == IF F("RemoveByName") /\ t["hyb"] # inst THEN t ELSE [t EXCEPT !["hyb"] = None]

VARIABLES aRun, aCog, aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, sPend, 
          fExt, uExt, uRun, uLib, lExt, lRun, lErr, nExt, nErr, eExt, eOld, 
          eSub, eErr

vars == << pc, loaded, foreign, loop, ext, sysmod, submod, cogs, cmd, tree, 
           lis, chk, active, adding, faults, cancels, exc, op, result, want, 
           gone, started, ended, cancelled, norestore, otherCode, 
           foreignOverridden, stack, aRun, aCog, aOver, aInst, aBad, rCog, 
           sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
           lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

ProcSet == (Tasks) \cup ({Probe})

Init == (* Global variables *)
        /\ loaded \in InitLoaded
        /\ foreign \in InitForeign
        /\ loop = 0
        /\ ext = [e \in Exts |-> IF e \in loaded THEN <<e, 0, 1>> ELSE None]
        /\ sysmod = ext
        /\ submod = ext
        /\ cogs = [c \in Cogs |-> IF \E e \in loaded : c \in CogsOf(e)
                                  THEN << <<CHOOSE e \in loaded : c \in CogsOf(e), 0, 1>>, c >> ELSE None]
        /\ cmd = cogs["k"]
        /\ tree = [x \in Keys |-> IF x = foreign THEN Foreign
                                  ELSE IF x = "grp" THEN cogs["g"] ELSE cogs["k"]]
        /\ lis = (({cogs[c] : c \in Cogs} \ {None}) \cup {<< <<e, 0, 1>>, "raw" >> : e \in loaded})
        /\ chk = {cogs[c] : c \in {"k", "n"}} \ {None}
        /\ active = [p \in Tasks \cup {Probe} |-> "-"]
        /\ adding = {}
        /\ faults = MaxFaults
        /\ cancels = MaxCancels
        /\ exc = [p \in Tasks \cup {Probe} |-> "ok"]
        /\ op = [p \in Tasks \cup {Probe} |-> <<"-", "-">>]
        /\ result = [p \in Tasks \cup {Probe} |-> "-"]
        /\ want = ext
        /\ gone = {}
        /\ started = {cogs[c] : c \in Cogs} \ {None}
        /\ ended = {}
        /\ cancelled = {}
        /\ norestore = {}
        /\ otherCode = FALSE
        /\ foreignOverridden = FALSE
        (* Procedure AddCog *)
        /\ aRun = [ self \in ProcSet |-> defaultInitValue]
        /\ aCog = [ self \in ProcSet |-> defaultInitValue]
        /\ aOver = [ self \in ProcSet |-> defaultInitValue]
        /\ aInst = [ self \in ProcSet |-> None]
        /\ aBad = [ self \in ProcSet |-> FALSE]
        (* Procedure RemoveCog *)
        /\ rCog = [ self \in ProcSet |-> defaultInitValue]
        (* Procedure Sweep *)
        /\ sExt = [ self \in ProcSet |-> defaultInitValue]
        /\ sTodo = [ self \in ProcSet |-> {}]
        /\ sSnap = [ self \in ProcSet |-> None]
        /\ sPend = [ self \in ProcSet |-> "ok"]
        (* Procedure Finalize *)
        /\ fExt = [ self \in ProcSet |-> defaultInitValue]
        (* Procedure Setup *)
        /\ uExt = [ self \in ProcSet |-> defaultInitValue]
        /\ uRun = [ self \in ProcSet |-> defaultInitValue]
        /\ uLib = [ self \in ProcSet |-> defaultInitValue]
        (* Procedure Load *)
        /\ lExt = [ self \in ProcSet |-> defaultInitValue]
        /\ lRun = [ self \in ProcSet |-> defaultInitValue]
        /\ lErr = [ self \in ProcSet |-> "ok"]
        (* Procedure Unload *)
        /\ nExt = [ self \in ProcSet |-> defaultInitValue]
        /\ nErr = [ self \in ProcSet |-> "ok"]
        (* Procedure Reload *)
        /\ eExt = [ self \in ProcSet |-> defaultInitValue]
        /\ eOld = [ self \in ProcSet |-> None]
        /\ eSub = [ self \in ProcSet |-> None]
        /\ eErr = [ self \in ProcSet |-> "ok"]
        /\ stack = [self \in ProcSet |-> << >>]
        /\ pc = [self \in ProcSet |-> CASE self \in Tasks -> "T0"
                                        [] self \in {Probe} -> "P0"]

AC1(self) == /\ pc[self] = "AC1"
             /\ loop = self
             /\ IF F("AddCogRace") /\ aCog[self] \in AddingNames
                   THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                        /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                        /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                        /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                        /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << adding, gone, rCog >>
                   ELSE /\ IF cogs[aCog[self]] # None /\ ~aOver[self]
                              THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                                   /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                   /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                                   /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                                   /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                                   /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                                   /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                                   /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                   /\ UNCHANGED << adding, gone, rCog >>
                              ELSE /\ aInst' = [aInst EXCEPT ![self] = <<aRun[self], aCog[self]>>]
                                   /\ exc' = [exc EXCEPT ![self] = "ok"]
                                   /\ adding' = (adding \cup {<<aRun[self], aCog[self]>>})
                                   /\ IF cogs[aCog[self]] # None
                                         THEN /\ gone' = (gone \cup {cogs[aCog[self]]})
                                              /\ /\ rCog' = [rCog EXCEPT ![self] = aCog[self]]
                                                 /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "RemoveCog",
                                                                                          pc        |->  "AC2",
                                                                                          rCog      |->  rCog[self] ] >>
                                                                                      \o stack[self]]
                                              /\ pc' = [pc EXCEPT ![self] = "RC1"]
                                         ELSE /\ pc' = [pc EXCEPT ![self] = "AC2"]
                                              /\ UNCHANGED << gone, stack, 
                                                              rCog >>
                                   /\ UNCHANGED << aRun, aCog, aOver, aBad >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, faults, cancels, op, 
                             result, want, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, sExt, 
                             sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, lExt, 
                             lRun, lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

AC2(self) == /\ pc[self] = "AC2"
             /\ loop = self
             /\ IF exc[self] # "ok"
                   THEN /\ adding' = adding \ {aInst[self]}
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                        /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                        /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                        /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                        /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << loop, tree, exc >>
                   ELSE /\ IF aCog[self] = "g" /\ tree["grp"] # None
                              THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                                   /\ adding' = adding \ {aInst[self]}
                                   /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                   /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                                   /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                                   /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                                   /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                                   /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                                   /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                   /\ UNCHANGED << loop, tree >>
                              ELSE /\ IF aCog[self] = "g"
                                         THEN /\ tree' = [tree EXCEPT !["grp"] = aInst[self]]
                                         ELSE /\ TRUE
                                              /\ tree' = tree
                                   /\ loop' = 0
                                   /\ pc' = [pc EXCEPT ![self] = "AC3"]
                                   /\ UNCHANGED << adding, exc, stack, aRun, 
                                                   aCog, aOver, aInst, aBad >>
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             lis, chk, active, faults, cancels, op, result, 
                             want, gone, started, ended, cancelled, norestore, 
                             otherCode, foreignOverridden, rCog, sExt, sTodo, 
                             sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

AC3(self) == /\ pc[self] = "AC3"
             /\ loop = 0
             /\ loop' = self
             /\ \/ /\ exc' = [exc EXCEPT ![self] = "ok"]
                   /\ UNCHANGED <<faults, cancels, cancelled>>
                \/ /\ TRUE /\ faults > 0 /\ self # Probe
                   /\ faults' = faults - 1
                   /\ exc' = [exc EXCEPT ![self] = "err"]
                   /\ UNCHANGED <<cancels, cancelled>>
                \/ /\ cancels > 0 /\ self # Probe
                   /\ cancels' = cancels - 1
                   /\ exc' = [exc EXCEPT ![self] = "cancel"]
                   /\ cancelled' = (cancelled \cup {self})
                   /\ UNCHANGED faults
             /\ IF exc'[self] = "ok"
                   THEN /\ started' = (started \cup {aInst[self]})
                        /\ pc' = [pc EXCEPT ![self] = "AC4"]
                        /\ UNCHANGED << tree, adding, stack, aRun, aCog, aOver, 
                                        aInst, aBad >>
                   ELSE /\ IF F("GroupLeak")
                              THEN /\ tree' = DropTree(tree, aInst[self])
                              ELSE /\ TRUE
                                   /\ tree' = tree
                        /\ adding' = adding \ {aInst[self]}
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                        /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                        /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                        /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                        /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED started
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             lis, chk, active, op, result, want, gone, ended, 
                             norestore, otherCode, foreignOverridden, rCog, 
                             sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub, 
                             eErr >>

AC4(self) == /\ pc[self] = "AC4"
             /\ loop = self
             /\ IF aCog[self] = "k"
                   THEN /\ \/ /\ IF cmd # None
                                    THEN /\ aBad' = [aBad EXCEPT ![self] = TRUE]
                                         /\ UNCHANGED << cmd, tree >>
                                    ELSE /\ IF tree["hyb"] # None
                                               THEN /\ aBad' = [aBad EXCEPT ![self] = TRUE]
                                                    /\ IF ~F("InjectNoUndo")
                                                          THEN /\ cmd' = aInst[self]
                                                          ELSE /\ TRUE
                                                               /\ cmd' = cmd
                                                    /\ tree' = tree
                                               ELSE /\ cmd' = aInst[self]
                                                    /\ tree' = [tree EXCEPT !["hyb"] = aInst[self]]
                                                    /\ aBad' = aBad
                              /\ UNCHANGED faults
                           \/ /\ faults > 0 /\ cmd = None /\ self # Probe
                              /\ faults' = faults - 1
                              /\ aBad' = [aBad EXCEPT ![self] = TRUE]
                              /\ tree' = DropHybrid(tree, aInst[self])
                              /\ cmd' = cmd
                   ELSE /\ TRUE
                        /\ UNCHANGED << cmd, tree, faults, aBad >>
             /\ pc' = [pc EXCEPT ![self] = "AC5"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             lis, chk, active, adding, cancels, exc, op, 
                             result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, stack, 
                             aRun, aCog, aOver, aInst, rCog, sExt, sTodo, 
                             sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

AC5(self) == /\ pc[self] = "AC5"
             /\ loop = self
             /\ IF aBad[self]
                   THEN /\ ended' = (ended \cup {aInst[self]})
                        /\ loop' = 0
                        /\ pc' = [pc EXCEPT ![self] = "AC7"]
                        /\ UNCHANGED << tree, lis, chk, foreignOverridden, 
                                        aBad >>
                   ELSE /\ lis' = (lis \cup {aInst[self]})
                        /\ IF HasCheck(aCog[self])
                              THEN /\ chk' = (chk \cup {aInst[self]})
                              ELSE /\ TRUE
                                   /\ chk' = chk
                        /\ IF aCog[self] = "k"
                              THEN /\ IF tree["app1"] # None /\ ~aOver[self]
                                         THEN /\ aBad' = [aBad EXCEPT ![self] = TRUE]
                                              /\ UNCHANGED << tree, 
                                                              foreignOverridden >>
                                         ELSE /\ IF tree["app2"] # None /\ ~aOver[self]
                                                    THEN /\ aBad' = [aBad EXCEPT ![self] = TRUE]
                                                         /\ tree' = [tree EXCEPT !["app1"] = aInst[self]]
                                                         /\ UNCHANGED foreignOverridden
                                                    ELSE /\ IF tree["app2"] = Foreign
                                                               THEN /\ foreignOverridden' = TRUE
                                                               ELSE /\ TRUE
                                                                    /\ UNCHANGED foreignOverridden
                                                         /\ tree' = [tree EXCEPT !["app1"] = aInst[self], !["app2"] = aInst[self]]
                                                         /\ aBad' = aBad
                              ELSE /\ TRUE
                                   /\ UNCHANGED << tree, foreignOverridden, 
                                                   aBad >>
                        /\ pc' = [pc EXCEPT ![self] = "AC6"]
                        /\ UNCHANGED << loop, ended >>
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             active, adding, faults, cancels, exc, op, result, 
                             want, gone, started, cancelled, norestore, 
                             otherCode, stack, aRun, aCog, aOver, aInst, rCog, 
                             sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub, 
                             eErr >>

AC6(self) == /\ pc[self] = "AC6"
             /\ loop = self
             /\ IF ~aBad[self]
                   THEN /\ cogs' = [cogs EXCEPT ![aCog[self]] = aInst[self]]
                        /\ adding' = adding \ {aInst[self]}
                        /\ exc' = [exc EXCEPT ![self] = "ok"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                        /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                        /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                        /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                        /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << loop, cmd, tree, lis, chk, ended >>
                   ELSE /\ IF ~F("InjectNoUndo")
                              THEN /\ adding' = adding \ {aInst[self]}
                                   /\ exc' = [exc EXCEPT ![self] = "err"]
                                   /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                   /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
                                   /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
                                   /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
                                   /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
                                   /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
                                   /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                   /\ UNCHANGED << loop, cmd, tree, lis, chk, 
                                                   ended >>
                              ELSE /\ tree' = DropTree(tree, aInst[self])
                                   /\ lis' = lis \ {aInst[self]}
                                   /\ chk' = chk \ {aInst[self]}
                                   /\ IF cmd = aInst[self]
                                         THEN /\ cmd' = None
                                         ELSE /\ TRUE
                                              /\ cmd' = cmd
                                   /\ ended' = (ended \cup {aInst[self]})
                                   /\ loop' = 0
                                   /\ pc' = [pc EXCEPT ![self] = "AC7"]
                                   /\ UNCHANGED << adding, exc, stack, aRun, 
                                                   aCog, aOver, aInst, aBad >>
                        /\ cogs' = cogs
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, active, 
                             faults, cancels, op, result, want, gone, started, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, rCog, sExt, sTodo, sSnap, 
                             sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                             nExt, nErr, eExt, eOld, eSub, eErr >>

AC7(self) == /\ pc[self] = "AC7"
             /\ loop = 0
             /\ loop' = self
             /\ \/ /\ exc' = [exc EXCEPT ![self] = "ok"]
                   /\ UNCHANGED <<faults, cancels, cancelled>>
                \/ /\ FALSE /\ faults > 0 /\ self # Probe
                   /\ faults' = faults - 1
                   /\ exc' = [exc EXCEPT ![self] = "err"]
                   /\ UNCHANGED <<cancels, cancelled>>
                \/ /\ cancels > 0 /\ self # Probe
                   /\ cancels' = cancels - 1
                   /\ exc' = [exc EXCEPT ![self] = "cancel"]
                   /\ cancelled' = (cancelled \cup {self})
                   /\ UNCHANGED faults
             /\ pc' = [pc EXCEPT ![self] = "AC8"]
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             tree, lis, chk, active, adding, op, result, want, 
                             gone, started, ended, norestore, otherCode, 
                             foreignOverridden, stack, aRun, aCog, aOver, 
                             aInst, aBad, rCog, sExt, sTodo, sSnap, sPend, 
                             fExt, uExt, uRun, uLib, lExt, lRun, lErr, nExt, 
                             nErr, eExt, eOld, eSub, eErr >>

AC8(self) == /\ pc[self] = "AC8"
             /\ loop = self
             /\ IF ~(exc[self] = "cancel" /\ F("SwallowedCancel"))
                   THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                   ELSE /\ TRUE
                        /\ exc' = exc
             /\ adding' = adding \ {aInst[self]}
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ aInst' = [aInst EXCEPT ![self] = Head(stack[self]).aInst]
             /\ aBad' = [aBad EXCEPT ![self] = Head(stack[self]).aBad]
             /\ aRun' = [aRun EXCEPT ![self] = Head(stack[self]).aRun]
             /\ aCog' = [aCog EXCEPT ![self] = Head(stack[self]).aCog]
             /\ aOver' = [aOver EXCEPT ![self] = Head(stack[self]).aOver]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, faults, cancels, op, 
                             result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, rCog, 
                             sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub, 
                             eErr >>

AddCog(self) == AC1(self) \/ AC2(self) \/ AC3(self) \/ AC4(self)
                   \/ AC5(self) \/ AC6(self) \/ AC7(self) \/ AC8(self)

RC1(self) == /\ pc[self] = "RC1"
             /\ loop = self
             /\ IF cogs[rCog[self]] = None
                   THEN /\ exc' = [exc EXCEPT ![self] = "ok"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ rCog' = [rCog EXCEPT ![self] = Head(stack[self]).rCog]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << loop, cogs, cmd, tree, lis, chk, ended >>
                   ELSE /\ LET inst == cogs[rCog[self]] IN
                             /\ cogs' = [cogs EXCEPT ![rCog[self]] = None]
                             /\ lis' = lis \ {inst}
                             /\ chk' = chk \ {inst}
                             /\ IF rCog[self] = "g"
                                   THEN /\ IF F("GroupNotRemoved")
                                              THEN /\ tree' = DropTree(tree, inst)
                                              ELSE /\ TRUE
                                                   /\ tree' = tree
                                        /\ cmd' = cmd
                                   ELSE /\ IF rCog[self] = "k"
                                              THEN /\ tree' = [x \in Keys |->
                                                                IF F("RemoveByName") /\ tree[x] # inst THEN tree[x]
                                                                ELSE IF x = "app1" \/ (x = "hyb" /\ cmd # None) \/ (x = "app2" /\ F("StickyGuild"))
                                                                     THEN None ELSE tree[x]]
                                                   /\ cmd' = None
                                              ELSE /\ TRUE
                                                   /\ UNCHANGED << cmd, tree >>
                             /\ ended' = (ended \cup {inst})
                        /\ loop' = 0
                        /\ pc' = [pc EXCEPT ![self] = "RC2"]
                        /\ UNCHANGED << exc, stack, rCog >>
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, active, 
                             adding, faults, cancels, op, result, want, gone, 
                             started, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub, 
                             eErr >>

RC2(self) == /\ pc[self] = "RC2"
             /\ loop = 0
             /\ loop' = self
             /\ \/ /\ exc' = [exc EXCEPT ![self] = "ok"]
                   /\ UNCHANGED <<faults, cancels, cancelled>>
                \/ /\ FALSE /\ faults > 0 /\ self # Probe
                   /\ faults' = faults - 1
                   /\ exc' = [exc EXCEPT ![self] = "err"]
                   /\ UNCHANGED <<cancels, cancelled>>
                \/ /\ cancels > 0 /\ self # Probe
                   /\ cancels' = cancels - 1
                   /\ exc' = [exc EXCEPT ![self] = "cancel"]
                   /\ cancelled' = (cancelled \cup {self})
                   /\ UNCHANGED faults
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ rCog' = [rCog EXCEPT ![self] = Head(stack[self]).rCog]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             tree, lis, chk, active, adding, op, result, want, 
                             gone, started, ended, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub, 
                             eErr >>

RemoveCog(self) == RC1(self) \/ RC2(self)

SW1(self) == /\ pc[self] = "SW1"
             /\ loop = self
             /\ sSnap' = [sSnap EXCEPT ![self] = cogs]
             /\ sTodo' = [sTodo EXCEPT ![self] = {c \in Cogs : cogs[c] # None /\ Under(sExt[self], Owner(cogs[c]))}]
             /\ pc' = [pc EXCEPT ![self] = "SW2"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, stack, aRun, aCog, aOver, 
                             aInst, aBad, rCog, sExt, sPend, fExt, uExt, uRun, 
                             uLib, lExt, lRun, lErr, nExt, nErr, eExt, eOld, 
                             eSub, eErr >>

SW2(self) == /\ pc[self] = "SW2"
             /\ loop = self
             /\ exc' = [exc EXCEPT ![self] = "ok"]
             /\ IF sTodo[self] = {}
                   THEN /\ pc' = [pc EXCEPT ![self] = "SW4"]
                        /\ UNCHANGED << stack, rCog, sTodo >>
                   ELSE /\ LET c == First(sTodo[self]) IN
                             /\ sTodo' = [sTodo EXCEPT ![self] = sTodo[self] \ {c}]
                             /\ IF F("StaleSnapshot") /\ cogs[c] # sSnap[self][c]
                                   THEN /\ pc' = [pc EXCEPT ![self] = "SW2"]
                                        /\ UNCHANGED << stack, rCog >>
                                   ELSE /\ /\ rCog' = [rCog EXCEPT ![self] = c]
                                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "RemoveCog",
                                                                                    pc        |->  "SW3",
                                                                                    rCog      |->  rCog[self] ] >>
                                                                                \o stack[self]]
                                        /\ pc' = [pc EXCEPT ![self] = "RC1"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             sExt, sSnap, sPend, fExt, uExt, uRun, uLib, lExt, 
                             lRun, lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

SW3(self) == /\ pc[self] = "SW3"
             /\ loop = self
             /\ IF exc[self] = "cancel" /\ ~F("CancelUnload")
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ sTodo' = [sTodo EXCEPT ![self] = Head(stack[self]).sTodo]
                        /\ sSnap' = [sSnap EXCEPT ![self] = Head(stack[self]).sSnap]
                        /\ sPend' = [sPend EXCEPT ![self] = Head(stack[self]).sPend]
                        /\ sExt' = [sExt EXCEPT ![self] = Head(stack[self]).sExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                   ELSE /\ sPend' = [sPend EXCEPT ![self] = Worst(sPend[self], exc[self])]
                        /\ pc' = [pc EXCEPT ![self] = "SW2"]
                        /\ UNCHANGED << stack, sExt, sTodo, sSnap >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                             nExt, nErr, eExt, eOld, eSub, eErr >>

SW4(self) == /\ pc[self] = "SW4"
             /\ loop = self
             /\ IF cmd # None /\ Under(sExt[self], Owner(cmd))
                   THEN /\ tree' = DropHybrid(tree, cmd)
                        /\ cmd' = None
                   ELSE /\ TRUE
                        /\ UNCHANGED << cmd, tree >>
             /\ lis' = {i \in lis : ~Under(sExt[self], Owner(i))}
             /\ pc' = [pc EXCEPT ![self] = "SW5"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             chk, active, adding, faults, cancels, exc, op, 
                             result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, stack, 
                             aRun, aCog, aOver, aInst, aBad, rCog, sExt, sTodo, 
                             sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

SW5(self) == /\ pc[self] = "SW5"
             /\ loop = self
             /\ tree' = [x \in Keys |-> IF tree[x] # None /\ Under(sExt[self], Owner(tree[x])) THEN None ELSE tree[x]]
             /\ exc' = [exc EXCEPT ![self] = sPend[self]]
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ sTodo' = [sTodo EXCEPT ![self] = Head(stack[self]).sTodo]
             /\ sSnap' = [sSnap EXCEPT ![self] = Head(stack[self]).sSnap]
             /\ sPend' = [sPend EXCEPT ![self] = Head(stack[self]).sPend]
             /\ sExt' = [sExt EXCEPT ![self] = Head(stack[self]).sExt]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, lis, chk, active, adding, faults, cancels, 
                             op, result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, aRun, 
                             aCog, aOver, aInst, aBad, rCog, fExt, uExt, uRun, 
                             uLib, lExt, lRun, lErr, nExt, nErr, eExt, eOld, 
                             eSub, eErr >>

Sweep(self) == SW1(self) \/ SW2(self) \/ SW3(self) \/ SW4(self)
                  \/ SW5(self)

FI1(self) == /\ pc[self] = "FI1"
             /\ loop = self
             /\ loop' = 0
             /\ pc' = [pc EXCEPT ![self] = "FI2"]
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             tree, lis, chk, active, adding, faults, cancels, 
                             exc, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, stack, aRun, aCog, aOver, 
                             aInst, aBad, rCog, sExt, sTodo, sSnap, sPend, 
                             fExt, uExt, uRun, uLib, lExt, lRun, lErr, nExt, 
                             nErr, eExt, eOld, eSub, eErr >>

FI2(self) == /\ pc[self] = "FI2"
             /\ loop = 0
             /\ loop' = self
             /\ \/ /\ exc' = [exc EXCEPT ![self] = "ok"]
                   /\ UNCHANGED <<faults, cancels, cancelled>>
                \/ /\ FALSE /\ faults > 0 /\ self # Probe
                   /\ faults' = faults - 1
                   /\ exc' = [exc EXCEPT ![self] = "err"]
                   /\ UNCHANGED <<cancels, cancelled>>
                \/ /\ cancels > 0 /\ self # Probe
                   /\ cancels' = cancels - 1
                   /\ exc' = [exc EXCEPT ![self] = "cancel"]
                   /\ cancelled' = (cancelled \cup {self})
                   /\ UNCHANGED faults
             /\ ext' = [ext EXCEPT ![fExt[self]] = None]
             /\ sysmod' = [e \in Exts |-> IF Under(fExt[self], e) THEN None ELSE sysmod[e]]
             /\ submod' = [e \in Exts |-> IF Under(fExt[self], e) THEN None ELSE submod[e]]
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ fExt' = [fExt EXCEPT ![self] = Head(stack[self]).fExt]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, cogs, cmd, tree, lis, chk, 
                             active, adding, op, result, want, gone, started, 
                             ended, norestore, otherCode, foreignOverridden, 
                             aRun, aCog, aOver, aInst, aBad, rCog, sExt, sTodo, 
                             sSnap, sPend, uExt, uRun, uLib, lExt, lRun, lErr, 
                             nExt, nErr, eExt, eOld, eSub, eErr >>

Finalize(self) == FI1(self) \/ FI2(self)

SE1(self) == /\ pc[self] = "SE1"
             /\ loop = self
             /\ IF submod[uExt[self]] = None
                   THEN /\ submod' = [submod EXCEPT ![uExt[self]] = <<uExt[self], self, "disk">>]
                        /\ otherCode' = TRUE
                   ELSE /\ IF submod[uExt[self]] # uLib[self]
                              THEN /\ otherCode' = TRUE
                              ELSE /\ TRUE
                                   /\ UNCHANGED otherCode
                        /\ UNCHANGED submod
             /\ lis' = (lis \cup {<<uRun[self], "raw">>})
             /\ /\ aCog' = [aCog EXCEPT ![self] = First(CogsOf(uExt[self]))]
                /\ aOver' = [aOver EXCEPT ![self] = uExt[self] = "B"]
                /\ aRun' = [aRun EXCEPT ![self] = uRun[self]]
                /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "AddCog",
                                                         pc        |->  "SE2",
                                                         aInst     |->  aInst[self],
                                                         aBad      |->  aBad[self],
                                                         aRun      |->  aRun[self],
                                                         aCog      |->  aCog[self],
                                                         aOver     |->  aOver[self] ] >>
                                                     \o stack[self]]
             /\ aInst' = [aInst EXCEPT ![self] = None]
             /\ aBad' = [aBad EXCEPT ![self] = FALSE]
             /\ pc' = [pc EXCEPT ![self] = "AC1"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, cogs, cmd, 
                             tree, chk, active, adding, faults, cancels, exc, 
                             op, result, want, gone, started, ended, cancelled, 
                             norestore, foreignOverridden, rCog, sExt, sTodo, 
                             sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

SE2(self) == /\ pc[self] = "SE2"
             /\ loop = self
             /\ IF exc[self] # "ok"
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ uExt' = [uExt EXCEPT ![self] = Head(stack[self]).uExt]
                        /\ uRun' = [uRun EXCEPT ![self] = Head(stack[self]).uRun]
                        /\ uLib' = [uLib EXCEPT ![self] = Head(stack[self]).uLib]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << aRun, aCog, aOver, aInst, aBad >>
                   ELSE /\ IF uExt[self] = "A"
                              THEN /\ /\ aCog' = [aCog EXCEPT ![self] = "k"]
                                      /\ aOver' = [aOver EXCEPT ![self] = FALSE]
                                      /\ aRun' = [aRun EXCEPT ![self] = uRun[self]]
                                      /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "AddCog",
                                                                               pc        |->  "SE3",
                                                                               aInst     |->  aInst[self],
                                                                               aBad      |->  aBad[self],
                                                                               aRun      |->  aRun[self],
                                                                               aCog      |->  aCog[self],
                                                                               aOver     |->  aOver[self] ] >>
                                                                           \o stack[self]]
                                   /\ aInst' = [aInst EXCEPT ![self] = None]
                                   /\ aBad' = [aBad EXCEPT ![self] = FALSE]
                                   /\ pc' = [pc EXCEPT ![self] = "AC1"]
                              ELSE /\ pc' = [pc EXCEPT ![self] = "SE3"]
                                   /\ UNCHANGED << stack, aRun, aCog, aOver, 
                                                   aInst, aBad >>
                        /\ UNCHANGED << uExt, uRun, uLib >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, rCog, sExt, sTodo, sSnap, 
                             sPend, fExt, lExt, lRun, lErr, nExt, nErr, eExt, 
                             eOld, eSub, eErr >>

SE3(self) == /\ pc[self] = "SE3"
             /\ loop = self
             /\ IF exc[self] # "ok"
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ uExt' = [uExt EXCEPT ![self] = Head(stack[self]).uExt]
                        /\ uRun' = [uRun EXCEPT ![self] = Head(stack[self]).uRun]
                        /\ uLib' = [uLib EXCEPT ![self] = Head(stack[self]).uLib]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ loop' = loop
                   ELSE /\ loop' = 0
                        /\ pc' = [pc EXCEPT ![self] = "SE4"]
                        /\ UNCHANGED << stack, uExt, uRun, uLib >>
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             tree, lis, chk, active, adding, faults, cancels, 
                             exc, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

SE4(self) == /\ pc[self] = "SE4"
             /\ loop = 0
             /\ loop' = self
             /\ \/ /\ exc' = [exc EXCEPT ![self] = "ok"]
                   /\ UNCHANGED <<faults, cancels, cancelled>>
                \/ /\ TRUE /\ faults > 0 /\ self # Probe
                   /\ faults' = faults - 1
                   /\ exc' = [exc EXCEPT ![self] = "err"]
                   /\ UNCHANGED <<cancels, cancelled>>
                \/ /\ cancels > 0 /\ self # Probe
                   /\ cancels' = cancels - 1
                   /\ exc' = [exc EXCEPT ![self] = "cancel"]
                   /\ cancelled' = (cancelled \cup {self})
                   /\ UNCHANGED faults
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ uExt' = [uExt EXCEPT ![self] = Head(stack[self]).uExt]
             /\ uRun' = [uRun EXCEPT ![self] = Head(stack[self]).uRun]
             /\ uLib' = [uLib EXCEPT ![self] = Head(stack[self]).uLib]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                             tree, lis, chk, active, adding, op, result, want, 
                             gone, started, ended, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, lExt, lRun, 
                             lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

Setup(self) == SE1(self) \/ SE2(self) \/ SE3(self) \/ SE4(self)

LO1(self) == /\ pc[self] = "LO1"
             /\ loop = self
             /\ IF ext[lExt[self]] # None
                   THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                        /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                        /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << sysmod, submod, faults, uExt, uRun, 
                                        uLib >>
                   ELSE /\ \/ /\ sysmod' = [sysmod EXCEPT ![lExt[self]] = lRun[self]]
                              /\ IF submod[lExt[self]] = None
                                    THEN /\ submod' = [submod EXCEPT ![lExt[self]] = lRun[self]]
                                    ELSE /\ TRUE
                                         /\ UNCHANGED submod
                              /\ /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Setup",
                                                                          pc        |->  "LO2",
                                                                          uExt      |->  uExt[self],
                                                                          uRun      |->  uRun[self],
                                                                          uLib      |->  uLib[self] ] >>
                                                                      \o stack[self]]
                                 /\ uExt' = [uExt EXCEPT ![self] = lExt[self]]
                                 /\ uLib' = [uLib EXCEPT ![self] = lRun[self]]
                                 /\ uRun' = [uRun EXCEPT ![self] = lRun[self]]
                              /\ pc' = [pc EXCEPT ![self] = "SE1"]
                              /\ UNCHANGED <<faults, exc, lExt, lRun, lErr>>
                           \/ /\ faults > 0 /\ self # Probe
                              /\ faults' = faults - 1
                              /\ exc' = [exc EXCEPT ![self] = "err"]
                              /\ sysmod' = [sysmod EXCEPT ![lExt[self]] = None]
                              /\ submod' = [submod EXCEPT ![lExt[self]] = IF F("SubmodulesKept") THEN None
                                                                          ELSE IF submod[lExt[self]] = None THEN lRun[self] ELSE submod[lExt[self]]]
                              /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                              /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                              /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                              /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                              /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                              /\ UNCHANGED <<uExt, uRun, uLib>>
             /\ UNCHANGED << loaded, foreign, loop, ext, cogs, cmd, tree, lis, 
                             chk, active, adding, cancels, op, result, want, 
                             gone, started, ended, cancelled, norestore, 
                             otherCode, foreignOverridden, aRun, aCog, aOver, 
                             aInst, aBad, rCog, sExt, sTodo, sSnap, sPend, 
                             fExt, nExt, nErr, eExt, eOld, eSub, eErr >>

LO2(self) == /\ pc[self] = "LO2"
             /\ loop = self
             /\ IF exc[self] = "ok"
                   THEN /\ ext' = [ext EXCEPT ![lExt[self]] = lRun[self]]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                        /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                        /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << sysmod, exc, sExt, sTodo, sSnap, sPend >>
                   ELSE /\ IF exc[self] = "cancel" /\ ~F("CancelLoad")
                              THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                   /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                                   /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                                   /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                                   /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                   /\ UNCHANGED << sysmod, exc, sExt, sTodo, 
                                                   sSnap, sPend >>
                              ELSE /\ IF sysmod[lExt[self]] = None
                                         THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                                              /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                              /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                                              /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                                              /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                                              /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                              /\ UNCHANGED << sysmod, sExt, 
                                                              sTodo, sSnap, 
                                                              sPend >>
                                         ELSE /\ lErr' = [lErr EXCEPT ![self] = exc[self]]
                                              /\ sysmod' = [sysmod EXCEPT ![lExt[self]] = None]
                                              /\ /\ sExt' = [sExt EXCEPT ![self] = lExt[self]]
                                                 /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Sweep",
                                                                                          pc        |->  "LO3",
                                                                                          sTodo     |->  sTodo[self],
                                                                                          sSnap     |->  sSnap[self],
                                                                                          sPend     |->  sPend[self],
                                                                                          sExt      |->  sExt[self] ] >>
                                                                                      \o stack[self]]
                                              /\ sTodo' = [sTodo EXCEPT ![self] = {}]
                                              /\ sSnap' = [sSnap EXCEPT ![self] = None]
                                              /\ sPend' = [sPend EXCEPT ![self] = "ok"]
                                              /\ pc' = [pc EXCEPT ![self] = "SW1"]
                                              /\ UNCHANGED << exc, lExt, lRun >>
                        /\ ext' = ext
             /\ UNCHANGED << loaded, foreign, loop, submod, cogs, cmd, tree, 
                             lis, chk, active, adding, faults, cancels, op, 
                             result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, aRun, 
                             aCog, aOver, aInst, aBad, rCog, fExt, uExt, uRun, 
                             uLib, nExt, nErr, eExt, eOld, eSub, eErr >>

LO3(self) == /\ pc[self] = "LO3"
             /\ loop = self
             /\ IF exc[self] = "cancel" /\ ~F("CancelLoad")
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
                        /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
                        /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ fExt' = fExt
                   ELSE /\ lErr' = [lErr EXCEPT ![self] = Worst(lErr[self], exc[self])]
                        /\ /\ fExt' = [fExt EXCEPT ![self] = lExt[self]]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Finalize",
                                                                    pc        |->  "LO4",
                                                                    fExt      |->  fExt[self] ] >>
                                                                \o stack[self]]
                        /\ pc' = [pc EXCEPT ![self] = "FI1"]
                        /\ UNCHANGED << lExt, lRun >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, uExt, uRun, uLib, 
                             nExt, nErr, eExt, eOld, eSub, eErr >>

LO4(self) == /\ pc[self] = "LO4"
             /\ loop = self
             /\ exc' = [exc EXCEPT ![self] = Worst(lErr[self], exc[self])]
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ lErr' = [lErr EXCEPT ![self] = Head(stack[self]).lErr]
             /\ lExt' = [lExt EXCEPT ![self] = Head(stack[self]).lExt]
             /\ lRun' = [lRun EXCEPT ![self] = Head(stack[self]).lRun]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, 
                             uLib, nExt, nErr, eExt, eOld, eSub, eErr >>

Load(self) == LO1(self) \/ LO2(self) \/ LO3(self) \/ LO4(self)

UN1(self) == /\ pc[self] = "UN1"
             /\ loop = self
             /\ IF ext[nExt[self]] = None
                   THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ nErr' = [nErr EXCEPT ![self] = Head(stack[self]).nErr]
                        /\ nExt' = [nExt EXCEPT ![self] = Head(stack[self]).nExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << sExt, sTodo, sSnap, sPend >>
                   ELSE /\ /\ sExt' = [sExt EXCEPT ![self] = nExt[self]]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Sweep",
                                                                    pc        |->  "UN2",
                                                                    sTodo     |->  sTodo[self],
                                                                    sSnap     |->  sSnap[self],
                                                                    sPend     |->  sPend[self],
                                                                    sExt      |->  sExt[self] ] >>
                                                                \o stack[self]]
                        /\ sTodo' = [sTodo EXCEPT ![self] = {}]
                        /\ sSnap' = [sSnap EXCEPT ![self] = None]
                        /\ sPend' = [sPend EXCEPT ![self] = "ok"]
                        /\ pc' = [pc EXCEPT ![self] = "SW1"]
                        /\ UNCHANGED << exc, nExt, nErr >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                             eExt, eOld, eSub, eErr >>

UN2(self) == /\ pc[self] = "UN2"
             /\ loop = self
             /\ IF exc[self] = "cancel" /\ ~F("CancelUnload")
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ nErr' = [nErr EXCEPT ![self] = Head(stack[self]).nErr]
                        /\ nExt' = [nExt EXCEPT ![self] = Head(stack[self]).nExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ fExt' = fExt
                   ELSE /\ nErr' = [nErr EXCEPT ![self] = exc[self]]
                        /\ /\ fExt' = [fExt EXCEPT ![self] = nExt[self]]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Finalize",
                                                                    pc        |->  "UN3",
                                                                    fExt      |->  fExt[self] ] >>
                                                                \o stack[self]]
                        /\ pc' = [pc EXCEPT ![self] = "FI1"]
                        /\ nExt' = nExt
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, uExt, uRun, uLib, 
                             lExt, lRun, lErr, eExt, eOld, eSub, eErr >>

UN3(self) == /\ pc[self] = "UN3"
             /\ loop = self
             /\ exc' = [exc EXCEPT ![self] = Worst(nErr[self], exc[self])]
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ nErr' = [nErr EXCEPT ![self] = Head(stack[self]).nErr]
             /\ nExt' = [nExt EXCEPT ![self] = Head(stack[self]).nExt]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, 
                             uLib, lExt, lRun, lErr, eExt, eOld, eSub, eErr >>

Unload(self) == UN1(self) \/ UN2(self) \/ UN3(self)

RE1(self) == /\ pc[self] = "RE1"
             /\ loop = self
             /\ IF ext[eExt[self]] = None
                   THEN /\ exc' = [exc EXCEPT ![self] = "err"]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
                        /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
                        /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
                        /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << sExt, sTodo, sSnap, sPend >>
                   ELSE /\ eOld' = [eOld EXCEPT ![self] = ext[eExt[self]]]
                        /\ eSub' = [eSub EXCEPT ![self] = submod[eExt[self]]]
                        /\ /\ sExt' = [sExt EXCEPT ![self] = eExt[self]]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Sweep",
                                                                    pc        |->  "RE2",
                                                                    sTodo     |->  sTodo[self],
                                                                    sSnap     |->  sSnap[self],
                                                                    sPend     |->  sPend[self],
                                                                    sExt      |->  sExt[self] ] >>
                                                                \o stack[self]]
                        /\ sTodo' = [sTodo EXCEPT ![self] = {}]
                        /\ sSnap' = [sSnap EXCEPT ![self] = None]
                        /\ sPend' = [sPend EXCEPT ![self] = "ok"]
                        /\ pc' = [pc EXCEPT ![self] = "SW1"]
                        /\ UNCHANGED << exc, eExt, eErr >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                             nExt, nErr >>

RE2(self) == /\ pc[self] = "RE2"
             /\ loop = self
             /\ IF exc[self] = "cancel" /\ ~F("CancelUnload")
                   THEN /\ pc' = [pc EXCEPT ![self] = "RE5"]
                        /\ UNCHANGED << stack, fExt, eErr >>
                   ELSE /\ eErr' = [eErr EXCEPT ![self] = exc[self]]
                        /\ /\ fExt' = [fExt EXCEPT ![self] = eExt[self]]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Finalize",
                                                                    pc        |->  "RE3",
                                                                    fExt      |->  fExt[self] ] >>
                                                                \o stack[self]]
                        /\ pc' = [pc EXCEPT ![self] = "FI1"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub >>

RE3(self) == /\ pc[self] = "RE3"
             /\ loop = self
             /\ exc' = [exc EXCEPT ![self] = Worst(eErr[self], exc[self])]
             /\ IF exc'[self] # "ok"
                   THEN /\ pc' = [pc EXCEPT ![self] = "RE5"]
                        /\ UNCHANGED << stack, lExt, lRun, lErr >>
                   ELSE /\ /\ lExt' = [lExt EXCEPT ![self] = eExt[self]]
                           /\ lRun' = [lRun EXCEPT ![self] = <<eExt[self], self, 1>>]
                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Load",
                                                                    pc        |->  "RE4",
                                                                    lErr      |->  lErr[self],
                                                                    lExt      |->  lExt[self],
                                                                    lRun      |->  lRun[self] ] >>
                                                                \o stack[self]]
                        /\ lErr' = [lErr EXCEPT ![self] = "ok"]
                        /\ pc' = [pc EXCEPT ![self] = "LO1"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, 
                             uLib, nExt, nErr, eExt, eOld, eSub, eErr >>

RE4(self) == /\ pc[self] = "RE4"
             /\ loop = self
             /\ IF exc[self] = "ok"
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
                        /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
                        /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
                        /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                   ELSE /\ pc' = [pc EXCEPT ![self] = "RE5"]
                        /\ UNCHANGED << stack, eExt, eOld, eSub, eErr >>
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, 
                             uLib, lExt, lRun, lErr, nExt, nErr >>

RE5(self) == /\ pc[self] = "RE5"
             /\ loop = self
             /\ IF exc[self] = "cancel" /\ ~F("CancelReload")
                   THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
                        /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
                        /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
                        /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << sysmod, submod, uExt, uRun, uLib >>
                   ELSE /\ eErr' = [eErr EXCEPT ![self] = exc[self]]
                        /\ IF F("RollbackNewCode")
                              THEN /\ sysmod' = [sysmod EXCEPT ![eExt[self]] = eOld[self]]
                                   /\ submod' = [submod EXCEPT ![eExt[self]] = eSub[self]]
                              ELSE /\ TRUE
                                   /\ UNCHANGED << sysmod, submod >>
                        /\ /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Setup",
                                                                    pc        |->  "RE6",
                                                                    uExt      |->  uExt[self],
                                                                    uRun      |->  uRun[self],
                                                                    uLib      |->  uLib[self] ] >>
                                                                \o stack[self]]
                           /\ uExt' = [uExt EXCEPT ![self] = eExt[self]]
                           /\ uLib' = [uLib EXCEPT ![self] = eOld[self]]
                           /\ uRun' = [uRun EXCEPT ![self] = <<eExt[self], self, 2>>]
                        /\ pc' = [pc EXCEPT ![self] = "SE1"]
                        /\ UNCHANGED << eExt, eOld, eSub >>
             /\ UNCHANGED << loaded, foreign, loop, ext, cogs, cmd, tree, lis, 
                             chk, active, adding, faults, cancels, exc, op, 
                             result, want, gone, started, ended, cancelled, 
                             norestore, otherCode, foreignOverridden, aRun, 
                             aCog, aOver, aInst, aBad, rCog, sExt, sTodo, 
                             sSnap, sPend, fExt, lExt, lRun, lErr, nExt, nErr >>

RE6(self) == /\ pc[self] = "RE6"
             /\ loop = self
             /\ IF exc[self] = "ok"
                   THEN /\ ext' = [ext EXCEPT ![eExt[self]] = eOld[self]]
                        /\ sysmod' = [sysmod EXCEPT ![eExt[self]] = eOld[self]]
                        /\ submod' = [submod EXCEPT ![eExt[self]] = eSub[self]]
                        /\ exc' = [exc EXCEPT ![self] = eErr[self]]
                        /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                        /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
                        /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
                        /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
                        /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
                        /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                        /\ UNCHANGED << norestore, sExt, sTodo, sSnap, sPend >>
                   ELSE /\ norestore' = (norestore \cup {self})
                        /\ IF ~F("RollbackRemnants")
                              THEN /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
                                   /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
                                   /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
                                   /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
                                   /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
                                   /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
                                   /\ UNCHANGED << sysmod, sExt, sTodo, sSnap, 
                                                   sPend >>
                              ELSE /\ eErr' = [eErr EXCEPT ![self] = Worst(eErr[self], exc[self])]
                                   /\ sysmod' = [sysmod EXCEPT ![eExt[self]] = None]
                                   /\ /\ sExt' = [sExt EXCEPT ![self] = eExt[self]]
                                      /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Sweep",
                                                                               pc        |->  "RE7",
                                                                               sTodo     |->  sTodo[self],
                                                                               sSnap     |->  sSnap[self],
                                                                               sPend     |->  sPend[self],
                                                                               sExt      |->  sExt[self] ] >>
                                                                           \o stack[self]]
                                   /\ sTodo' = [sTodo EXCEPT ![self] = {}]
                                   /\ sSnap' = [sSnap EXCEPT ![self] = None]
                                   /\ sPend' = [sPend EXCEPT ![self] = "ok"]
                                   /\ pc' = [pc EXCEPT ![self] = "SW1"]
                                   /\ UNCHANGED << eExt, eOld, eSub >>
                        /\ UNCHANGED << ext, submod, exc >>
             /\ UNCHANGED << loaded, foreign, loop, cogs, cmd, tree, lis, chk, 
                             active, adding, faults, cancels, op, result, want, 
                             gone, started, ended, cancelled, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                             nExt, nErr >>

RE7(self) == /\ pc[self] = "RE7"
             /\ loop = self
             /\ eErr' = [eErr EXCEPT ![self] = Worst(eErr[self], exc[self])]
             /\ /\ fExt' = [fExt EXCEPT ![self] = eExt[self]]
                /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Finalize",
                                                         pc        |->  "RE8",
                                                         fExt      |->  fExt[self] ] >>
                                                     \o stack[self]]
             /\ pc' = [pc EXCEPT ![self] = "FI1"]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, exc, op, result, want, gone, started, 
                             ended, cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, uExt, uRun, uLib, 
                             lExt, lRun, lErr, nExt, nErr, eExt, eOld, eSub >>

RE8(self) == /\ pc[self] = "RE8"
             /\ loop = self
             /\ exc' = [exc EXCEPT ![self] = Worst(eErr[self], exc[self])]
             /\ pc' = [pc EXCEPT ![self] = Head(stack[self]).pc]
             /\ eOld' = [eOld EXCEPT ![self] = Head(stack[self]).eOld]
             /\ eSub' = [eSub EXCEPT ![self] = Head(stack[self]).eSub]
             /\ eErr' = [eErr EXCEPT ![self] = Head(stack[self]).eErr]
             /\ eExt' = [eExt EXCEPT ![self] = Head(stack[self]).eExt]
             /\ stack' = [stack EXCEPT ![self] = Tail(stack[self])]
             /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                             cmd, tree, lis, chk, active, adding, faults, 
                             cancels, op, result, want, gone, started, ended, 
                             cancelled, norestore, otherCode, 
                             foreignOverridden, aRun, aCog, aOver, aInst, aBad, 
                             rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, 
                             uLib, lExt, lRun, lErr, nExt, nErr >>

Reload(self) == RE1(self) \/ RE2(self) \/ RE3(self) \/ RE4(self)
                   \/ RE5(self) \/ RE6(self) \/ RE7(self) \/ RE8(self)

T0(self) == /\ pc[self] = "T0"
            /\ loop = 0
            /\ \E o \in Ops:
                 /\ op' = [op EXCEPT ![self] = o]
                 /\ IF F("Overlap") /\ IsExtOp(o) /\ o[2] \in Busy
                       THEN /\ IF Design = "reject"
                                  THEN /\ result' = [result EXCEPT ![self] = "rejected"]
                                       /\ pc' = [pc EXCEPT ![self] = "TE"]
                                  ELSE /\ pc' = [pc EXCEPT ![self] = "TW"]
                                       /\ UNCHANGED result
                            /\ UNCHANGED << loop, active >>
                       ELSE /\ loop' = self
                            /\ IF IsExtOp(o)
                                  THEN /\ active' = [active EXCEPT ![self] = o[2]]
                                  ELSE /\ TRUE
                                       /\ UNCHANGED active
                            /\ pc' = [pc EXCEPT ![self] = "T1"]
                            /\ UNCHANGED result
            /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                            tree, lis, chk, adding, faults, cancels, exc, want, 
                            gone, started, ended, cancelled, norestore, 
                            otherCode, foreignOverridden, stack, aRun, aCog, 
                            aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                            nExt, nErr, eExt, eOld, eSub, eErr >>

TW(self) == /\ pc[self] = "TW"
            /\ loop = 0 /\ op[self][2] \notin Busy
            /\ loop' = self
            /\ active' = [active EXCEPT ![self] = op[self][2]]
            /\ pc' = [pc EXCEPT ![self] = "T1"]
            /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                            tree, lis, chk, adding, faults, cancels, exc, op, 
                            result, want, gone, started, ended, cancelled, 
                            norestore, otherCode, foreignOverridden, stack, 
                            aRun, aCog, aOver, aInst, aBad, rCog, sExt, sTodo, 
                            sSnap, sPend, fExt, uExt, uRun, uLib, lExt, lRun, 
                            lErr, nExt, nErr, eExt, eOld, eSub, eErr >>

T1(self) == /\ pc[self] = "T1"
            /\ loop = self
            /\ IF op[self][1] = "load"
                  THEN /\ /\ lExt' = [lExt EXCEPT ![self] = op[self][2]]
                          /\ lRun' = [lRun EXCEPT ![self] = <<op[self][2], self, 1>>]
                          /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Load",
                                                                   pc        |->  "T2",
                                                                   lErr      |->  lErr[self],
                                                                   lExt      |->  lExt[self],
                                                                   lRun      |->  lRun[self] ] >>
                                                               \o stack[self]]
                       /\ lErr' = [lErr EXCEPT ![self] = "ok"]
                       /\ pc' = [pc EXCEPT ![self] = "LO1"]
                       /\ UNCHANGED << gone, aRun, aCog, aOver, aInst, aBad, 
                                       rCog, nExt, nErr, eExt, eOld, eSub, 
                                       eErr >>
                  ELSE /\ IF op[self][1] = "unload"
                             THEN /\ /\ nExt' = [nExt EXCEPT ![self] = op[self][2]]
                                     /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Unload",
                                                                              pc        |->  "T2",
                                                                              nErr      |->  nErr[self],
                                                                              nExt      |->  nExt[self] ] >>
                                                                          \o stack[self]]
                                  /\ nErr' = [nErr EXCEPT ![self] = "ok"]
                                  /\ pc' = [pc EXCEPT ![self] = "UN1"]
                                  /\ UNCHANGED << gone, aRun, aCog, aOver, 
                                                  aInst, aBad, rCog, eExt, 
                                                  eOld, eSub, eErr >>
                             ELSE /\ IF op[self][1] = "reload"
                                        THEN /\ /\ eExt' = [eExt EXCEPT ![self] = op[self][2]]
                                                /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Reload",
                                                                                         pc        |->  "T2",
                                                                                         eOld      |->  eOld[self],
                                                                                         eSub      |->  eSub[self],
                                                                                         eErr      |->  eErr[self],
                                                                                         eExt      |->  eExt[self] ] >>
                                                                                     \o stack[self]]
                                             /\ eOld' = [eOld EXCEPT ![self] = None]
                                             /\ eSub' = [eSub EXCEPT ![self] = None]
                                             /\ eErr' = [eErr EXCEPT ![self] = "ok"]
                                             /\ pc' = [pc EXCEPT ![self] = "RE1"]
                                             /\ UNCHANGED << gone, aRun, aCog, 
                                                             aOver, aInst, 
                                                             aBad, rCog >>
                                        ELSE /\ IF op[self][1] = "add"
                                                   THEN /\ /\ aCog' = [aCog EXCEPT ![self] = op[self][2]]
                                                           /\ aOver' = [aOver EXCEPT ![self] = op[self][3]]
                                                           /\ aRun' = [aRun EXCEPT ![self] = <<"main", self, 0>>]
                                                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "AddCog",
                                                                                                    pc        |->  "T2",
                                                                                                    aInst     |->  aInst[self],
                                                                                                    aBad      |->  aBad[self],
                                                                                                    aRun      |->  aRun[self],
                                                                                                    aCog      |->  aCog[self],
                                                                                                    aOver     |->  aOver[self] ] >>
                                                                                                \o stack[self]]
                                                        /\ aInst' = [aInst EXCEPT ![self] = None]
                                                        /\ aBad' = [aBad EXCEPT ![self] = FALSE]
                                                        /\ pc' = [pc EXCEPT ![self] = "AC1"]
                                                        /\ UNCHANGED << gone, 
                                                                        rCog >>
                                                   ELSE /\ IF cogs[op[self][2]] # None
                                                              THEN /\ gone' = (gone \cup {cogs[op[self][2]]})
                                                              ELSE /\ TRUE
                                                                   /\ gone' = gone
                                                        /\ /\ rCog' = [rCog EXCEPT ![self] = op[self][2]]
                                                           /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "RemoveCog",
                                                                                                    pc        |->  "T2",
                                                                                                    rCog      |->  rCog[self] ] >>
                                                                                                \o stack[self]]
                                                        /\ pc' = [pc EXCEPT ![self] = "RC1"]
                                                        /\ UNCHANGED << aRun, 
                                                                        aCog, 
                                                                        aOver, 
                                                                        aInst, 
                                                                        aBad >>
                                             /\ UNCHANGED << eExt, eOld, eSub, 
                                                             eErr >>
                                  /\ UNCHANGED << nExt, nErr >>
                       /\ UNCHANGED << lExt, lRun, lErr >>
            /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                            cmd, tree, lis, chk, active, adding, faults, 
                            cancels, exc, op, result, want, started, ended, 
                            cancelled, norestore, otherCode, foreignOverridden, 
                            sExt, sTodo, sSnap, sPend, fExt, uExt, uRun, uLib >>

T2(self) == /\ pc[self] = "T2"
            /\ loop = self
            /\ result' = [result EXCEPT ![self] = exc[self]]
            /\ IF op[self][1] \in {"load", "reload"} /\ exc[self] = "ok"
                  THEN /\ want' = [want EXCEPT ![op[self][2]] = <<op[self][2], self, 1>>]
                  ELSE /\ IF \/ op[self][1] = "unload" /\ exc[self] # "err"
                             \/ op[self][1] = "reload" /\ self \in norestore
                             THEN /\ want' = [want EXCEPT ![op[self][2]] = None]
                             ELSE /\ TRUE
                                  /\ want' = want
            /\ active' = [active EXCEPT ![self] = "-"]
            /\ loop' = 0
            /\ pc' = [pc EXCEPT ![self] = "TE"]
            /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                            tree, lis, chk, adding, faults, cancels, exc, op, 
                            gone, started, ended, cancelled, norestore, 
                            otherCode, foreignOverridden, stack, aRun, aCog, 
                            aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                            nExt, nErr, eExt, eOld, eSub, eErr >>

TE(self) == /\ pc[self] = "TE"
            /\ TRUE
            /\ pc' = [pc EXCEPT ![self] = "Done"]
            /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                            cmd, tree, lis, chk, active, adding, faults, 
                            cancels, exc, op, result, want, gone, started, 
                            ended, cancelled, norestore, otherCode, 
                            foreignOverridden, stack, aRun, aCog, aOver, aInst, 
                            aBad, rCog, sExt, sTodo, sSnap, sPend, fExt, uExt, 
                            uRun, uLib, lExt, lRun, lErr, nExt, nErr, eExt, 
                            eOld, eSub, eErr >>

T(self) == T0(self) \/ TW(self) \/ T1(self) \/ T2(self) \/ TE(self)

P0(self) == /\ pc[self] = "P0"
            /\ loop = 0 /\ \A t \in Tasks : pc[t] = "Done"
            /\ loop' = self
            /\ tree' = [x \in Keys |-> IF tree[x] = Foreign THEN None ELSE tree[x]]
            /\ foreignOverridden' = TRUE
            /\ pc' = [pc EXCEPT ![self] = "P1"]
            /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                            lis, chk, active, adding, faults, cancels, exc, op, 
                            result, want, gone, started, ended, cancelled, 
                            norestore, otherCode, stack, aRun, aCog, aOver, 
                            aInst, aBad, rCog, sExt, sTodo, sSnap, sPend, fExt, 
                            uExt, uRun, uLib, lExt, lRun, lErr, nExt, nErr, 
                            eExt, eOld, eSub, eErr >>

P1(self) == /\ pc[self] = "P1"
            /\ IF \E e \in Exts : ext[e] # None
                  THEN /\ loop = self
                       /\ LET e == CHOOSE e \in Exts : ext[e] # None IN
                            /\ active' = [active EXCEPT ![self] = e]
                            /\ want' = [want EXCEPT ![e] = None]
                            /\ /\ nExt' = [nExt EXCEPT ![self] = e]
                               /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Unload",
                                                                        pc        |->  "P1",
                                                                        nErr      |->  nErr[self],
                                                                        nExt      |->  nExt[self] ] >>
                                                                    \o stack[self]]
                            /\ nErr' = [nErr EXCEPT ![self] = "ok"]
                            /\ pc' = [pc EXCEPT ![self] = "UN1"]
                  ELSE /\ pc' = [pc EXCEPT ![self] = "P2"]
                       /\ UNCHANGED << active, want, stack, nExt, nErr >>
            /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                            cmd, tree, lis, chk, adding, faults, cancels, exc, 
                            op, result, gone, started, ended, cancelled, 
                            norestore, otherCode, foreignOverridden, aRun, 
                            aCog, aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                            eExt, eOld, eSub, eErr >>

P2(self) == /\ pc[self] = "P2"
            /\ IF \E c \in Cogs : cogs[c] # None
                  THEN /\ loop = self
                       /\ LET c == CHOOSE c \in Cogs : cogs[c] # None IN
                            /\ gone' = (gone \cup {cogs[c]})
                            /\ /\ rCog' = [rCog EXCEPT ![self] = c]
                               /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "RemoveCog",
                                                                        pc        |->  "P2",
                                                                        rCog      |->  rCog[self] ] >>
                                                                    \o stack[self]]
                            /\ pc' = [pc EXCEPT ![self] = "RC1"]
                  ELSE /\ pc' = [pc EXCEPT ![self] = "P3"]
                       /\ UNCHANGED << gone, stack, rCog >>
            /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                            cmd, tree, lis, chk, active, adding, faults, 
                            cancels, exc, op, result, want, started, ended, 
                            cancelled, norestore, otherCode, foreignOverridden, 
                            aRun, aCog, aOver, aInst, aBad, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                            nExt, nErr, eExt, eOld, eSub, eErr >>

P3(self) == /\ pc[self] = "P3"
            /\ loop = self
            /\ active' = [active EXCEPT ![self] = "A"]
            /\ /\ lExt' = [lExt EXCEPT ![self] = "A"]
               /\ lRun' = [lRun EXCEPT ![self] = <<"A", self, 1>>]
               /\ stack' = [stack EXCEPT ![self] = << [ procedure |->  "Load",
                                                        pc        |->  "P4",
                                                        lErr      |->  lErr[self],
                                                        lExt      |->  lExt[self],
                                                        lRun      |->  lRun[self] ] >>
                                                    \o stack[self]]
            /\ lErr' = [lErr EXCEPT ![self] = "ok"]
            /\ pc' = [pc EXCEPT ![self] = "LO1"]
            /\ UNCHANGED << loaded, foreign, loop, ext, sysmod, submod, cogs, 
                            cmd, tree, lis, chk, adding, faults, cancels, exc, 
                            op, result, want, gone, started, ended, cancelled, 
                            norestore, otherCode, foreignOverridden, aRun, 
                            aCog, aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, nExt, nErr, eExt, 
                            eOld, eSub, eErr >>

P4(self) == /\ pc[self] = "P4"
            /\ loop = self
            /\ result' = [result EXCEPT ![self] = exc[self]]
            /\ IF exc[self] = "ok"
                  THEN /\ want' = [want EXCEPT !["A"] = <<"A", self, 1>>]
                  ELSE /\ TRUE
                       /\ want' = want
            /\ active' = [active EXCEPT ![self] = "-"]
            /\ loop' = 0
            /\ pc' = [pc EXCEPT ![self] = "Done"]
            /\ UNCHANGED << loaded, foreign, ext, sysmod, submod, cogs, cmd, 
                            tree, lis, chk, adding, faults, cancels, exc, op, 
                            gone, started, ended, cancelled, norestore, 
                            otherCode, foreignOverridden, stack, aRun, aCog, 
                            aOver, aInst, aBad, rCog, sExt, sTodo, sSnap, 
                            sPend, fExt, uExt, uRun, uLib, lExt, lRun, lErr, 
                            nExt, nErr, eExt, eOld, eSub, eErr >>

P(self) == P0(self) \/ P1(self) \/ P2(self) \/ P3(self) \/ P4(self)

(* Allow infinite stuttering to prevent deadlock on termination. *)
Terminating == /\ \A self \in ProcSet: pc[self] = "Done"
               /\ UNCHANGED vars

Next == (\E self \in ProcSet:  \/ AddCog(self) \/ RemoveCog(self)
                               \/ Sweep(self) \/ Finalize(self)
                               \/ Setup(self) \/ Load(self) \/ Unload(self)
                               \/ Reload(self))
           \/ (\E self \in Tasks: T(self))
           \/ (\E self \in {Probe}: P(self))
           \/ Terminating

Spec == Init /\ [][Next]_vars

Termination == <>(\A self \in ProcSet: pc[self] = "Done")

\* END TRANSLATION

-----------------------------------------------------------------------------
\* Everything registered right now, except the main program's own slash command
Pieces == (lis \cup chk \cup {cmd} \cup {cogs[c] : c \in Cogs} \cup {tree[x] : x \in Keys}) \ {None, Foreign}
Complete(i) == LET c == i[2] IN
  /\ cogs[c] = i /\ i \in lis /\ (HasCheck(c) => i \in chk)
  /\ c = "k" => cmd = i
  /\ \A x \in KeysOf(c) : tree[x] = i
Idle(e) == e \notin Busy
Quiet   == loop = 0

(* An extension nobody is working on is fully there or fully gone.          *)
AllOrNothing == Quiet => \A e \in Exts : Idle(e) =>
  IF ext[e] = None
  THEN /\ \A i \in Pieces : Owner(i) # e
       /\ sysmod[e] = None /\ submod[e] = None
  ELSE /\ sysmod[e] = ext[e] /\ submod[e] = ext[e]
       /\ \E r \in {i[1] : i \in {j \in lis : Owner(j) = e /\ j[2] = "raw"}} :
            /\ \A c \in CogsOf(e) : Complete(<<r, c>>) \/ <<r, c>> \in gone
            /\ \A i \in Pieces : Owner(i) = e => i[1] = r

(* A cog nobody is adding is registered completely or not at all.           *)
CogAllOrNothing == Quiet => \A i \in Pieces : i[2] = "raw" \/ i \in adding \/ Complete(i)

(* An idle extension is what the last successful operation left: a failed   *)
(* load or reload changes nothing, and nobody undoes a success.             *)
LastSuccessWins == Quiet => \A e \in Exts : Idle(e) => ext[e] = want[e]

(* A cog whose cog_load finished and which isn't registered got cog_unload. *)
HooksPaired == Quiet => \A i \in started : i \in adding \/ cogs[i[2]] = i \/ i \in ended

(* The main program's slash command survives, unless overridden on purpose. *)
OthersUntouched == foreign # "no" /\ ~foreignOverridden => tree[foreign] = Foreign

(* setup always runs with the submodule that belongs to its own version.    *)
RunsOwnCode == ~otherCode

(* A cancelled task ends as cancelled.                                      *)
CancelHonoured == \A t \in Tasks : t \in cancelled /\ result[t] # "-" => result[t] = "cancel"

(* Liveness *)
EveryoneFinishes == \A t \in Tasks \ {Hang} : <>(pc[t] = "Done")
Recoverable      == <>(result[Probe] = "ok")

Step(p) == \/ AddCog(p) \/ RemoveCog(p) \/ Sweep(p) \/ Finalize(p) \/ Setup(p) \/ Load(p) \/ Unload(p) \/ Reload(p)
           \/ (p \in Tasks /\ T(p)) \/ (p = Probe /\ P(p))
(* A task that has the loop runs on to its next await. A suspended one is   *)
(* resumed in the end, except the hooks of the task named by Hang.          *)
Fairness == \A p \in Tasks \cup {Probe} :
  /\ WF_vars(loop = p /\ Step(p))
  /\ p # Hang => WF_vars(Step(p))
FairSpec == Spec /\ Fairness
=============================================================================
