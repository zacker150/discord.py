------------------------------ MODULE TasksLoop ------------------------------
(* discord.ext.tasks.Loop: one object that owns at most one asyncio task.

   Everything runs on one event-loop thread, so Python code between two awaits
   is one step here. The public methods (Start, Stop, Cancel, Restart, Change)
   contain no await. They are enabled in every state: while the task is
   suspended the caller is other code, while the task is on the CPU the caller
   is the body, before_loop, after_loop or the error handler itself.

   Real time is replaced by order. A sleep ends "some time later" (Fire).

   Eager: asyncio.eager_task_factory is used. A new task then runs inside
   create_task() until it suspends for the first time, before start() has
   stored it in _task.
   Fixed: names of the bugs that are treated as fixed. See README.md.
   Break: deliberate mistakes that are NOT in the code. They only show that
          a property which no real bug violates is able to fail. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Eager, Fixed, Break, Counts, MaxCalls, MaxFaults

VARIABLE s
(* The Loop object:
     pc      where the task is; "idle" = there is no unfinished task
     cpu     inside user code: "fresh" (on the CPU, may still await), "wait"
             (suspended), "last" (on the CPU, will not await again)
     known   _task is the unfinished task
     fired   the clock has reached the end of the current sleep, the task did not
             resume yet (its timer may even be late)
     creq    task.cancel() was called, CancelledError was not thrown yet
     mode    "rel" (seconds=...) or "exp" (time=...);  count: 0 = None
     stopF _stop_next_iteration   cancF _is_being_cancelled   failF _has_failed
     lastFail _last_iteration_failed   cur _current_loop
     lastSet _last_iteration is not MISSING
     behind  "rel" only: _next_iteration lies in the past, so the loop catches up
     nextNew _next_iteration comes from the newest interval, or was due already
             when the interval changed
     hNew    the current sleep ends at that _next_iteration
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
     err     user code raised, and the error handler was not called yet
     entered before_loop returned, so this run owes a call of after_loop
     after   after_loop was reached
     live    number of unfinished tasks
     bad     names of rules that were broken
     calls, faults   budget used *)

Fix(b) == b \in Fixed
Flag(t, name, cond) == IF cond THEN [t EXCEPT !.bad = @ \cup {name}] ELSE t

(* "beforeerr", "error", "aftererr": the error handler, called because
   before_loop, the body or after_loop raised. *)
UserPcs   == {"before", "beforeerr", "body", "error", "after", "aftererr"}
HandlePcs == {"presleep", "drift", "postsleep"}      \* SleepHandle, can be moved
SleepPcs  == HandlePcs \cup {"yield", "backoff"}     \* plus plain asyncio.sleep
Idle(t)   == t.pc = "idle"

Init ==
  \E m \in {"rel", "exp"}, c \in Counts :
    s = [pc |-> "idle", cpu |-> "fresh", known |-> TRUE, fired |-> FALSE, creq |-> FALSE,
         armed |-> TRUE, mode |-> m, count |-> c,
         stopF |-> FALSE, cancF |-> FALSE, failF |-> FALSE,
         lastFail |-> FALSE, cur |-> 0, lastSet |-> FALSE,
         behind |-> FALSE, err |-> FALSE,
         nextNew |-> TRUE, hNew |-> TRUE, cbs |-> <<>>, ready |-> <<>>,
         want |-> "run", owed |-> FALSE, args |-> 0, good |-> 0,
         stopped |-> FALSE, dlv |-> FALSE, entered |-> FALSE, after |-> FALSE,
         live |-> 0, bad |-> {}, calls |-> 0, faults |-> 0]

-----------------------------------------------------------------------------
(* Pieces of Loop._loop. Each maps a state to the state at the next await. *)

User(t, p)  == [t EXCEPT !.pc = p, !.cpu = "fresh"]
(* The task suspends. If this is the first time, create_task() returns. *)
Sleep(t, p) == [t EXCEPT !.pc = p, !.fired = FALSE, !.armed = TRUE,
                         !.hNew = t.nextNew, !.known = TRUE]

(* The task is done. asyncio schedules its done callbacks.
   how = "clean":  the `finally` block ran to its end and reset the flags
   how = "raised": after_loop raised or was cancelled inside `finally`
   how = "early":  the run ended before the `try` block *)
End(t, how) ==
  LET v == Flag(t, "noafter", t.entered /\ ~t.after)
      u == [Flag(v, "unreported", t.err) EXCEPT !.err = FALSE]
      resets(b) == how = "clean" \/ (how = "raised" /\ Fix(b))
  IN [u EXCEPT !.pc = "idle", !.cpu = "fresh", !.creq = FALSE,
               !.known = TRUE, !.fired = FALSE, !.live = @ - 1,
               !.ready = @ \o t.cbs, !.cbs = <<>>,
               !.cancF = IF resets("StaleCancelled") THEN FALSE ELSE @,
               !.cur   = IF resets("StaleCount") THEN 0 ELSE @,
               !.stopF = IF resets("StaleStop") THEN FALSE ELSE @]

(* Enter the `finally` block: call after_loop. *)
Exit(t) ==
  User([Flag(t, "blind", t.dlv /\ ~t.cancF) EXCEPT !.after = TRUE], "after")
ExitStopped(t) == Exit(Flag(t, "stopleak", ~t.stopped))

(* `except Exception`: remember the failure and call the error handler. *)
Report(t, p) == User([t EXCEPT !.failF = TRUE, !.err = FALSE], p)

BodyStart(t) ==
  IF Fix("StopExtraRun") /\ t.stopF /\ ~t.lastFail
  THEN ExitStopped(t)
  ELSE LET a == Flag(t, "extra", t.want = "stop" /\ ~t.lastFail)
       IN User(Flag(a, "cancelbody", t.creq \/ (t.dlv /\ t.want = "cancel")), "body")

(* _get_next_sleep_time. A loop that catches up may still be behind afterwards. *)
Next1(t) == {[t EXCEPT !.nextNew = TRUE, !.behind = b] :
               b \in IF t.mode = "rel" /\ t.behind THEN BOOLEAN ELSE {FALSE}}

(* From waking up to the body. A set, because an explicit-time loop may wake a
   moment early and then sleeps once more ("clock drift"). *)
Advance(t) ==
  IF t.lastFail THEN {BodyStart(t)}
  ELSE UNION {{BodyStart(u)} \cup
              (IF t.mode = "exp" THEN {Sleep(u, "drift")} ELSE {}) :
                u \in Next1([t EXCEPT !.lastSet = TRUE])}

LoopTop(t) ==
  IF t.mode = "exp" /\ ~(Fix("RetryWaits") /\ t.lastFail)
  THEN {Sleep(t, "presleep")}
  ELSE Advance(t)

FirstCheck(t) == IF t.stopF THEN {ExitStopped(t)} ELSE LoopTop(t)

AfterBefore(t) ==    \* before_loop returned
  LET u == [t EXCEPT !.entered = TRUE, !.lastFail = FALSE, !.nextNew = TRUE,
                    !.behind = FALSE,
                    !.lastSet = IF Fix("ChangeIgnored") THEN FALSE ELSE @]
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

(* (CommandSwallows): the body waits in Bot.invoke. The command ends, and the
   body goes on as if nothing had happened. *)
Swallowed(t) == [t EXCEPT !.creq = FALSE, !.dlv = TRUE, !.cpu = "last"]

(* CancelledError is thrown at the await where the task is suspended. *)
Deliver(t) ==
  LET u == [t EXCEPT !.creq = FALSE, !.dlv = TRUE, !.fired = FALSE]
      f == [u EXCEPT !.cancF = TRUE]
  IN CASE t.pc \in {"new", "before", "beforeerr"} -> End(u, "early")
       [] t.pc = "yield" ->
            IF Fix("YieldOutsideTry") THEN Exit(f) ELSE End(u, "early")
       [] t.pc = "error" -> Exit(IF Fix("CancelInError") THEN f ELSE u)
       [] t.pc \in {"after", "aftererr"} -> End(u, "raised")
       [] OTHER -> Exit(f)

-----------------------------------------------------------------------------
(* Steps of the task *)

Begin ==        \* the first step of a new task
  /\ s.pc = "new" /\ ~s.creq
  /\ s' = User(s, "before")

DeliverCancel ==
  /\ s.creq
  /\ \/ s.pc = "new"
     \/ s.pc \in UserPcs /\ s.cpu = "wait"
     \/ s.pc \in SleepPcs
  /\ \/ s' = Deliver(s)
     \/ ~Fix("CommandSwallows") /\ s.pc = "body" /\ s' = Swallowed(s)

UserAwait ==    \* user code awaits something that really suspends
  /\ s.pc \in UserPcs /\ s.cpu = "fresh"
  /\ s' = [s EXCEPT !.cpu = "wait", !.known = TRUE]

UserResume ==   \* a slow body runs past the next iteration
  /\ s.pc \in UserPcs /\ s.cpu = "wait" /\ ~s.creq
  /\ \E late \in IF s.pc = "body" /\ s.mode = "rel" THEN BOOLEAN ELSE {FALSE} :
       s' = [s EXCEPT !.cpu = "last", !.behind = @ \/ late]

OnCpu(p) == s.pc = p /\ s.cpu # "wait"

BeforeReturns == OnCpu("before") /\ s' \in AfterBefore(s)
BodyReturns   == OnCpu("body") /\ s' \in BodyOk(s)
ErrorReturns  == OnCpu("error") /\ s' = Exit(s)
AfterReturns  == OnCpu("after") /\ s' = End(s, "clean")
BeforeErrReturns == OnCpu("beforeerr") /\ s' = End(s, "early")
AfterErrReturns  == OnCpu("aftererr") /\ s' = End(s, "raised")

Fault == s.faults < MaxFaults
Used  == [s EXCEPT !.faults = @ + 1]
Raised == [Used EXCEPT !.err = TRUE]

BodyRetryable ==   \* OSError etc. with reconnect=True: back off, then retry
  /\ Fault /\ OnCpu("body")
  /\ s' = Sleep([Used EXCEPT !.lastFail = TRUE], "backoff")
BodyFails == Fault /\ OnCpu("body") /\ s' = Report(Raised, "error")
BeforeFails ==
  /\ Fault /\ OnCpu("before")
  /\ s' = IF Fix("BeforeErrorHidden")
          THEN Report(Raised, "beforeerr") ELSE End(Raised, "early")
ErrorFails == Fault /\ OnCpu("error") /\ s' = Exit(Used)
AfterFails ==
  /\ Fault /\ OnCpu("after")
  /\ s' = IF Fix("AfterErrorHidden")
          THEN Report(Raised, "aftererr") ELSE End(Raised, "raised")
BeforeErrFails == Fault /\ OnCpu("beforeerr") /\ s' = End(Used, "early")
AfterErrFails  == Fault /\ OnCpu("aftererr") /\ s' = End(Used, "raised")

Fire ==         \* time passes: the timer of the current sleep fires
  /\ s.pc \in SleepPcs /\ ~s.fired /\ ~s.creq /\ s.armed
  /\ s' = [s EXCEPT !.fired = TRUE]

Wake ==         \* the task resumes after a sleep
  /\ s.pc \in SleepPcs /\ s.fired /\ ~s.creq
  /\ s' \in CASE s.pc = "yield"     -> FirstCheck(s)
              [] s.pc = "presleep"  -> Advance(s)
              [] s.pc = "drift"     -> {BodyStart(u) : u \in Next1(s)}
              [] s.pc = "postsleep" -> CountStep(s)
              [] s.pc = "backoff"   -> LoopTop(s)

-----------------------------------------------------------------------------
(* Public methods *)

NewRun(t) ==    \* the successful part of start()
  LET u == [t EXCEPT !.failF = FALSE, !.cpu = "fresh",
              !.pc = IF Eager THEN "before" ELSE "new",
              !.known = ~Eager \/ Fix("EagerStart"),
              !.creq = FALSE, !.fired = FALSE, !.live = @ + 1, !.owed = FALSE,
              !.good = 0, !.stopped = FALSE, !.dlv = FALSE, !.entered = FALSE,
              !.after = FALSE,
              !.stopF = IF Fix("StaleStop") THEN FALSE ELSE @]
  IN u

(* What the methods take for an unfinished task. *)
Running == ~Idle(s) /\ s.known

May  == s.calls < MaxCalls
Call == [s EXCEPT !.calls = @ + 1]

Start ==        \* start(); with an unfinished task it raises and changes nothing
  /\ May /\ ~Running
  /\ s' = NewRun([Call EXCEPT !.want = "run",
                    !.ready = IF Fix("DoubleRestart") THEN <<>> ELSE @])

