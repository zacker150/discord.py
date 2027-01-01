---------------------------- MODULE EventWaiters ----------------------------
(***************************************************************************)
(* Who gets an event: `Client.wait_for`, `Client.dispatch` and             *)
(* `BotBase.dispatch` (discord/client.py, discord/ext/commands/bot.py),    *)
(* and with Socket = TRUE `DiscordWebSocket.wait_for` and the end of       *)
(* `received_message` (discord/gateway.py).                                *)
(*                                                                         *)
(* One event-loop thread. `dispatch` never awaits, but it calls the        *)
(* `check` of each waiter, and a check is user code: it can cancel tasks,  *)
(* call `wait_for` and dispatch another event before it answers. So an     *)
(* action here is a run of Python code up to the next point where user     *)
(* code or the event loop can do something else. `stack` has the calls of  *)
(* `dispatch` that have not returned yet.                                  *)
(*                                                                         *)
(* All events have the same name. The client has another list for each      *)
(* name. The socket has one for all, and passes over the other names.      *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Waiters,     \* Calls of `wait_for`.
    Timed,       \* Those with a timeout.
    Listeners,   \* Extra listeners of a Bot (`add_listener`).
    MaxEvents,   \* How many events are dispatched.
    MaxDepth,    \* How many calls of `dispatch` can be inside each other.
    MaxCloses,   \* How many times the client is closed.
    LoopEnds,    \* Whether an event loop can be left or closed while tasks still wait, unlike asyncio.run does it.
    Eager,       \* Whether asyncio.eager_task_factory is used: a new task runs at once, inside `dispatch`.
    Socket,      \* FALSE: the client. TRUE: the WebSocket.
    Fixed,       \* Names of the bugs treated as fixed.
    Mutant       \* A mistake made on purpose, to see a property fail. "" is none.

Fix(b) == b \in Fixed

VARIABLES
    lists,       \* Every list of waiters that was ever in `_listeners[event]`. A call of `dispatch` can hold an old one.
    key,         \* Which of them is in `_listeners[event]` now. 0: there is no such key.
    fut,         \* fut[w]: "none" (wait_for was not called), "pending", "result", "error", "cancelled".
    got,         \* got[w]: the event that is the result of the future.
    task,        \* The task that awaits it: "none", "unstarted", "waiting", "done".
    why,         \* Why that task was interrupted: "no", "cancel" or "timeout".
    sched,       \* Waiters whose future is done and whose done callback has not run yet.
    left,        \* Waiters that belong to an event loop that the client has left for another one.
    dead,        \* Waiters that belong to an event loop that was closed.
    client,      \* "open" or "closed". `wait_for` raises while it is closed.
    up,          \* An event loop runs.
    stack,       \* The running calls of `dispatch`, the innermost last.
    extra,       \* `extra_events['on_' + event]`.
    \* Bookkeeping for the properties.
    begun,       \* How many events were dispatched. They are numbered in this order.
    over,        \* Events whose `dispatch` is over, normally or with an exception.
    handled,     \* Events that reached `on_...`. For the socket: after which it goes on reading.
    since,       \* since[w]: how many events had begun when w called wait_for.
    asked,       \* asked[w]: the events that its check was called with, in order.
    yes,         \* yes[w]: the first event that its check said yes to. 0 is none.
    failed,      \* Waiters whose check (or the socket's result function) raised.
    outcome,     \* What `await wait_for(...)` did: "none", "event", "error", "cancel" or "timeout".
    unheard,     \* <<listener, event>>: it was registered when the listeners were called, but did not get the event.
    closes

reg == <<lists, key>>
fate == <<fut, got, task, why, sched, outcome>>
life == <<left, dead, client, up, closes>>
book == <<begun, over, handled, since, asked, yes, failed>>
bots == <<extra, unheard>>
vars == <<reg, fate, life, stack, book, bots>>

Range(s) == {s[i] : i \in DOMAIN s}
Without(s, S) == SelectSeq(s, LAMBDA x : x \notin S)
Current == IF key = 0 THEN <<>> ELSE lists[key]
Listed == Range(Current)
Top == stack[Len(stack)]
Inside == stack # <<>>
Pushed(f) == Append(stack, f)
Popped == SubSeq(stack, 1, Len(stack) - 1)
Replaced(f) == [stack EXCEPT ![Len(stack)] = f]

Init ==
    /\ lists = <<>> /\ key = 0
    /\ fut = [w \in Waiters |-> "none"] /\ got = [w \in Waiters |-> 0]
    /\ task = [w \in Waiters |-> "none"] /\ why = [w \in Waiters |-> "no"]
    /\ sched = {} /\ left = {} /\ dead = {} /\ client = "open" /\ up = TRUE /\ stack = <<>> /\ closes = 0
    /\ extra \in {s \in UNION {[1..n -> Listeners] : n \in {Cardinality(Listeners)}} : Range(s) = Listeners}
    /\ begun = 0 /\ over = {} /\ handled = {}
    /\ since = [w \in Waiters |-> 0] /\ asked = [w \in Waiters |-> <<>>] /\ yes = [w \in Waiters |-> 0]
    /\ failed = {} /\ outcome = [w \in Waiters |-> "none"] /\ unheard = {}

\* User code runs: a callback of the event loop, a check, or with Eager the body of a listener.
UserCode == up /\ IF Inside THEN Top.phase \in {"check", "body"} ELSE TRUE
\* A callback of the event loop, so no `dispatch` is running.
FromLoop == up /\ ~Inside

(***************************************************************************)
(* The list. Without NestedEvent, a call of `dispatch` changes the list    *)
(* object that it holds. With it, `_listeners[event]` gets a new one. Once *)
(* no call reads the list while checks run (JoinsEvent), which object it   *)
(* is makes no difference, and the model keeps only the current one.       *)
(***************************************************************************)
OneList == Fix("NestedEvent") /\ Fix("JoinsEvent")
SetCurrent(s) ==
    CASE s = Current -> UNCHANGED reg
      [] s # Current /\ OneList -> lists' = (IF s = <<>> THEN <<>> ELSE <<s>>) /\ key' = Len(lists')
      [] s # Current /\ ~OneList /\ s = <<>> -> key' = 0 /\ UNCHANGED lists
      [] OTHER -> lists' = Append(lists, s) /\ key' = Len(lists) + 1

(***************************************************************************)
(* Tasks that wait.                                                        *)
(***************************************************************************)

\* `client.wait_for(...)`. The waiter is in the list from the call on, also if its coroutine starts later. The socket
\* returns a future, so there is nothing to start.
Register(w) ==
    /\ UserCode /\ client = "open" /\ fut[w] = "none"
    /\ fut' = [fut EXCEPT ![w] = "pending"]
    /\ task' = [task EXCEPT ![w] = IF Socket THEN "waiting" ELSE "unstarted"]
    /\ since' = [since EXCEPT ![w] = begun]
    /\ IF key = 0
       THEN IF OneList THEN lists' = <<<<w>>>> /\ key' = 1 ELSE lists' = Append(lists, <<w>>) /\ key' = Len(lists) + 1
       ELSE lists' = [lists EXCEPT ![key] = Append(@, w)] /\ UNCHANGED key
    /\ UNCHANGED <<got, why, sched, outcome, life, stack, begun, over, handled, asked, yes, failed, bots>>

\* A future that is done calls its done callbacks in the next turn of the loop. Ours was added first, so it runs before
\* the task wakes up.
Ends(w) == sched' = IF Fix("EndedKept") THEN sched \cup {w} ELSE sched

\* `task.cancel()`, or the timeout of asyncio.wait_for. A task that waits cancels its future.
Interrupt(w, reason) ==
    /\ task[w] \in {"unstarted", "waiting"} /\ why[w] = "no" /\ w \notin dead
    /\ IF reason = "timeout" THEN FromLoop /\ w \in Timed /\ task[w] = "waiting" ELSE UserCode
    /\ why' = [why EXCEPT ![w] = reason]
    /\ IF task[w] = "waiting" /\ fut[w] = "pending"
       THEN fut' = [fut EXCEPT ![w] = "cancelled"] /\ Ends(w)
       ELSE UNCHANGED <<fut, sched>>
    /\ UNCHANGED <<reg, got, task, outcome, life, stack, book, bots>>
Cancel(w) == Interrupt(w, "cancel")
TimeOut(w) == Interrupt(w, "timeout")

End(w) == CASE fut[w] = "result" -> "event" [] fut[w] = "error" -> "error" [] OTHER -> "cancel"

\* The first step of the task. If it was cancelled before, its coroutine never runs, and the future stays pending. If the
\* future is done already, the task does not wait.
Start(w) ==
    /\ FromLoop /\ task[w] = "unstarted" /\ w \notin dead
    /\ IF why[w] = "no" /\ fut[w] = "pending" THEN task' = [task EXCEPT ![w] = "waiting"] /\ UNCHANGED outcome
       ELSE /\ task' = [task EXCEPT ![w] = "done"]
            /\ outcome' = [outcome EXCEPT ![w] = IF why[w] = "no" THEN End(w) ELSE "cancel"]
    /\ UNCHANGED <<reg, fut, got, why, sched, life, stack, book, bots>>

\* The task wakes up. If it was interrupted after the event had come, the Python version decides what it sees.
Wake(w) ==
    /\ FromLoop /\ task[w] = "waiting" /\ fut[w] # "pending" /\ w \notin sched /\ w \notin dead /\ Mutant # "NoWakeUp"
    /\ \E o \in (IF why[w] = "no" THEN {End(w)} ELSE IF fut[w] = "cancelled" THEN {why[w]} ELSE {why[w], End(w)}) :
            outcome' = [outcome EXCEPT ![w] = o]
    /\ task' = [task EXCEPT ![w] = "done"]
    /\ UNCHANGED <<reg, fut, got, why, sched, life, stack, book, bots>>

\* EndedKept: the done callback takes the waiter out of the list.
Forget(w) ==
    /\ FromLoop /\ w \in sched /\ sched' = sched \ {w}
    /\ SetCurrent(IF Mutant = "ForgetsAll" THEN <<>> ELSE Without(Current, {w}))
    /\ UNCHANGED <<fut, got, task, why, outcome, life, stack, book, bots>>

\* NeverStarted: the coroutine is gone, because the app let go of its task. The event loop cancels the future.
Collected(w) ==
    /\ Fix("NeverStarted") /\ FromLoop /\ task[w] = "done" /\ fut[w] = "pending" /\ w \notin dead
    /\ fut' = [fut EXCEPT ![w] = "cancelled"] /\ Ends(w)
    /\ UNCHANGED <<reg, got, task, why, outcome, life, stack, book, bots>>

(***************************************************************************)
(* `dispatch`. A call is a record:                                         *)
(*   phase  "loop" (between two waiters), "check" (the check of `w` runs), *)
(*          "listeners" (between two listeners), "body" (one runs)         *)
(*   l      the list that it holds;  todo  a copy of it from the start     *)
(*   i      how many waiters (then listeners) it has visited               *)
(*   removed  the indexes to delete at the end                             *)
(*   hs     the listeners when it began to call them; then todo is those   *)
(*          that it has called                                             *)
(***************************************************************************)
Dispatch ==
    /\ UserCode /\ begun < MaxEvents /\ Len(stack) < MaxDepth
    /\ IF Inside THEN Top.phase = "check" /\ ~Socket ELSE TRUE     \* received_message is a coroutine, so a check can't run it.
    /\ begun' = begun + 1
    /\ stack' = Pushed([ev |-> begun + 1, phase |-> "loop", w |-> 0, l |-> key, todo |-> Current, i |-> 0,
                        removed |-> <<>>, hs |-> <<>>])
    /\ UNCHANGED <<reg, fate, life, over, handled, since, asked, yes, failed, bots>>

