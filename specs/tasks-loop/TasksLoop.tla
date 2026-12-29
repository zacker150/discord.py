------------------------------ MODULE TasksLoop ------------------------------
(* discord.ext.tasks.Loop: one object that owns at most one asyncio task.

   Everything runs on one event-loop thread, so Python code between two awaits
   is one step here. The public methods (Start, Stop, Cancel, Restart, Change)
   contain no await. They are enabled in every state: while the task is
   suspended the caller is other code, while the task is on the CPU the caller
   is the body, before_loop, after_loop or the error handler itself.

   Real time is replaced by order. A sleep ends "some time later" (Fire).

   Fixed: names of the bugs that are treated as fixed. See README.md.
   Break: deliberate mistakes that are NOT in the code. They only show that
          a property which no real bug violates is able to fail. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Fixed, Break, Counts, MaxCalls, MaxFaults

VARIABLE s
(* The Loop object:
     pc      where the task is; "idle" = there is no unfinished task
     cpu     inside user code: "fresh" (on the CPU, may still await), "wait"
             (suspended), "last" (on the CPU, will not await again)
     fired   the timer of the current sleep has fired, the task did not resume yet
     creq    task.cancel() was called, CancelledError was not thrown yet
     mode    "rel" (seconds=...) or "exp" (time=...);  count: 0 = None
     stopF _stop_next_iteration   cancF _is_being_cancelled   failF _has_failed
     lastFail _last_iteration_failed   cur _current_loop
     lastSet _last_iteration is not MISSING
     lastBehind, nextBehind   _last_iteration / _next_iteration lies in the past
             because of change_interval, not because the body was slow
     nextNew, hNew   _next_iteration / the sleeping timer was computed from the
             newest interval
     cbs     restart callbacks on the unfinished task (the restart's number
             stands for its arguments)
     ready   callbacks of a finished task that asyncio has yet to call
   Bookkeeping that only the properties read:
     want    the newest request: "run", "stop" or "cancel"
     owed    a restart() was accepted by nobody yet: a new run must follow
     args    number of the newest restart()
     good    successful iterations of this run
     stopped stop() was called during this run
     dlv     CancelledError was thrown into this run
     began, after   before_loop was reached / after_loop was reached
     live    number of unfinished tasks
     bad     names of rules that were broken
     calls, faults   budget used *)

Fix(b) == b \in Fixed
Flag(t, name, cond) == IF cond THEN [t EXCEPT !.bad = @ \cup {name}] ELSE t

UserPcs   == {"before", "body", "error", "after", "aftererr"}
HandlePcs == {"presleep", "drift", "postsleep"}      \* SleepHandle, can be moved
SleepPcs  == HandlePcs \cup {"yield", "backoff"}     \* plus plain asyncio.sleep
Idle(t)   == t.pc = "idle"

Init ==
  \E m \in {"rel", "exp"}, c \in Counts :
    s = [pc |-> "idle", cpu |-> "fresh", fired |-> FALSE, creq |-> FALSE,
         armed |-> TRUE, mode |-> m, count |-> c,
         stopF |-> FALSE, cancF |-> FALSE, failF |-> FALSE,
         lastFail |-> FALSE, cur |-> 0, lastSet |-> FALSE,
         lastBehind |-> FALSE, nextBehind |-> FALSE,
         nextNew |-> TRUE, hNew |-> TRUE, cbs |-> <<>>, ready |-> <<>>,
         want |-> "run", owed |-> FALSE, args |-> 0, good |-> 0,
         stopped |-> FALSE, dlv |-> FALSE, began |-> FALSE, after |-> FALSE,
         live |-> 0, bad |-> {}, calls |-> 0, faults |-> 0]

-----------------------------------------------------------------------------
(* Pieces of Loop._loop. Each maps a state to the state at the next await. *)

User(t, p)  == [t EXCEPT !.pc = p, !.cpu = "fresh"]
Sleep(t, p) == [t EXCEPT !.pc = p, !.fired = FALSE, !.armed = TRUE,
                         !.hNew = t.nextNew]

(* The task is done. asyncio schedules its done callbacks. `reset` says whether
   the last lines of the `finally` block were reached. *)
End(t, reset) ==
  LET u == Flag(t, "noafter", t.began /\ ~t.after)
      v == [u EXCEPT !.pc = "idle", !.cpu = "fresh", !.creq = FALSE,
                     !.fired = FALSE, !.live = @ - 1,
                     !.ready = @ \o t.cbs, !.cbs = <<>>]
  IN IF reset THEN [v EXCEPT !.cancF = FALSE, !.cur = 0, !.stopF = FALSE] ELSE v

(* Enter the `finally` block: call after_loop. *)
Exit(t) ==
  User([Flag(t, "blind", t.dlv /\ ~t.cancF) EXCEPT !.after = TRUE], "after")
ExitStopped(t) == Exit(Flag(t, "stopleak", ~t.stopped))

(* `except Exception`: remember the failure and call the error handler. *)
Raise(t) == User([t EXCEPT !.failF = TRUE], "error")

BodyStart(t) ==
  IF Fix("StopExtraRun") /\ t.stopF /\ ~t.lastFail
  THEN ExitStopped(t)
  ELSE LET a == Flag(t, "extra", t.want = "stop" /\ ~t.lastFail)
           b == Flag(a, "cancelbody", t.creq)
           c == Flag(b, "burst", t.mode = "rel" /\ t.lastBehind)
       IN User(c, "body")

(* _get_next_sleep_time *)
Next1(t) == [t EXCEPT !.nextNew = TRUE,
                      !.nextBehind = (t.mode = "rel" /\ t.lastBehind)]

(* From waking up to the body. A set, because an explicit-time loop may wake a
   moment early and then sleeps once more ("clock drift"). *)
Advance(t) ==
  IF t.lastFail THEN {BodyStart(t)}
  ELSE LET u == Next1([t EXCEPT !.lastSet = TRUE, !.lastBehind = t.nextBehind])
       IN {BodyStart(u)} \cup
          (IF t.mode = "exp" THEN {Sleep(u, "drift")} ELSE {})

LoopTop(t) ==
  IF t.mode = "exp" /\ ~(Fix("RetryWaits") /\ t.lastFail)
  THEN {Sleep(t, "presleep")}
  ELSE Advance(t)

FirstCheck(t) == IF t.stopF THEN {ExitStopped(t)} ELSE LoopTop(t)

AfterBefore(t) ==    \* before_loop returned
  LET u == [t EXCEPT !.lastFail = FALSE, !.nextNew = TRUE, !.nextBehind = FALSE]
  IN IF t.mode = "exp" \/ "NoYield" \in Break THEN FirstCheck(u)
     ELSE {Sleep(u, "yield")}

CountStep(t) ==
  IF t.count = 0 THEN LoopTop(t)
  ELSE LET n == IF t.cur > t.count THEN t.cur ELSE t.cur + 1
           u == [t EXCEPT !.cur = n]
       IN IF n = t.count THEN {Exit(Flag(u, "count", t.good # t.count))}
          ELSE LoopTop(u)

BodyOk(t) ==
  LET n == IF t.count = 0 \/ t.good > t.count THEN t.good ELSE t.good + 1
      u == Flag([t EXCEPT !.lastFail = FALSE, !.good = n],
                "count", t.count # 0 /\ n > t.count)
  IN IF t.stopF THEN {ExitStopped(u)}
     ELSE IF t.mode = "rel" THEN {Sleep(u, "postsleep")}
     ELSE CountStep(u)

(* CancelledError is thrown at the await where the task is suspended. *)
Deliver(t) ==
  LET u == [t EXCEPT !.creq = FALSE, !.dlv = TRUE, !.fired = FALSE]
      f == [u EXCEPT !.cancF = TRUE]
  IN CASE t.pc = "new" -> End(u, FALSE)      \* _loop never ran a single line
       [] t.pc \in {"before", "yield"} ->
            IF Fix("BeforeOutsideTry") THEN Exit(f) ELSE End(u, FALSE)
       [] t.pc = "error" -> Exit(IF Fix("CancelInError") THEN f ELSE u)
       [] t.pc \in {"after", "aftererr"} -> End(u, FALSE)
       [] OTHER -> Exit(f)

-----------------------------------------------------------------------------
(* Steps of the task *)

Begin ==        \* the first step of a new task
  /\ s.pc = "new" /\ ~s.creq
  /\ s' = User([s EXCEPT !.began = TRUE], "before")

DeliverCancel ==
  /\ s.creq
  /\ \/ s.pc = "new"
     \/ s.pc \in UserPcs /\ s.cpu = "wait"
     \/ s.pc \in SleepPcs
  /\ s' = Deliver(s)

UserAwait ==    \* user code awaits something that really suspends
  /\ s.pc \in UserPcs /\ s.cpu = "fresh"
  /\ s' = [s EXCEPT !.cpu = "wait"]

UserResume ==
  /\ s.pc \in UserPcs /\ s.cpu = "wait" /\ ~s.creq
  /\ s' = [s EXCEPT !.cpu = "last"]

OnCpu(p) == s.pc = p /\ s.cpu # "wait"

BeforeReturns == OnCpu("before") /\ s' \in AfterBefore(s)
BodyReturns   == OnCpu("body") /\ s' \in BodyOk(s)
ErrorReturns  == OnCpu("error") /\ s' = Exit(s)
AfterReturns  == OnCpu("after") /\ s' = End(s, TRUE)
AfterErrReturns == OnCpu("aftererr") /\ s' = End(s, FALSE)

Fault == s.faults < MaxFaults
Used  == [s EXCEPT !.faults = @ + 1]

BodyRetryable ==   \* OSError etc. with reconnect=True: back off, then retry
  /\ Fault /\ OnCpu("body")
  /\ s' = Sleep([Used EXCEPT !.lastFail = TRUE], "backoff")
BodyFails == Fault /\ OnCpu("body") /\ s' = Raise(Used)
BeforeFails ==
  /\ Fault /\ OnCpu("before")
  /\ s' = IF Fix("BeforeOutsideTry") THEN Raise(Used)
          ELSE End(Flag(Used, "unreported", TRUE), FALSE)
ErrorFails == Fault /\ OnCpu("error") /\ s' = Exit(Used)
AfterFails ==
  /\ Fault /\ OnCpu("after")
  /\ s' = IF Fix("AfterErrorHidden")
          THEN User([Used EXCEPT !.failF = TRUE], "aftererr")
          ELSE End(Flag(Used, "unreported", TRUE), FALSE)
AfterErrFails == Fault /\ OnCpu("aftererr") /\ s' = End(Used, FALSE)

Fire ==         \* time passes: the timer of the current sleep fires
  /\ s.pc \in SleepPcs /\ ~s.fired /\ ~s.creq /\ s.armed
  /\ s' = [s EXCEPT !.fired = TRUE]

Wake ==         \* the task resumes after a sleep
  /\ s.pc \in SleepPcs /\ s.fired /\ ~s.creq
  /\ s' \in CASE s.pc = "yield"     -> FirstCheck(s)
              [] s.pc = "presleep"  -> Advance(s)
              [] s.pc = "drift"     -> {BodyStart(Next1(s))}
              [] s.pc = "postsleep" -> CountStep(s)
              [] s.pc = "backoff"   -> LoopTop(s)

-----------------------------------------------------------------------------
(* Public methods *)

NewRun(t) ==    \* the successful part of start()
  LET u == [t EXCEPT !.failF = FALSE, !.pc = "new", !.cpu = "fresh",
              !.creq = FALSE, !.fired = FALSE, !.live = @ + 1, !.owed = FALSE,
              !.good = 0, !.stopped = FALSE, !.dlv = FALSE, !.began = FALSE,
              !.after = FALSE,
              !.stopF  = IF Fix("StaleStop") THEN FALSE ELSE @,
              !.cur    = IF Fix("StaleCount") THEN 0 ELSE @,
              !.cancF  = IF Fix("StaleCancelled") THEN FALSE ELSE @]
  IN u

May  == s.calls < MaxCalls
Call == [s EXCEPT !.calls = @ + 1]

Start ==        \* start(); with an unfinished task it raises and changes nothing
  /\ May /\ Idle(s)
  /\ s' = NewRun([Call EXCEPT !.want = "run",
                    !.ready = IF Fix("DoubleRestart") THEN <<>> ELSE @])

Forget(t) ==    \* the fix for RestartOutlivesCancel: drop a pending restart
  IF Fix("RestartOutlivesCancel") THEN [t EXCEPT !.cbs = <<>>, !.ready = <<>>]
  ELSE t

Stop ==
  /\ May /\ (~Idle(s) \/ s.ready # <<>>)
  /\ LET t == Forget([Call EXCEPT !.owed = FALSE,
                        !.want = IF @ = "cancel" THEN @ ELSE "stop"])
     IN s' = IF Idle(s) THEN t ELSE [t EXCEPT !.stopF = TRUE, !.stopped = TRUE]

Cancel ==
  /\ May /\ (~Idle(s) \/ s.ready # <<>>)
  /\ LET t == Forget([Call EXCEPT !.owed = FALSE, !.want = "cancel"])
     IN s' = IF Idle(s) \/ s.cancF THEN t ELSE [t EXCEPT !.creq = TRUE]

Restart ==      \* restart(); without an unfinished task it changes nothing
  /\ May /\ ~Idle(s)
  /\ LET n == s.args + 1
         t == [Call EXCEPT !.owed = TRUE, !.want = "run", !.args = n]
         u == [t EXCEPT !.cbs = IF Fix("DoubleRestart") THEN <<n>>
                                ELSE Append(@, n)]
     IN s' = IF ~s.cancF THEN [u EXCEPT !.creq = TRUE]
             ELSE IF Fix("RestartLost") THEN u ELSE t

RestartCallback ==   \* restart_when_over, called by asyncio
  /\ s.ready # <<>>
  /\ LET t == [s EXCEPT !.ready = Tail(@)]
         a == Flag(t, "outlive", s.want # "run")
         b == Flag(a, "args", Head(s.ready) # s.args)
     IN s' = IF Idle(s) \/ "NoStartGuard" \in Break THEN NewRun(b)
             ELSE Flag(t, "cberr", TRUE)      \* start() raises RuntimeError

(* change_interval(). `late`: last iteration + new interval is already over. *)
Change(m, late) ==
  /\ May
  /\ LET t == [Call EXCEPT !.mode = m, !.nextNew = FALSE, !.hNew = FALSE]
         asleep == s.pc \in HandlePcs /\ ~s.fired /\ ~s.creq
         behind == m = "rel" /\ late /\ s.lastSet /\ ~Fix("ChangeBurst")
     IN s' = IF Idle(s) \/ ~(s.lastSet \/ Fix("ChangeIgnored")) THEN t
             ELSE [t EXCEPT !.nextNew = TRUE, !.nextBehind = behind,
                            !.hNew = asleep,
                            !.armed = ~(asleep /\ "LostTimer" \in Break)]
ChangeInterval == \E m \in {"rel", "exp"}, late \in BOOLEAN : Change(m, late)

-----------------------------------------------------------------------------
TaskStep ==
  \/ Begin \/ DeliverCancel \/ UserAwait \/ UserResume
  \/ BeforeReturns \/ BodyReturns \/ ErrorReturns \/ AfterReturns
  \/ AfterErrReturns \/ BodyRetryable \/ BodyFails \/ BeforeFails
  \/ ErrorFails \/ AfterFails \/ AfterErrFails \/ Fire \/ Wake
Api == Start \/ Stop \/ Cancel \/ Restart \/ ChangeInterval

Next == TaskStep \/ RestartCallback \/ Api

(* Fairness: the task keeps getting CPU time, timers fire, everything user code
   awaits ends, and asyncio calls done callbacks. Nobody has to call a method. *)
Spec == Init /\ [][Next]_s /\ WF_s(TaskStep) /\ WF_s(RestartCallback)

-----------------------------------------------------------------------------
(* Safety *)
OneTask             == s.live <= 1
StopOnlyWhenAsked   == "stopleak" \notin s.bad
CountExact          == "count" \notin s.bad
CancelledFlagIsTrue == (~Idle(s) /\ s.cancF) => s.dlv
StopIsFinal         == "extra" \notin s.bad
NoBodyAfterCancel   == "cancelbody" \notin s.bad
RetryAfterBackoff   == ~(s.pc = "presleep" /\ s.lastFail)
ChangeTakesEffect   == (s.pc \in HandlePcs /\ ~s.fired /\ ~s.creq) => s.hNew
NoInventedBacklog   == "burst" \notin s.bad
ErrorsReported      == "unreported" \notin s.bad
AfterLoopRuns       == "noafter" \notin s.bad
AfterLoopSeesCancel == "blind" \notin s.bad
NewestRestartWins   == s.bad \cap {"args", "cberr"} = {}
NoRunAfterCancel    == "outlive" \notin s.bad

(* Liveness *)
Over == Idle(s) /\ s.ready = <<>>
CancelEnds     == (s.want = "cancel") ~> (Over \/ s.want # "cancel")
StopEnds       == (s.want = "stop")   ~> (Over \/ s.want # "stop")
RestartHappens == s.owed ~> ~s.owed
CountEnds      == (s.count > 0 /\ ~Idle(s)) ~> Idle(s)
KeepsRunning   == []<>(Idle(s) \/ s.pc = "body")
=============================================================================
