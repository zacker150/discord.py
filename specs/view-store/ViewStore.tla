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
    Fixed       \* Names of the bugs treated as fixed.

CONSTANTS None, Dyn, NoMsg   \* No view; a dynamic button; the table for views without a message.

Keys   == Ids \cup {Dyn}
Places == Msgs \cup {NoMsg}
Fix(b) == b \in Fixed

VARIABLES
    \* The library's state.
    items,      \* items[v]: the buttons the view has now.
    look,       \* look[v]: which version of the labels, `disabled` etc. the view's buttons have now.
    store,      \* store[p][k]: `_views`: the view whose button answers k on p.
    synced,     \* synced[m]: `_synced_message_views`.
    dynOn,      \* Whether the dynamic class is in `_dynamic_items`.
    listening,  \* listening[v]: `__cancel_callback` is set.
    cacheKey,   \* cacheKey[v]: `_cache_key`.
    kept,       \* kept[v][p]: the buttons that the view remembers having stored for p: `__snapshot`.
    op,         \* op[m]: the request in flight for m, seen from the Python that awaits it.
    \* The world.
    appReg,     \* The app called `Client.add_dynamic_items` for the class.
    ended,      \* ended[v]: the view was stopped or timed out.
    shown,      \* shown[m]: what users see: the view it came from, the buttons, their look.
    reply,      \* reply[m]: the message answers a command, so its updates have an `interaction` field.
    updates,    \* updates[m]: the MESSAGE_UPDATE events on their way.
    \* Bookkeeping for the properties.
    latest,     \* latest[k]: the last view added without a message for k, until it ends or drops k.
    unknown,    \* unknown[m]: a request raised although Discord applied it, so the bot can't know.
    apart,      \* apart[v]: why the view's look may differ from its message's: "failed", the last request
                \* that involved it raised; "shared", it was on several messages, which may differ; or "no".
    n, faults

lib   == <<items, look, store, synced, dynOn, listening, cacheKey, kept, op>>
world == <<appReg, ended, shown, reply, updates>>
vars  == <<items, look, store, synced, dynOn, listening, cacheKey, kept, op,
           appReg, ended, shown, reply, updates, latest, unknown, apart, n, faults>>

Idle    == [phase |-> "idle"]
Nothing == [view |-> None, keys |-> {}, look |-> 0]
Busy(m) == op[m] # Idle
Exists(m) == m \in OldMsgs \/ shown[m] # Nothing \/ unknown[m]
InFlight(v) == \E m \in Msgs : Busy(m) /\ op[m].view = v

Init ==
    /\ items = [v \in Views |-> {}]
    /\ look = [v \in Views |-> 0]
    /\ store = [p \in Places |-> [k \in Ids |-> None]]
    /\ synced = [m \in Msgs |-> None]
    /\ appReg \in BOOLEAN
    /\ dynOn = appReg
    /\ listening = [v \in Views |-> FALSE]
    /\ cacheKey = [v \in Views |-> NoMsg]
    /\ kept = [v \in Views |-> [p \in Places |-> {}]]
    /\ op = [m \in Msgs |-> Idle]
    /\ ended = [v \in Views |-> FALSE]
    /\ shown = [m \in Msgs |-> IF m \in OldMsgs THEN [view |-> None, keys |-> Ids, look |-> 0] ELSE Nothing]
    /\ reply = [m \in Msgs |-> FALSE]
    /\ updates = [m \in Msgs |-> <<>>]
    /\ latest = [k \in Ids |-> None]
    /\ unknown = [m \in Msgs |-> FALSE]
    /\ apart = [v \in Views |-> "no"]
    /\ n = 0
    /\ faults = 0