\* Later code of this call doesn't run. If a check made the call, the exception goes on into that check, which can answer
\* with it or catch it. Otherwise it ends `connect()`, and with it the bot.
Escape == stack' = Popped /\ over' = over \cup {Top.ev} /\ UNCHANGED <<handled, bots>>

Visits == IF Fix("JoinsEvent") THEN Top.todo ELSE IF Top.l = 0 THEN <<>> ELSE lists[Top.l]
Ended(w) == IF Fix("NestedEvent") THEN fut[w] # "pending" ELSE fut[w] = "cancelled"

\* The next waiter. One that has ended is skipped.
Visit ==
    /\ Inside /\ Top.phase = "loop" /\ Top.i < Len(Visits)
    /\ LET w == Visits[Top.i + 1]
       IN IF Ended(w) /\ Mutant # "AsksEnded"
          THEN stack' = Replaced([Top EXCEPT !.i = @ + 1, !.removed = Append(@, Top.i + 1)]) /\ UNCHANGED asked
          ELSE /\ stack' = Replaced([Top EXCEPT !.i = @ + (IF Mutant = "AsksTwice" /\ Len(asked[w]) = 0 THEN 0 ELSE 1),
                                                       !.phase = "check", !.w = w])
               /\ asked' = [asked EXCEPT ![w] = Append(@, Top.ev)]
    /\ UNCHANGED <<reg, fate, life, begun, over, handled, since, yes, failed, bots>>