Forget(t) ==    \* the fix for RestartOutlivesCancel: drop a pending restart
  IF Fix("RestartOutlivesCancel") THEN [t EXCEPT !.cbs = <<>>, !.ready = <<>>]
  ELSE t

Stop ==
  /\ May /\ (~Idle(s) \/ s.ready # <<>>)
  /\ LET t == Forget([Call EXCEPT !.owed = FALSE,
                        !.want = IF @ = "cancel" THEN @ ELSE "stop"])
     IN s' = IF ~Running THEN t ELSE [t EXCEPT !.stopF = TRUE, !.stopped = TRUE]

Cancel ==
  /\ May /\ (~Idle(s) \/ s.ready # <<>>)
  /\ LET t == Forget([Call EXCEPT !.owed = FALSE, !.want = "cancel"])
     IN s' = IF ~Running \/ s.cancF THEN t ELSE [t EXCEPT !.creq = TRUE]

(* restart(). Without an unfinished task it changes nothing. The hooks of a run
   that is being cancelled cannot restart it either: after_loop may call
   restart() to keep a loop alive, and cancel() must still end that loop. *)
Restart ==
  /\ May /\ ~Idle(s)
  /\ LET own  == s.pc \in UserPcs /\ s.cpu # "wait"   \* called by the task itself
         void == own /\ s.dlv /\ "SelfRestart" \notin Break
         n == s.args + 1
         t == IF own /\ s.dlv THEN Call
              ELSE [Call EXCEPT !.owed = TRUE, !.want = "run", !.args = n]
         u == [t EXCEPT !.cbs = IF Fix("DoubleRestart") THEN <<n>>
                                ELSE Append(@, n)]
     IN s' = IF ~Running THEN t
             ELSE IF ~s.cancF THEN [u EXCEPT !.creq = TRUE]
             ELSE IF Fix("RestartLost") /\ ~void THEN u ELSE t

RestartCallback ==   \* restart_when_over, called by asyncio
  /\ s.ready # <<>>
  /\ LET t == [s EXCEPT !.ready = Tail(@)]
         a == Flag(t, "outlive", s.want # "run")
         b == Flag(a, "args", Head(s.ready) # s.args)
     IN s' = IF Idle(s) \/ "NoStartGuard" \in Break THEN NewRun(b)
             ELSE Flag(t, "cberr", TRUE)      \* start() raises RuntimeError

(* change_interval(). `late`: last iteration + new interval is already over.
   "burst": the loop has to catch up on iterations that it was not behind on.
   "dropped": it was behind and no longer catches up. *)
Change(m, late) ==
  /\ May
  /\ LET t == [Call EXCEPT !.mode = m, !.nextNew = FALSE, !.hNew = FALSE,
                           !.behind = @ /\ m = "rel"]
         sleeps == s.pc \in HandlePcs /\ ~s.creq
         asleep == sleeps /\ ~s.fired
         due    == sleeps /\ (s.fired \/ s.behind)
         over   == m = "rel" /\ late /\ s.lastSet
         behind == over /\ (Fix("ChangeBurst") => s.behind)
                        /\ "DropBacklog" \notin Break
         used   == s.pc \in SleepPcs \cup {"body"}  \* else computed again before use
         f      == Flag(t, "burst", used /\ behind /\ ~s.behind)
         g      == Flag(f, "dropped", used /\ over /\ s.behind /\ ~behind)
     IN s' = IF due /\ Fix("ChangeSkipsIteration")
             THEN [t EXCEPT !.nextNew = s.nextNew, !.hNew = s.hNew]
             ELSE IF Idle(s) \/ ~(s.lastSet \/ Fix("ChangeIgnored")) THEN t
             ELSE [g EXCEPT !.nextNew = TRUE, !.behind = behind,
                            !.hNew = asleep,
                            !.armed = ~(asleep /\ "LostTimer" \in Break)]
ChangeInterval == \E m \in {"rel", "exp"}, late \in BOOLEAN : Change(m, late)

-----------------------------------------------------------------------------
TaskStep ==
  \/ Begin \/ DeliverCancel \/ UserAwait \/ UserResume
  \/ BeforeReturns \/ BodyReturns \/ ErrorReturns \/ AfterReturns
  \/ BeforeErrReturns \/ AfterErrReturns \/ BodyRetryable \/ BodyFails \/ BeforeFails
  \/ ErrorFails \/ AfterFails
  \/ BeforeErrFails \/ AfterErrFails \/ Fire \/ Wake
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
IdleFlagsClear      == Idle(s) => (~s.cancF /\ s.cur = 0)
StopIsFinal         == "extra" \notin s.bad
NoBodyAfterCancel   == "cancelbody" \notin s.bad
RetryAfterBackoff   == ~(s.pc = "presleep" /\ s.lastFail)
ChangeTakesEffect   == (s.pc \in HandlePcs /\ ~s.creq) => s.hNew
NoInventedBacklog   == "burst" \notin s.bad
BacklogKept         == "dropped" \notin s.bad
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
