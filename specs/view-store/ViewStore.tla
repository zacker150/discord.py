----------------------------- MODULE ViewStore -----------------------------
(***************************************************************************)
(* Which view answers a click on which message.                            *)
(*                                                                         *)
(* discord/ui/view.py `ViewStore` keeps three tables: the buttons of each  *)
(* message, the one view per message whose buttons follow the message's    *)
(* updates, and the classes that answer "dynamic" buttons. Views enter the *)
(* tables after a message was sent or edited, and leave when they end.     *)
(*                                                                         *)
(* All of this runs on one event-loop thread. An action below is one run   *)
(* of Python code without a suspending `await`. Every request is several   *)
(* actions: start, Discord applies it, the answer arrives (or an error).   *)
(* How and when a view ends is in ViewLife.tla. Modals are in              *)
(* ModalStore.tla.                                                         *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Views,      \* View objects.
    Msgs,       \* Messages.
    OldMsgs,    \* The messages that were sent before the bot started. Subset of Msgs.
    Ids,        \* The custom_ids of ordinary buttons. Views may share them.
    Contents,   \* The sets of buttons a view may be given. Subsets of Ids \cup {Dyn}.
    MaxSteps,   \* How many sends, edits and add_view calls there are in total.
    MaxFaults,  \* How many requests fail.
    Fixed,      \* Names of the bugs treated as fixed.
    Mutant      \* A mistake made on purpose, to see a property fail. "" is none.

CONSTANTS None, Dyn, NoMsg   \* No view; a dynamic button; the table for views without a message.

Keys   == Ids \cup {Dyn}
Places == Msgs \cup {NoMsg}
Fix(b) == b \in Fixed

VARIABLES
    \* The library's state.
    items,      \* items[v]: the buttons the view has now.
    pinned,     \* A view with a dynamic button ended, and its message had no ordinary buttons. The class
                \* then stays for good: `_dynamic_item_uses` in the fix.
    look,       \* look[v]: which version of the labels, `disabled` etc. the view's buttons have now.
    store,      \* store[p][k]: `_views`: the view whose button answers k on p.
    synced,     \* synced[m]: `_synced_message_views`.
    dynOn,      \* Whether the dynamic class is in `_dynamic_items`.
    listening,  \* listening[v]: `__cancel_callback` is set.
    cacheKey,   \* cacheKey[v]: `_cache_key`.
    kept,       \* kept[v][p]: the buttons that the view remembers having stored for p: `__snapshot`.
    op,         \* op[m]: the requests in flight for m, seen from the Python that awaits them. Each one is
                \* known by its `look`, which no two share. Edits of one message may overlap.
    \* The world.
    appReg,     \* The app called `Client.add_dynamic_items` for the class.
    ended,      \* ended[v]: the view was stopped or timed out.
    shown,      \* shown[m]: what users see: the view it came from, the buttons, their look.
    reply,      \* reply[m]: the message answers an interaction, so its updates have an `interaction` field.
    updates,    \* updates[m]: the MESSAGE_UPDATE events on their way.
    \* Bookkeeping for the properties.
    latest,     \* latest[k]: the last view added without a message for k, until it ends or drops k.
    last,       \* last[m]: how the last request for m to end did so: "ok" or "failed".
    newest,     \* newest[m], applied[m], answered[m]: the last request for m that started, that Discord
    applied,    \* applied, and whose answer arrived. A request can raise although Discord applied it, and
    answered,   \* overlapping requests can be applied or answered in another order.
    shared,     \* shared[v]: the view was on several messages, which may differ.
    n, faults

lib   == <<items, look, store, synced, dynOn, pinned, listening, cacheKey, kept, op>>
world == <<appReg, ended, shown, reply, updates>>
vars  == <<items, look, store, synced, dynOn, pinned, listening, cacheKey, kept, op,
           appReg, ended, shown, reply, updates, latest, last, newest, applied, answered, shared, n, faults>>

Nothing == [view |-> None, keys |-> {}, look |-> 0]
Busy(m) == op[m] # {}
Exists(m) == m \in OldMsgs \/ shown[m] # Nothing
InFlight(v) == \E m \in Msgs : \E o \in op[m] : o.view = v

Init ==
    /\ items = [v \in Views |-> {}]
    /\ look = [v \in Views |-> 0]
    /\ store = [p \in Places |-> [k \in Ids |-> None]]
    /\ synced = [m \in Msgs |-> None]
    /\ appReg \in BOOLEAN
    /\ dynOn = appReg
    /\ pinned = FALSE
    /\ listening = [v \in Views |-> FALSE]
    /\ cacheKey = [v \in Views |-> NoMsg]
    /\ kept = [v \in Views |-> [p \in Places |-> {}]]
    /\ op = [m \in Msgs |-> {}]
    /\ ended = [v \in Views |-> FALSE]
    /\ shown = [m \in Msgs |-> IF m \in OldMsgs THEN [view |-> None, keys |-> Ids, look |-> 0] ELSE Nothing]
    /\ reply = [m \in Msgs |-> FALSE]
    /\ updates = [m \in Msgs |-> <<>>]
    /\ latest = [k \in Ids |-> None]
    /\ last = [m \in Msgs |-> "ok"]
    /\ newest = [m \in Msgs |-> 0] /\ applied = [m \in Msgs |-> 0] /\ answered = [m \in Msgs |-> 0]
    /\ shared = [v \in Views |-> FALSE]
    /\ n = 0
    /\ faults = 0

(***************************************************************************)
(* The store's own functions.                                              *)
(***************************************************************************)

\* Whether the class must stay: the app registered it, a view that is still going uses it, or it is
\* pinned. `without` is the view that is leaving. The fix counts the uses instead of listing views.
DynNeeded(k, without, pin) ==
    \/ appReg \/ pin
    \/ \E v \in Views \ {without}, p \in Places : ~ended[v] /\ Dyn \in k[v][p]

\* ViewStore.add_view, for a view that isn't a modal. `buttons` is what the view has now. `track`:
\* the view may follow the message's updates.
AddView(v, p, buttons, track) ==
    LET ids  == buttons \ {Dyn}
        \* `_get_snapshot_diff` compares with the last call, whichever message that was for.
        old  == IF Fix("OneMessageRemembered") THEN kept[v][p] ELSE UNION {kept[v][q] : q \in Places}
        gone == old \ buttons
        kept1 == IF Fix("OneMessageRemembered")
                 THEN [kept EXCEPT ![v][p] = buttons]
                 ELSE [kept EXCEPT ![v] = [q \in Places |-> IF q = p THEN buttons ELSE {}]]
        on1  == dynOn \/ Dyn \in buttons
    IN  /\ store' = [store EXCEPT ![p] = [k \in Ids |->
                        IF k \in ids THEN v
                        ELSE IF k \in gone /\ (@[k] = v \/ ~Fix("EndTakesOthers")) THEN None
                        ELSE @[k]]]
        /\ kept' = kept1
        /\ dynOn' = IF Dyn \notin gone THEN on1
                    ELSE IF Fix("SharedDynamic") THEN DynNeeded(kept1, None, pinned)
                    ELSE FALSE
        /\ cacheKey' = IF Fix("OneMessageRemembered") THEN cacheKey ELSE [cacheKey EXCEPT ![v] = p]
        /\ pinned' = pinned
        /\ listening' = [listening EXCEPT ![v] = TRUE]   \* _start_listening_from_store
        /\ synced' = IF p \in Msgs /\ ids # {} /\ track THEN [synced EXCEPT ![p] = v] ELSE synced

\* ViewStore.remove_view, for a view that isn't a modal.
RemoveView(v) ==
    LET places == IF Fix("OneMessageRemembered") THEN {p \in Places : kept[v][p] # {}} ELSE {cacheKey[v]}
        untrack == IF Fix("OneMessageRemembered") THEN places \cup {m \in Msgs : synced[m] = v} ELSE places
        \* `if dispatch_info and snapshot`: if the message has no ordinary buttons, the dynamic ones are
        \* skipped, and go on answering after the view has ended.
        others(p) == \E k \in Ids : store[p][k] # None
        release == \E p \in places : Dyn \in kept[v][p] /\ others(p)
        pin == pinned \/ \E p \in places : Dyn \in kept[v][p] /\ ~others(p)
    IN  /\ store' = [p \in Places |-> [k \in Ids |->
                        IF p \in places /\ k \in kept[v][p] /\ (store[p][k] = v \/ ~Fix("EndTakesOthers"))
                        THEN None ELSE store[p][k]]]
        /\ synced' = [m \in Msgs |->
                        IF m \in untrack /\ (synced[m] = v \/ ~Fix("EndTakesOthers"))
                        THEN None ELSE synced[m]]
        /\ dynOn' = IF ~release THEN dynOn
                    ELSE IF Mutant = "KeepClass" THEN TRUE
                    ELSE IF Fix("SharedDynamic") THEN DynNeeded(kept, v, pin)
                    ELSE FALSE
        /\ pinned' = pin
        /\ kept' = [kept EXCEPT ![v] = [p \in Places |-> {}]]
        /\ listening' = [listening EXCEPT ![v] = FALSE]