(***************************************************************************)
(* The store's own functions.                                              *)
(***************************************************************************)

\* Whether the class must stay: the app registered it, or a view that is still going uses it.
\* The fix keeps a count of views per class. `without` is the view that is leaving.
DynNeeded(k, without) ==
    \/ appReg
    \/ \E v \in Views \ {without}, p \in Places : ~ended[v] /\ Dyn \in k[v][p]

\* ViewStore.add_view, for a view that isn't a modal. `buttons` is what the view has now.
AddView(v, p, buttons) ==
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
                    ELSE IF Fix("SharedDynamic") THEN DynNeeded(kept1, None)
                    ELSE FALSE
        /\ cacheKey' = IF Fix("OneMessageRemembered") THEN cacheKey ELSE [cacheKey EXCEPT ![v] = p]
        /\ listening' = [listening EXCEPT ![v] = TRUE]   \* _start_listening_from_store
        /\ synced' = IF p \in Msgs /\ ids # {} THEN [synced EXCEPT ![p] = v] ELSE synced

\* ViewStore.remove_view, for a view that isn't a modal.
RemoveView(v) ==
    LET places == IF Fix("OneMessageRemembered") THEN {p \in Places : kept[v][p] # {}} ELSE {cacheKey[v]}
        untrack == IF Fix("OneMessageRemembered") THEN places \cup {m \in Msgs : synced[m] = v} ELSE places
        \* `if dispatch_info and snapshot`: without ordinary buttons, the dynamic ones are skipped too.
        release == \E p \in places :
                      /\ Dyn \in kept[v][p]
                      /\ Fix("DynamicOnlyNeverEnds") \/ \E k \in Ids : store[p][k] # None
    IN  /\ store' = [p \in Places |-> [k \in Ids |->
                        IF p \in places /\ k \in kept[v][p] /\ (store[p][k] = v \/ ~Fix("EndTakesOthers"))
                        THEN None ELSE store[p][k]]]
        /\ synced' = [m \in Msgs |->
                        IF m \in untrack /\ (synced[m] = v \/ ~Fix("EndTakesOthers"))
                        THEN None ELSE synced[m]]
        /\ dynOn' = IF ~release THEN dynOn
                    ELSE IF Fix("SharedDynamic") THEN DynNeeded(kept, v)
                    ELSE FALSE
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
UsedElsewhere(v, m) == \E o \in Msgs \ {m} : shown[o].view = v \/ (Busy(o) /\ op[o].view = v)
NoteUse(v, m) == apart' = IF UsedElsewhere(v, m) THEN [apart EXCEPT ![v] = "shared"] ELSE apart
Note(v, why) == [apart EXCEPT ![v] = IF @ = "shared" THEN @ ELSE why]

\* Messageable.send, ForumChannel.create_thread, Webhook.send, InteractionResponse.send_message.
StartSend(m, v, buttons, isReply) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ ~Exists(m) /\ ~Busy(m) /\ ~ended[v]
    /\ Give(v, buttons)
    /\ op' = [op EXCEPT ![m] = [phase |-> "sent", kind |-> "send", view |-> v, keys |-> buttons,
                                look |-> n + 1, untracked |-> None]]
    /\ reply' = [reply EXCEPT ![m] = isReply]
    /\ NoteUse(v, m)
    /\ UNCHANGED <<store, synced, dynOn, listening, cacheKey, kept, appReg, ended, shown, updates,
                   latest, unknown, faults>>

\* "guarded" is Message.edit, PartialMessage.edit and InteractionResponse.edit_message, which call
\* `prevent_view_updates_for` first. "unguarded" is Interaction.edit_original_response and
\* Webhook.edit_message, which don't. v = None is `view=None`.
StartEdit(m, v, buttons, route) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ Exists(m) /\ ~Busy(m)
    /\ IF v = None THEN buttons = {} /\ UNCHANGED <<items, look, apart>>
                   ELSE ~ended[v] /\ Give(v, buttons) /\ NoteUse(v, m)
    /\ LET untrack == route = "guarded" \/ Fix("UnguardedEdit")
       IN  /\ synced' = IF untrack THEN [synced EXCEPT ![m] = None] ELSE synced
           /\ op' = [op EXCEPT ![m] = [phase |-> "sent", kind |-> "edit", view |-> v, keys |-> buttons,
                                       look |-> n + 1, untracked |-> IF untrack THEN synced[m] ELSE None]]
    /\ UNCHANGED <<store, dynOn, listening, cacheKey, kept, appReg, ended, shown, reply, updates,
                   latest, unknown, faults>>

\* Discord does what the request asks, and tells the gateway about an edit.
Apply(m) ==
    /\ op[m] # Idle /\ op[m].phase = "sent"
    /\ LET now == [view |-> op[m].view, keys |-> op[m].keys, look |-> op[m].look]
       IN  /\ shown' = [shown EXCEPT ![m] = now]
           /\ updates' = IF op[m].kind = "edit" THEN [updates EXCEPT ![m] = Append(@, now)] ELSE updates
    /\ op' = [op EXCEPT ![m].phase = "applied"]
    /\ UNCHANGED <<items, look, store, synced, dynOn, listening, cacheKey, kept, appReg, ended, reply,
                   latest, unknown, apart, n, faults>>

