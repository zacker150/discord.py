------------------------- MODULE Interactions -------------------------
EXTENDS Naturals
CONSTANT Fault
VARIABLES age, ack, original, flags, sent, phase, result
vars == <<age, ack, original, flags, sent, phase, result>>
store == <<ack, original, flags, sent>>
\* One user-only installation. Age buckets are within 3s, later, expired.
\* Original: absent, loading, initial text, replacement text. Flags omit
\* LOADING (already in original). sent counts distinct follow-up messages.
Init == /\ age = 0 /\ ack = 0 /\ original = 0 /\ flags = 0 /\ sent = 0
        /\ phase = 0 /\ result = <<0,0,0,0,0,0>>

\* Result: input, HTTP status, Discord code, resource (0 none, 1 original,
\* 2 new message, 3 callback without resource), message text state, flags.
Empty(i, s, c) == result' = <<i,s,c,0,0,0>>
Reject(i, s, c) == UNCHANGED store /\ Empty(i,s,c)
Private(i) == IF i \in {2,4,11} THEN 64 ELSE 0

\* I1, I2, I4: callbacks with and without a response body, plus a bad type.
Callback(i) ==
    IF ack # 0 /\ Fault # "Once"
       /\ ~(Fault = "Retry" /\ age = 0 /\ result[1] = i /\ result[2] = 200 /\ i \in 1..4)
    THEN Reject(i,400,40060)
    ELSE IF age # 0 /\ Fault # "Prompt" THEN Reject(i,404,10062)
    ELSE IF i = 6 THEN Reject(i,400,50035)
    ELSE /\ ack' = IF i \in {3,4} THEN 5 ELSE 4
         /\ original' = IF ack' = 5 THEN 1 ELSE 2
         /\ flags' = Private(i)
         /\ sent' = sent
         /\ IF i = 5 THEN Empty(i,IF Fault = "Body" THEN 200 ELSE 204,0)
            ELSE IF ack' = 5 THEN result' = <<i,200,0,3,0,flags'>>
            ELSE result' = <<i,200,0,1,2,flags'>>

\* I3, F1-F4: inspect, edit or remove the original. The compatibility POST
\* consumes the loading state, not one of the five new message slots.
Webhook(i) ==
    IF ack = 0 \/ (age = 2 /\ Fault # "Valid") THEN Reject(i,404,10015)
    ELSE IF i <= 9 /\ original = 0 THEN Reject(i,404,10008)
    ELSE CASE i = 7 -> /\ UNCHANGED store
                       /\ result' = <<i,200,0,1,original,flags>>
           [] i = 9 -> /\ UNCHANGED <<ack,sent>> /\ flags' = 0
                       /\ original' = IF Fault = "Delete" THEN original ELSE 0
                       /\ Empty(i,204,0)
           [] i = 8 \/ (i >= 10 /\ original = 1) ->
                       /\ UNCHANGED <<ack,sent>> /\ original' = 3
                       /\ flags' = IF Fault = "Private" THEN Private(i) ELSE flags
                       /\ result' = <<i,200,0,1,3,flags'>>
           [] OTHER -> IF sent >= (IF Fault = "Limit" THEN 6 ELSE 5)
                       THEN Reject(i,400,40094)
                       ELSE /\ UNCHANGED <<ack,original,flags>> /\ sent' = sent + 1
                            /\ result' = <<i,200,0,2,3,Private(i)>>

Tick == /\ age < 2 /\ age' = age + 1 /\ UNCHANGED phase /\ UNCHANGED store /\ Empty(12,0,0)
\* Toggle on every request, even if its result and the store repeat.
Next == Tick \/ (\E i \in 1..11 : UNCHANGED age /\ phase' = 1 - phase /\ IF i <= 6 THEN Callback(i) ELSE Webhook(i))
Spec == Init /\ [][Next]_vars /\ (Fault = "Expires" \/ WF_vars(Tick))


\* Independent postconditions. The input number is the first slot in the trace.
\* Specify the entire output and next store, including fields that must not change.
Answer(status,code,resource,text,privacy,nextStore) ==
    /\ result' = <<result'[1],status,code,resource,text,privacy>>
    /\ <<ack',original',flags',sent'>> = nextStore
Refused(status,code) == Answer(status,code,0,0,0,<<ack,original,flags,sent>>)

\* I1, I2, I4, I7. Default retry precedence and all callback variants.
AckContract(op) ==
    CASE ack # 0 -> Refused(400,40060)
      [] ack = 0 /\ age > 0 -> Refused(404,10062)
      [] OTHER -> CASE op = 1 -> Answer(200,0,1,2,0,<<4,2,0,sent>>)
                    [] op = 2 -> Answer(200,0,1,2,64,<<4,2,64,sent>>)
                    [] op = 3 -> Answer(200,0,3,0,0,<<5,1,0,sent>>)
                    [] op = 4 -> Answer(200,0,3,0,64,<<5,1,64,sent>>)
                    [] op = 5 -> Answer(204,0,0,0,0,<<4,2,0,sent>>)
                    [] op = 6 -> Refused(400,50035)

\* I3 and F1-F4. Read, edit, delete, complete and create, in that order.
HookContract(op) ==
    IF age < 2 /\ ack \in {4,5}
    THEN IF original = 0 /\ op \in {7,8,9}
         THEN Refused(404,10008)
         ELSE CASE op = 7 -> Answer(200,0,1,original,flags,<<ack,original,flags,sent>>)
                [] op = 8 -> Answer(200,0,1,3,flags,<<ack,3,flags,sent>>)
                [] op = 9 -> Answer(204,0,0,0,0,<<ack,0,0,sent>>)
                [] OTHER -> IF original = 1
                            THEN Answer(200,0,1,3,flags,<<ack,3,flags,sent>>)
                            ELSE IF sent < 5
                                 THEN Answer(200,0,2,3,IF op = 11 THEN 64 ELSE 0,<<ack,original,flags,1+sent>>)
                                 ELSE Refused(400,40094)
    ELSE Refused(404,10015)

\* Only a tick advances time. Every request toggles phase, even on refusal.
Contract ==
    LET op == result'[1] IN
    IF op = 12
    THEN /\ <<age,age'>> \in {<<0,1>>,<<1,2>>} /\ phase' = phase
         /\ Answer(0,0,0,0,0,<<ack,original,flags,sent>>)
    ELSE /\ op \in 1..11 /\ age' = age /\ phase' + phase = 1
         /\ IF op \in 1..6 THEN AckContract(op) ELSE HookContract(op)
Exact == [][Contract]_vars

\* I1-I4: accepting another callback is forbidden even if identical.
OK == result'[2] \in {200,204}
Once == [][(ack # 0 /\ result'[1] <= 6) => ~OK]_vars
Prompt == [][age > 0 => ack' = ack]_vars
Valid == [][(age = 2 \/ ack = 0) /\ result'[1] \in 7..11 => ~OK]_vars
Body == [][(result'[1] = 5 /\ OK) => result'[2] = 204]_vars
\* F1-F4: effects on stored state as well as returned privacy.
Delete == [][(result'[1] = 9 /\ OK) => original' = 0]_vars
PrivateReply == [][(original = 1 /\ result'[1] \in {8,10,11} /\ OK)
                    => (original' = 3 /\ flags' = flags /\ result'[6] = flags /\ sent' = sent)]_vars
Limit == sent <= 5
\* I3: time progresses, with no fairness assumption on clients.
Expires == <>(age = 2)
=======================================================================
