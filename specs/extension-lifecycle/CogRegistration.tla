--------------------------- MODULE CogRegistration ---------------------------
(* Adding one cog to a bot and removing it again.                           *)
(*   discord/ext/commands/bot.py: add_cog, remove_cog, add_command,         *)
(*   remove_command. discord/ext/commands/cog.py: Cog._inject, Cog._eject.  *)
(*   discord/app_commands/tree.py: add_command, remove_command.             *)
(*                                                                          *)
(* One event loop thread runs all tasks. A task gives it up only when a     *)
(* user hook (cog_load or cog_unload) suspends. So one action here is what  *)
(* Python runs from the end of one hook to the start of the next.           *)
(*                                                                          *)
(* Meanwhile somebody can use a command: bot.py can_run, hybrid.py          *)
(* _invoke_with_namespace. The checks and the callback of the command       *)
(* suspend too.                                                             *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
  Tasks,        \* each task does one operation
  ForeignKeys,  \* which slash command the main program may own at the start
  MaxFaults,    \* how many hooks may raise, and aliases may clash, in total
  MaxCancels,   \* how many times Task.cancel() lands, in total
  Fixed,        \* names of the bugs treated as fixed
  Design,       \* with AddCogRace fixed, a second add_cog for a busy name: "reject" or "wait"
  SlashHalf,    \* with RemoveByName fixed, which slash command belongs to the hybrid command of cog k:
                \*   "any":     each one that was made for this hybrid command
                \*   "present": only the one that it has now. None after TurnOff
  Hang,         \* a task whose hooks may never return, or 0
  Using,        \* the commands that somebody may use, once. "main": one of the main program. "grp": a hybrid one
                \* in the slash group of cog g. {}: nobody uses one
  RemovedCheck  \* with LiveChecks fixed, a check that is removed while an earlier one runs: "runs" or "skipped"

F(bug) == bug \in Fixed
None   == <<>>

(* The cogs. g: a GroupCog with the slash group "grp". k: a hybrid command  *)
(* (text command and slash command "hyb"), the guild slash command "guild", *)
(* the global slash command "global", a listener and a bot-wide check.      *)
(* n: a listener and a check. "name-g" is a slash command that happens to   *)
(* have the name of the cog g. Nothing in the cogs registers it.            *)
Cogs    == {"g", "k", "n"}
Keys    == {"grp", "hyb", "guild", "global", "name-g"}
KeysOf(c) == CASE c = "g" -> {"grp"} [] c = "k" -> {"hyb", "guild", "global"} [] c = "n" -> {}
HasCheck(c) == c \in {"k", "n"}
Range(q) == {q[j] : j \in 1..Len(q)}
Ops     == [kind : {"add"}, cog : Cogs, over : {FALSE}] \cup [kind : {"add"}, cog : {"k"}, over : {TRUE}]
           \cup [kind : {"remove"}, cog : Cogs, over : {FALSE}]
Foreign == <<0, "foreign">>

VARIABLES
  cogs,      \* bot.cogs: name -> cog instance <<task that added it, name>>
  cmd,       \* bot.all_commands: whose text command of cog k is registered
  tree,      \* bot.tree: slash command name -> owner
  lis, chk,  \* bot.extra_events, bot._checks: the cogs that have a listener, a check. The checks have an order
  at,        \* where each task is suspended
  turnedOff, \* cogs whose hybrid command lost its slash command after that was registered
  op, result, faults, cancels,
  use,       \* the use of a command, see below
  \* history, only read by the properties
  foreign,   \* the slash command that the main program owns, or "no". override=True can take it away
  live,      \* cogs whose add_cog succeeded and that nobody removed since
  started,   \* cogs whose cog_load finished
  ended,     \* cogs whose cog_unload was called
  cancelled  \* tasks that received a cancellation

regs == <<cogs, cmd, tree, lis, chk>>
hist == <<live, started, ended>>
vars == <<regs, turnedOff, at, op, result, faults, cancels, use, foreign, hist, cancelled>>

Inst(p) == <<p, op[p].cog>>
Suspended == {"load", "undo", "unload", "replace"}
Adding  == {p \in Tasks : at[p] \in {"load", "undo", "replace"}}
BusyNames == {op[p].cog : p \in Adding}

Init ==
  /\ foreign \in ForeignKeys
  /\ cogs = [c \in Cogs |-> None] /\ cmd = None /\ lis = {} /\ chk = <<>>
  /\ tree = [x \in Keys |-> IF x = foreign THEN Foreign ELSE None]
  /\ at = [p \in Tasks |-> "start"] /\ result = [p \in Tasks |-> "-"]
  /\ op \in [Tasks -> Ops]
  /\ faults = MaxFaults /\ cancels = MaxCancels
  /\ use = [at |-> "none", of |-> None, early |-> FALSE, before |-> FALSE, after |-> FALSE, begun |-> <<>>, i |-> 0, ran |-> {}, missed |-> {}]
  /\ turnedOff = {} /\ live = {} /\ started = {} /\ ended = {} /\ cancelled = {}

Finish(p, out) == at' = [at EXCEPT ![p] = "done"] /\ result' = [result EXCEPT ![p] = out]
Suspend(p, where) == at' = [at EXCEPT ![p] = where] /\ UNCHANGED result

(* Slash commands left when a cog i of kind c lets go of the names ks:      *)
(* by name, or with RemoveByName fixed only those that are its own.         *)
Own(t, i, x) == t[x] = i /\ (x = "hyb" /\ i \in turnedOff => SlashHalf = "any")
Without(t, i, ks) == [x \in Keys |-> IF x \in ks /\ (F("RemoveByName") => Own(t, i, x)) THEN None ELSE t[x]]

(* The synchronous half of remove_cog: pop the cog, then Cog._eject.        *)
Eject(c) ==
  LET i == cogs[c] IN
  /\ cogs' = [cogs EXCEPT ![c] = None]
  /\ lis' = lis \ {i} /\ chk' = SelectSeq(chk, LAMBDA x : x # i)
  /\ cmd' = IF c = "k" THEN None ELSE cmd
  /\ tree' = CASE c = "k" -> Without(tree, i, (IF cmd # None THEN {"hyb"} ELSE {}) \cup {"guild"}
                                               \cup (IF F("StickyGuild") THEN {"global"} ELSE {}))
               [] c = "g" -> Without(tree, i, IF F("GroupNotRemoved") THEN {"grp"} ELSE {"name-g"})
               [] c = "n" -> tree
  /\ ended' = ended \cup {i} /\ live' = live \ {i}

(* The part of add_cog before cog_load. As written, a GroupCog's group goes *)
(* into the tree here. With EarlyGroup fixed, nothing does.                 *)
(* t is the tree at this point.                                             *)
BeginLoad(p, t) ==
  IF F("EarlyGroup") THEN Suspend(p, "load") /\ tree' = t
  ELSE IF op[p].cog = "g" /\ t["grp"] # None
  THEN Finish(p, "err") /\ tree' = t                       \* CommandAlreadyRegistered
  ELSE Suspend(p, "load") /\ tree' = IF op[p].cog = "g" THEN [t EXCEPT !["grp"] = Inst(p)] ELSE t

Keep == UNCHANGED <<op, faults, cancels, foreign, cancelled>>

-----------------------------------------------------------------------------
(* bot.add_cog up to the first hook                                         *)
AddCog(p) ==
  /\ at[p] = "start" /\ op[p].kind = "add"
  /\ LET c == op[p].cog IN
     IF F("AddCogRace") /\ c \in BusyNames
     THEN Design = "reject" /\ Finish(p, "err") /\ UNCHANGED <<regs, hist>>
     ELSE IF cogs[c] = None
     THEN BeginLoad(p, tree) /\ UNCHANGED <<cogs, cmd, lis, chk, hist>>
     ELSE IF ~op[p].over
     THEN Finish(p, "err") /\ UNCHANGED <<regs, hist>>     \* ClientException: already loaded
     ELSE Eject(c) /\ Suspend(p, "replace") /\ UNCHANGED started
  /\ Keep

(* override=True: the old cog's cog_unload ended                            *)
Replaced(p) ==
  /\ at[p] = "replace"
  /\ BeginLoad(p, tree) /\ UNCHANGED <<cogs, cmd, lis, chk, hist>> /\ Keep

(* cog_load returned: the rest of Cog._inject. aliasClash: the text command *)
(* has an alias that is taken, so add_command removes the command again,    *)
(* which calls BotBase.remove_command and touches the slash command too.    *)
CogLoaded(p, aliasClash) ==
  /\ at[p] = "load"
  /\ aliasClash => op[p].cog = "k" /\ cmd = None /\ faults > 0
  /\ faults' = IF aliasClash THEN faults - 1 ELSE faults
  /\ LET c == op[p].cog
         i == Inst(p)
         over == op[p].over
         textFails  == c = "k" /\ (aliasClash \/ cmd # None \/ tree["hyb"] # None)
         slashFails == \/ c = "k" /\ ~over /\ (tree["guild"] # None \/ tree["global"] # None)
                       \/ c = "g" /\ F("EarlyGroup") /\ tree["grp"] # None
         undo == Suspend(p, "undo") /\ ended' = ended \cup {i}
     IN
     /\ started' = started \cup {i}
     /\ IF textFails THEN                                  \* bot.add_command raised
          /\ cmd' = IF ~aliasClash /\ cmd = None /\ ~F("InjectNoUndo") THEN i ELSE cmd
          /\ tree' = LET t == IF aliasClash THEN Without(tree, i, {"hyb"}) ELSE tree IN t
          /\ undo /\ UNCHANGED <<cogs, lis, chk, live, foreign>>
        ELSE IF slashFails THEN                            \* bot.tree.add_command raised
          IF F("InjectNoUndo") THEN undo /\ UNCHANGED <<regs, live, foreign>>
          ELSE /\ lis' = lis \cup {i} /\ cmd' = (IF c = "k" THEN i ELSE cmd)
               /\ chk' = (IF c = "k" THEN Append(chk, i) ELSE chk)
               /\ tree' = IF c = "g" THEN tree ELSE [tree EXCEPT !["hyb"] = i, !["guild"] = IF @ = None THEN i ELSE @]
               /\ Finish(p, "err") /\ UNCHANGED <<cogs, live, ended, foreign>>
        ELSE
          /\ cogs' = [cogs EXCEPT ![c] = i]
          /\ cmd' = IF c = "k" THEN i ELSE cmd
          /\ tree' = [x \in Keys |-> IF x \in KeysOf(c) THEN i ELSE tree[x]]
          /\ lis' = lis \cup {i} /\ chk' = IF HasCheck(c) THEN Append(chk, i) ELSE chk
          /\ live' = live \cup {i}
          /\ foreign' = IF foreign \in KeysOf(c) THEN "no" ELSE foreign   \* only possible with override=True
          /\ Finish(p, "ok") /\ UNCHANGED ended
  /\ UNCHANGED <<op, cancels, cancelled>>

(* cog_load raised or was cancelled                                         *)
LoadAborted(p, out) ==
  /\ at[p] = "load"
  /\ tree' = IF F("GroupLeak") THEN [x \in Keys |-> IF tree[x] = Inst(p) THEN None ELSE tree[x]] ELSE tree
  /\ Finish(p, out) /\ UNCHANGED <<cogs, cmd, lis, chk, hist, op, foreign>>
CogLoadRaised(p) ==
  /\ faults > 0 /\ faults' = faults - 1 /\ LoadAborted(p, "err") /\ UNCHANGED <<cancels, cancelled>>
Cancel(p) == cancels > 0 /\ cancels' = cancels - 1 /\ cancelled' = cancelled \cup {p} /\ UNCHANGED faults
CogLoadCancelled(p) == Cancel(p) /\ LoadAborted(p, "cancel")

(* cog_unload ended after a failed _inject. Its own exceptions are ignored. *)
UndoDone(p) == at[p] = "undo" /\ Finish(p, "err") /\ UNCHANGED <<regs, hist>> /\ Keep
UndoCancelled(p) ==                                        \* as written: `finally: raise e`
  /\ at[p] = "undo" /\ Cancel(p)
  /\ Finish(p, IF F("SwallowedCancel") THEN "cancel" ELSE "err") /\ UNCHANGED <<regs, hist, op, foreign>>

(* bot.remove_cog                                                           *)
RemoveCog(p) ==
  /\ at[p] = "start" /\ op[p].kind = "remove"
  /\ IF cogs[op[p].cog] = None THEN Finish(p, "ok") /\ UNCHANGED <<regs, hist>>
     ELSE Eject(op[p].cog) /\ Suspend(p, "unload") /\ UNCHANGED started
  /\ Keep
Unloaded(p) == at[p] = "unload" /\ Finish(p, "ok") /\ UNCHANGED <<regs, hist>> /\ Keep
UnloadCancelled(p) ==
  /\ at[p] \in {"unload", "replace"} /\ Cancel(p) /\ Finish(p, "cancel") /\ UNCHANGED <<regs, hist, op, foreign>>

(* The main program calls update(with_app_command=False) on the hybrid      *)
(* command of cog k. The command then has no slash command, but the tree    *)
(* keeps the registered one. with_app_command=True makes a new one, which   *)
(* the tree doesn't have, so that changes nothing here. Nor does any other  *)
(* Command.update: it changes the registered slash command in place.        *)
TurnOff ==
  /\ cogs["k"] \notin {None} \cup turnedOff /\ turnedOff' = turnedOff \cup {cogs["k"]}
  /\ UNCHANGED <<regs, at, op, result, faults, cancels, foreign, hist, cancelled>>

(* A use of a command: bot.can_run awaits the checks one by one, then the   *)
(* callback runs. A use changes nothing that others read, so one is enough. *)
(*   of      the cog of the command                                         *)
(*   early   the use began before cog_load of that cog had finished         *)
(*   before, after   cog_before_invoke and cog_after_invoke ran             *)
(*   begun   bot._checks when the first check began                         *)
(*   i       the position of the check that runs                            *)
(*   ran     the checks that ran                                            *)
(*   missed  when the callback started: the checks that the bot had all the *)
(*           time, but that did not run                                     *)
(* Cog._inject sets command.cog after cog_load, and the hooks look there.   *)
HasHooks(u) == u.of \in started
NextCheck(u) ==
  LET list == IF F("LiveChecks") THEN u.begun ELSE chk
      left == {j \in 1..Len(list) : j > u.i /\ (RemovedCheck = "skipped" => list[j] \in Range(chk))}
      j == CHOOSE x \in left : \A y \in left : x <= y
  IN IF left = {} THEN [u EXCEPT !.at = "callback", !.before = HasHooks(u),
                                    !.missed = (Range(u.begun) \cap Range(chk)) \ u.ran]
     ELSE [u EXCEPT !.i = j, !.ran = @ \cup {list[j]}]
UseBegins ==
  /\ use.at = "none"
  /\ \E c \in Using :
       /\ c = "grp" => tree["grp"] \notin {None, Foreign}
       /\ LET i == IF c = "grp" THEN tree["grp"] ELSE None IN
          use' = NextCheck([use EXCEPT !.at = "checks", !.begun = chk, !.of = i, !.early = i # None /\ i \notin started])
UseGoesOn ==
  \/ use.at = "checks" /\ use' = NextCheck(use)
  \/ use.at = "callback" /\ use' = [use EXCEPT !.at = "done", !.after = HasHooks(use)]

Start(p)  == (AddCog(p) \/ RemoveCog(p)) /\ UNCHANGED turnedOff
Resume(p) == /\ UNCHANGED turnedOff
             /\ \/ Replaced(p) \/ CogLoaded(p, FALSE) \/ CogLoaded(p, TRUE) \/ CogLoadRaised(p)
                \/ CogLoadCancelled(p) \/ UndoDone(p) \/ UndoCancelled(p) \/ Unloaded(p) \/ UnloadCancelled(p)
NotUse == <<regs, turnedOff, at, op, result, faults, cancels, foreign, hist, cancelled>>
Next == \/ (TurnOff \/ \E p \in Tasks : Start(p) \/ Resume(p)) /\ UNCHANGED use
        \/ (UseBegins \/ UseGoesOn) /\ UNCHANGED NotUse

(* A started task runs. Every hook ends, except those of the task Hang. So  *)
(* do the checks and callbacks of commands.                                 *)
Spec == /\ Init /\ [][Next]_vars
        /\ \A p \in Tasks : /\ WF_vars(Start(p) /\ UNCHANGED use)
                            /\ p # Hang => WF_vars(Resume(p) /\ UNCHANGED use)
        /\ WF_vars(UseGoesOn /\ UNCHANGED NotUse)

-----------------------------------------------------------------------------
Complete(i) == LET c == i[2] IN
  /\ cogs[c] = i /\ i \in lis /\ (HasCheck(c) => i \in Range(chk)) /\ (c = "k" => cmd = i)
  /\ \A x \in KeysOf(c) : tree[x] = i
Pieces == (lis \cup Range(chk) \cup {cmd} \cup {cogs[c] : c \in Cogs} \cup {tree[x] : x \in Keys}) \ {None, Foreign}

(* A cog that nobody is adding is registered completely or not at all.      *)
AllOrNothing == \A i \in Pieces : (i[1] \in Adding) \/ Complete(i)
(* If add_cog succeeded, then the cog stays until somebody removes it.      *)
SuccessLasts == \A i \in live : cogs[i[2]] = i
(* A cog whose cog_load finished gets cog_unload once it isn't registered.  *)
HooksPaired == \A i \in started : cogs[i[2]] = i \/ i \in ended
(* The main program keeps its slash command, until override=True takes it.  *)
OthersUntouched == foreign # "no" => tree[foreign] = Foreign
(* A task that was cancelled ends as cancelled.                             *)
CancelIsRaised == \A p \in cancelled : result[p] = "cancel"
(* No use gets past a check that the bot had all the time.                  *)
RegisteredChecksRun == use.missed = {}
(* Nor past one that was removed meanwhile. A reload removes the check of a *)
(* cog and adds that of the new version, which this use doesn't run.        *)
RemovedChecksRun == use.at \in {"callback", "done"} => Range(use.begun) \subseteq use.ran
(* Nobody uses a command of a cog whose cog_load has not finished.          *)
OnlyLoadedCogs == ~use.early
(* A use that runs cog_after_invoke has run cog_before_invoke, and the      *)
(* other way round.                                                         *)
UseHooksPaired == use.at = "done" => use.before = use.after
(* Every use of a command ends.                                             *)
UsesEnd == (use.at = "checks") ~> (use.at = "done")
(* Nobody waits forever, not even if a hook of another task never returns.  *)
EveryoneFinishes == \A p \in Tasks \ {Hang} : <>(at[p] = "done")
=============================================================================