\* The table lookup in ViewStore.dispatch_view.
Lookup(m, k) == IF store[m][k] # None THEN store[m][k] ELSE store[NoMsg][k]

(***************************************************************************)
(* The callers.                                                            *)
(***************************************************************************)

\* The app gives the view its buttons in the same step in which it starts the request: nothing
\* suspends between changing a view and the request reading it.
Give(v, buttons) ==
    /\ buttons = items[v] \/ ~InFlight(v)
    /\ items' = [items EXCEPT ![v] = buttons]
    /\ look' = [look EXCEPT ![v] = n + 1]

\* The view is on another message as well, or on its way there.
UsedElsewhere(v, m) == \E o \in Msgs \ {m} : shown[o].view = v \/ \E x \in op[o] : x.view = v
NoteUse(v, m) == shared' = [shared EXCEPT ![v] = @ \/ UsedElsewhere(v, m)]

\* Messageable.send, ForumChannel.create_thread, Webhook.send, InteractionResponse.send_message. `named`:
\* the answer says which message it is. That of a webhook doesn't if the request didn't ask it to wait, and
\* Discord calls the field of a response's answer optional.
StartSend(m, v, buttons, isReply, named) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ ~Exists(m) /\ ~Busy(m) /\ ~ended[v]
    /\ Give(v, buttons)
    /\ op' = [op EXCEPT ![m] = {[phase |-> "sent", kind |-> "send", view |-> v, keys |-> buttons,
                                 look |-> n + 1, guard |-> FALSE, named |-> named]}]
    /\ newest' = [newest EXCEPT ![m] = n + 1]
    /\ reply' = [reply EXCEPT ![m] = isReply]
    /\ NoteUse(v, m)
    /\ UNCHANGED <<store, synced, dynOn, pinned, listening, cacheKey, kept, appReg, ended, shown, updates,
                   latest, last, applied, answered, faults>>

