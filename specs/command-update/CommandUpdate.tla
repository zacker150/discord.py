---------------------------- MODULE CommandUpdate ----------------------------
(***************************************************************************)
(* Command.update of discord.ext.commands takes kwargs. It changes a live  *)
(* command by running __init__ on it again, with the arguments that it was *)
(* created with and the new ones on top. Whatever __init__ knows nothing   *)
(* about has to be put back by hand. The README has the places in the      *)
(* library, the bugs and what is left out.                                 *)
(*                                                                         *)
(* There is one command, "c", and maybe another one that has a name which  *)
(* "c" would like to have. A step of the model is a call that somebody     *)
(* makes. All of them are synchronous, so nothing can come in between.     *)
(* Only a use of the command takes several steps, because it waits for its *)
(* checks and its callback. Any call can happen while it waits.            *)
(***************************************************************************)
CONSTANTS
  Kinds,      \* which of "command", "group", "hybrid" (text and slash in one), "hybridgroup"
  Places,     \* what "c" is added to: "bot", "group", or "groupcog", a cog that is one slash group in the command tree.
              \* "cogsub" is a hybrid group in such a cog. It has "c" from the start, and the bot gets both with the cog
  Changes,    \* the kwargs that an update can have, see Values
  Settings,   \* which of "checks", "hooks", "limits", "enabled" is looked at, or "none". Update treats each on its own,
              \* so one at a time is enough
  Subs,       \* the subcommands that can be added
  Others,     \* the names that another command can have, or "none" for no other command
  Refusals,   \* where a wrong argument can make update() fail: "early", "late"
  Runs,       \* how the command is used: "text", "slash"
  Fixed,      \* the bugs that are fixed
  Accepted,   \* the bugs that the properties overlook
  Wrong       \* mistakes in a fix

VARIABLES
  kind, place, setting, other,   \* chosen at the start
  made,     \* what the command was created with. With the fix for Forgets, updates are added to it
  c,        \* the command object
  text,     \* what each name leads to as a text command: "free", "c" or "other"
  first,    \* the name that "c" was added by, or None while it is not added. The other names are aliases
  sent,     \* the slash command of "c" that sync() sends to Discord, or NoHalf. Its name is the key that the bot has it by
  same,     \* whether that is the object c.half. If so, they change together
  run,      \* a use of the command: its phase, how it was started, and whether its before hook ran
  want,     \* this and the next three are only for the properties: what the user has asked for
  as,       \* what the user had asked for when "c" was added
  keys,     \* the text names that "c" should have now
  wrong     \* what went wrong in a single step

library == <<kind, place, setting, other, made, c, text, first, sent, same, run>>
ghosts == <<want, as, keys, wrong>>
vars == <<library, ghosts>>

None == "none"
Hybrid == kind \in {"hybrid", "hybridgroup"}
IsGroup == kind \in {"group", "hybridgroup"}
Added == first # None
Names == {"a", "b", "y", "z"}
SetOf(name) == {name} \ {None}
InCog == place \in {"groupcog", "cogsub"}

Values == [name |-> {"a", "b"}, desc |-> {"old", "new"}, alias |-> {"y", "z"}, guild |-> {"all", "one"},
           fallback |-> {None, "get", "sub"}, slash |-> {"yes", "no"}, setting |-> {"newer"}]
