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
(*                                                                         *)
(* Two more things end with an opening of the client, and are here too:    *)
(* `Client.wait_until_ready`, which waits for an asyncio.Event, and the    *)
(* cache of messages that `Client.clear` replaces.                         *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Waiters,     \* Calls of `wait_for`.
    Timed,       \* Those with a timeout.
    Readies,     \* Calls of `wait_until_ready`.
    Listeners,   \* Extra listeners of a Bot (`add_listener`).
    MaxEvents,   \* How many events are dispatched.
    MaxDepth,    \* How many calls of `dispatch` can be inside each other.
    MaxCloses,   \* How many times the client is closed.
    MaxClears,   \* How many times clear() is called while the client is connected.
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
    left,        \* Waiters, also of `Readies`, whose task belongs to an event loop that the program has left for another one.
    dead,        \* Those whose event loop was closed.
    client,      \* "open", "closed", or "cleared": clear() was called, and login() or `async with client` is still to come.
    up,          \* An event loop runs.
    bound,       \* It is `client.loop`. If not, `client.loop` is the one of the last opening.
    shut,        \* `client.loop` is closed.
    apart,       \* Waits, also of `Readies`, that began in another loop than `client.loop` while that one was not closed.
    foreign,     \* Waiters whose future belongs to another event loop than their task.
    ready,       \* The asyncio.Event of `wait_until_ready`, and who waits for it. See "Waiting until the client is ready".
    cache,       \* Which deque has the cached messages. clear() makes a new one.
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
    early,       \* Waiters of the socket that were added while the library handled a message, before the socket asked its waiters.
    broken,      \* The code that called `dispatch` for Discord's event raised afterwards, so the connection ended.
    closes

reg == <<lists, key>>
fate == <<fut, got, task, why, sched, outcome>>
life == <<left, dead, client, up, bound, shut, apart, closes>>
more == <<foreign, ready, cache, early, broken>>
book == <<begun, over, handled, since, asked, yes, failed>>
bots == <<extra, unheard>>
vars == <<reg, fate, life, stack, book, bots, more>>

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
    /\ sched = {} /\ left = {} /\ dead = {} /\ client = "open" /\ up = TRUE /\ bound = TRUE /\ stack = <<>> /\ closes = 0
    /\ extra \in {s \in UNION {[1..n -> Listeners] : n \in {Cardinality(Listeners)}} : Range(s) = Listeners}
    /\ begun = 0 /\ over = {} /\ handled = {}
    /\ since = [w \in Waiters |-> 0] /\ asked = [w \in Waiters |-> <<>>] /\ yes = [w \in Waiters |-> 0]
    /\ failed = {} /\ outcome = [w \in Waiters |-> "none"] /\ unheard = {}
    /\ shut = FALSE /\ apart = {} /\ foreign = {} /\ cache = 0 /\ early = {} /\ broken = FALSE
    /\ ready = [set |-> FALSE, tied |-> "no", task |-> [r \in Readies |-> "none"]]

\* User code runs: a callback of the event loop, a check, with Eager the body of a listener, or for the socket ("parser") a
\* check of the client or an eager handler.
UserCode == up /\ IF Inside THEN Top.phase \in {"check", "body", "parser"} ELSE TRUE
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
(* The event loop of the client. After clear() it is still the one of the  *)
(* last opening. As written, only login() and `async with client` change   *)
(* that. With OldLoop a wait that begins before them does it too, if it    *)
(* runs in another loop and the one of the client is closed. A loop that   *)
(* was left without closing it may go on later, so the client stays there. *)
(***************************************************************************)
Rebinds == ~bound /\ shut /\ client # "open" /\ Fix("OldLoop")
\* What is the same for both kinds of waits: `x` begins now.
Begins(x) ==
    /\ bound' = (bound \/ Rebinds) /\ shut' = (shut /\ ~Rebinds)
    /\ apart' = IF ~bound /\ ~shut THEN apart \cup {x} ELSE apart
\* `_ready` is replaced. Nobody who is still meant waits for the old one: see `ready.task`, where "lost" is the exception.
NewEvent(rd) == [rd EXCEPT !.set = FALSE, !.tied = "no",
                           !.task = [r \in Readies |-> IF @[r] = "waiting" /\ r \notin left THEN "lost" ELSE @[r]]]

(***************************************************************************)
(* Tasks that wait.                                                        *)
(***************************************************************************)

\* `client.wait_for(...)`. The waiter is in the list from the call on, also if its coroutine starts later. The socket
\* returns a future, so there is nothing to start. On a closed client this raises. Without ClosedWait, AutoShardedClient
\* accepts it.
Register(w) ==
    /\ UserCode /\ (client = "closed" => ~Fix("ClosedWait")) /\ fut[w] = "none"
    /\ fut' = [fut EXCEPT ![w] = "pending"]
    /\ task' = [task EXCEPT ![w] = IF Socket THEN "waiting" ELSE "unstarted"]
    /\ since' = [since EXCEPT ![w] = IF Inside /\ Top.phase = "parser" THEN begun - 1 ELSE begun]
    /\ IF key = 0
       THEN IF OneList THEN lists' = <<<<w>>>> /\ key' = 1 ELSE lists' = Append(lists, <<w>>) /\ key' = Len(lists) + 1
       ELSE lists' = [lists EXCEPT ![key] = Append(@, w)] /\ UNCHANGED key
    /\ Begins(w) /\ ready' = IF Rebinds THEN NewEvent(ready) ELSE ready
    /\ foreign' = IF bound \/ Rebinds THEN foreign ELSE foreign \cup {w}
    /\ early' = IF Inside /\ Top.phase = "parser" THEN early \cup {w} ELSE early
    /\ UNCHANGED <<got, why, sched, outcome, left, dead, client, up, closes, stack, begun, over, handled, asked, yes, failed,
                   bots, cache, broken>>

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
    /\ UNCHANGED <<reg, got, task, outcome, life, stack, book, bots, more>>
Cancel(w) == Interrupt(w, "cancel")
TimeOut(w) == Interrupt(w, "timeout")

End(w) == CASE fut[w] = "result" -> "event" [] fut[w] = "error" -> "error" [] OTHER -> "cancel"

\* The first step of the task. If it was cancelled before, its coroutine never runs, and the future stays pending. If the
\* future is done already, the task does not wait. It can't wait for a future of another event loop: that raises.
Start(w) ==
    /\ FromLoop /\ task[w] = "unstarted" /\ w \notin dead
    /\ IF why[w] = "no" /\ fut[w] = "pending" /\ w \in foreign
       THEN task' = [task EXCEPT ![w] = "done"] /\ outcome' = [outcome EXCEPT ![w] = "error"]
       ELSE IF why[w] = "no" /\ fut[w] = "pending" THEN task' = [task EXCEPT ![w] = "waiting"] /\ UNCHANGED outcome
       ELSE /\ task' = [task EXCEPT ![w] = "done"]
            /\ outcome' = [outcome EXCEPT ![w] = IF why[w] = "no" THEN End(w) ELSE "cancel"]
    /\ UNCHANGED <<reg, fut, got, why, sched, life, stack, book, bots, more>>

\* The task wakes up. If it was interrupted after the event had come, the Python version decides what it sees.
Wake(w) ==
    /\ FromLoop /\ task[w] = "waiting" /\ fut[w] # "pending" /\ w \notin sched /\ w \notin dead /\ Mutant # "NoWakeUp"
    /\ \E o \in (IF why[w] = "no" THEN {End(w)} ELSE IF fut[w] = "cancelled" THEN {why[w]} ELSE {why[w], End(w)}) :
            outcome' = [outcome EXCEPT ![w] = o]
    /\ task' = [task EXCEPT ![w] = "done"]
    /\ UNCHANGED <<reg, fut, got, why, sched, life, stack, book, bots, more>>

\* EndedKept: the done callback takes the waiter out of the list.
Forget(w) ==
    /\ FromLoop /\ w \in sched /\ sched' = sched \ {w}
    /\ SetCurrent(IF Mutant = "ForgetsAll" THEN <<>> ELSE Without(Current, {w}))
    /\ UNCHANGED <<fut, got, task, why, outcome, life, stack, book, bots, more>>

\* NeverStarted: the coroutine is gone, because the app let go of its task. The event loop cancels the future.
Collected(w) ==
    /\ Fix("NeverStarted") /\ FromLoop /\ task[w] = "done" /\ fut[w] = "pending" /\ w \notin dead \cup foreign
    /\ fut' = [fut EXCEPT ![w] = "cancelled"] /\ Ends(w)
    /\ UNCHANGED <<reg, got, task, why, outcome, life, stack, book, bots, more>>

(***************************************************************************)
(* Waiting until the client is ready. `ready` is a record:                 *)
(*   set   the asyncio.Event is set                                        *)
(*   tied  an asyncio.Event belongs to the event loop in which a task has  *)
(*         waited for it first: "no", "this" or "old"                      *)
(*   task  "none", "waiting", "done", "refused" (the event belongs to      *)
(*         another loop), or "lost" (the client has a new event since)     *)
(***************************************************************************)

\* The first step of a task that awaits `client.wait_until_ready()`. A closed client accepts it, too.
ReadyStart(r) ==
    /\ FromLoop /\ ready.task[r] = "none"
    /\ LET now == IF Rebinds THEN NewEvent(ready) ELSE ready
       IN ready' = CASE now.set -> [now EXCEPT !.task[r] = "done"]
                     [] ~now.set /\ now.tied = "old" -> [now EXCEPT !.task[r] = "refused"]
                     [] OTHER -> [now EXCEPT !.task[r] = "waiting", !.tied = "this"]
    /\ Begins(r)
    /\ UNCHANGED <<reg, fate, left, dead, client, up, closes, stack, book, bots, foreign, cache, early, broken>>

\* Discord has sent everything that the client waits for.
BecomesReady ==
    /\ Readies # {} /\ FromLoop /\ client = "open" /\ ~ready.set
    /\ ready' = [ready EXCEPT !.set = TRUE, !.task = [r \in Readies |-> IF @[r] = "waiting" /\ r \notin left THEN "done" ELSE @[r]]]
    /\ UNCHANGED <<reg, fate, life, stack, book, bots, foreign, cache, early, broken>>

(***************************************************************************)
(* `dispatch`. A call is a record:                                         *)
(*   phase  "loop" (between two waiters), "check" (the check of `w` runs), *)
(*          "listeners" (between two listeners), "body" (one runs)         *)
(*          "parser": only for the socket, whose message first goes to the *)
(*          client, with everything else here, and then to its own waiters *)
(*   l      the list that it holds;  todo  a copy of it from the start     *)
(*   i      how many waiters (then listeners) it has visited               *)
(*   removed  the indexes to delete at the end                             *)
(*   hs     the listeners when it began to call them; then todo is those   *)
(*          that it has called                                             *)
(*   cache  the deque of messages when the call began                      *)
(***************************************************************************)
Dispatch ==
    /\ UserCode /\ begun < MaxEvents /\ Len(stack) < MaxDepth
    /\ IF Inside THEN Top.phase = "check" /\ ~Socket ELSE TRUE     \* received_message is a coroutine, so a check can't run it.
    /\ begun' = begun + 1
    /\ stack' = Pushed([ev |-> begun + 1, phase |-> IF Socket THEN "parser" ELSE "loop", w |-> 0, l |-> key, todo |-> Current,
                        i |-> 0, removed |-> <<>>, hs |-> <<>>, cache |-> cache])
    /\ UNCHANGED <<reg, fate, life, over, handled, since, asked, yes, failed, bots, more>>

