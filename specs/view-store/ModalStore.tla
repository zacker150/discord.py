----------------------------- MODULE ModalStore -----------------------------
(***************************************************************************)
(* Which modal gets which submission.                                      *)
(*                                                                         *)
(* `ViewStore._modals` maps a custom_id to a modal. An app that gives its  *)
(* form class a fixed custom_id has several modals with that custom_id:    *)
(* one per user who opened the form, one per time a user opened it, and    *)
(* maybe one that was added with Client.add_view, for forms that were on   *)
(* a screen when the bot started.                                          *)
(*                                                                         *)
(* A modal made while no event loop runs, usually at import time, can be   *)
(* sent any number of times: sending it again starts it again. Other       *)
(* modals end for good.                                                    *)
(*                                                                         *)
(* In the fix, `_sent_modals` is the table. It holds weak references.      *)
(* `_modals` keeps the modals alive that are going and that a submission   *)
(* can still reach.                                                        *)
(*                                                                         *)
(* One event-loop thread. An action is one run of Python code without a    *)
(* suspending `await`.                                                     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    Modals,     \* Modal objects. All have the same custom_id: others never meet in the table.
    Imported,   \* The modals that were made while no event loop ran. Subset of Modals.
    Users,
    Waiting,    \* The users for whom the app calls `await modal.wait()` after send_modal. Subset of Users.
    MaxSends,   \* How many times the app calls send_modal.
    MaxFails,   \* How many submissions are refused by the modal's check or fail.
    OneAtATime, \* A user opens a form only when they have no other one on the way or on screen.
    Fixed,      \* Names of the bugs treated as fixed.
    Mutant      \* A mistake made on purpose, to see a property fail. "" is none.
CONSTANTS
    None,
    Anyone,     \* The table entry for submissions of any user.
    Old         \* A form from before the bot started, or from another copy of the modal.

Fix(b) == b \in Fixed

\* MoreModals checks safety. Renaming ordinary modals throughout a state
\* preserves every step and check. Leave imported modals and users fixed.
ModalSymmetry == Permutations(Modals \ Imported)

\* The entry "imported" belongs to a mistake: one entry for all users who got an imported modal.
Entries == Users \cup {Anyone} \cup (IF Mutant = "OneEntry" THEN {"imported"} ELSE {})

VARIABLES
    table,      \* table[e]: the modal last stored for e. `_modals` today, `_sent_modals` in the fix.
                \* Today there is one entry, so all of these are equal.
    storedAt,   \* storedAt[f]: the entries that f was stored at since it last ended.
    kept,       \* The modals that `_modals` keeps alive in the fix. Today, `table` does that.
    finished,   \* finished[f]: what `is_finished()` returns.
    future,     \* future[f]: `__stopped` exists. Today it is needed to finish.
    request,    \* request[f][u]: f's last send_modal to u: "none", "sent", "applied", "done", "failed" (Discord
                \* refused it), or "lost" (it raised, and Discord may have opened the form).
    open,       \* open[u]: the form on u's screen. Discord shows one at a time.
    inbox,      \* inbox[u]: a submission by u that the bot hasn't handled.
    running,    \* running[f][u]: how many submissions of f by u are being handled. See Handler.
    waiter,     \* waiter[f][u]: the task that waits after sending f to u: "no", "waiting", "returned".
    \* Bookkeeping for the properties.
    ended,      \* ended[f]: stopped or timed out, and not sent again since.
    since,      \* since[f][u]: f ended after the answer to its last send to u, or had ended for good.
    handled,    \* handled[f]: the users whose last submission of f was handled by f.
    added,      \* added[f]: f was added for everyone.
    everyone,   \* The last modal added for everyone, until it ends.
    answered,   \* answered[f]: a submission of f passed the check and was answered, and f wasn't stored since.
    back,       \* back[u]: the form that u submitted last, as long as Discord may show it to them again.
    fails, n

failing == <<answered, back, fails>>
ghosts == <<since, handled, added, everyone, failing>>
vars == <<table, storedAt, kept, finished, future, request, open, inbox, running, waiter, ended, ghosts, n>>

\* The entries that change when a modal is stored for e.
Shared(e) == IF Fix("ModalCrossUser") THEN {e} ELSE Entries