Keep == "keep"
\* All combinations of kwargs
Args == {args \in [Changes -> {Keep} \cup UNION {Values[k] : k \in Changes}] :
           /\ \A k \in Changes : args[k] \in Values[k] \cup {Keep}
           /\ \E k \in Changes : args[k] # Keep}
Given(args, k) == k \in Changes /\ args[k] # Keep

\* Hooks can't be a kwarg, and some kwargs are only for some kinds of commands
Fits(args) ==
  /\ Given(args, "setting") => setting # "hooks"
  /\ Given(args, "slash") => Hybrid
  /\ Given(args, "fallback") \/ Given(args, "guild") => kind = "hybridgroup"

\* The kwargs of the command, with new ones on top
Merge(old, args) == [k \in DOMAIN old |-> IF Given(args, k) THEN args[k] ELSE old[k]]
\* What the next update starts from. A decorator below @command is no kwarg, and stays on the callback.
Remembered(args) == [Merge(made, args) EXCEPT !.setting = IF made.setting = "below" THEN made.setting ELSE @]

---------------------------------------------------------------------------
(* The steps of the library *)

NoHalf == [name |-> None, desc |-> None, guild |-> None, kids |-> {}, own |-> None, bound |-> FALSE]
\* A new slash half. For hybrid groups, "kids" are its slash subcommands. "own" is the one that runs the group itself, the
\* fallback command. "bound" is whether the slash half of a hybrid command has the cog. Without it, a slash use gets no self,
\* and asks no check of the cog. It is FALSE for hybrid groups, which don't run themselves
NewHalf(m, bound) == [name |-> m.name, desc |-> m.desc, guild |-> m.guild, kids |-> SetOf(m.fallback), own |-> m.fallback,
                      bound |-> kind = "hybrid" /\ bound]

\* What __init__ leaves behind. It gets the kwargs, and reads what decorators below @command have put on the callback.
\* Hooks can't be given as a kwarg.
Init__(m, old) ==
  [name |-> m.name, desc |-> m.desc, alias |-> m.alias, fallback |-> m.fallback, slash |-> m.slash,
   setting |-> m.setting, subs |-> {}, parent |-> made.parent, cog |-> old.cog,
   half |-> IF Hybrid /\ m.slash = "yes" THEN NewHalf(m, old.cog) ELSE NoHalf,
   \* only the fix for SlashGroup or HybridHalf has these. __init__ does not touch them
   waitName |-> old.waitName, waitGuild |-> old.waitGuild, wasAdded |-> old.wasAdded]

\* An object that the bot has keeps its slash half, which only gets the new texts. A new name and new guilds wait.
KeepsHalf == (kind = "hybridgroup" /\ "SlashGroup" \in Fixed) \/ (kind = "hybrid" /\ "HybridHalf" \in Fixed)

\* _use_new_place in hybrid.py: a copy of the slash half gets the name and the guilds that waited.
\* Not while a GroupCog has the half, since that knows it by its name.
Waits(cmd) == cmd.waitName \/ cmd.waitGuild # None
MayMove(isSent) == ~(InCog /\ isSent)
Moved(cmd) ==
  [cmd EXCEPT !.half.name = IF cmd.waitName THEN cmd.name ELSE @,
              !.half.guild = IF cmd.waitGuild # None THEN cmd.waitGuild ELSE @,
              !.waitName = FALSE, !.waitGuild = None]

\* The command after update(args), and whether it still has the slash half that was sent
Updated(args) ==
  LET m == Merge(made, args)
      new == Init__(m, c)
      \* A decorator below the command takes precedence over kwargs
      kept == setting \in Fixed /\ (~Given(args, "setting") \/ made.setting = "below")
      base == [new EXCEPT !.setting = IF kept THEN c.setting ELSE @,
                          !.parent = IF "Parent" \in Fixed THEN c.parent ELSE @,
                          !.subs = IF "Subcommands" \in Fixed THEN c.subs ELSE @]
  IN IF ~KeepsHalf THEN [cmd |-> base, same |-> FALSE]
     ELSE IF new.half = NoHalf THEN [cmd |-> [base EXCEPT !.waitName = FALSE, !.waitGuild = None], same |-> FALSE]
     ELSE LET kids == (IF c.half # NoHalf THEN c.half.kids \ SetOf(c.fallback) ELSE c.subs) \cup new.half.kids
              inPlace == [base EXCEPT !.half = [c.half EXCEPT !.desc = new.half.desc, !.kids = kids, !.own = new.half.own],
                                      !.waitName = new.half.name # c.half.name,
                                      !.waitGuild = IF ~Given(args, "guild") THEN @
                                                    ELSE IF new.half.guild = c.half.guild THEN None ELSE new.half.guild]
              fresh == [base EXCEPT !.half.kids = kids, !.waitName = FALSE]
              result == IF c.half # NoHalf THEN inPlace ELSE fresh
              isSame == c.half # NoHalf /\ same
          IN IF ~c.wasAdded /\ Waits(result) /\ MayMove(isSame)
             THEN [cmd |-> Moved(result), same |-> FALSE]
             ELSE [cmd |-> result, same |-> isSame]

\* The fallback command would have the name of a subcommand. Without the fix, the subcommands are gone by then.
Conflict(args) ==
  /\ KeepsHalf /\ Merge(made, args).slash = "yes"
  /\ (SetOf(Merge(made, args).fallback) \cap c.subs) # {}

\* sent is a value and not a reference, so it has to follow c.half
Follow(isSame, half) == IF isSame THEN half ELSE sent

\* What the user has asked for after an update. A decorator below the command beats kwargs: that is how it was built.
Wanted(args) ==
  LET start == IF "Forgets" \in Accepted THEN made ELSE want
  IN [k \in DOMAIN want |->
        IF k = "setting" /\ (made.setting = "below" \/ ~Given(args, k)) THEN want[k]
        ELSE IF k \in {"subs", "parent", "guild"} /\ ~Given(args, k) THEN want[k]
        ELSE IF Given(args, k) THEN args[k] ELSE start[k]]

---------------------------------------------------------------------------
(* The calls. l is the label of a step, for the comparison with the library *)

Update(args) ==
  /\ ~Conflict(args)
  /\ Fits(args)
  /\ LET u == Updated(args)
     IN /\ c' = u.cmd
        /\ same' = (u.same /\ sent # NoHalf)
        /\ sent' = Follow(same', u.cmd.half)
  /\ made' = IF "Forgets" \in Fixed THEN Remembered(args) ELSE made
  /\ want' = Wanted(args)
  /\ UNCHANGED <<kind, place, setting, other, text, first, run, as, keys, wrong>>

\* An update that raises. new is what __init__ makes of the arguments, and the command keeps it without the fix
Raises(new) ==
  /\ c' = IF "Refused" \in Fixed THEN c ELSE new
  /\ same' = (same /\ c'.half # NoHalf)
  /\ wrong' = IF c' = c THEN wrong ELSE wrong \cup {"refused"}
  /\ UNCHANGED <<kind, place, setting, other, made, text, first, sent, run, want, as, keys>>

RaiseConflict(args) == Conflict(args) /\ Raises(Init__(Merge(made, args), c))

\* A wrong argument next to a new description. "early" is a cooldown that is none: __init__ has set the texts, the checks
\* and an empty list of subcommands by then. "late" is a name that a slash command can't have.
Refuse(where) ==
  LET new == Init__([made EXCEPT !.desc = "new"], c)
  IN \/ /\ where = "early"
        /\ Raises([c EXCEPT !.name = new.name, !.desc = new.desc, !.alias = new.alias, !.subs = {},
                            !.setting = IF setting \in {"enabled", "checks"} THEN new.setting ELSE @])
     \/ /\ where = "late" /\ new.half # NoHalf
        /\ Raises([new EXCEPT !.name = "bad", !.half = IF kind = "hybridgroup" THEN NoHalf ELSE c.half])

\* The command gets a check, a hook or a limit, or is turned off, by a decorator above @command or a method
Set ==
  /\ setting # None
  /\ c' = [c EXCEPT !.setting = "later"]
  /\ want' = [want EXCEPT !.setting = "later"]
  /\ UNCHANGED <<kind, place, setting, other, made, text, first, sent, same, run, as, keys, wrong>>

ChangeSub(s, there) ==
  /\ IsGroup
  /\ (s \in c.subs) # there
  /\ there => s # c.fallback /\ s \notin c.half.kids  \* otherwise the call is refused
  /\ LET Change(set) == IF there THEN set \cup {s} ELSE set \ {s}
     IN /\ c' = [c EXCEPT !.subs = Change(@), !.half = IF c.half = NoHalf THEN NoHalf ELSE [@ EXCEPT !.kids = Change(@)]]
        /\ want' = [want EXCEPT !.subs = Change(@)]
  /\ sent' = Follow(same, c'.half)
  /\ UNCHANGED <<kind, place, setting, other, made, text, first, same, run, as, keys, wrong>>