\* The answer arrives: `if view and not view.is_finished() and view.is_dispatchable(): store_view(...)`.
Answer(m) ==
    /\ op[m] # Idle /\ op[m].phase = "applied"
    /\ LET v == op[m].view
       IN  IF v # None /\ ~ended[v] /\ (items[v] # {} \/ Fix("LinkOnlyNeverEnds"))
           THEN AddView(v, m, items[v])
           ELSE UNCHANGED <<store, synced, dynOn, listening, cacheKey, kept>>
    /\ op' = [op EXCEPT ![m] = Idle]
    /\ unknown' = [unknown EXCEPT ![m] = FALSE]
    /\ apart' = IF op[m].view = None THEN apart ELSE Note(op[m].view, "no")
    /\ UNCHANGED <<items, look, appReg, ended, shown, reply, updates, latest, n, faults>>

\* The awaited request raises: refused by Discord ("sent"), or cancelled or cut off after Discord
\* had applied it ("applied"). The fix tracks the old view again.
Raise(m) ==
    /\ faults < MaxFaults /\ faults' = faults + 1
    /\ op[m] # Idle
    /\ LET v == op[m].untracked
       IN  synced' = IF Fix("FailedEditUntracks") /\ v # None /\ ~ended[v] /\ synced[m] = None
                     THEN [synced EXCEPT ![m] = v] ELSE synced
    /\ op' = [op EXCEPT ![m] = Idle]
    /\ unknown' = IF op[m].phase = "applied" THEN [unknown EXCEPT ![m] = TRUE] ELSE unknown
    /\ apart' = [v \in Views |-> IF v \in {op[m].view, op[m].untracked} /\ apart[v] = "no" THEN "failed" ELSE apart[v]]
    /\ UNCHANGED <<items, look, store, dynOn, listening, cacheKey, kept, appReg, ended, shown, reply,
                   updates, latest, n>>

\* Client.add_view(view, message_id=...): for all messages, or for one sent before the bot started.
AddPersistent(v, p, buttons) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ buttons # {} /\ ~ended[v]
    /\ p = NoMsg \/ (p \in OldMsgs /\ shown[p].view = None /\ shown[p].keys \subseteq buttons /\ ~Busy(p))
    /\ buttons = items[v] \/ ~InFlight(v)
    /\ items' = [items EXCEPT ![v] = buttons]
    /\ AddView(v, p, buttons)
    /\ shown' = IF p = NoMsg THEN shown ELSE [shown EXCEPT ![p].view = v, ![p].look = look[v]]
    /\ latest' = IF p # NoMsg THEN latest
                 ELSE [k \in Ids |-> IF k \in buttons THEN v ELSE IF latest[k] = v THEN None ELSE latest[k]]
    /\ IF p = NoMsg THEN apart' = apart ELSE NoteUse(v, p)
    /\ UNCHANGED <<look, op, appReg, ended, reply, updates, unknown, faults>>

\* BaseView.stop or BaseView._dispatch_timeout, at any time, also while a request is in flight. The end
\* of a view that was never used changes nothing, so it's left out.
End(v) ==
    /\ ~ended[v] /\ (listening[v] \/ InFlight(v) \/ \E m \in Msgs : shown[m].view = v)
    /\ ended' = [ended EXCEPT ![v] = TRUE]
    /\ IF listening[v] THEN RemoveView(v)
                       ELSE UNCHANGED <<store, synced, dynOn, kept, listening>>
    /\ latest' = [k \in Ids |-> IF latest[k] = v THEN None ELSE latest[k]]
    /\ UNCHANGED <<items, look, cacheKey, op, appReg, shown, reply, updates, unknown, apart, n, faults>>

\* ConnectionState.parse_message_update, ViewStore.update_from_message and BaseView._refresh. For a
\* reply to a command, the tables are searched for the interaction's id, which is never in them.
Update(m) ==
    /\ updates[m] # <<>>
    /\ updates' = [updates EXCEPT ![m] = Tail(@)]
    /\ LET v == synced[m]
           new == Head(updates[m])
       IN  IF v # None /\ (~reply[m] \/ Fix("CommandReplyUntracked")) /\ new.keys \cap items[v] \cap Ids # {}
           THEN look' = [look EXCEPT ![v] = new.look] /\ apart' = Note(v, "no")
           ELSE UNCHANGED <<look, apart>>
    /\ UNCHANGED <<items, store, synced, dynOn, listening, cacheKey, kept, op, appReg, ended, shown,
                   reply, latest, unknown, n, faults>>

