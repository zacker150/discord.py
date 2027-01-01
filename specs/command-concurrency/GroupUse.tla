------------------------------ MODULE GroupUse ------------------------------
(* One use of a subcommand of a text command: somebody writes "!root sub leaf".
   root and sub are groups (discord.ext.commands.Group), and leaf is a command.
     bot.py   BotBase.get_context, invoke, _remove_module_references,
              reload_extension
     core.py  Group.invoke, Command.invoke, Command.prepare,
              hooked_wrapped_callback

   Everything runs on one event-loop thread, so Python code between two awaits
   is one step here. The use waits in checks, for a slot of max_concurrency, in
   converters, hooks and callbacks. While it waits, the bot unloads or reloads
   the extension with these commands, adds or removes a subcommand, or cancels
   the task of the use.

   Fixed: names of the bugs that are treated as fixed. See README.md.
   Break: deliberate mistakes that are NOT in the code. They show that a
          property can fail, or why the code is not written in that way. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Fixed, Break, Kinds, MaxChanges, MaxCancels, MaxFaults

Fix(b) == b \in Fixed
Groups == {1, 2}            \* root and sub, by their place in the message. leaf is 3
Commands == Groups \cup {3}

VARIABLES kinds, bot, use, changes, cancels, faults
vars == <<kinds, bot, use, changes, cancels, faults>>
(* kinds  for each group, when its callback runs: "first", before its
          subcommand, or "alone", only if there is no subcommand
          (invoke_without_command)
   bot    the extension and its groups
     loaded   the bot finds the root
     new      the bot has another version of it than the one that the use got
     has      what is in the groups of the version of the use, under the word of
              the message: "own", the subcommand of that version, "other", another
              command with the same name, or "-". "other" has no subcommands
     reload   the subcommands that a reload puts back if it fails, while it runs
   use
     pc       "none"    it did not begin
              "once"    bot.invoke: the checks that run once per use
              "prepare" Command.prepare: checks, a slot, converters, before hooks
              "body"    the callback
              "after"   the after hooks. The slot is free
              "done"
     at       the command that it is at, by its place in the message
     other    that is the "other" one
     known    fixed (QueuedUse): what was in the groups when the bot found the
              root, or in sub when it began if root did not have it then
     next     what Group.invoke has found
     cancel   the callback was cancelled
     failed   the callback raised
     ran      the callbacks that began, in order: 1 root, 2 sub, 3 leaf, and 4
              and 5 for the others in root and in sub
     out      how bot.invoke ends: "returned", "cancelled" (raises CancelledError)
              or "-"
     event    what bot.invoke reports: "completion", "error" or "-"
   Only the properties read these:
     began    what was in the groups when the bot found the root
     lost     a group did not find the subcommand that it had then
     hit      the task was cancelled *)

Empty == [g \in Groups |-> "-"]
NoUse == [pc |-> "none", at |-> 1, other |-> FALSE, known |-> Empty, next |-> "-", cancel |-> FALSE,
          failed |-> FALSE, ran |-> <<>>, out |-> "-", event |-> "-", began |-> Empty, lost |-> FALSE,
          hit |-> FALSE]

Init ==
  /\ kinds \in [Groups -> Kinds]
  /\ \E has \in [Groups -> {"-", "own"}] :
       bot = [loaded |-> TRUE, new |-> FALSE, has |-> has, reload |-> Empty]
  /\ use = NoUse
  /\ changes = 0 /\ cancels = 0 /\ faults = 0

(* What can be reached from the root. If root does not have sub, then nobody who
   looks at the root sees what sub has. *)
Below(has)  == [g \in Groups |-> IF g = 1 \/ has[1] = "own" THEN has[g] ELSE "-"]
Hidden(has) == [g \in Groups |-> IF Below(has)[g] = "-" THEN has[g] ELSE "-"]

Waits == use.pc \in {"once", "prepare", "body", "after"}

-----------------------------------------------------------------------------
(* The use *)

End(u, out, event) == [u EXCEPT !.pc = "done", !.out = out, !.event = event]
Prepare(u, c) == [u EXCEPT !.pc = "prepare", !.at = c]

Message ==      \* get_context finds the root, and bot.invoke begins
  /\ use.pc = "none" /\ bot.loaded /\ ~bot.new
  /\ use' = [use EXCEPT !.pc = "once", !.began = Below(bot.has),
                        !.known = IF "KnowsLater" \in Break THEN Empty ELSE Below(bot.has)]
  /\ UNCHANGED <<kinds, bot, changes, cancels, faults>>

