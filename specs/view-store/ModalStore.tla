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
(* One event-loop thread. An action is one run of Python code without a    *)
(* suspending `await`.                                                     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    Modals,     \* Modal objects. All have the same custom_id: others never meet in the table.
    Users,
    Fixed,      \* Names of the bugs treated as fixed.
    Mutant      \* A mistake made on purpose, to see a property fail. "" is none.
CONSTANTS
    None,
    Anyone,     \* The table entry for submissions of any user.
    Old         \* A form from before the bot started, or from another copy of the modal.

Fix(b) == b \in Fixed
Entries == Users \cup {Anyone}

VARIABLES
    table,      \* table[e]: `_modals`. Without the fix there is one entry, so all of these are equal.
    storedAt,   \* storedAt[f]: the entries that f was stored at. Empty: no `__cancel_callback`.
    ended,      \* ended[f]: stopped or timed out.
    request,    \* request[f][u]: f's send_modal to u: "none", "sent", "applied", "done", "failed".
    open,       \* open[u]: the form on u's screen. Discord shows one at a time.
    inbox,      \* inbox[u]: a submission by u that the bot hasn't handled.
    running,    \* running[f]: `on_submit` is running.
    \* Bookkeeping for the properties.
    handled,    \* handled[f]: the users whose submissions f got.
    added,      \* added[f]: f was added for everyone.
    everyone    \* The last modal added for everyone, until it ends.

vars == <<table, storedAt, ended, request, open, inbox, running, handled, added, everyone>>

\* The entries that change when a modal is stored for e.
Shared(e) == IF Fix("ModalCrossUser") THEN {e} ELSE Entries

Init ==
    /\ table = [e \in Entries |-> None]
    /\ storedAt = [f \in Modals |-> {}]
    /\ ended = [f \in Modals |-> FALSE]
    /\ request = [f \in Modals |-> [u \in Users |-> "none"]]
    /\ open \in [Users -> {None, Old}]
    /\ inbox = [u \in Users |-> None]
    /\ running = [f \in Modals |-> FALSE]
    /\ handled = [f \in Modals |-> {}]
    /\ added = [f \in Modals |-> FALSE]
    /\ everyone = None

InFlight(f, u) == request[f][u] \in {"sent", "applied"}

\* ViewStore.add_modal in the fix, the modal part of ViewStore.add_view today.
Store(f, e) ==
    /\ table' = [x \in Entries |-> IF x \in Shared(e) THEN f ELSE table[x]]
    /\ storedAt' = [storedAt EXCEPT ![f] = IF Mutant = "OneEntry" THEN Shared(e) ELSE @ \cup Shared(e)]

\* Client.add_view(modal).
Add(f) ==
    /\ ~ended[f] /\ ~added[f]
    /\ added' = [added EXCEPT ![f] = TRUE] /\ everyone' = f
    /\ Store(f, Anyone)
    /\ UNCHANGED <<ended, request, open, inbox, running, handled>>

\* InteractionResponse.send_modal, up to the request. It answers a click or command of the user, who
\* can't click anything while a form is on screen. The gateway delivers a user's actions in order.
\* One modal object may be sent to several users.
Send(f, u) ==
    /\ ~ended[f] /\ request[f][u] = "none"
    /\ open[u] = None /\ inbox[u] = None
    /\ \A g \in Modals : ~InFlight(g, u)
    /\ request' = [request EXCEPT ![f][u] = "sent"]
    /\ UNCHANGED <<table, storedAt, ended, open, inbox, running, handled, added, everyone>>

\* Discord opens the form on the user's screen.
Apply(f, u) ==
    /\ request[f][u] = "sent" /\ request' = [request EXCEPT ![f][u] = "applied"]
    /\ open' = [open EXCEPT ![u] = f]
    /\ UNCHANGED <<table, storedAt, ended, inbox, running, handled, added, everyone>>

\* The answer: `if not modal.is_finished():` store the modal.
Answer(f, u) ==
    /\ request[f][u] = "applied" /\ request' = [request EXCEPT ![f][u] = "done"]
    /\ IF ended[f] THEN UNCHANGED <<table, storedAt>> ELSE Store(f, u)
    /\ UNCHANGED <<ended, open, inbox, running, handled, added, everyone>>

\* The request raises. The bot can't know whether the form opened.
Raise(f, u) ==
    /\ InFlight(f, u) /\ request' = [request EXCEPT ![f][u] = "failed"]
    /\ UNCHANGED <<table, storedAt, ended, open, inbox, running, handled, added, everyone>>

\* The user closes the form. Discord doesn't tell the bot.
Close(u) ==
    /\ open[u] # None /\ open' = [open EXCEPT ![u] = None]
    /\ UNCHANGED <<table, storedAt, ended, request, inbox, running, handled, added, everyone>>

\* The user submits the form. People are slower than the answer to the request.
Submit(u) ==
    /\ open[u] # None /\ inbox[u] = None /\ \A f \in Modals : ~InFlight(f, u)
    /\ inbox' = [inbox EXCEPT ![u] = open[u]]
    /\ open' = [open EXCEPT ![u] = None]
    /\ UNCHANGED <<table, storedAt, ended, request, running, handled, added, everyone>>

Lookup(u) == IF table[u] # None THEN table[u] ELSE table[Anyone]

\* ViewStore.dispatch_modal and Modal._dispatch_submit.
Dispatch(u) ==
    /\ inbox[u] # None /\ inbox' = [inbox EXCEPT ![u] = None]
    /\ LET f == Lookup(u)
       IN  IF f = None THEN UNCHANGED <<handled, running>>
           ELSE /\ handled' = [handled EXCEPT ![f] = @ \cup {u}]
                /\ running' = [running EXCEPT ![f] = TRUE]
    /\ UNCHANGED <<table, storedAt, ended, request, open, added, everyone>>

\* BaseView.stop or _dispatch_timeout, and ViewStore.remove_view.
Finish(f) ==
    /\ ended' = [ended EXCEPT ![f] = TRUE]
    /\ table' = [e \in Entries |->
          IF e \in storedAt[f] /\ (table[e] = f \/ ~Fix("EndTakesOthers")) THEN None ELSE table[e]]
    /\ storedAt' = [storedAt EXCEPT ![f] = {}]
    /\ everyone' = IF everyone = f THEN None ELSE everyone