\* "guarded" is Message.edit, PartialMessage.edit and InteractionResponse.edit_message, which call
\* `prevent_view_updates_for` first. "unguarded" is Interaction.edit_original_response and
\* Webhook.edit_message, which don't. v = None is `view=None`. Another edit may be in flight, for example
\* because two users clicked at almost the same time. The fix counts the guarded edits in flight.
StartEdit(m, v, buttons, route) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ Exists(m) /\ \A o \in op[m] : o.kind = "edit"
    /\ IF v = None THEN buttons = {} /\ UNCHANGED <<items, look, shared>>
                   ELSE ~ended[v] /\ Give(v, buttons) /\ NoteUse(v, m)
    /\ LET guard == route = "guarded" \/ Fix("UnguardedEdit")
       IN  /\ synced' = IF guard THEN [synced EXCEPT ![m] = None] ELSE synced
           /\ op' = [op EXCEPT ![m] = @ \cup {[phase |-> "sent", kind |-> "edit", view |-> v, keys |-> buttons,
                                               look |-> n + 1, guard |-> guard, named |-> TRUE]}]
    /\ newest' = [newest EXCEPT ![m] = n + 1]
    /\ UNCHANGED <<store, dynOn, pinned, listening, cacheKey, kept, appReg, ended, shown, reply, updates,
                   latest, last, applied, answered, faults>>

