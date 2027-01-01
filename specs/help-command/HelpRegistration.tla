--------------------------- MODULE HelpRegistration ---------------------------
(***************************************************************************)
(* Which help command a bot has: the setter of `Bot.help_command`,         *)
(* `HelpCommand._add_to_bot` and `_remove_from_bot`, the setter of         *)
(* `HelpCommand.cog`, `add_check`, and `Command.update`.                   *)
(*                                                                         *)
(* None of this waits, so each call is one step. The order of the calls is *)
(* what matters.                                                           *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    NameOf,      \* NameOf[h] is the name of help command h in its command_attrs
    Fixed,       \* Names of the bugs treated as fixed.
    Wrong,       \* Mistakes made on purpose, to see a property fail.
    MaxCalls

\* Values for NameOf
SameName == <<"help", "help">>
OtherName == <<"help", "play">>

Helps == DOMAIN NameOf
Own == 9                       \* a command that the bot's owner added
Names == {"help", "play"}
Fix(b) == b \in Fixed

VARIABLES
    names,       \* names[n]: who has the name in Bot.all_commands. 0: nobody
    called,      \* called[h]: the name of h now. The bot knows h by the name that it had when it was added
    help,        \* Bot.help_command, 0: None
    incog,       \* incog[h]: h.cog is the cog
    wrapped,     \* the wrappers around cog.get_commands, innermost first. Each adds its help command to the list
    check,       \* check[h]: the command of h has the check of add_check
    added,       \* added[h]: add_check was called
    refused,     \* the last call raised
    last,        \* the state before the last call, for the properties
    op, calls

vars == <<names, called, help, incog, wrapped, check, added, refused, last, op, calls>>
State == [names |-> names, help |-> help, incog |-> incog]

Init ==
    /\ names = [n \in Names |-> IF n = NameOf[1] THEN 1 ELSE 0] /\ called = NameOf
    /\ help = 1
    /\ incog = [h \in Helps |-> FALSE] /\ wrapped = <<>>
    /\ check = [h \in Helps |-> FALSE] /\ added = check
    /\ refused = FALSE /\ last = State /\ op = <<"init", 0>> /\ calls = 0

Call(o) == calls < MaxCalls /\ calls' = calls + 1 /\ op' = o /\ last' = State

Without(list, h) == SelectSeq(list, LAMBDA x : x # h)
\* _eject_cog takes the outermost wrapper off, whoever put it there
Unwrapped(list, h, was) ==
    IF ~was THEN list
    ELSE IF Fix("OwnListing") THEN Without(list, h)
    ELSE SubSeq(list, 1, Len(list) - 1)

\* _remove_from_bot, as the new `names`
Removed(h) ==
    IF h = 0 \/ "KeepsOld" \in Wrong THEN names
    ELSE IF Fix("OnlyOwnCommand") THEN [n \in Names |-> IF names[n] = h THEN 0 ELSE names[n]]
    ELSE [names EXCEPT ![called[h]] = 0]
\* What the bot knows after a name was taken. `left` is without `old`, and `now` has the names of today
PutBack(old, left, now) ==
    IF ~Fix("OnlyOwnCommand") THEN left
    ELSE IF Fix("OldName") \/ left = names THEN names
    ELSE IF left[now[old]] # 0 THEN left  \* add_command raises once more
    ELSE [left EXCEPT ![now[old]] = old]

\* bot.help_command = h, where 0 is None
Assign(h) ==
    /\ Call(<<"assign", h>>)
    /\ LET old == help
           left == Removed(old)
           conflict == h # 0 /\ left[NameOf[h]] # 0
           off == old # 0 /\ ~(conflict /\ Fix("OnlyOwnCommand"))   \* the fix puts the old one back
           \* _add_to_bot updates the command first, which creates it again from command_attrs
           now == IF h = 0 THEN called ELSE [called EXCEPT ![h] = NameOf[h]]
       IN /\ refused' = conflict /\ called' = now
          /\ names' = IF conflict THEN PutBack(old, left, now)
                      ELSE IF h = 0 \/ "NotRegistered" \in Wrong THEN left ELSE [left EXCEPT ![NameOf[h]] = h]
          /\ help' = IF conflict /\ Fix("OnlyOwnCommand") THEN old ELSE h
          /\ incog' = IF off THEN [incog EXCEPT ![old] = FALSE] ELSE incog
          /\ wrapped' = IF off THEN Unwrapped(wrapped, old, incog[old]) ELSE wrapped
          /\ check' = IF h # 0 /\ ~Fix("KeepsChecks") THEN [check EXCEPT ![h] = FALSE] ELSE check
    /\ UNCHANGED added

AddCheck(h) ==
    /\ ~added[h] /\ Call(<<"check", h>>)
    /\ added' = [added EXCEPT ![h] = TRUE] /\ check' = [check EXCEPT ![h] = TRUE]
    /\ refused' = FALSE /\ UNCHANGED <<names, called, help, incog, wrapped>>

\* bot.get_command('help').update(hidden=True)
Update(h) ==
    /\ Call(<<"update", h>>)
    /\ check' = IF Fix("KeepsChecks") THEN check ELSE [check EXCEPT ![h] = FALSE]
    /\ refused' = FALSE /\ UNCHANGED <<names, called, help, incog, wrapped, added>>

\* The same with another name
Rename(h) ==
    /\ Call(<<"rename", h>>)
    /\ called' = [called EXCEPT ![h] = CHOOSE n \in Names : n # called[h]]
    /\ check' = IF Fix("KeepsChecks") THEN check ELSE [check EXCEPT ![h] = FALSE]
    /\ refused' = FALSE /\ UNCHANGED <<names, help, incog, wrapped, added>>

\* help_command.cog = cog
SetCog(h) ==
    /\ Call(<<"cog", h>>)
    /\ incog' = [incog EXCEPT ![h] = TRUE]
    /\ wrapped' = Append(Unwrapped(wrapped, h, incog[h]), h)
    /\ refused' = FALSE /\ UNCHANGED <<names, called, help, check, added>>

\* help_command.cog = None
ClearCog(h) ==
    /\ incog[h] /\ Call(<<"nocog", h>>)
    /\ incog' = [incog EXCEPT ![h] = FALSE]
    /\ wrapped' = Unwrapped(wrapped, h, TRUE)
    /\ refused' = FALSE /\ UNCHANGED <<names, called, help, check, added>>

\* bot.remove_command(n) and bot.add_command of the owner's own command
RemoveCommand(n) ==
    /\ names[n] # 0 /\ Call(<<"remove", n>>)
    /\ names' = [names EXCEPT ![n] = 0]
    /\ refused' = FALSE /\ UNCHANGED <<called, help, incog, wrapped, check, added>>
AddOwn(n) ==
    /\ names[n] = 0 /\ Call(<<"own", n>>)
    /\ names' = [names EXCEPT ![n] = Own]
    /\ refused' = FALSE /\ UNCHANGED <<called, help, incog, wrapped, check, added>>

Next ==
    \/ \E h \in {0} \cup Helps : Assign(h)
    \/ \E h \in Helps : AddCheck(h) \/ Update(h) \/ Rename(h) \/ SetCog(h) \/ ClearCog(h)
    \/ \E n \in Names : RemoveCommand(n) \/ AddOwn(n)

Spec == Init /\ [][Next]_vars

\* Changing the help command leaves the owner's own commands alone
OwnCommandsStay == op[1] = "assign" => \A n \in Names : last.names[n] = Own => names[n] = Own
\* If the name is taken, the bot keeps the help command that it had
RefusedChangesNothing == refused => State = last
\* Only the bot's help command is registered as one
OneHelpCommand == \A n \in Names : names[n] \in {0, Own, help}
AssignedIsRegistered == op[1] = "assign" /\ ~refused /\ help # 0 => names[NameOf[help]] = help
ChecksStay == check = added
\* cog.get_commands lists the help commands that are in the cog, each once
CogListsItsHelp ==
    /\ {wrapped[i] : i \in 1..Len(wrapped)} = {h \in Helps : incog[h]}
    /\ Len(wrapped) = Cardinality({h \in Helps : incog[h]})
=============================================================================