\* The ways in which a check can end. "badbool" is an answer whose bool() raises, like an array of numpy.
\* "cancelled" is a CancelledError, for example from the result() of a cancelled task. It is no Exception.
\* "badresult" is a yes after which the socket's result function raises.
Answers == {"yes", "no", "raise", "badbool", "cancelled"} \cup (IF Socket THEN {"badresult"} ELSE {})

\* Sets the result or exception of the future to `state`. That raises if the future is done. If its loop is closed, the
\* future is set, but calling its done callbacks raises. With ClosedLoop the waiter is forgotten instead.
SetFuture(w, state) ==
    IF w \in dead /\ Fix("ClosedLoop")
    THEN /\ SetCurrent(Without(Current, {w})) /\ stack' = Replaced([Top EXCEPT !.phase = "loop"])
         /\ UNCHANGED <<fut, got, sched, over, handled, bots>>
    ELSE IF fut[w] # "pending"
    THEN /\ UNCHANGED <<reg, fut, got, sched>>
         /\ IF Fix("OwnCancel") THEN stack' = Replaced([Top EXCEPT !.phase = "loop"]) /\ UNCHANGED <<over, handled, bots>>
            ELSE Escape
    ELSE /\ fut' = [fut EXCEPT ![w] = state] /\ got' = [got EXCEPT ![w] = IF state = "result" THEN Top.ev - (IF Mutant = "ServesLate" THEN 1 ELSE 0) ELSE 0]
         /\ UNCHANGED reg
         /\ IF w \in dead /\ (task[w] = "waiting" \/ Fix("EndedKept")) THEN Escape /\ UNCHANGED sched
            ELSE /\ Ends(w)
                 /\ stack' = Replaced([Top EXCEPT !.phase = "loop", !.removed = Append(@, Top.i)])
                 /\ UNCHANGED <<over, handled, bots>>