\* Discord does what the request asks, and tells the gateway about an edit.
Apply(m, o) ==
    /\ o \in op[m] /\ o.phase = "sent"
    /\ LET now == [view |-> o.view, keys |-> o.keys, look |-> o.look]
       IN  /\ shown' = [shown EXCEPT ![m] = now]
           /\ updates' = IF o.kind = "edit" THEN [updates EXCEPT ![m] = Append(@, now)] ELSE updates
    /\ op' = [op EXCEPT ![m] = (@ \ {o}) \cup {[o EXCEPT !.phase = "applied"]}]
    /\ applied' = [applied EXCEPT ![m] = o.look]
    /\ UNCHANGED <<items, look, store, synced, dynOn, pinned, listening, cacheKey, kept, appReg, ended,
                   reply, latest, last, newest, answered, shared, n, faults>>

\* The answer arrives: `if view and not view.is_finished() and view.is_dispatchable(): store_view(...)`.
\* Today, a view whose message isn't named is stored like one that Client.add_view added for all messages.
Answer(m, o) ==
    /\ o \in op[m] /\ o.phase = "applied"
    /\ LET v == o.view
           others == \E x \in op[m] \ {o} : x.guard
       IN  IF v # None /\ ~ended[v] /\ items[v] # {}
           THEN AddView(v, IF o.named THEN m ELSE NoMsg, items[v], ~others \/ ~Fix("OverlappingEdits"))
           ELSE UNCHANGED <<store, synced, dynOn, pinned, listening, cacheKey, kept>>
    /\ op' = [op EXCEPT ![m] = @ \ {o}]
    /\ last' = [last EXCEPT ![m] = "ok"]
    /\ answered' = [answered EXCEPT ![m] = o.look]
    /\ UNCHANGED <<items, look, appReg, ended, shown, reply, updates, latest, newest, applied, shared,
                   n, faults>>

\* The awaited request raises: refused by Discord ("sent"), or cancelled or cut off after Discord
\* had applied it ("applied"). Nothing follows the message's updates then.
Raise(m, o) ==
    /\ faults < MaxFaults /\ faults' = faults + 1
    /\ o \in op[m]
    /\ op' = [op EXCEPT ![m] = @ \ {o}]
    /\ last' = [last EXCEPT ![m] = "failed"]
    /\ UNCHANGED <<items, look, store, synced, dynOn, pinned, listening, cacheKey, kept, appReg, ended,
                   shown, reply, updates, latest, newest, applied, answered, shared, n>>

\* Client.add_view(view, message_id=...): for all messages, or for one sent before the bot started.
AddPersistent(v, p, buttons) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ buttons # {} /\ ~ended[v]
    /\ p = NoMsg \/ (p \in OldMsgs /\ shown[p].view = None /\ shown[p].keys \subseteq buttons /\ ~Busy(p))
    /\ buttons = items[v] \/ ~InFlight(v)
    /\ items' = [items EXCEPT ![v] = buttons]
    /\ AddView(v, p, buttons, TRUE)
    /\ shown' = IF p = NoMsg THEN shown ELSE [shown EXCEPT ![p].view = v, ![p].look = look[v]]
    /\ latest' = IF p # NoMsg THEN latest
                 ELSE [k \in Ids |-> IF k \in buttons THEN v ELSE IF latest[k] = v THEN None ELSE latest[k]]
    /\ IF p = NoMsg THEN shared' = shared ELSE NoteUse(v, p)
    /\ UNCHANGED <<look, op, appReg, ended, reply, updates, last, newest, applied, answered, faults>>

