--------------------------- MODULE Rest ---------------------------
EXTENDS Integers, Sequences
CONSTANT Fault
VARIABLES s, op, out
vars == <<s, op, out>>
\* Three independent projections of the REST service. The last input and
\* observation stay in the state so even rejected requests label edges.
Quota == Len(s) = 7
Hook == Len(s) = 2
Steps == Len(s) = 1
Init == /\ s \in {<<0,0,0,0,0,0,0>>, <<1,0>>, <<0>>}
        /\ op = 0 /\ out = <<>>
Inputs == IF Steps THEN 18..19 ELSE IF Quota THEN 1..7 ELSE 8..17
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
    IF i \in {16,17} THEN <<502,0>>
    ELSE IF s[1] = 0 THEN <<404,10015>>
    ELSE CASE i = 13 -> <<401,50027>>
           [] i = 15 -> <<400,50006>>
           [] i \in 10..12 /\ s[2] = 0 -> <<404,10008>>
           [] OTHER -> IF i \in {9,12,14} THEN <<204,0>> ELSE <<200,IF i = 10 THEN s[2] ELSE IF i = 11 THEN 2 ELSE 1>>
Effect(i) ==
    IF s[1] = 0 THEN s
    ELSE CASE i = 14 -> <<0,s[2]>>
           [] i \in {8,9,17} -> <<1,1>>
           [] i = 11 /\ s[2] # 0 -> <<1,2>>
           [] i = 12 -> <<1,0>>
           [] OTHER -> s
\* R2-R3. One webhook bucket, 5 slots at 4 deciseconds per slot.
\* s[1] is the time until full, relative to now. 18 ticks, 19 sends.
\* Observation: status, remaining, reset delta, header seconds, body delta.
Leaky(i) ==
    LET full == s[1]
        accept == full + 4 <= 20
        reset == IF accept THEN full + 4 ELSE full
        delay == full + 4 - 20
    IN IF i = 18 THEN s' = <<Dec(full)>> /\ out' = <<>>
       ELSE /\ s' = <<reset>>
            /\ out' = <<IF accept THEN 200 ELSE 429, (20-reset) \div 4, reset,
                        IF accept THEN 0 ELSE (reset+9) \div 10,
                        IF accept THEN 0 ELSE IF delay < 3 THEN 3 ELSE delay>>
Request(i) ==
    /\ i \in Inputs
    /\ op' = i
    /\ IF Steps THEN Leaky(i) ELSE IF Quota THEN
          IF i = 1 THEN s' = Tick /\ out' = <<>>
          ELSE /\ out' = Reply(i)
               /\ s' = IF Fault = 2 /\ i = 5 THEN [Step(i) EXCEPT ![1] = 1]
                       ELSE IF Fault = 3 /\ i = 6 THEN [Step(i) EXCEPT ![6] = 0] ELSE Step(i)
       ELSE /\ out' = IF Fault = 4 /\ i = 9 THEN <<200,1>> ELSE Result(i)
            /\ s' = IF Fault = 6 /\ i = 16 THEN <<1,1>> ELSE Effect(i)
Next == \E i \in 1..19 : Request(i)
\* Time must advance, but the client need never retry.
Spec == Init /\ [][Next]_vars /\ WF_vars(Quota /\ Request(1))