\* bot.add_command, group.add_command or bot.add_cog. Refused calls are left out
Add ==
  /\ ~Added
  /\ \A n \in {c.name} \cup SetOf(c.alias) : text[n] = "free"
  /\ LET moves == c.half # NoHalf /\ KeepsHalf /\ Waits(c)
         cogMoves == moves /\ ~MayMove(same) /\ "GroupCogKeeps" \in Fixed
         moved == [(IF moves /\ (MayMove(same) \/ cogMoves) THEN Moved(c) ELSE c) EXCEPT !.wasAdded = TRUE, !.cog = InCog,
                      !.half.bound = InCog /\ kind = "hybrid" /\ c.half # NoHalf]
     IN /\ c' = IF place = "group" THEN [moved EXCEPT !.parent = TRUE] ELSE moved
        /\ IF ~InCog
           THEN sent' = c'.half /\ same' = (c'.half # NoHalf)
           ELSE sent' = Follow(same, c'.half) /\ same' = same
  /\ text' = [n \in Names |-> IF n = c.name \/ n \in SetOf(c.alias) THEN "c" ELSE text[n]]
  /\ first' = c.name
  /\ as' = want
  /\ keys' = {want.name} \cup SetOf(want.alias)
  /\ want' = IF place = "group" THEN [want EXCEPT !.parent = TRUE] ELSE want
  /\ UNCHANGED <<kind, place, setting, other, made, run, wrong>>

