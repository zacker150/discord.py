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
SetFirst == /\ first = 0 /\ now < 1
            /\ s' = <<now, 1, second, source, "None", failed>>
SetSecond == /\ second = 0 /\ now < 2
             /\ s' = <<now, first, 1, source, "None", failed>>
CancelFirst == s' = <<now, IF Fault = "cancel" THEN first ELSE 0, second, source, "None", failed>>
CancelSecond == s' = <<now, first, 0, source, "None", failed>>
Arrive(kind) == /\ (source = "Idle" \/ (source = "Wait" /\ kind = "Thread"))
                /\ s' = <<now, first, second, kind, "None", failed>>
Release == /\ source \in {"Wait", "Socket"}
           /\ s' = <<now, first, second, "Idle", "None", failed>>
\* C1-C6: poll returns work, runs a timer, reports deadlock, or waits safely.
Poll == s' = CASE source # "Idle" ->
                 <<IF Fault = "back" THEN now-1 ELSE now, first, second,
                   IF source \in {"Wait","Socket"} THEN source ELSE "Idle",
                   IF Fault = "wake" THEN "Hang" ELSE source, failed>>
             [] first = 1 ->
                 <<IF Fault = "early" THEN 0 ELSE 1, 0, second, "Idle", "One", failed>>
             [] second = 1 -> <<2, 0, 0, "Idle", "Two", failed>>
             [] OTHER -> <<now, 0, 0, "Idle", IF Fault = "hang" THEN "Wait" ELSE "Hang", failed>>
Error == s' = <<now, first, second, source, "None", TRUE>>
Close == s' = <<now, IF Fault = "leak" THEN first ELSE 0, 0, "Idle",
                 IF failed /\ Fault # "ignore" THEN "Fail" ELSE "Clean", FALSE>>
Next == Error \/ Close \/ SetFirst \/ SetSecond \/ CancelFirst \/ CancelSecond \/ Release
        \/ Arrive("Soon") \/ Arrive("IO") \/ Arrive("Thread")
        \/ Arrive("Wait") \/ Arrive("Socket") \/ Poll
Spec == Init /\ [][Next]_s /\ (Fault = "starve" \/ WF_s(Poll))
\* C1 monotonic, C2 ordered exact deadlines, C3 cancellation, C4-C5 wake, C6 deadlock.
Monotonic == [][now' >= now]_s
Timers == [][Poll => ((out' = "One" => first = 1 /\ now' = 1)
                   /\ (out' = "Two" => first = 0 /\ second = 1 /\ now' = 2))]_s
Cancellation == [][(CancelFirst => first' = 0) /\ (CancelSecond => second' = 0)]_s
Wake == [][Poll /\ source # "Idle" => out' = source /\ now' = now]_s
Deadlock == [][Poll => ((out' = "Hang") <=> (source = "Idle" /\ first + second = 0))]_s
\* C8, C9: cleanup clears pending work and surfaces background errors.
Cleanup == [][Close => first' + second' = 0 /\ source' = "Idle" /\ ~failed']_s
Failure == [][(Error => failed') /\ (Close => (failed <=> out' = "Fail"))]_s
\* C7: no progress guarantee against continuous input or an uncooperative producer.
Progress == (<>[](source = "Idle")) => []<>(first + second = 0)
=============================================================================