\* BaseView.stop or BaseView._dispatch_timeout, at any time, also while a request is in flight. The end
\* of a view that was never used changes nothing, so it's left out.
End(v) ==
    /\ ~ended[v] /\ (listening[v] \/ InFlight(v) \/ \E m \in Msgs : shown[m].view = v)
    /\ ended' = [ended EXCEPT ![v] = TRUE]
    /\ IF listening[v] THEN RemoveView(v)
                       ELSE UNCHANGED <<store, synced, dynOn, pinned, kept, listening>>
    /\ latest' = [k \in Ids |-> IF latest[k] = v THEN None ELSE latest[k]]
    /\ UNCHANGED <<items, look, cacheKey, op, appReg, shown, reply, updates, last, newest, applied, answered,
                   shared, n, faults>>

\* ConnectionState.parse_message_update, ViewStore.update_from_message and BaseView._refresh. For a
\* reply to an interaction, the tables are searched for the interaction's id, which is never in them.
Update(m) ==
    /\ updates[m] # <<>>
    /\ updates' = [updates EXCEPT ![m] = Tail(@)]
    /\ LET v == synced[m]
           new == Head(updates[m])
       IN  IF v # None /\ (~reply[m] \/ Fix("CommandReplyUntracked")) /\ new.keys \cap items[v] \cap Ids # {}
           THEN look' = [look EXCEPT ![v] = new.look]
           ELSE look' = look
    /\ UNCHANGED <<items, store, synced, dynOn, pinned, listening, cacheKey, kept, op, appReg, ended,
                   shown, reply, latest, last, newest, applied, answered, shared, n, faults>>

\* Another program that uses the same bot account changes the look of the message's buttons.
OutsideEdit(m) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ ~Busy(m) /\ shown[m].view # None /\ shown[m].keys # {}
    /\ shown' = [shown EXCEPT ![m].look = n + 1]
    /\ updates' = [updates EXCEPT ![m] = Append(@, shown'[m])]
    /\ UNCHANGED <<lib, appReg, ended, reply, latest, last, newest, applied, answered, shared, faults>>

Next ==
    \/ \E m \in Msgs :
          \/ \E b \in Contents, v \in Views, r \in BOOLEAN, named \in {TRUE, Fix("NoMessageId")} :
                StartSend(m, v, b, r, named)
          \/ \E b \in Contents \cup {{}}, v \in Views \cup {None}, r \in {"guarded", "unguarded"} :
                StartEdit(m, v, b, r)
          \/ \E o \in op[m] : Apply(m, o) \/ Answer(m, o) \/ Raise(m, o)
          \/ Update(m) \/ OutsideEdit(m)
    \/ \E v \in Views :
          \/ End(v)
          \/ \E p \in OldMsgs \cup {NoMsg}, b \in Contents : AddPersistent(v, p, b)

\* Discord answers requests and delivers updates in the end. Nothing else has to happen.
Fairness == \A m \in Msgs :
    /\ WF_vars(\E o \in op[m] : Apply(m, o)) /\ WF_vars(\E o \in op[m] : Answer(m, o))
    /\ WF_vars(Update(m))

Spec == Init /\ [][Next]_vars /\ Fairness

\* Only for configs without liveness properties. Old messages must be all or none of Msgs.
Symmetry == Permutations(Views) \cup Permutations(Msgs)

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

TypeOK ==
    /\ items \in [Views -> SUBSET Keys]
    /\ look \in [Views -> 0..MaxSteps]
    /\ store \in [Places -> [Ids -> Views \cup {None}]]
    /\ synced \in [Msgs -> Views \cup {None}]
    /\ dynOn \in BOOLEAN /\ pinned \in BOOLEAN /\ appReg \in BOOLEAN
    /\ listening \in [Views -> BOOLEAN] /\ ended \in [Views -> BOOLEAN]
    /\ cacheKey \in [Views -> Places]
    /\ kept \in [Views -> [Places -> SUBSET Keys]]
    /\ \A m \in Msgs : shown[m].view \in Views \cup {None}
    /\ latest \in [Ids -> Views \cup {None}]

