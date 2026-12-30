------------------------------- MODULE Clock -------------------------------
EXTENDS Integers, TLC
CONSTANT Fault
\* At most two distinct deadlines, and one externally visible source per poll.
\* A source may be ready, promised by another thread, or an idle socket.
\* The environment can stop making progress, cancel twice, or never post.
VARIABLE s
now == s[1]
first == s[2]
second == s[3]
source == s[4]
out == s[5]
failed == s[6]
Init == s = <<0, 0, 0, "Idle", "None", FALSE>>
Open == out \notin {"Clean","Fail"}
SetFirst == /\ Open /\ first = 0 /\ now < 1
            /\ s' = <<now, 1, second, source, "None", IF Fault = "Forget" THEN FALSE ELSE failed>>
SetSecond == /\ Open /\ second = 0 /\ now < 2
             /\ s' = <<now, first, 1, source, "None", failed>>
CancelFirst == Open /\ s' = <<now, IF Fault = "cancel" THEN first ELSE 0, second, source, "Cancelled1", failed>>
CancelSecond == Open /\ s' = <<now, first, 0, source, "Cancelled2", failed>>
Arrive(kind) == /\ Open /\ (source = "Idle" \/ (source = "Wait" /\ kind = "Thread"))
                /\ s' = <<now, first, second, kind, "None", failed>>
Release == /\ Open /\ source \in {"Wait", "Socket"}
           /\ s' = <<now, first, second, "Idle", "None", failed>>
\* C1-C6: poll returns work, runs a timer, reports deadlock, or waits safely.
Poll == Open /\ s' = CASE source # "Idle" ->
                 <<IF Fault = "back" THEN now-1 ELSE now, first, second,
                   IF source \in {"Wait","Socket"} THEN source ELSE "Idle",
                   IF Fault = "wake" THEN "Hang" ELSE source, failed>>
             [] source = "Idle" /\ first = 1 ->
                 <<IF Fault = "early" THEN 0 ELSE 1, 0,
                   IF Fault = "LostSecond" THEN 0 ELSE second, "Idle",
                   IF Fault = "Drop" THEN "None" ELSE "One", failed>>
             [] source = "Idle" /\ first = 0 /\ second = 1 -> <<2, 0, 0, "Idle", "Two", failed>>
             [] OTHER -> <<now, 0, 0, "Idle", IF Fault = "hang" THEN "Wait" ELSE "Hang", failed>>
Error == Open /\ s' = <<now, first, second, source, "None", TRUE>>
Close == Open /\ s' = <<now, IF Fault = "leak" THEN first ELSE 0, 0, "Idle",
                 IF failed /\ Fault # "ignore" THEN "Fail" ELSE "Clean", FALSE>>
Done == ~Open /\ UNCHANGED s
Next == Done \/ Error \/ Close \/ SetFirst \/ SetSecond \/ CancelFirst \/ CancelSecond \/ Release
        \/ Arrive("Soon") \/ Arrive("IO") \/ Arrive("Thread")
        \/ Arrive("Wait") \/ Arrive("Socket") \/ Poll
Spec == Init /\ [][Next]_s /\ (Fault = "starve" \/ WF_s(Poll))
\* C1-C9. Check the whole successor relation per input, including self-loops
\* (which a temporal action property would allow as stuttering). EXCEPT
\* preserves every field outside the action's write set.
Matches(step, allowed, expected) ==
    /\ (ENABLED step) = allowed
    /\ ~ENABLED (step /\ s' # expected)

Running == ~(out = "Fail" \/ out = "Clean")
Silent == [s EXCEPT ![5] = "None"]
AfterPoll ==
    IF source \in {"Soon", "IO", "Thread"} THEN [s EXCEPT ![4] = "Idle", ![5] = source]
    ELSE IF source \in {"Wait", "Socket"} THEN [s EXCEPT ![5] = source]
    ELSE IF first # 0 THEN [s EXCEPT ![1] = 1, ![2] = 0, ![5] = "One"]
    ELSE IF second # 0 THEN [s EXCEPT ![1] = 2, ![3] = 0, ![5] = "Two"]
    ELSE [s EXCEPT ![5] = "Hang"]

Contracts ==
    /\ Matches(SetFirst, Running /\ first # 1 /\ now = 0, [Silent EXCEPT ![2] = 1])
    /\ Matches(SetSecond, Running /\ second # 1 /\ now \in {0,1}, [Silent EXCEPT ![3] = 1])
    /\ Matches(CancelFirst, Running, [s EXCEPT ![2] = 0, ![5] = "Cancelled1"])
    /\ Matches(CancelSecond, Running, [s EXCEPT ![3] = 0, ![5] = "Cancelled2"])
    /\ \A k \in {"Soon", "IO", "Thread", "Wait", "Socket"} :
          Matches(Arrive(k), Running /\ source \in (IF k = "Thread" THEN {"Idle","Wait"} ELSE {"Idle"}),
                  [Silent EXCEPT ![4] = k])
    /\ Matches(Release, Running /\ (source = "Wait" \/ source = "Socket"), [Silent EXCEPT ![4] = "Idle"])
    /\ Matches(Poll, Running, AfterPoll)
    /\ Matches(Error, Running, [Silent EXCEPT ![6] = TRUE])
    /\ Matches(Close, Running, <<now, 0, 0, "Idle", IF failed THEN "Fail" ELSE "Clean", FALSE>>)
    /\ Matches(Done, ~Running, s)

\* C1 monotonic, C2 ordered exact deadlines, C3 cancellation, C4-C5 wake, C6 deadlock.
Monotonic == [][now' >= now]_s
Timers == [][Poll /\ source = "Idle" =>
             /\ (first = 1 => out' = "One" /\ now' = 1 /\ first' = 0)
             /\ (first = 0 /\ second = 1 => out' = "Two" /\ now' = 2 /\ second' = 0)]_s
\* C2-C3. Only firing, explicit cancellation or closing can remove a live timer.
Preserve == [][(first = 1 /\ ~CancelFirst /\ ~Close /\ out' # "One" => first' = 1)
            /\ (second = 1 /\ ~CancelSecond /\ ~Close /\ out' # "Two" => second' = 1)]_s
Cancellation == [][(CancelFirst => first' = 0) /\ (CancelSecond => second' = 0)]_s
Wake == [][Poll /\ source # "Idle" => out' = source /\ now' = now]_s
Deadlock == [][Poll => ((out' = "Hang") <=> (source = "Idle" /\ first + second = 0))]_s
\* C8, C9: cleanup clears pending work and surfaces background errors.
Cleanup == [][Close => first' + second' = 0 /\ source' = "Idle" /\ ~failed']_s
Failure == [][((Error \/ failed) /\ ~Close => failed')
           /\ (Close => (failed <=> out' = "Fail"))]_s
\* C7: no progress guarantee against continuous input or an uncooperative producer.
Progress == (<>[](source = "Idle")) =>
             /\ [](first = 1 => (<>(out = "One") \/ <>(out = "Cancelled1" \/ ~Open)))
             /\ [](second = 1 => (<>(out = "Two") \/ <>(out = "Cancelled2" \/ ~Open)))
=============================================================================