\* Modal._scheduled_task calls stop() after on_submit.
FinishSubmit(f) ==
    /\ running[f] /\ running' = [running EXCEPT ![f] = FALSE]
    /\ Finish(f)
    /\ UNCHANGED <<request, open, inbox, handled, added>>

\* The modal times out, or the app stops it, at any time.
End(f) ==
    /\ ~ended[f] /\ Finish(f)
    /\ UNCHANGED <<request, open, inbox, running, handled, added>>

Next ==
    \/ \E f \in Modals, u \in Users : Send(f, u) \/ Apply(f, u) \/ Answer(f, u) \/ Raise(f, u)
    \/ \E f \in Modals : Add(f) \/ FinishSubmit(f) \/ End(f)
    \/ \E u \in Users : Close(u) \/ Submit(u) \/ Dispatch(u)

\* Requests end, the gateway delivers, and `on_submit` returns. No user has to do anything.
Fairness ==
    /\ \A f \in Modals, u \in Users : WF_vars(Apply(f, u)) /\ WF_vars(Answer(f, u))
    /\ \A f \in Modals : WF_vars(FinishSubmit(f))
    /\ \A u \in Users : WF_vars(Dispatch(u))

Spec == Init /\ [][Next]_vars /\ Fairness

\* Only for configs without liveness properties.
Symmetry == Permutations(Modals) \cup Permutations(Users)

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

TypeOK ==
    /\ table \in [Entries -> Modals \cup {None}]
    /\ storedAt \in [Modals -> SUBSET Entries]
    /\ open \in [Users -> Modals \cup {None, Old}] /\ inbox \in [Users -> Modals \cup {None, Old}]
    /\ handled \in [Modals -> SUBSET Users]
    /\ everyone \in Modals \cup {None}

\* The forms of u that are on screen or submitted.
Forms(u) == {open[u], inbox[u]} \ {None}

\* If a form is on a user's screen, or submitted, and its modal is still going, then the submission
\* reaches that modal. The bot must have got the answer to send_modal.
SubmissionReachesModal == \A u \in Users : \A f \in Forms(u) \ {Old} :
    ~ended[f] /\ request[f][u] = "done" => Lookup(u) = f

\* The submission of an old form reaches the modal that was added for everyone.
OldFormReachesEveryone == \A u \in Users : Old \in Forms(u) /\ everyone # None => Lookup(u) = everyone

\* A modal gets submissions only from users it was sent to, unless it was added for everyone.
OnlyOwnUser == \A f \in Modals : handled[f] \subseteq
    IF added[f] THEN Users ELSE {u \in Users : request[f][u] # "none"}

\* Nothing of a modal is in the store once it has ended.
NothingLeft == \A f \in Modals, e \in Entries : ended[f] => table[e] # f

\* A submission is handled in the end, unless the modal ended or the bot never knew that it opened.
SubmissionHandled == \A u \in Users, f \in Modals :
    inbox[u] = f /\ request[f][u] = "done" ~> u \in handled[f] \/ ended[f]
=============================================================================