\* bot.remove_command(k) or group.remove_command(k). If k is an alias, then only the alias goes
Remove(k) ==
  /\ ~InCog
  /\ text[k] = "c"
  /\ LET onlyAlias == IF "OldAliases" \in Fixed THEN k # first ELSE k \in SetOf(c.alias)
         goes == IF onlyAlias THEN {k}
                 ELSE IF "OldAliases" \in Fixed THEN {n \in Names : text[n] = "c"}
                 ELSE {k} \cup {n \in SetOf(c.alias) : text[n] = "c" \/ ("NoPutBack" \in Wrong /\ text[n] = "other")}
         rest == [n \in Names |-> IF n \in goes THEN "free" ELSE text[n]]
         gone == \A n \in Names : rest[n] # "c"
     IN /\ text' = rest
        /\ sent' = IF sent # NoHalf /\ (sent.name = k \/ (place = "bot" /\ gone)) THEN NoHalf ELSE sent
        /\ first' = IF gone THEN None ELSE IF rest[first] = "c" THEN first ELSE CHOOSE n \in Names : rest[n] = "c"
        /\ keys' = IF k = first THEN {} ELSE keys \ {k}
  /\ same' = (same /\ sent' # NoHalf)
  /\ UNCHANGED <<kind, place, setting, other, made, c, run, want, as, wrong>>

\* bot.remove_cog looks at the objects and not at their names. The slash half stays in the cog
RemoveCog ==
  /\ InCog /\ Added
  /\ text' = [n \in Names |-> IF text[n] = "c" THEN "free" ELSE text[n]]
  /\ first' = None
  /\ keys' = {}
  /\ UNCHANGED <<kind, place, setting, other, made, c, sent, same, run, want, as, wrong>>

\* A use of the command. Its checks run first, and can wait. As a slash command, it finds the slash half that was sent.
\* A slash group can't be used itself, only its fallback command.
Start(via) ==
  /\ run.phase = "idle" /\ Added
  /\ via = "slash" => sent # NoHalf /\ (IsGroup => sent.own # None)
  /\ run' = [phase |-> "checks", via |-> via, opened |-> FALSE]
  /\ UNCHANGED <<kind, place, setting, other, made, c, text, first, sent, same, ghosts>>

