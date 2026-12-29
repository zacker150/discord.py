----------------------------- MODULE ModalStore -----------------------------
(***************************************************************************)
(* Which modal gets which submission.                                      *)
(*                                                                         *)
(* `ViewStore._modals` maps a custom_id to a modal. An app that gives its  *)
(* form class a fixed custom_id has several modals with that custom_id:    *)
(* one per user who opened the form, and one per time a user opened it.    *)
(*                                                                         *)
(* One event-loop thread. An action is one run of Python code without a    *)
(* suspending `await`.                                                     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Modals,     \* Modal objects. All have the same custom_id: others never meet in the table.
    Users,
    Fixed       \* Names of the bugs treated as fixed.
CONSTANT None

Fix(b) == b \in Fixed

VARIABLES
    table,      \* table[u]: the modal stored for u. Without the fix all users share one entry.
    ended,      \* ended[f]: stopped or timed out.
    request,    \* request[f]: the send_modal in flight: "none", "sent", "applied", "done", "failed".
    user,       \* user[f]: whom f was sent to.
    open,       \* open[u]: the modal on u's screen. Discord shows one at a time.
    inbox,      \* inbox[u]: a submission by u that the bot hasn't handled.
    handled,    \* handled[f]: the users whose submissions f got.
    running     \* running[f]: `on_submit` is running.

vars == <<table, ended, request, user, open, inbox, handled, running>>

Entry(u) == IF Fix("ModalCrossUser") THEN {u} ELSE Users

Init ==
    /\ table = [u \in Users |-> None]
    /\ ended = [f \in Modals |-> FALSE]
    /\ request = [f \in Modals |-> "none"]
    /\ user \in [Modals -> Users]
    /\ open = [u \in Users |-> None]
    /\ inbox = [u \in Users |-> None]
    /\ handled = [f \in Modals |-> {}]
    /\ running = [f \in Modals |-> FALSE]

\* InteractionResponse.send_modal, up to the request. It answers a click or command of the user, who
\* can't click anything while a form is on screen. The gateway delivers a user's actions in order.
Send(f) ==
    /\ request[f] = "none" /\ request' = [request EXCEPT ![f] = "sent"]
    /\ open[user[f]] = None /\ inbox[user[f]] = None
    /\ \A g \in Modals : user[g] = user[f] => request[g] \notin {"sent", "applied"}
    /\ UNCHANGED <<table, ended, user, open, inbox, handled, running>>

\* Discord opens the form on the user's screen, instead of one that was open.
Apply(f) ==
    /\ request[f] = "sent" /\ request' = [request EXCEPT ![f] = "applied"]
    /\ open' = [open EXCEPT ![user[f]] = f]
    /\ UNCHANGED <<table, ended, user, inbox, handled, running>>

\* The answer: `if not modal.is_finished(): store_view(modal)`, then ViewStore.add_view.
Answer(f) ==
    /\ request[f] = "applied" /\ request' = [request EXCEPT ![f] = "done"]
    /\ table' = IF ended[f] THEN table ELSE [u \in Users |-> IF u \in Entry(user[f]) THEN f ELSE table[u]]
    /\ UNCHANGED <<ended, user, open, inbox, handled, running>>

\* The request raises. The bot can't know whether the form opened.
Raise(f) ==
    /\ request[f] \in {"sent", "applied"} /\ request' = [request EXCEPT ![f] = "failed"]
    /\ UNCHANGED <<table, ended, user, open, inbox, handled, running>>

\* The user closes the form. Discord doesn't tell the bot.
Close(u) ==
    /\ open[u] # None /\ open' = [open EXCEPT ![u] = None]
    /\ UNCHANGED <<table, ended, request, user, inbox, handled, running>>

\* The user submits the form. People are slower than the answer to the request.
Submit(u) ==
    /\ open[u] # None /\ request[open[u]] \notin {"sent", "applied"} /\ inbox[u] = None
    /\ inbox' = [inbox EXCEPT ![u] = open[u]]
    /\ open' = [open EXCEPT ![u] = None]
    /\ UNCHANGED <<table, ended, request, user, handled, running>>

\* ViewStore.dispatch_modal and Modal._dispatch_submit.
Dispatch(u) ==
    /\ inbox[u] # None /\ inbox' = [inbox EXCEPT ![u] = None]
    /\ LET f == table[u]
       IN  IF f = None THEN UNCHANGED <<handled, running>>
           ELSE /\ handled' = [handled EXCEPT ![f] = @ \cup {u}]
                /\ running' = [running EXCEPT ![f] = TRUE]
    /\ UNCHANGED <<table, ended, request, user, open>>

\* ViewStore.remove_view.
Remove(f) == table' = [u \in Users |->
    IF /\ request[f] = "done"          \* The view was stored, so there is a `__cancel_callback`.
       /\ u \in Entry(user[f])
       /\ table[u] = f \/ ~Fix("EndTakesOthers")
    THEN None ELSE table[u]]

\* Modal._scheduled_task calls stop() after on_submit.
FinishSubmit(f) ==
    /\ running[f] /\ running' = [running EXCEPT ![f] = FALSE]
    /\ ended' = [ended EXCEPT ![f] = TRUE]
    /\ IF ended[f] THEN UNCHANGED table ELSE Remove(f)
    /\ UNCHANGED <<request, user, open, inbox, handled>>

\* The modal times out, or the app stops it, at any time.
End(f) ==
    /\ ~ended[f] /\ ended' = [ended EXCEPT ![f] = TRUE]
    /\ Remove(f)
    /\ UNCHANGED <<request, user, open, inbox, handled, running>>

Next ==
    \/ \E f \in Modals : Send(f) \/ Apply(f) \/ Answer(f) \/ Raise(f) \/ FinishSubmit(f) \/ End(f)
    \/ \E u \in Users : Close(u) \/ Submit(u) \/ Dispatch(u)

\* Requests end, the gateway delivers, and `on_submit` returns. No user has to do anything.
Fairness ==
    /\ \A f \in Modals : WF_vars(Apply(f)) /\ WF_vars(Answer(f)) /\ WF_vars(FinishSubmit(f))
    /\ \A u \in Users : WF_vars(Dispatch(u))

Spec == Init /\ [][Next]_vars /\ Fairness

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

TypeOK ==
    /\ table \in [Users -> Modals \cup {None}]
    /\ open \in [Users -> Modals \cup {None}]
    /\ handled \in [Modals -> SUBSET Users]

\* If a form is on a user's screen, or submitted, and its modal is still going, then the submission
\* reaches that modal. The bot must have got the answer to send_modal.
SubmissionReachesModal == \A u \in Users : \A f \in {open[u], inbox[u]} \ {None} :
    ~ended[f] /\ request[f] = "done" => table[u] = f

\* A modal gets submissions only from the user it was sent to.
OnlyOwnUser == \A f \in Modals : handled[f] \subseteq {user[f]}

\* Nothing of a modal is in the store once it has ended.
NothingLeft == \A f \in Modals, u \in Users : ended[f] => table[u] # f

\* A submission is handled in the end, unless the modal ended or the bot never knew that it opened.
SubmissionHandled == \A u \in Users, f \in Modals :
    inbox[u] = f /\ request[f] = "done" ~> u \in handled[f] \/ ended[f]
=============================================================================
