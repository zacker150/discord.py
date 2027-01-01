------------------------------ MODULE ViewLife ------------------------------
(***************************************************************************)
(* How one view (or modal) starts, times out, is stopped and is waited     *)
(* for: discord/ui/view.py `BaseView`.                                     *)
(*                                                                         *)
(* One event-loop thread. An action is one run of Python code without a    *)
(* suspending `await`. The app may end the event loop and go on in a new   *)
(* one, as with two calls of Client.run. Time is the number of ticks left  *)
(* until something is due. The event loop isn't starved: code that is      *)
(* ready runs before the next tick.                                        *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Waiters,     \* Tasks that call `await view.wait()`.
    Timeouts,    \* The values `timeout` can have, in ticks. 0 means no timeout, like None.
    MaxSends,    \* How many sends and edits with this view.
    MaxClicks,   \* How many clicks.
    MaxSets,     \* How many times the app assigns `view.timeout`.
    MaxRestarts, \* How many times the app goes on in a new event loop.
    Fixed,       \* Names of the bugs treated as fixed.
    Mutant       \* A mistake made on purpose, to see a property fail. "" is none.

CONSTANT None    \* No timeout, no expiry.

Fix(b) == b \in Fixed

VARIABLES
    fut,         \* `__stopped`: "none" (no future), "pending", "stopped" (False), "timedout" (True),
                 \* "cancelled".
    timeout,     \* `timeout`.
    expiry,      \* `__timeout_expiry`, as ticks from now.
    timer,       \* `__timeout_task`: "off" (no task), "ready" (about to run), "sleeping", "done".
    wake,        \* When the sleeping timer task wakes up, in ticks from now.
    listening,   \* `__cancel_callback` is set.
    stored,      \* The view's buttons are in the store.
    buttons,     \* The view has buttons that can be clicked, not only links or text.
    sending,     \* A request with this view is in flight.
    clicked,     \* A click's `_scheduled_task` is running, before it refreshes the timeout.
    waiter,      \* waiter[w]: "idle", "waiting", "stopped" or "timedout" (what `wait` returned),
                 \* "cancelled" (the app cancelled the task), "hurt" (CancelledError or RuntimeError out of
                 \* nowhere).
    oldFut,      \* `__stopped` belongs to an event loop that is closed.
    oldLoop,     \* `__loop`, where the view listens, is closed.
    \* Bookkeeping for the properties.
    over,        \* "no", or how the view ended as the app sees it: "stopped" or "timedout".
    sent,        \* A message with this view was sent while the view was not over.
    overdue,     \* A tick passed although the timeout had run out.
    dropped,     \* A click was thrown away although the view wasn't over.
    late,        \* Whether the last new timeout came from another thread, which can't restart the timer:
                 \* "no", "late" (it counts when the timer wakes up), or "never" (there is no timer).
    sends, clicks, sets, restarts

loops == <<oldFut, oldLoop, restarts>>
vars == <<fut, timeout, expiry, timer, wake, listening, stored, buttons, sending, clicked, waiter,
          over, sent, overdue, dropped, late, sends, clicks, sets, loops>>

HasTimeout(t) == t \notin {None, 0}

Init ==
    \* Before the fix of MadeOutsideLoop: "pending" is a view made with a running event loop, "none" one made without.
    \* With the fix, every view starts with "none", and its first wait() makes the future. Starting with "pending" too
    \* only adds behavior.
    /\ fut \in {"none", "pending"}
    /\ timeout \in Timeouts \cup {None}
    /\ expiry = None /\ timer = "off" /\ wake = 0
    /\ listening = FALSE /\ stored = FALSE
    /\ buttons \in BOOLEAN
    /\ sending = FALSE /\ clicked = FALSE
    /\ waiter = [w \in Waiters |-> "idle"]
    /\ over = "no" /\ sent = FALSE /\ overdue = FALSE /\ dropped = FALSE /\ late = "no"
    /\ sends = 0 /\ clicks = 0 /\ sets = 0
    /\ oldFut = FALSE /\ oldLoop = FALSE /\ restarts = 0

Done == fut \notin {"none", "pending"}   \* is_finished

\* Whether clicks and the timeout work. Without the fix they need the future.
Works == fut = "pending" \/ (fut = "none" /\ Fix("MadeOutsideLoop"))

\* Any send or edit with the view, up to the request.
StartSend ==
    /\ sends < MaxSends /\ sends' = sends + 1
    /\ ~sending /\ sending' = TRUE
    /\ UNCHANGED <<loops, fut, timeout, expiry, timer, wake, listening, stored, buttons, clicked, waiter,
                   over, sent, overdue, dropped, clicks, sets, late>>

\* A new timer task. A task that is replaced is cancelled and never runs again.
StartTimer(t) == expiry' = t /\ timer' = "ready" /\ wake' = 0

\* __restart_timeout in the fix.
RestartTimer(t) == IF HasTimeout(t) THEN StartTimer(t) ELSE expiry' = None /\ timer' = "off" /\ wake' = 0

\* The answer: `if view and not view.is_finished() and view.is_dispatchable(): store_view(...)`, then
\* ViewStore.add_view and _start_listening_from_store. InteractionResponse.send_message doesn't check
\* is_dispatchable, so `check` is FALSE.
SendDone(check) ==
    /\ sending /\ sending' = FALSE
    /\ sent' = (sent \/ over = "no")
    /\ UNCHANGED <<oldFut, restarts>>
    /\ oldLoop' = (oldLoop /\ ~(~Done /\ (buttons \/ ~check)))
    /\ IF ~Done /\ (buttons \/ ~check)
       THEN /\ listening' = TRUE
            /\ stored' = buttons
            /\ IF HasTimeout(timeout) \/ Fix("TimeoutChange") THEN RestartTimer(timeout) /\ late' = "no"
               ELSE UNCHANGED <<expiry, timer, wake, late>>
       ELSE UNCHANGED <<listening, stored, expiry, timer, wake, late>>
    /\ UNCHANGED <<fut, timeout, buttons, clicked, waiter, over, overdue, dropped, sends, clicks, sets>>

\* The request raises.
SendFailed ==
    /\ sending /\ sending' = FALSE
    /\ UNCHANGED <<loops, fut, timeout, expiry, timer, wake, listening, stored, buttons, clicked, waiter,
                   over, sent, overdue, dropped, sends, clicks, sets, late>>

\* `view.timeout = t`. The fix restarts the timer of a view that is listening.
SetTimeout(t) ==
    /\ sets < MaxSets /\ sets' = sets + 1
    /\ t # timeout /\ timeout' = t
    /\ IF Fix("TimeoutChange")
       THEN IF ~listening THEN UNCHANGED <<expiry, timer, wake, late>>
            ELSE IF oldLoop THEN expiry' = t /\ late' = "never" /\ UNCHANGED <<timer, wake>>
            ELSE RestartTimer(t) /\ late' = "no"
       ELSE /\ expiry' = IF timer # "off" THEN t ELSE expiry
            /\ UNCHANGED <<timer, wake, late>>
    /\ UNCHANGED <<loops, fut, listening, stored, buttons, sending, clicked, waiter,
                   over, sent, overdue, dropped, sends, clicks>>

\* The same from another thread, with or without an event loop of its own. The timer runs in the loop where the
\* view listens, so it can't be restarted from there.
SetTimeoutInThread(t) ==
    /\ sets < MaxSets /\ sets' = sets + 1
    /\ t # timeout /\ timeout' = t
    /\ IF listening
       THEN /\ expiry' = IF timer # "off" \/ Fix("TimeoutChange") THEN t ELSE expiry
            /\ late' = IF timer \in {"ready", "sleeping"} THEN "late" ELSE "never"
            /\ IF Mutant = "ThreadCancels" THEN timer' = "off" /\ wake' = 0 ELSE UNCHANGED <<timer, wake>>
       ELSE UNCHANGED <<expiry, timer, wake, late>>
    /\ UNCHANGED <<loops, fut, listening, stored, buttons, sending, clicked, waiter,
                   over, sent, overdue, dropped, sends, clicks>>

\* _dispatch_timeout, called by the timer task as its last act.
TimeOut ==
    /\ timer' = "done" /\ UNCHANGED wake
    /\ IF ~Works
       THEN UNCHANGED <<fut, listening, stored, over>>
       ELSE /\ fut' = "timedout" /\ over' = "timedout"
            /\ listening' = FALSE /\ stored' = FALSE

\* One round of the loop in __timeout_task_impl.
RunTimer ==
    /\ timer = "ready"
    /\ IF timeout = None
       THEN timer' = "done" /\ UNCHANGED <<fut, listening, stored, over, wake>>
       ELSE IF expiry = None \/ expiry = 0
       THEN TimeOut
       ELSE timer' = "sleeping" /\ wake' = expiry /\ UNCHANGED <<fut, listening, stored, over>>
    /\ UNCHANGED <<loops, timeout, expiry, buttons, sending, clicked, waiter, sent, overdue, dropped,
                   sends, clicks, sets, late>>

\* asyncio.sleep returns.
WakeTimer ==
    /\ timer = "sleeping" /\ wake = 0
    /\ IF Mutant = "NoRecheck" THEN TimeOut
       ELSE timer' = "ready" /\ UNCHANGED <<fut, listening, stored, over, wake>>
    /\ UNCHANGED <<loops, timeout, expiry, buttons, sending, clicked, waiter,
                   sent, overdue, dropped, sends, clicks, sets, late>>

Minus1(x) == IF x = None \/ x = 0 THEN x ELSE x - 1

Tick ==
    /\ timer # "ready" /\ ~(timer = "sleeping" /\ wake = 0)
    /\ (expiry # None /\ expiry > 0) \/ (timer = "sleeping" /\ wake > 0)
    /\ expiry' = Minus1(expiry)
    /\ wake' = Minus1(wake)
    /\ overdue' = (overdue \/ (sent /\ over = "no" /\ HasTimeout(timeout) /\ expiry = 0 /\ late = "no"))
    /\ UNCHANGED <<loops, fut, timeout, timer, listening, stored, buttons, sending, clicked, waiter,
                   over, sent, dropped, sends, clicks, sets, late>>

\* ViewStore.dispatch_view finds the button, and BaseView._dispatch_item starts a task.
Click ==
    /\ stored /\ clicks < MaxClicks /\ clicks' = clicks + 1
    /\ ~clicked
    /\ IF Works THEN clicked' = TRUE /\ UNCHANGED dropped
                ELSE clicked' = FALSE /\ dropped' = (dropped \/ over = "no")
    /\ UNCHANGED <<loops, fut, timeout, expiry, timer, wake, listening, stored, buttons, sending, waiter,
                   over, sent, overdue, sends, sets, late>>

\* _scheduled_task after the checks: the click restarts the timeout.
RunClick ==
    /\ clicked /\ clicked' = FALSE
    /\ expiry' = IF HasTimeout(timeout) THEN timeout ELSE expiry
    /\ UNCHANGED <<loops, fut, timeout, timer, wake, listening, stored, buttons, sending, waiter,
                   over, sent, overdue, dropped, sends, clicks, sets, late>>

\* The app, or Modal._scheduled_task after a submission, calls stop().
Stop ==
    /\ over = "no" /\ over' = "stopped"
    /\ fut' = IF Works THEN "stopped" ELSE fut
    /\ IF oldFut /\ ~Fix("ClosedLoop")
       THEN UNCHANGED <<expiry, timer, wake, listening, stored>>   \* set_result raises: the loop is closed
       ELSE /\ expiry' = None /\ timer' = "off" /\ wake' = 0
            /\ listening' = FALSE /\ stored' = (stored /\ ~listening)
    /\ UNCHANGED <<timeout, loops, buttons, sending, clicked, waiter, sent, overdue, dropped, sends, clicks, sets, late>>

StartWait(w) ==
    /\ waiter[w] = "idle"
    /\ IF oldFut /\ fut = "pending" /\ ~Fix("ClosedLoop")
       THEN waiter' = [waiter EXCEPT ![w] = "hurt"] /\ UNCHANGED <<fut, oldFut>>
       ELSE /\ waiter' = [waiter EXCEPT ![w] = "waiting"]
            /\ fut' = IF fut = "none" THEN "pending" ELSE fut
            /\ oldFut' = (oldFut /\ fut # "pending")      \* A new future takes the place of the old one
    /\ UNCHANGED <<oldLoop, restarts, timeout, expiry, timer, wake, listening, stored, buttons, sending, clicked,
                   over, sent, overdue, dropped, sends, clicks, sets, late>>

FinishWait(w) ==
    /\ waiter[w] = "waiting" /\ Done
    /\ waiter' = [waiter EXCEPT ![w] = IF fut = "cancelled" THEN "hurt" ELSE fut]
    /\ UNCHANGED <<loops, fut, timeout, expiry, timer, wake, listening, stored, buttons, sending, clicked,
                   over, sent, overdue, dropped, sends, clicks, sets, late>>

\* The app cancels a waiting task, for example with asyncio.wait_for(view.wait(), 60). Cancelling a
\* task cancels the future that it awaits. The fix awaits asyncio.shield(future).
CancelWait(w) ==
    /\ waiter[w] = "waiting" /\ waiter' = [waiter EXCEPT ![w] = "cancelled"]
    /\ fut' = IF fut = "pending" /\ ~Fix("CancelledWait") THEN "cancelled" ELSE fut
    /\ UNCHANGED <<loops, timeout, expiry, timer, wake, listening, stored, buttons, sending, clicked,
                   over, sent, overdue, dropped, sends, clicks, sets, late>>

\* The event loop ends and the app goes on in a new one. asyncio.run cancels all tasks at the end. The client
\* needs Client.clear before its next login, and that makes an empty store.
Restart ==
    /\ restarts < MaxRestarts /\ restarts' = restarts + 1
    /\ oldFut' = (oldFut \/ fut = "pending") /\ oldLoop' = (oldLoop \/ listening)
    /\ waiter' = [w \in Waiters |-> IF waiter[w] = "waiting" THEN "cancelled" ELSE waiter[w]]
    /\ fut' = IF fut = "pending" /\ ~Fix("CancelledWait") /\ \E w \in Waiters : waiter[w] = "waiting"
              THEN "cancelled" ELSE fut
    /\ timer' = IF timer = "off" THEN "off" ELSE "done"
    /\ wake' = 0
    /\ stored' = FALSE /\ sending' = FALSE /\ clicked' = FALSE
    /\ sent' = FALSE                              \* The view has to be sent or added again
    /\ UNCHANGED <<timeout, expiry, listening, buttons, over, overdue, dropped, late, sends, clicks, sets>>

Next ==
    \/ Restart
    \/ StartSend \/ SendDone(TRUE) \/ SendDone(FALSE) \/ SendFailed
    \/ RunTimer \/ WakeTimer \/ Tick \/ Click \/ RunClick \/ Stop
    \/ \E t \in Timeouts \cup {None} : SetTimeout(t) \/ SetTimeoutInThread(t)
    \/ \E w \in Waiters : StartWait(w) \/ FinishWait(w) \/ CancelWait(w)

\* The event loop runs what is ready, time passes, and a request ends (it may fail). Nobody has to
\* click, stop, or cancel.
Fairness ==
    /\ WF_vars(RunTimer) /\ WF_vars(WakeTimer) /\ WF_vars(Tick) /\ WF_vars(RunClick)
    /\ WF_vars(SendDone(TRUE) \/ SendDone(FALSE) \/ SendFailed)
    /\ \A w \in Waiters : WF_vars(FinishWait(w))

Spec == Init /\ [][Next]_vars /\ Fairness

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

TypeOK ==
    /\ fut \in {"none", "pending", "stopped", "timedout", "cancelled"}
    /\ timeout \in Timeouts \cup {None}
    /\ timer \in {"off", "ready", "sleeping", "done"}
    /\ waiter \in [Waiters -> {"idle", "waiting", "stopped", "timedout", "cancelled", "hurt"}]
    /\ over \in {"no", "stopped", "timedout"}

\* A click on a view that isn't over is never thrown away.
ClickHandled == ~dropped

\* A view that is over has nothing in the store, and says that it's finished.
OverMeansGone == over # "no" => ~stored /\ ~listening /\ Done

\* `wait` returns how the view ended. It raises only CancelledError, and only in a task that was cancelled.
WaitTellsTruth == \A w \in Waiters :
    /\ waiter[w] # "hurt"
    /\ waiter[w] \in {"stopped", "timedout"} => waiter[w] = over

\* A view times out when its timeout has run out: not later, and not earlier. A timeout of 0 never runs
\* out. A timeout that was set in another thread may count too late.
OnTime == ~overdue
NotEarly == [][over = "no" /\ over' = "timedout" =>
    /\ timeout # None /\ expiry = 0
    /\ timeout = 0 => late # "no"]_vars

\* A view that was sent with buttons and has a timeout ends. Exception: it had no timer, and the timeout
\* was set in another thread.
TimesOut == <>[](sent /\ buttons /\ HasTimeout(timeout) /\ late # "never" => over # "no")

\* Nobody waits forever for a view that is over.
WaitReturns == \A w \in Waiters : waiter[w] = "waiting" /\ over # "no" ~> waiter[w] # "waiting"

\* A known limit: this doesn't hold, with or without the fixes. Views with only links aren't stored,
\* so their timeout never starts.
LimitLinksTimeOut == <>[](sent /\ HasTimeout(timeout) /\ late # "never" => over # "no")
=============================================================================