\* m shows a view that is still going, and that was the last thing the bot heard about m.
Live(m) == LET v == shown[m].view IN v # None /\ ~ended[v] /\ ~Busy(m) /\ answered[m] = applied[m]

\* The ordinary buttons that m shows and that are still in the view.
Buttons(m) == shown[m].keys \cap items[shown[m].view] \cap Ids

\* A click on a button of a view that is still going reaches that view, unless the app has taken the
\* button out of the view.
ClickReachesView == \A m \in Msgs : Live(m) => \A k \in Buttons(m) : Lookup(m, k) = shown[m].view

\* The same for a dynamic button. A class that the app registered always answers.
DynamicClickAnswered ==
    /\ appReg => dynOn
    /\ \A m \in Msgs : Live(m) /\ Dyn \in shown[m].keys \cap items[shown[m].view] => dynOn

\* A view that was added without a message keeps its buttons until it ends or another such view
\* takes them.
PersistentViewKept == \A k \in Ids : latest[k] # None => store[NoMsg][k] = latest[k]

\* Nothing of a view is in the store once it has ended.
NothingLeft == \A v \in Views : ended[v] =>
    /\ \A p \in Places, k \in Ids : store[p][k] # v
    /\ \A m \in Msgs : synced[m] # v

\* A dynamic class stays only as long as something needs it, or for good if it is pinned.
ClassGoesWithLastView == dynOn => DynNeeded(kept, None, pinned)

\* The view that a message shows is the one that follows the message's updates.
ViewFollowsMessage ==
    \A m \in Msgs : Live(m) /\ last[m] = "ok" /\ Buttons(m) # {} => synced[m] = shown[m].view

\* The step that handles an update of m.
Handles(m) == Len(updates'[m]) < Len(updates[m])

\* While a message is being edited, its earlier updates don't undo what the app did to the view.
EditNotUndone ==
    [][\A m \in Msgs : \A o \in op[m] : o.view # None /\ Handles(m) => look'[o.view] = look[o.view]]_vars

\* The answers to overlapping edits arrived in another order than Discord applied them. A known limit.
Crossed(m) == ~Busy(m) /\ last[m] = "ok" /\ answered[m] # applied[m]

\* An update of a message only changes the view that the message shows.
UpdateHitsShownView ==
    [][\A m \in Msgs, v \in Views :
        Handles(m) /\ look'[v] # look[v] => shown[m].view = v \/ Crossed(m)]_vars

\* Once things settle, a view that was only ever on one message looks like that message, unless the
\* last request for the message failed, or overlapping requests were applied in another order.
LookSettles ==
    <>[](\A m \in Msgs : Live(m) /\ last[m] = "ok" /\ newest[m] = answered[m] /\ ~shared[shown[m].view] /\ Buttons(m) # {}
            => look[shown[m].view] = shown[m].look)

(***************************************************************************)
(* Known limits: these don't hold, with or without the fixes.              *)
(***************************************************************************)

\* A dynamic button on its own stops answering when its view ends.
LimitDynamicEnds == dynOn => DynNeeded(kept, None, FALSE)

\* A view follows its message also after an edit that Discord refused.
LimitFollowsAfterRefusal == \A m \in Msgs : Live(m) /\ Buttons(m) # {} => synced[m] = shown[m].view

\* Clicks reach the view that a message shows, whatever the order of the answers.
LimitAnyOrder == \A m \in Msgs :
    LET v == shown[m].view
    IN  v # None /\ ~Busy(m) /\ last[m] = "ok" => ended[v] \/ \A k \in Buttons(m) : Lookup(m, k) = v
=============================================================================