\* The end of `received_message`: the client has handled the message, and the socket asks those who wait now.
ParserEnds ==
    /\ Inside /\ Top.phase = "parser"
    /\ stack' = Replaced([Top EXCEPT !.phase = "loop", !.l = key, !.todo = Current])
    /\ UNCHANGED <<reg, fate, life, book, bots, more>>

\* Later code of this call doesn't run. If a check made the call, the exception goes on into that check, which can answer
\* with it or catch it. Otherwise it ends `connect()`, and with it the bot.
Escape == stack' = Popped /\ over' = over \cup {Top.ev} /\ UNCHANGED <<handled, bots, broken>>

\* `dispatch` returns. If Discord sent the event, and it is the deletion of a cached message, the library then removes this
\* message from the cache. Without ClearInCheck it looks for it in the deque of that moment, and raises if clear() has
\* replaced the one where it found it.
Returns == broken' = (broken \/ (Len(stack) = 1 /\ Top.cache # cache /\ ~Fix("ClearInCheck")))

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
    /\ UNCHANGED <<reg, fate, life, begun, over, handled, since, yes, failed, bots, more>>

\* The ways in which a check can end. "badbool" is an answer whose bool() raises, like an array of numpy.
\* "cancelled" is a CancelledError, for example from the result() of a cancelled task. It is no Exception.
\* "badresult" is a yes after which the socket's result function raises.
Answers == {"yes", "no", "raise", "badbool", "cancelled"} \cup (IF Socket THEN {"badresult"} ELSE {})