Answer(a) ==
    /\ Inside /\ Top.phase = "check" /\ UserCode
    /\ LET w == Top.w IN
       /\ yes' = IF a \in {"yes", "badresult"} /\ yes[w] = 0 THEN [yes EXCEPT ![w] = Top.ev] ELSE yes
       /\ failed' = IF a \in {"yes", "no"} THEN failed ELSE failed \cup {w}
       /\ CASE a = "no" -> /\ stack' = Replaced([Top EXCEPT !.phase = "loop"])
                           /\ UNCHANGED <<reg, fut, got, sched, over, handled, bots>>
            [] a = "yes" -> SetFuture(w, "result")
            [] a = "raise" \/ (a = "badbool" /\ Fix("BadAnswer")) \/ (a = "badresult" /\ Fix("BadResult")) ->
                 SetFuture(w, "error")
            [] a = "cancelled" /\ Fix("CancelledAnswer") -> SetFuture(w, "cancelled")
            [] OTHER -> Escape /\ UNCHANGED <<reg, fut, got, sched>>
    /\ UNCHANGED <<task, why, outcome, life, begun, since, asked>>

\* After the last waiter, as written: `_listeners.pop(event)` if all are to be removed, else `del listeners[index]` from
\* the highest to the lowest index. Both can raise if another call changed the list. `del` can also hit another waiter.
RECURSIVE Delete(_, _)
Delete(s, removed) ==
    IF removed = <<>> THEN [s |-> s, ok |-> TRUE]
    ELSE LET i == removed[Len(removed)]
         IN IF i > Len(s) THEN [s |-> s, ok |-> FALSE]
            ELSE Delete(SubSeq(s, 1, i - 1) \o SubSeq(s, i + 1, Len(s)), SubSeq(removed, 1, Len(removed) - 1))

Leave == \* The end of the part about waiters, if nothing raised.
    /\ handled' = handled \cup {Top.ev}
    /\ IF Eager THEN stack' = Replaced([Top EXCEPT !.phase = "listeners", !.i = 0, !.todo = <<>>, !.hs = extra]) /\ UNCHANGED over
       ELSE stack' = Popped /\ over' = over \cup {Top.ev}
    /\ UNCHANGED bots