(* Group.invoke looks for the next word of the message. "alone" does that
   before it prepares, and prepares itself only if it finds nothing. *)
Finds(u, c) ==
  LET known == IF Fix("QueuedUse") THEN u.known[c] ELSE "-"
      now   == IF "OnlyKnown" \in Break THEN "-" ELSE bot.has[c]
  IN IF "GroupFirst" \in Break THEN (IF now # "-" THEN now ELSE known)
     ELSE IF known # "-" THEN known ELSE now
Looks(u, c) == [u EXCEPT !.next = Finds(u, c),
                         !.lost = @ \/ (u.began[c] # "-" /\ Finds(u, c) # u.began[c])]

RECURSIVE Enter(_, _)
Enter(v, c) ==  \* invoke() of the command c, up to its first await
  LET w == [v EXCEPT !.other = v.next = "other", !.next = "-"]
  IN IF c = 3 \/ w.other THEN Prepare(w, c)
     ELSE LET new == "KnowsLater" \in Break \/ (c = 2 /\ w.known[1] # "own")
              u == IF new THEN [w EXCEPT !.known[c] = bot.has[c]] ELSE w
              l == Looks(u, c)
          IN IF kinds[c] = "first" THEN Prepare(u, c)
             ELSE IF l.next # "-" THEN Enter(l, c + 1) ELSE Prepare(l, c)

(* Break "WaitsForReload": a use waits until the bot has its commands again. *)
Held == "WaitsForReload" \in Break /\ ~bot.loaded

OnceDone ==
  /\ use.pc = "once" /\ ~Held /\ use' = Enter(use, 1)
  /\ UNCHANGED <<kinds, bot, changes, cancels, faults>>

Prepared ==     \* the callback begins
  /\ use.pc = "prepare" /\ ~Held
  /\ LET u == IF use.at \in Groups /\ ~use.other /\ kinds[use.at] = "first" THEN Looks(use, use.at) ELSE use
     IN use' = [u EXCEPT !.pc = "body", !.ran = Append(@, IF u.other THEN u.at + 2 ELSE u.at)]
  /\ UNCHANGED <<kinds, bot, changes, cancels, faults>>

BodyReturns ==
  /\ use.pc = "body" /\ use' = [use EXCEPT !.pc = "after"]
  /\ UNCHANGED <<kinds, bot, changes, cancels, faults>>

AfterDone ==
  /\ use.pc = "after" /\ ~Held
  /\ use' = IF use.cancel /\ Fix("HidesCancel") THEN End(use, "cancelled", "-")
            ELSE IF use.cancel /\ "StopsQuietly" \in Break THEN End(use, "returned", "-")
            ELSE IF use.failed THEN End(use, "returned", "error")
            ELSE IF use.next # "-" THEN Enter(use, use.at + 1)
            ELSE End(use, "returned", "completion")
  /\ UNCHANGED <<kinds, bot, changes, cancels, faults>>

(* A check, a converter, a hook or the callback raises. The after hooks run also
   if it was the callback. An after hook that raises after a cancellation: the
   error is logged, and the cancellation goes on. *)
Fails ==
  /\ Waits /\ faults < MaxFaults /\ faults' = faults + 1
  /\ use' = IF use.pc = "after" /\ use.cancel /\ Fix("HidesCancel") THEN End(use, "cancelled", "-")
            ELSE IF use.pc = "body" THEN [use EXCEPT !.pc = "after", !.failed = TRUE]
            ELSE End(use, "returned", "error")
  /\ UNCHANGED <<kinds, bot, changes, cancels>>

CancelEvent == IF "ReportsCancel" \in Break THEN "error" ELSE "-"

(* CancelledError is thrown where the use waits. As written, the wrapper of the
   callback catches it, calls the after hooks, and returns. *)
Cancelled ==
  /\ Waits /\ cancels < MaxCancels /\ cancels' = cancels + 1
  /\ use' = IF use.pc = "body" THEN [use EXCEPT !.pc = "after", !.cancel = TRUE, !.hit = TRUE]
            ELSE End([use EXCEPT !.hit = TRUE], "cancelled", CancelEvent)
  /\ UNCHANGED <<kinds, bot, changes, faults>>

-----------------------------------------------------------------------------
(* The bot *)

Change == use.pc # "done" /\ changes < MaxChanges /\ changes' = changes + 1

Unload ==       \* takes the subcommands out of the groups, too
  /\ Change /\ bot.loaded /\ bot.reload = Empty
  /\ bot' = IF bot.new THEN [bot EXCEPT !.loaded = FALSE]
            ELSE [bot EXCEPT !.loaded = FALSE, !.has = Hidden(@)]
  /\ UNCHANGED <<kinds, use, cancels, faults>>

ReloadBegins == \* unloads it, and runs the new setup, which can wait
  /\ Change /\ bot.loaded /\ ~bot.new /\ Below(bot.has) # Empty
  /\ bot' = [bot EXCEPT !.loaded = FALSE, !.has = Hidden(@), !.reload = Below(bot.has)]
  /\ UNCHANGED <<kinds, use, cancels, faults>>

ReloadEnds ==   \* the bot has the new version
  /\ bot.reload # Empty
  /\ bot' = [bot EXCEPT !.loaded = TRUE, !.new = TRUE, !.reload = Empty]
  /\ UNCHANGED <<kinds, use, changes, cancels, faults>>

ReloadFails ==  \* the old version comes back, with the same groups
  /\ bot.reload # Empty
  /\ bot' = [bot EXCEPT !.loaded = TRUE, !.reload = Empty,
                        !.has = [g \in Groups |-> IF bot.reload[g] # "-" THEN bot.reload[g] ELSE @[g]]]
  /\ UNCHANGED <<kinds, use, changes, cancels, faults>>

AddSubcommand == \* group.add_command, for example in a check or a hook
  /\ Change /\ bot.reload = Empty
  /\ \E g \in Groups, sub \in {"own", "other"} : bot.has[g] = "-" /\ bot' = [bot EXCEPT !.has[g] = sub]
  /\ UNCHANGED <<kinds, use, cancels, faults>>

RemoveSubcommand == \* group.remove_command
  /\ Change /\ \E g \in Groups : bot.has[g] # "-" /\ bot' = [bot EXCEPT !.has[g] = "-"]
  /\ UNCHANGED <<kinds, use, cancels, faults>>

-----------------------------------------------------------------------------
UseGoesOn == OnceDone \/ Prepared \/ BodyReturns \/ AfterDone
Next ==
  \/ Message \/ UseGoesOn \/ Fails \/ Cancelled
  \/ Unload \/ ReloadBegins \/ ReloadEnds \/ ReloadFails \/ AddSubcommand \/ RemoveSubcommand
Spec == Init /\ [][Next]_vars /\ WF_vars(UseGoesOn)

-----------------------------------------------------------------------------
TypeOK ==
  /\ use.pc \in {"none", "once", "prepare", "body", "after", "done"} /\ use.at \in Commands
  /\ use.out \in {"-", "returned", "cancelled"} /\ use.event \in {"-", "completion", "error"}
  /\ {bot.has, bot.reload, use.known} \subseteq [Groups -> {"-", "own", "other"}] /\ use.next \in {"-", "own", "other"}

(* A use goes on with the version of the commands that it began with. *)
KeepsItsVersion == ~use.lost

(* Code of the bot can add the subcommand that the use needs, as late as the
   group looks for it. *)
FindsAddedOnes ==
  [][\A g \in Groups : (bot.has[g] # "-" /\ use.at = g /\ ~use.other /\ use'.at = g /\ use.pc = "prepare"
                         /\ use'.pc = "body" /\ kinds[g] = "first") => use'.next # "-"]_vars

(* Once the task was cancelled, no other callback begins. *)
NothingAfterCancel == [][use.hit => use'.ran = use.ran]_vars

(* Whoever cancelled the task, and whoever awaits bot.invoke, learns that. *)
CallerHears == use.pc = "done" /\ use.hit => use.out = "cancelled"

(* on_command_completion "is called only if the command succeeded". *)
CompletionIsTrue == use.event = "completion" => ~use.hit

(* A cancellation is no error of the command. *)
CancelIsNoError == use.out = "cancelled" => use.event = "-"

UseEnds == (use.pc = "once") ~> (use.pc = "done")
=============================================================================