\* Sets the result or exception of the future to `state`. That raises if the future is done. If its loop is closed, the
\* future is set, but calling its done callbacks raises. With ClosedLoop the waiter is forgotten instead.
SetFuture(w, state) ==
    IF w \in dead /\ Fix("ClosedLoop")
    THEN /\ SetCurrent(Without(Current, {w})) /\ stack' = Replaced([Top EXCEPT !.phase = "loop"])
         /\ UNCHANGED <<fut, got, sched, over, handled, bots, broken>>
    ELSE IF fut[w] # "pending"
    THEN /\ UNCHANGED <<reg, fut, got, sched>>
         /\ IF Fix("OwnCancel") THEN stack' = Replaced([Top EXCEPT !.phase = "loop"]) /\ UNCHANGED <<over, handled, bots, broken>>
            ELSE Escape
    ELSE /\ fut' = [fut EXCEPT ![w] = state] /\ got' = [got EXCEPT ![w] = IF state = "result" THEN Top.ev - (IF Mutant = "ServesLate" THEN 1 ELSE 0) ELSE 0]
         /\ UNCHANGED reg
         /\ IF w \in dead /\ (task[w] = "waiting" \/ Fix("EndedKept")) THEN Escape /\ UNCHANGED sched
            ELSE /\ Ends(w)
                 /\ stack' = Replaced([Top EXCEPT !.phase = "loop", !.removed = Append(@, Top.i)])
                 /\ UNCHANGED <<over, handled, bots, broken>>