\* The arguments are read and the before hook runs. A slash use reads them with the half that the command has now. If that is
\* gone, then the use fails.
NoRun == [phase |-> "idle", via |-> None, opened |-> FALSE]
Open ==
  /\ run.phase = "checks"
  /\ LET found == c.half # NoHalf /\ (IsGroup => c.fallback # None)
         fails == run.via = "slash" /\ ~found /\ "SlashArguments" \notin Fixed
     IN /\ wrong' = IF fails THEN wrong \cup {"arguments"} ELSE wrong
        /\ run' = IF fails THEN NoRun
                  ELSE [run EXCEPT !.phase = "callback", !.opened = setting = "hooks" /\ c.setting # None]
  /\ UNCHANGED <<kind, place, setting, other, made, c, text, first, sent, same, want, as, keys>>

\* The callback ends or fails, and the after hook runs
Close ==
  /\ run.phase = "callback"
  /\ wrong' = IF run.opened /\ c.setting = None THEN wrong \cup {"hooks"} ELSE wrong
  /\ run' = NoRun
  /\ UNCHANGED <<kind, place, setting, other, made, c, text, first, sent, same, want, as, keys>>

---------------------------------------------------------------------------
Init ==
  /\ kind \in Kinds /\ place \in Places /\ setting \in Settings /\ other \in Others
  \* A setting can come from a decorator below @command, or from a kwarg. @group.command() gives the parent as a kwarg,
  \* and group.add_command() sets it later. Commands of a cog are made with decorators
  /\ \E origin \in {None, "below", "kwarg"}, parent \in BOOLEAN :
       /\ setting = None => origin = None
       /\ setting = "hooks" => origin # "kwarg"
       /\ setting = "enabled" => origin # "below"
       /\ parent => place \in {"group", "cogsub"}
       /\ place = "cogsub" => parent
       /\ made = [name |-> "a", desc |-> "old", alias |-> IF "alias" \in Changes THEN "y" ELSE None, guild |-> "all",
                  fallback |-> IF kind = "hybridgroup" THEN "get" ELSE None, slash |-> IF Hybrid THEN "yes" ELSE "no",
                  setting |-> origin, parent |-> parent]
  /\ c = [name |-> made.name, desc |-> made.desc, alias |-> made.alias, fallback |-> made.fallback, slash |-> made.slash,
          setting |-> made.setting, subs |-> {}, parent |-> made.parent, cog |-> FALSE,
          \* A cog gives itself to its slash commands when it is made, and to its commands when it is added
          half |-> IF Hybrid THEN NewHalf(made, place = "groupcog" \/ (place = "cogsub" /\ "Unbound" \in Fixed)) ELSE NoHalf,
          waitName |-> FALSE, waitGuild |-> None, wasAdded |-> place = "cogsub"]
  /\ text = [n \in Names |-> IF n = other THEN "other" ELSE "free"]
  \* The slash group of a GroupCog has the half from the start, and the tree gets it with the cog
  /\ sent = IF InCog THEN c.half ELSE NoHalf
  /\ same = (sent # NoHalf)
  /\ first = None
  /\ run = NoRun
  /\ want = [k \in {"name", "desc", "alias", "guild", "fallback", "slash", "setting", "parent", "subs"} |->
               IF k = "subs" THEN {} ELSE made[k]]
  /\ as = want
  /\ keys = {}
  /\ wrong = {}

Labels ==
  [op : {"Update", "Conflict"}, args : Args] \cup [op : {"Refuse"}, where : Refusals]
    \cup [op : {"Set", "Add", "RemoveCog", "Open", "Close"}] \cup [op : {"AddSub", "RemoveSub"}, name : Subs]
    \cup [op : {"Remove"}, name : Names] \cup [op : {"Start"}, via : Runs]

Do(l) ==
  \/ l.op = "Update" /\ Update(l.args)
  \/ l.op = "Conflict" /\ RaiseConflict(l.args)
  \/ l.op = "Refuse" /\ Refuse(l.where)
  \/ l.op = "Set" /\ Set
  \/ l.op = "AddSub" /\ ChangeSub(l.name, TRUE)
  \/ l.op = "RemoveSub" /\ ChangeSub(l.name, FALSE)
  \/ l.op = "Add" /\ Add
  \/ l.op = "Remove" /\ Remove(l.name)
  \/ l.op = "RemoveCog" /\ RemoveCog
  \/ l.op = "Start" /\ Start(l.via)
  \/ l.op = "Open" /\ Open
  \/ l.op = "Close" /\ Close

\* After an update that failed halfway, the command is broken. There is nothing more to learn from it
Next == "refused" \notin wrong /\ \E l \in Labels : Do(l)
Spec == Init /\ [][Next]_vars

---------------------------------------------------------------------------
(* What users can see *)

\* The command is what the user has made of it: nothing that was set is lost, unless an update replaces it
Guild == IF c.waitGuild # None THEN c.waitGuild ELSE c.half.guild
NothingLost ==
  "refused" \in wrong \/
    /\ \A k \in {"name", "desc", "alias", "fallback", "slash", "setting", "subs"} : c[k] = want[k]
    /\ kind = "hybridgroup" /\ c.half # NoHalf => Guild = want.guild

\* A command in a group knows its group, and so its full name
KnowsItsGroup == place \in {"group", "cogsub"} /\ Added /\ "refused" \notin wrong => c.parent

\* The slash half has the same subcommands as the text command, and the fallback
Kids(cmd) == cmd.subs \cup SetOf(cmd.fallback)
TextAndSlashAgree == kind = "hybridgroup" /\ c.half # NoHalf /\ "refused" \notin wrong => c.half.kids = Kids(c)

\* The next sync tells Discord what the command is now. The name and the guilds are those that it was added with
DiscordGetsIt ==
  Added /\ sent # NoHalf /\ ~(kind = "hybrid" /\ "HybridHalf" \in Accepted) =>
    /\ sent.desc = want.desc
    /\ kind = "hybridgroup" => sent.kids = Kids(want)

\* The bot knows the command by the name, the alias and the guilds that the user had asked for when it was added
KnownAsAdded ==
  as.name \in keys =>
    /\ first = as.name
    /\ (sent # NoHalf) = (as.slash = "yes")
    /\ sent # NoHalf =>
         /\ sent.name = as.name \/ (InCog /\ "GroupCogKeeps" \in Accepted)
         /\ kind = "hybridgroup" /\ ~InCog => sent.guild = as.guild

\* Removing takes away all names of the command, or one alias, and nothing else
RemovesItsNames ==
  /\ \A n \in Names : text[n] = "c" <=> n \in keys
  /\ ~InCog /\ keys = {} => sent = NoHalf
OthersUntouched == \A n \in Names : text[n] = "other" <=> n = other

RefusedChangesNothing == "refused" \notin wrong
\* If the before hook ran, for example to open a database, then the after hook runs too
AfterHookRuns == "hooks" \notin wrong
SlashUseHasArguments == "arguments" \notin wrong
\* A slash use runs with the cog that the command is in, and asks its checks
SlashUseHasCog == Added /\ InCog /\ kind = "hybrid" /\ sent # NoHalf => sent.bound

\* The records have the right shape. If this fails then the model is wrong, not the library
HalfType == [name : Names, desc : Values.desc, guild : Values.guild, kids : SUBSET (Subs \cup (Values.fallback \ {None})),
             own : Values.fallback, bound : BOOLEAN]
TypeOK ==
  /\ c.half = NoHalf \/ c.half \in HalfType
  /\ sent = NoHalf \/ sent \in HalfType
  /\ same => sent = c.half /\ sent # NoHalf
  /\ \A half \in {c.half, sent} : SetOf(half.own) \subseteq half.kids
  /\ first = None <=> \A n \in Names : text[n] # "c"
=============================================================================