Init ==
    /\ table = [e \in Entries |-> None]
    /\ storedAt = [f \in Modals |-> {}]
    /\ kept = {}
    /\ finished = [f \in Modals |-> FALSE]
    /\ future = [f \in Modals |-> f \notin Imported]
    /\ request = [f \in Modals |-> [u \in Users |-> "none"]]
    /\ open \in [Users -> {None, Old}]
    /\ inbox = [u \in Users |-> None]
    /\ running = [f \in Modals |-> [u \in Users |-> 0]]
    /\ answered = [f \in Modals |-> FALSE] /\ back = [u \in Users |-> None] /\ fails = 0
    /\ waiter = [f \in Modals |-> [u \in Users |-> "no"]]
    /\ ended = [f \in Modals |-> FALSE]
    /\ since = [f \in Modals |-> [u \in Users |-> FALSE]]
    /\ handled = [f \in Modals |-> {}]
    /\ added = [f \in Modals |-> FALSE]
    /\ everyone = None
    /\ n = 0

InFlight(f, u) == request[f][u] \in {"sent", "applied"}

\* ViewStore.add_modal in the fix, the modal part of ViewStore.add_view today. In the fix, a finished
\* modal that is stored starts again, with a new future. A modal that loses its last entry isn't kept.
Store(f, e) ==
    /\ table' = IF Mutant = "OneEntry" /\ f \in Imported /\ e # Anyone
                THEN [table EXCEPT ![e] = None, !["imported"] = f]
                ELSE [x \in Entries |-> IF x \in Shared(e) THEN f ELSE table[x]]
    /\ kept' = {f} \cup CASE Mutant = "KeepReplaced" -> kept
                          [] Mutant = "DropTooEarly" -> {g \in kept : table[e] # g}
                          [] OTHER -> {g \in kept : \E x \in Entries : table'[x] = g}
    /\ storedAt' = [storedAt EXCEPT ![f] = @ \cup Shared(e)]
    /\ finished' = [finished EXCEPT ![f] = FALSE]
    /\ ended' = [ended EXCEPT ![f] = FALSE]
    /\ answered' = [answered EXCEPT ![f] = FALSE]

\* Whether an imported modal may start again.
Reusable(f) == f \in Imported /\ Fix("MadeOutsideLoop") /\ Mutant # "NoReuse"

\* Client.add_view(modal).
Add(f) ==
    /\ ~added[f] \/ (f \in Imported /\ ended[f])
    /\ ~finished[f] \/ Reusable(f)
    /\ added' = [added EXCEPT ![f] = TRUE] /\ everyone' = f
    /\ Store(f, Anyone)
    /\ UNCHANGED <<future, request, open, inbox, running, waiter, since, handled, back, fails, n>>

\* InteractionResponse.send_modal, up to the request. It answers a click or command of the user, who
\* can't click anything while a form is on screen. The gateway delivers a user's actions in order.
\* Without OneAtATime, two commands of the user run at the same time, and both answer with a form.
\* One modal object may be sent to several users.
Send(f, u) ==
    /\ n < MaxSends /\ n' = n + 1
    /\ ~ended[f] \/ f \in Imported
    /\ OneAtATime => open[u] = None /\ inbox[u] = None /\ \A g \in Modals : ~InFlight(g, u)
    /\ ~InFlight(f, u)
    /\ request' = [request EXCEPT ![f][u] = "sent"]
    /\ back' = [back EXCEPT ![u] = None]        \* The user has left the form
    /\ UNCHANGED <<table, storedAt, kept, finished, future, open, inbox, running, waiter, ended,
                   since, handled, added, everyone, answered, fails>>

\* Discord opens the form on the user's screen.
Apply(f, u) ==
    /\ request[f][u] = "sent" /\ request' = [request EXCEPT ![f][u] = "applied"]
    /\ open' = [open EXCEPT ![u] = f]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, inbox, running, waiter, ended, ghosts, n>>

\* The answer: store the modal, unless it has finished and can't start again.
Answer(f, u) ==
    /\ request[f][u] = "applied" /\ request' = [request EXCEPT ![f][u] = "done"]
    /\ IF ~finished[f] \/ Reusable(f)
       THEN Store(f, u)
       ELSE /\ UNCHANGED <<table, storedAt, kept, finished, answered>>
            /\ ended' = [ended EXCEPT ![f] = @ /\ f \notin Imported]
    /\ since' = [since EXCEPT ![f][u] = ended[f] /\ f \notin Imported]
    /\ waiter' = [waiter EXCEPT ![f][u] = IF @ = "returned" THEN "no" ELSE @]
    /\ UNCHANGED <<future, open, inbox, running, handled, added, everyone, back, fails, n>>

\* The request raises, because Discord refused the form.
Refuse(f, u) ==
    /\ request[f][u] = "sent" /\ request' = [request EXCEPT ![f][u] = "failed"]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, open, inbox, running, waiter, ended, ghosts, n>>

\* The request raises, and the bot can't know whether the form opened: the connection broke, Discord answered
\* with a server error, or the task was cancelled. The fix stores the modal as after an answer.
Lose(f, u) ==
    /\ InFlight(f, u) /\ request' = [request EXCEPT ![f][u] = "lost"]
    /\ IF Fix("LostFormReply") /\ (~finished[f] \/ Reusable(f))
       THEN Store(f, u)
       ELSE UNCHANGED <<table, storedAt, kept, finished, ended, answered>>
    /\ UNCHANGED <<future, open, inbox, running, waiter, since, handled, added, everyone, back, fails, n>>

\* `await modal.wait()`, after the answer.
Wait(f, u) ==
    /\ u \in Waiting /\ request[f][u] = "done" /\ waiter[f][u] = "no"
    /\ waiter' = [waiter EXCEPT ![f][u] = IF finished[f] THEN "returned" ELSE "waiting"]
    /\ future' = [future EXCEPT ![f] = TRUE]
    /\ UNCHANGED <<table, storedAt, kept, finished, request, open, inbox, running, ended, ghosts, n>>

\* The user closes the form. Discord doesn't tell the bot.
Close(u) ==
    /\ open[u] # None /\ open' = [open EXCEPT ![u] = None]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, request, inbox, running, waiter, ended, ghosts, n>>

\* The user submits the form. People are slower than the answer to the request.
Submit(u) ==
    /\ open[u] # None /\ inbox[u] = None /\ \A f \in Modals : ~InFlight(f, u)
    /\ inbox' = [inbox EXCEPT ![u] = open[u]]
    /\ open' = [open EXCEPT ![u] = None]
    /\ handled' = [f \in Modals |-> IF f = open[u] THEN handled[f] \ {u} ELSE handled[f]]
    /\ back' = [back EXCEPT ![u] = IF MaxFails > 0 /\ open[u] # Old THEN open[u] ELSE None]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, request, running, waiter, ended, since, added, everyone,
                   answered, fails, n>>

\* Whose submission a handler has matters only if it can fail: then that user may see the form again. Otherwise, all
\* are counted for one user, which leaves fewer states.
Handler(u) == IF MaxFails = 0 THEN CHOOSE v \in Users : TRUE ELSE u

\* The table lookup in ViewStore.dispatch_modal. The fix skips finished modals. Today, they are removed.
\* The app keeps imported modals. Another one is gone from the table if the library doesn't keep it.
Going(f) == f # None /\ (Fix("EndTakesOthers") /\ Mutant # "NoFinishedCheck" =>
    ~finished[f] /\ (f \in Imported \/ f \in kept))
Lookup(u) ==
    IF Going(table[u]) THEN table[u]
    ELSE IF Mutant = "OneEntry" /\ Going(table["imported"]) THEN table["imported"]
    ELSE IF Going(table[Anyone]) THEN table[Anyone] ELSE None

\* ViewStore.dispatch_modal and Modal._dispatch_submit.
Dispatch(u) ==
    /\ inbox[u] # None /\ inbox' = [inbox EXCEPT ![u] = None]
    /\ LET f == Lookup(u)
       IN  IF f = None THEN UNCHANGED <<handled, running>>
           ELSE /\ handled' = [handled EXCEPT ![f] = @ \cup {u}]
                /\ running' = [running EXCEPT ![f][Handler(u)] = @ + 1]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, request, open, waiter, ended, since, added, everyone,
                   failing, n>>

\* BaseView.stop or _dispatch_timeout, and ViewStore.remove_view.
Finish(f) ==
    /\ finished' = [finished EXCEPT ![f] = future[f] \/ Fix("MadeOutsideLoop")]
    /\ waiter' = [waiter EXCEPT ![f] = [u \in Users |-> IF @[u] = "waiting" THEN "returned" ELSE @[u]]]
    /\ table' = IF Fix("EndTakesOthers") /\ Mutant # "ForgetUsers" THEN table
                ELSE [e \in Entries |->
                        IF e \in storedAt[f] /\ (table[e] = f \/ ~Fix("EndTakesOthers")) THEN None ELSE table[e]]
    /\ storedAt' = [storedAt EXCEPT ![f] = {}]
    /\ kept' = kept \ {f}
    /\ ended' = [ended EXCEPT ![f] = TRUE]
    /\ since' = [since EXCEPT ![f] = [u \in Users |-> TRUE]]
    /\ everyone' = IF everyone = f THEN None ELSE everyone

HandlerEnds(f, u) == running[f][u] > 0 /\ running' = [running EXCEPT ![f][u] = @ - 1]
\* The user got an answer, which closes the form that they submitted.
Closed(f, u) == back' = [back EXCEPT ![u] = IF @ = f THEN None ELSE @]

\* Modal._scheduled_task calls stop() after on_submit.
FinishSubmit(f, u) ==
    /\ HandlerEnds(f, u) /\ Closed(f, u)
    /\ Finish(f)
    /\ UNCHANGED <<future, request, open, inbox, handled, added, answered, fails, n>>

\* The modal's check refuses the submission or raises, with or without an answer to the user.
CheckRefuses(f, u) ==
    /\ fails < MaxFails /\ fails' = fails + 1
    /\ HandlerEnds(f, u) /\ (Closed(f, u) \/ UNCHANGED back)
    /\ UNCHANGED <<table, storedAt, kept, finished, future, request, open, inbox, waiter, ended,
                   since, handled, added, everyone, answered, n>>

\* The check passes, and on_submit, and maybe on_error, raise or are cancelled. `answer` is what the library knows
\* when both have ended: "given", "none", or "unclear", for example after a lost reply.
Fail(f, u, answer) ==
    /\ fails < MaxFails /\ fails' = fails + 1
    /\ HandlerEnds(f, u)
    /\ CASE answer = "given" -> Closed(f, u)
         [] answer = "none" -> UNCHANGED back
         [] answer = "unclear" -> Closed(f, u) \/ UNCHANGED back
    /\ answered' = [answered EXCEPT ![f] = @ \/ answer = "given"]
    /\ IF Fix("FailedSubmit") /\ (answer # "none" \/ Mutant = "EndUnanswered")
       THEN Finish(f)
       ELSE UNCHANGED <<table, storedAt, kept, finished, waiter, ended, since, everyone>>
    /\ UNCHANGED <<future, request, open, inbox, handled, added, n>>

\* Nobody has answered for 3 seconds. Discord shows the form again with "Something went wrong. Try again.". The handler
\* may still be running. At most two of a user run at once in each modal, or there would be endless states.
ComesBack(u) ==
    /\ back[u] # None /\ open[u] = None /\ inbox[u] = None
    /\ \A f \in Modals : running[f][u] < 2
    /\ open' = [open EXCEPT ![u] = back[u]] /\ back' = [back EXCEPT ![u] = None]
    /\ UNCHANGED <<table, storedAt, kept, finished, future, request, inbox, running, waiter, ended,
                   since, handled, added, everyone, answered, fails, n>>

\* The modal times out, or the app stops it, at any time.
End(f) ==
    /\ ~ended[f] /\ Finish(f)
    /\ UNCHANGED <<future, request, open, inbox, running, handled, added, failing, n>>

Next ==
    \/ \E f \in Modals, u \in Users : 
        Send(f, u) \/ Apply(f, u) \/ Answer(f, u) \/ Refuse(f, u) \/ Lose(f, u) \/ Wait(f, u)
    \/ \E f \in Modals : Add(f) \/ End(f)
    \/ \E f \in Modals, u \in Users : FinishSubmit(f, u) \/ CheckRefuses(f, u)
    \/ \E f \in Modals, u \in Users, answer \in {"given", "none", "unclear"} : Fail(f, u, answer)
    \/ \E u \in Users : ComesBack(u) \/ Close(u) \/ Submit(u) \/ Dispatch(u)

\* Requests end, the gateway delivers, and `on_submit` returns. No user has to do anything.
Fairness ==
    /\ \A f \in Modals, u \in Users : WF_vars(Apply(f, u)) /\ WF_vars(Answer(f, u)) /\ WF_vars(FinishSubmit(f, u))
    /\ \A u \in Users : WF_vars(Dispatch(u))

Spec == Init /\ [][Next]_vars /\ Fairness

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

TypeOK ==
    /\ table \in [Entries -> Modals \cup {None}]
    /\ storedAt \in [Modals -> SUBSET Entries]
    /\ kept \subseteq Modals
    /\ finished \in [Modals -> BOOLEAN] /\ future \in [Modals -> BOOLEAN] /\ ended \in [Modals -> BOOLEAN]
    /\ open \in [Users -> Modals \cup {None, Old}] /\ inbox \in [Users -> Modals \cup {None, Old}]
    /\ waiter \in [Modals -> [Users -> {"no", "waiting", "returned"}]]
    /\ handled \in [Modals -> SUBSET Users]
    /\ running \in [Modals -> [Users -> Nat]] /\ answered \in [Modals -> BOOLEAN] /\ back \in [Users -> Modals \cup {None}]
    /\ everyone \in Modals \cup {None}

\* The forms of u that are on screen or submitted.
Forms(u) == {open[u], inbox[u]} \ {None}

\* If a form is on a user's screen, or submitted, and its modal is still going, then the submission
\* reaches that modal. The bot must have got the answer to send_modal. An imported modal that ended is
\* going again once it was sent again, to whomever, also for users who had it open before.
SubmissionReachesModal == \A u \in Users : \A f \in Forms(u) \ {Old} :
    ~ended[f] /\ request[f][u] = "done" => Lookup(u) = f

\* The same after a send_modal that raised, if the form may have opened all the same.
LostFormReachesModal == \A u \in Users : \A f \in Forms(u) \ {Old} :
    ~ended[f] /\ request[f][u] = "lost" => Lookup(u) = f

\* The submission of an old form reaches the modal that was added for everyone.
OldFormReachesEveryone == \A u \in Users : Old \in Forms(u) /\ everyone # None => Lookup(u) = everyone

\* A modal gets submissions only from users it was sent to, unless it was added for everyone.
OnlyOwnUser == \A f \in Modals : handled[f] \subseteq
    IF added[f] THEN Users ELSE {u \in Users : request[f][u] # "none"}

\* No submission reaches a modal once it has ended.
NothingLeft == \A f \in Modals, u \in Users : ended[f] => Lookup(u) # f

\* The library keeps a modal exactly as long as it is going and a submission can find it.
KeptWhileReachable == \A f \in Modals : f \in kept <=> ~ended[f] /\ \E e \in Entries : table[e] = f

\* `wait` after a send returns only if the modal ended after that send.
WaitForThisSend == \A f \in Modals, u \in Users : waiter[f][u] = "returned" => since[f][u]

\* Nobody waits for a modal that has ended.
WaitReturns == \A f \in Modals, u \in Users : waiter[f][u] = "waiting" => ~ended[f]

\* Once a submission has passed the check and was answered, its modal has ended: the form is closed, so nothing else
\* can end a modal without a timeout.
AnsweredFormEnds == \A f \in Modals : answered[f] => ended[f]

\* A submission that fails without an answer changes nothing. The user may submit the form again, and other submissions
\* of it may be running.
UnansweredChangesNothing ==
    [][\A f \in Modals, u \in Users : Fail(f, u, "none") => UNCHANGED <<table, kept, finished, ended, waiter>>]_vars

\* A submission is handled in the end, unless the modal ended or the bot never knew that it opened.
SubmissionHandled == \A u \in Users, f \in Modals :
    inbox[u] = f /\ request[f][u] = "done" ~> u \in handled[f] \/ ended[f]
=============================================================================