Answer(a) ==
    /\ Inside /\ Top.phase = "check" /\ UserCode
    /\ LET w == Top.w IN
       /\ yes' = IF a \in {"yes", "badresult"} /\ yes[w] = 0 THEN [yes EXCEPT ![w] = Top.ev] ELSE yes
       /\ failed' = IF a \in {"yes", "no"} THEN failed ELSE failed \cup {w}
       /\ CASE a = "no" -> /\ stack' = Replaced([Top EXCEPT !.phase = "loop"])
                           /\ UNCHANGED <<reg, fut, got, sched, over, handled, bots, broken>>
            [] a = "yes" -> SetFuture(w, "result")
            [] a = "raise" \/ (a = "badbool" /\ Fix("BadAnswer")) \/ (a = "badresult" /\ Fix("BadResult")) ->
                 SetFuture(w, "error")
            [] a = "cancelled" /\ Fix("CancelledAnswer") -> SetFuture(w, "cancelled")
            [] OTHER -> Escape /\ UNCHANGED <<reg, fut, got, sched>>
    /\ UNCHANGED <<task, why, outcome, life, begun, since, asked, foreign, ready, cache, early>>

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
    /\ IF Eager THEN stack' = Replaced([Top EXCEPT !.phase = "listeners", !.i = 0, !.todo = <<>>, !.hs = extra]) /\ UNCHANGED <<over, broken>>
       ELSE stack' = Popped /\ over' = over \cup {Top.ev} /\ Returns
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
    /\ UNCHANGED <<fate, life, begun, since, asked, yes, failed, foreign, ready, cache, early>>

\* With Eager, `for event in extra_events[...]` runs each listener up to its first await.
Calls == IF Fix("ListenerSkipped") THEN Top.hs ELSE extra
NextListener ==
    /\ Inside /\ Top.phase = "listeners"
    /\ IF Top.i < Len(Calls)
       THEN /\ LET x == Calls[Top.i + 1]
               IN stack' = Replaced([Top EXCEPT !.i = @ + 1, !.phase = "body", !.todo = Append(@, x)])
            /\ UNCHANGED <<over, unheard, broken>>
       ELSE /\ stack' = Popped /\ over' = over \cup {Top.ev} /\ Returns
            /\ unheard' = unheard \cup {<<x, Top.ev>> : x \in Range(Top.hs) \ Range(Top.todo)}
    /\ UNCHANGED <<reg, fate, life, begun, handled, since, asked, yes, failed, extra, foreign, ready, cache, early>>
BodyEnds ==
    /\ Inside /\ Top.phase = "body" /\ stack' = Replaced([Top EXCEPT !.phase = "listeners"])
    /\ UNCHANGED <<reg, fate, life, book, bots, more>>
RemoveListener(x) ==
    /\ Listeners # {} /\ UserCode /\ x \in Range(extra) /\ extra' = Without(extra, {x})
    /\ UNCHANGED <<reg, fate, life, stack, book, unheard, more>>