\* R1-R6, W1-W5, D1. Check each input separately, even if it stutters.
\* A contract gives the entire successor and observation. Fields omitted
\* from EXCEPT stay unchanged, including the other channel and older errors.
Matches(i, state, answer) ==
    /\ ENABLED Request(i)
    /\ ~ENABLED (Request(i) /\ <<s',op',out'>> # <<state,i,answer>>)

\* R2, R4, R5. One second releases the global budget, moves the invalid
\* log by one slot and retains only routes opened this second.
Advance ==
    Matches(1, <<0, IF s[3] = 2 THEN s[2] ELSE 0, IF s[3] = 2 THEN 1 ELSE 0,
                    IF s[5] = 2 THEN s[4] ELSE 0, IF s[5] = 2 THEN 1 ELSE 0,
                    0, s[6]>>, <<>>)

\* R1-R3, R6. A and B both allow two spends. Only the first on B
\* can succeed. The second spends personal capacity but is shared-limited.
Channel(i, j) ==
    LET paid == [s EXCEPT ![1] = @+1]
        until == s[j+1]
    IN CASE s[j] = 0 -> Matches(i, [paid EXCEPT ![j] = 1, ![j+1] = 2], <<200,0,1,2,0>>)
         [] s[j] = 2 -> Matches(i, [paid EXCEPT ![6] = @+1], <<429,1,0,until,until>>)
         [] OTHER -> Matches(i, [paid EXCEPT ![j] = 2],
                            IF j = 2 THEN <<200,0,0,until,0>> ELSE <<429,2,0,until,until>>)

\* R4-R6. IP restriction precedes the callback exemption. Global denials
\* add one invalid request. Authentication failures spend global capacity.
Budget(i) ==
    IF s[7]+s[6] >= 2 THEN Matches(i, s, <<429,4,-1,0,0>>)
    ELSE IF i = 5 THEN Matches(i, s, <<200,0,-1,0,0>>)
    ELSE IF s[1] = 3 THEN Matches(i, [s EXCEPT ![6] = @+1], <<429,3,-1,0,1>>)
    ELSE CASE i \in {2,3} -> Channel(i, 2)
           [] i = 4 -> Channel(i, 4)
           [] i = 6 -> Matches(i, [s EXCEPT ![1] = @+1, ![6] = @+1], <<401,0,-1,0,0>>)
           [] i = 7 -> Matches(i, [s EXCEPT ![1] = @+1, ![6] = @+1], <<403,0,-1,0,0>>)

\* W1-W5, D1. A lost confirmation hides the endpoint result, including
\* an unknown webhook. It can only create a message on a live webhook.
Webhook(i) ==
    IF i = 16 THEN Matches(i, s, <<502,0>>)
    ELSE IF i = 17 THEN Matches(i, IF s[1] = 1 THEN [s EXCEPT ![2] = 1] ELSE s, <<502,0>>)
    ELSE IF s[1] = 0 THEN Matches(i, s, <<404,10015>>)
    ELSE IF i \in {10,11,12} /\ s[2] = 0 THEN Matches(i, s, <<404,10008>>)
    ELSE CASE i = 8  -> Matches(i, [s EXCEPT ![2] = 1], <<200,1>>)
           [] i = 9  -> Matches(i, [s EXCEPT ![2] = 1], <<204,0>>)
           [] i = 10 -> Matches(i, s, <<200,s[2]>>)
           [] i = 11 -> Matches(i, [s EXCEPT ![2] = 2], <<200,2>>)
           [] i = 12 -> Matches(i, [s EXCEPT ![2] = 0], <<204,0>>)
           [] i = 13 -> Matches(i, s, <<401,50027>>)
           [] i = 14 -> Matches(i, [s EXCEPT ![1] = 0], <<204,0>>)
           [] i = 15 -> Matches(i, s, <<400,50006>>)

\* At 17..20 ticks outstanding no slot is available. The full reset
\* rounds to two seconds, but the first slot takes at most four ticks.
StepContract ==
    LET d == s[1]
    IN /\ Matches(18, <<IF d = 0 THEN 0 ELSE d-1>>, <<>>)
       /\ IF d > 16 THEN Matches(19, s, <<429,0,d,2,IF d = 20 THEN 4 ELSE 3>>)
          ELSE Matches(19, <<d+4>>, <<200,4-((d+3) \div 4),d+4,0,0>>)

Contracts ==
    IF Len(s) = 1 THEN StepContract /\ \A i \in 1..17 : ~ENABLED Request(i)
    ELSE IF Len(s) = 7 THEN
        /\ Advance
        /\ \A i \in 2..7 : Budget(i)
        /\ \A i \in 8..19 : ~ENABLED Request(i)
    ELSE
        /\ \A i \in 1..7 : ~ENABLED Request(i)
        /\ \A i \in 8..17 : Webhook(i)
        /\ \A i \in 18..19 : ~ENABLED Request(i)

\* R2,R3: denied requests never report success. R4: callbacks don't spend global budget.
Limited == Quota /\ op \in 2..7 => (out[2] # 0 <=> out[1] = 429)
Exempt == [][Quota /\ op' = 5 => s'[1] = g]_vars
\* R5: unauthorised requests count towards the IP limit until blocked.
Invalid == [][Quota /\ op' = 6 /\ ~Blocked => s'[6] = s[6]+1]_vars
\* R6: shared limits and the restriction itself do not extend the log.
Accounting == [][Quota /\ op' \in {2,3,4,5,7} =>
    s'[6] = s[6] + (IF out'[1] \in {401,403} \/ out'[2] \in {1,3} THEN 1 ELSE 0)]_vars
\* R2: the balance in a reply is the balance left on the addressed channel.
Capacity == Quota /\ op \in 2..4 /\ out[2] < 3 =>
    out[3] = 2 - (IF op = 4 THEN s[4] ELSE s[2])
\* R3: wait until the limiting counter reopens. The global window is one tick.
Retry == Quota /\ op \in 2..7 =>
    out[5] = CASE out[2] = 3 -> 1
               [] out[2] \in {1,2} -> IF op = 4 THEN s[5] ELSE s[3]
               [] OTHER -> 0
\* R2: every tick advances each active deadline and releases expired capacity.
Reopen == [][Quota /\ op' = 1 =>
    \A j \in {2,4} :
        IF s[j+1] > 1 THEN s'[j+1] = s[j+1]-1 /\ s'[j] = s[j]
        ELSE s'[j] = 0 /\ s'[j+1] = 0]_vars
\* R1: requests on one channel leave the other's balance unchanged.
Separate == [][Quota /\ op' \in 2..4 =>
    IF op' = 4 THEN s'[2] = s[2] ELSE s'[4] = s[4]]_vars
\* R4: a callback must actually get through unless the IP is restricted.
Served == [][Quota /\ op' = 5 /\ s[6]+s[7] < 2 => out'[1] = 200]_vars
\* D1, W1: loss after delivery preserves the write. Deletion revokes the hook.
After == [][Hook /\ op' = 17 /\ s[1] = 1 => s'[2] = 1 /\ out'[1] = 502]_vars
Deleted == [][Hook /\ op' = 14 => s'[1] = 0]_vars
\* W2, W4: quiet sends return no content. Failure before delivery has no effect.
Quiet == Hook /\ op = 9 /\ s[1] = 1 => out = <<204,0>>
Before == [][Hook /\ op' = 16 => s' = s]_vars
\* R4: every exhausted global counter eventually refills.
Refill == (Quota /\ g = 3) ~> (g = 0)
====================================================================