AfterLoop ==
    /\ Inside /\ Top.phase = "loop" /\ Top.i >= Len(Visits)
    /\ CASE Fix("EndedKept") \/ Top.todo = <<>> -> Leave /\ UNCHANGED reg
         [] ~Fix("EndedKept") /\ Top.todo # <<>> /\ Fix("NestedEvent") ->
              Leave /\ SetCurrent(SelectSeq(Current, LAMBDA w : fut[w] = "pending"))
         [] OTHER ->
              LET held == lists[Top.l] IN
              IF Len(Top.removed) = Len(held)
              THEN IF key = 0 THEN Escape /\ UNCHANGED reg
                   ELSE Leave /\ key' = 0 /\ UNCHANGED lists
              ELSE LET after == Delete(held, Top.removed) IN
                   /\ lists' = [lists EXCEPT ![Top.l] = after.s] /\ UNCHANGED key
                   /\ IF after.ok THEN Leave ELSE Escape
    /\ UNCHANGED <<fate, life, begun, since, asked, yes, failed>>

\* With Eager, `for event in extra_events[...]` runs each listener up to its first await.
Calls == IF Fix("ListenerSkipped") THEN Top.hs ELSE extra
NextListener ==
    /\ Inside /\ Top.phase = "listeners"
    /\ IF Top.i < Len(Calls)
       THEN /\ LET x == Calls[Top.i + 1]
               IN stack' = Replaced([Top EXCEPT !.i = @ + 1, !.phase = "body", !.todo = Append(@, x)])
            /\ UNCHANGED <<over, unheard>>
       ELSE /\ stack' = Popped /\ over' = over \cup {Top.ev}
            /\ unheard' = unheard \cup {<<x, Top.ev>> : x \in Range(Top.hs) \ Range(Top.todo)}
    /\ UNCHANGED <<reg, fate, life, begun, handled, since, asked, yes, failed, extra>>
BodyEnds ==
    /\ Inside /\ Top.phase = "body" /\ stack' = Replaced([Top EXCEPT !.phase = "listeners"])
    /\ UNCHANGED <<reg, fate, life, book, bots>>
RemoveListener(x) ==
    /\ Listeners # {} /\ UserCode /\ x \in Range(extra) /\ extra' = Without(extra, {x})
    /\ UNCHANGED <<reg, fate, life, stack, book, unheard>>

(***************************************************************************)
(* The end of the client and of its loop. close() and clear() leave the    *)
(* waiters alone. A check can only start a task that closes the client.    *)
(***************************************************************************)
Close ==
    /\ FromLoop /\ client = "open" /\ closes < MaxCloses
    /\ client' = "closed" /\ closes' = closes + 1
    /\ IF Mutant = "CloseDrops" THEN SetCurrent(<<>>) ELSE UNCHANGED reg
    /\ UNCHANGED <<fate, left, dead, up, stack, book, bots>>