\* Another program that uses the same bot account changes the look of the message's buttons.
OutsideEdit(m) ==
    /\ n < MaxSteps /\ n' = n + 1
    /\ ~Busy(m) /\ shown[m].view # None /\ shown[m].keys # {}
    /\ shown' = [shown EXCEPT ![m].look = n + 1]
    /\ updates' = [updates EXCEPT ![m] = Append(@, shown'[m])]
    /\ UNCHANGED <<lib, appReg, ended, reply, latest, unknown, apart, faults>>

Next ==
    \/ \E m \in Msgs :
          \/ \E b \in Contents, v \in Views, r \in BOOLEAN : StartSend(m, v, b, r)
          \/ \E b \in Contents \cup {{}}, v \in Views \cup {None}, r \in {"guarded", "unguarded"} :
                StartEdit(m, v, b, r)
          \/ Apply(m) \/ Answer(m) \/ Raise(m) \/ Update(m) \/ OutsideEdit(m)
    \/ \E v \in Views :
          \/ End(v)
          \/ \E p \in OldMsgs \cup {NoMsg}, b \in Contents : AddPersistent(v, p, b)

\* Discord answers requests and delivers updates in the end. Nothing else has to happen.
Fairness == \A m \in Msgs : WF_vars(Apply(m)) /\ WF_vars(Answer(m)) /\ WF_vars(Update(m))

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
    /\ dynOn \in BOOLEAN /\ appReg \in BOOLEAN
    /\ listening \in [Views -> BOOLEAN] /\ ended \in [Views -> BOOLEAN]
    /\ cacheKey \in [Views -> Places]
    /\ kept \in [Views -> [Places -> SUBSET Keys]]
    /\ \A m \in Msgs : shown[m].view \in Views \cup {None}
    /\ latest \in [Ids -> Views \cup {None}]

\* m shows a view that is still going, and the bot has heard so.
Live(m) == LET v == shown[m].view IN v # None /\ ~ended[v] /\ ~Busy(m) /\ ~unknown[m]

\* A click on a button of a view that is still going reaches that view, unless the app has taken the
\* button out of the view.
ClickReachesView ==
    \A m \in Msgs : Live(m) =>
        \A k \in shown[m].keys \cap items[shown[m].view] \cap Ids : Lookup(m, k) = shown[m].view

\* The same for a dynamic button. A class that the app registered always answers.
DynamicClickAnswered ==
    /\ appReg => dynOn
    /\ \A m \in Msgs : Live(m) /\ Dyn \in shown[m].keys \cap items[shown[m].view] => dynOn

\* A view that was added without a message keeps its buttons until it ends or another such view
\* takes them.
PersistentViewKept == \A k \in Ids : latest[k] # None => store[NoMsg][k] = latest[k]

\* Nothing of a view is in the store once it has ended. A dynamic class goes with its last view.
NothingLeft ==
    /\ \A v \in Views : ended[v] =>
          /\ \A p \in Places, k \in Ids : store[p][k] # v
          /\ \A m \in Msgs : synced[m] # v
    /\ dynOn => DynNeeded(kept, None)

\* The view that a message shows is the one that follows the message's updates.
ViewFollowsMessage ==
    \A m \in Msgs : Live(m) /\ shown[m].keys \cap items[shown[m].view] \cap Ids # {} => synced[m] = shown[m].view

\* While a message is being edited, its earlier updates don't undo what the app did to the view.
EditNotUndone ==
    [][\A m \in Msgs : Busy(m) /\ op[m].view # None /\ updates'[m] # updates[m] /\ Len(updates'[m]) < Len(updates[m])
          => look'[op[m].view] = look[op[m].view]]_vars

\* Once things settle, a view that was only ever on one message looks like that message, unless the
\* last request that involved it failed: an update that arrives during a request isn't applied.
LookSettles ==
    <>[](\A m \in Msgs :
            LET v == shown[m].view
            IN  /\ Live(m) /\ apart[v] = "no"
                /\ shown[m].keys \cap items[v] \cap Ids # {}
                => look[v] = shown[m].look)
=============================================================================