(***************************************************************************)
(* The end of the client and of its loop. close() and clear() leave the    *)
(* waiters alone. A check can only start a task that closes the client.    *)
(***************************************************************************)
Close ==
    /\ FromLoop /\ client = "open" /\ closes < MaxCloses
    /\ client' = "closed" /\ closes' = closes + 1
    /\ IF Mutant = "CloseDrops" THEN SetCurrent(<<>>) ELSE UNCHANGED reg
    /\ ready' = [ready EXCEPT !.set = FALSE]
    /\ UNCHANGED <<fate, left, dead, up, bound, shut, apart, stack, book, bots, foreign, cache, early, broken>>

\* clear() of a client that is connected: the cache is empty, and everything else goes on. A check can do that.
ClearCache ==
    /\ UserCode /\ client = "open" /\ cache < MaxClears /\ cache' = cache + 1
    /\ UNCHANGED <<reg, fate, life, stack, book, bots, foreign, ready, early, broken>>

\* asyncio.run cancels all tasks first, which is Cancel and Wake here. loop.close() alone does not.
Called == {w \in Waiters : fut[w] # "none"} \cup {r \in Readies : ready.task[r] # "none"}
LoopCloses ==
    /\ LoopEnds /\ FromLoop /\ client # "open" /\ bound
    /\ up' = FALSE /\ shut' = TRUE /\ dead' = dead \cup (Called \ left) /\ sched' = sched \cap left
    /\ UNCHANGED <<reg, fut, got, task, why, outcome, left, client, bound, closes, stack, book, bots, apart, more>>

\* The same for the loops that the program has left. They need not end before the client goes on in another one.
LeftLoopCloses ==
    /\ ~Inside /\ (left \ dead # {} \/ (~bound /\ ~shut))
    /\ shut' = (shut \/ ~bound) /\ dead' = dead \cup left /\ sched' = sched \ left
    /\ UNCHANGED <<reg, fut, got, task, why, outcome, left, client, up, bound, closes, stack, book, bots, apart, more>>

\* clear() of a closed client, in any event loop or in none.
Clear ==
    /\ client = "closed" /\ ~Inside /\ client' = "cleared"
    /\ UNCHANGED <<reg, fate, left, dead, up, bound, shut, apart, closes, stack, book, bots, more>>

\* The program goes on in another event loop, before or after clear(). The client doesn't know yet.
NextLoop ==
    /\ LoopEnds /\ client # "open" /\ bound /\ ~Inside
    /\ up' = TRUE /\ bound' = FALSE /\ left' = Called
    /\ ready' = [ready EXCEPT !.tied = IF @ = "this" THEN "old" ELSE @]
    /\ UNCHANGED <<reg, fate, dead, client, closes, stack, book, bots, shut, apart, foreign, cache, early, broken>>

\* login() or `async with client`, in the event loop that runs now.
SetUp ==
    /\ client = "cleared" /\ FromLoop /\ client' = "open" /\ bound' = TRUE /\ shut' = FALSE
    /\ ready' = IF bound THEN ready ELSE NewEvent(ready)
    /\ SetCurrent(CASE Mutant = "ReopenDrops" -> <<>>
                    [] Mutant # "ReopenDrops" /\ Fix("ClosedKept") /\ ~Socket -> Without(Current, dead)
                    [] OTHER -> Current)
    /\ UNCHANGED <<fate, left, dead, up, closes, stack, book, bots, apart, foreign, cache, early, broken>>

Loop(w) == Start(w) \/ Wake(w) \/ Forget(w) \/ Collected(w)
Library == ParserEnds \/ Visit \/ AfterLoop \/ NextListener
Reopens == Clear \/ SetUp \/ (~up /\ NextLoop)
Next ==
    \/ \E w \in Waiters : Register(w) \/ Cancel(w) \/ TimeOut(w) \/ Start(w) \/ Wake(w) \/ Forget(w) \/ Collected(w)
    \/ \E r \in Readies : ReadyStart(r)
    \/ BecomesReady
    \/ Dispatch \/ ParserEnds \/ Visit \/ AfterLoop \/ NextListener \/ BodyEnds
    \/ \E a \in Answers : Answer(a)
    \/ \E x \in Listeners : RemoveListener(x)
    \/ Close \/ ClearCache \/ LoopCloses \/ LeftLoopCloses \/ Clear \/ NextLoop \/ SetUp

\* Checks and listeners end, the event loop runs what is ready, and a client that is closed is opened again and becomes ready. Nobody has
\* to cancel, dispatch or wait, or to run a loop that the client has left.
Spec ==
    /\ Init /\ [][Next]_vars
    /\ WF_vars(Library) /\ WF_vars(BodyEnds) /\ WF_vars(\E a \in Answers : Answer(a)) /\ WF_vars(Reopens)
    /\ WF_vars(BecomesReady)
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
    /\ sched \subseteq Waiters /\ dead \cup left \cup apart \subseteq Waiters \cup Readies
    /\ over \subseteq 1..begun /\ Len(stack) <= MaxDepth
    /\ client \in {"open", "closed", "cleared"} /\ foreign \cup early \subseteq Waiters /\ cache \in 0..MaxClears
    /\ ready.tied \in {"no", "this", "old"} /\ ready.task \in [Readies -> {"none", "waiting", "done", "refused", "lost"}]

\* The properties about how a wait ends promise nothing for `apart`: a wait that begins in another event loop, before login(),
\* while the client still belongs to one that isn't closed.

\* Somebody still waits for this. A task that was cancelled before it started counts until its first step.
Waiting(w) == fut[w] = "pending" /\ task[w] # "done" /\ w \notin dead

\* One waiter's check never keeps an event from another waiter that was there first.
EveryWaiterAsked ==
    \A e \in over, w \in Waiters : Waiting(w) /\ since[w] < e => e \in Range(asked[w])

\* ... or from the handlers. For the socket: it goes on reading.
EveryEventHandled == over \subseteq handled

\* The code that called `dispatch` ends without an error, too, so that the connection goes on.
ConnectionGoesOn == ~broken

\* A waiter gets no event from before its wait_for, and none twice.
OnlyNewEvents == \A w \in Waiters : \A e \in Range(asked[w]) : e > since[w]
\* For the socket "before" means: before it asks its waiters, which is after the client has handled the same message. This is
\* stronger and does not hold: a wait gets nothing from a message that had already come.
OnlyNewMessages == \A w \in early : since[w] + 1 \notin Range(asked[w])
AskedOnce == \A w \in Waiters : Cardinality(Range(asked[w])) = Len(asked[w])

\* A check is not called once its wait is over.
EndedNotAsked == [][\A w \in Waiters : asked'[w] # asked[w] => fut[w] = "pending"]_vars

\* wait_for returns the first event that meets the requirements, and ends in another way only for a reason.
OutcomeIsTrue ==
    \A w \in Waiters :
        /\ outcome[w] = "event" => yes[w] # 0 /\ got[w] = yes[w]
        /\ outcome[w] = "error" => w \in failed \cup apart
        /\ outcome[w] = "timeout" => why[w] = "timeout"
        /\ outcome[w] = "cancel" => why[w] = "cancel" \/ w \in failed

\* Who waits is in the list. Also while the client is closed, so that a wait can span a reopening.
StaysListed == \A w \in Waiters : Waiting(w) => w \in Listed

\* Extra listeners don't keep events from each other.
EveryListenerCalled == unheard = {}

\* A wait whose check said yes ends.
Served == \A w \in Waiters : (yes[w] # 0 /\ w \notin dead \cup left) ~> (outcome[w] # "none" \/ w \in dead \cup left)

\* A task that waits until the client is ready, in the event loop where the client goes on, gets there.
ReadyAccepted == \A r \in Readies : ready.task[r] # "refused" \/ r \in apart
ReadyServed == \A r \in Readies : ready.task[r] \in {"waiting", "lost"} ~> (ready.task[r] = "done" \/ r \in dead \cup left \cup apart)

\* Nothing can come for a wait that begins while the client is closed, so it is refused.
ClosedRefuses == [][client = "closed" => \A w \in Waiters : fut[w] = "none" => fut'[w] = "none"]_vars

\* The list doesn't keep a wait that is over, with its check and everything that the check refers to.
EndedNotKept ==
    \A w \in Waiters : (fut[w] # "none" /\ ~Waiting(w) /\ w \notin dead \cup left \cup apart) ~> (w \notin Listed \/ w \in dead \cup left)

\* ... or one whose loop was closed before the client was opened again.
ClosedNotKept == [][client' # client /\ client' = "open" => Range(IF key' = 0 THEN <<>> ELSE lists'[key']) \cap dead = {}]_vars
=============================================================================