\* asyncio.run cancels all tasks first, which is Cancel and Wake here. loop.close() alone does not.
Called == {w \in Waiters : fut[w] # "none"}
LoopCloses ==
    /\ LoopEnds /\ FromLoop /\ client = "closed"
    /\ up' = FALSE /\ dead' = dead \cup (Called \ left) /\ sched' = sched \cap left
    /\ UNCHANGED <<reg, fut, got, task, why, outcome, left, client, closes, stack, book, bots>>

\* The same for the loops that the client has left. They need not end before the client goes on in another one.
LeftLoopCloses ==
    /\ ~Inside /\ left \ dead # {} /\ dead' = dead \cup left /\ sched' = sched \ left
    /\ UNCHANGED <<reg, fut, got, task, why, outcome, left, client, up, closes, stack, book, bots>>

\* clear(), and then `async with client` or login(), in the same loop or in a new one.
Reopen ==
    /\ client = "closed" /\ ~Inside /\ client' = "open" /\ up' = TRUE
    /\ left' \in {left} \cup (IF LoopEnds THEN {Called} ELSE {})
    /\ SetCurrent(CASE Mutant = "ReopenDrops" -> <<>>
                    [] Mutant # "ReopenDrops" /\ Fix("ClosedKept") /\ ~Socket -> Without(Current, dead)
                    [] OTHER -> Current)
    /\ UNCHANGED <<fate, dead, closes, stack, book, bots>>

Loop(w) == Start(w) \/ Wake(w) \/ Forget(w) \/ Collected(w)
Library == Visit \/ AfterLoop \/ NextListener
Next ==
    \/ \E w \in Waiters : Register(w) \/ Cancel(w) \/ TimeOut(w) \/ Start(w) \/ Wake(w) \/ Forget(w) \/ Collected(w)
    \/ Dispatch \/ Visit \/ AfterLoop \/ NextListener \/ BodyEnds
    \/ \E a \in Answers : Answer(a)
    \/ \E x \in Listeners : RemoveListener(x)
    \/ Close \/ LoopCloses \/ LeftLoopCloses \/ Reopen

\* Checks and listeners end, the event loop runs what is ready, and a client that is closed is opened again. Nobody has
\* to cancel, dispatch or wait, or to run a loop that the client has left.
Spec ==
    /\ Init /\ [][Next]_vars
    /\ WF_vars(Library) /\ WF_vars(BodyEnds) /\ WF_vars(\E a \in Answers : Answer(a)) /\ WF_vars(Reopen)
    /\ \A w \in Waiters : WF_vars(w \notin left /\ Loop(w))

\* For safety alone, where the waiters are interchangeable.
SafeSpec == Init /\ [][Next]_vars
Symmetry == Permutations(Waiters)

-----------------------------------------------------------------------------
TypeOK ==
    /\ key \in 0..Len(lists)
    /\ fut \in [Waiters -> {"none", "pending", "result", "error", "cancelled"}]
    /\ task \in [Waiters -> {"none", "unstarted", "waiting", "done"}]
    /\ why \in [Waiters -> {"no", "cancel", "timeout"}]
    /\ outcome \in [Waiters -> {"none", "event", "error", "cancel", "timeout"}]
    /\ sched \subseteq Waiters /\ dead \subseteq Waiters /\ over \subseteq 1..begun /\ Len(stack) <= MaxDepth

\* Somebody still waits for this. A task that was cancelled before it started counts until its first step.
Waiting(w) == fut[w] = "pending" /\ task[w] # "done" /\ w \notin dead

\* One waiter's check never keeps an event from another waiter that was there first.
EveryWaiterAsked ==
    \A e \in over, w \in Waiters : Waiting(w) /\ since[w] < e => e \in Range(asked[w])

\* ... or from the handlers. For the socket: it goes on reading.
EveryEventHandled == over \subseteq handled

\* A waiter gets no event from before its wait_for, and none twice.
OnlyNewEvents == \A w \in Waiters : \A e \in Range(asked[w]) : e > since[w]
AskedOnce == \A w \in Waiters : Cardinality(Range(asked[w])) = Len(asked[w])

\* A check is not called once its wait is over.
EndedNotAsked == [][\A w \in Waiters : asked'[w] # asked[w] => fut[w] = "pending"]_vars

\* wait_for returns the first event that meets the requirements, and ends in another way only for a reason.
OutcomeIsTrue ==
    \A w \in Waiters :
        /\ outcome[w] = "event" => yes[w] # 0 /\ got[w] = yes[w]
        /\ outcome[w] = "error" => w \in failed
        /\ outcome[w] = "timeout" => why[w] = "timeout"
        /\ outcome[w] = "cancel" => why[w] = "cancel" \/ w \in failed

\* Who waits is in the list. Also while the client is closed, so that a wait can span a reopening.
StaysListed == \A w \in Waiters : Waiting(w) => w \in Listed

\* Extra listeners don't keep events from each other.
EveryListenerCalled == unheard = {}

\* A wait whose check said yes ends.
Served == \A w \in Waiters : (yes[w] # 0 /\ w \notin dead \cup left) ~> (outcome[w] # "none" \/ w \in dead \cup left)

\* The list doesn't keep a wait that is over, with its check and everything that the check refers to.
EndedNotKept ==
    \A w \in Waiters : (fut[w] # "none" /\ ~Waiting(w) /\ w \notin dead \cup left) ~> (w \notin Listed \/ w \in dead \cup left)

\* ... or one whose loop was closed before the client was opened again.
ClosedNotKept == [][client' # client /\ client' = "open" => Range(IF key' = 0 THEN <<>> ELSE lists'[key']) \cap dead = {}]_vars
=============================================================================
