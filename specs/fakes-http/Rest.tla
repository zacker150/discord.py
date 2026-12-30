--------------------------- MODULE Rest ---------------------------
EXTENDS Integers, Sequences
CONSTANT Fault
VARIABLES s, op, out
vars == <<s, op, out>>
\* Two independent projections of the REST service. The last input and
\* observation stay in the state so even rejected requests label edges.
Quota == Len(s) = 7
Init == /\ s \in {<<0,0,0,0,0,0,0>>, <<1,0>>}
        /\ op = 0 /\ out = <<>>
Inputs == IF Quota THEN 1..7 ELSE 8..17
\* 1 tick, 2/3 aliases on A, 4 same bucket hash on B, 5 interaction,
\* 6 unauthorised, 7 forbidden. One IP, one principal. R1-R6.
g == s[1]
Used(i) == IF i = 4 THEN 4 ELSE 2
Age(i) == Used(i)+1
Blocked == s[6]+s[7] >= 2
Global(i) == i # 5 /\ g >= 3
Route(i) == i \in 2..4 /\ s[Used(i)] >= 2
Shared(i) == i = 4 /\ s[4] = 1
Scope(i) == CASE Blocked -> 4
              [] OTHER -> IF Global(i) THEN 3 ELSE IF Route(i) THEN 1 ELSE IF Shared(i) THEN 2 ELSE 0
Status(i) == IF Scope(i) # 0 THEN 429 ELSE IF i = 6 THEN 401 ELSE IF i = 7 THEN 403 ELSE 200
Count(i) == IF Status(i) \in {401,403,429} /\ Scope(i) \notin {2,4} THEN 1 ELSE 0
Charge(i) == i \in 2..4 /\ Scope(i) \in {0,2}
Spend(i,j) == IF Charge(i) /\ Used(i) = j THEN s[j]+1 ELSE s[j]
Timer(i,j) == IF Spend(i,j) > 0 /\ s[j+1] = 0 THEN 2 ELSE s[j+1]
Step(i) == <<IF i = 5 \/ Blocked \/ Global(i) THEN g ELSE g+1,
             Spend(i,2),Timer(i,2),Spend(i,4),Timer(i,4),s[6]+Count(i),s[7]>>
Dec(x) == IF x > 0 THEN x-1 ELSE 0
Tick == <<IF Fault = 5 THEN g ELSE 0,
          IF s[3] <= 1 THEN 0 ELSE s[2], Dec(s[3]),
          IF s[5] <= 1 THEN 0 ELSE s[4], Dec(s[5]),0,s[6]>>
\* Status, scope, remaining (-1 if absent), reset delta, retry delta.
Reply(i) ==
    LET k == Scope(i)
        hdr == i \in 2..4 /\ k < 3
    IN <<IF Fault = 1 /\ k = 1 THEN 200 ELSE Status(i), k,
         IF hdr THEN 2-Spend(i,Used(i)) ELSE -1,
         IF hdr THEN Timer(i,Used(i)) ELSE 0,
         IF k = 3 THEN 1 ELSE IF k \in {1,2} THEN s[Age(i)] ELSE 0>>
\* Webhook W1-W4. Observe live token and most recent target (0 absent,
\* 1 sent, 2 edited). 8 wait, 9 no wait, 10 fetch, 11 patch, 12 delete,
\* 13 bad token, 14 delete hook, 15 empty, 16/17 lose reply before/after.
Result(i) ==
    IF i = 16 THEN <<502,0>>
    ELSE IF s[1] = 0 THEN <<404,10015>>
    ELSE CASE i = 13 -> <<401,50027>>
           [] i = 15 -> <<400,50006>>
           [] i = 17 -> <<502,0>>
           [] i \in 10..12 /\ s[2] = 0 -> <<404,10008>>
           [] OTHER -> IF i \in {9,12,14} THEN <<204,0>> ELSE <<200,IF i = 10 THEN s[2] ELSE IF i = 11 THEN 2 ELSE 1>>
Effect(i) ==
    IF s[1] = 0 THEN s
    ELSE CASE i = 14 -> <<0,s[2]>>
           [] i \in {8,9,17} -> <<1,1>>
           [] i = 11 /\ s[2] # 0 -> <<1,2>>
           [] i = 12 -> <<1,0>>
           [] OTHER -> s
Request(i) ==
    /\ op' = i
    /\ IF Quota THEN
          IF i = 1 THEN s' = Tick /\ out' = <<>>
          ELSE /\ out' = Reply(i)
               /\ s' = IF Fault = 2 /\ i = 5 THEN [Step(i) EXCEPT ![1] = 1]
                       ELSE IF Fault = 3 /\ i = 6 THEN [Step(i) EXCEPT ![6] = 0] ELSE Step(i)
       ELSE /\ out' = IF Fault = 4 /\ i = 9 THEN <<200,1>> ELSE Result(i)
            /\ s' = IF Fault = 6 /\ i = 16 THEN <<1,1>> ELSE Effect(i)
Next == \E i \in Inputs : Request(i)
\* Time must advance, but the client need never retry.
Spec == Init /\ [][Next]_vars /\ WF_vars(Quota /\ Request(1))
\* R2,R3: denied requests never report success. R4: callbacks don't spend global budget.
Limited == Quota /\ op \in 2..7 => (out[2] # 0 <=> out[1] = 429)
Exempt == [][Quota /\ op' = 5 => s'[1] = g]_vars
\* R5: unauthorised requests count towards the IP limit until blocked.
Invalid == [][Quota /\ op' = 6 /\ ~Blocked => s'[6] = s[6]+1]_vars
\* W2, W4: quiet sends return no content. Failure before delivery has no effect.
Quiet == ~Quota /\ op = 9 /\ s[1] = 1 => out = <<204,0>>
Before == [][~Quota /\ op' = 16 => s' = s]_vars
\* R4: every exhausted global counter eventually refills.
Refill == (Quota /\ g = 3) ~> (g = 0)
====================================================================
