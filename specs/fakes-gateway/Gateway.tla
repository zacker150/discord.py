----------------------------- MODULE Gateway -----------------------------
EXTENDS Naturals, Sequences, Integers
CONSTANT Bound, Fault
VARIABLE x
\* phase: 0 disconnected, 1 awaiting authentication, 2 active.
\* Keep the most recently identified stream. Each entry is READY (1),
\* a user update (2), or RESUMED (3). The index is its sequence number.
phase == x[1]
log == x[2]
owed == x[3]
input == x[4]
output == x[5]
n == Len(log)
Init == x = <<0, <<>>, FALSE, 0, <<>>>>
Put(p,h,b,i,o) == x' = <<p,h,b,i,o>>
\* Dispatches carry kind and sequence. Controls use opcode, -9 means false.
Packet(h,j) == 100*h[j] + j
Reply(i,o) == Put(phase,log,owed,i,<<o>>)
End(i,forget,o) == Put(0, IF forget THEN <<>> ELSE log,FALSE,i,o)
Open == phase = 0 /\ Put(1,log,FALSE,1,IF Fault=1 THEN <<>> ELSE <<10>>)
\* H2,H3. Even an unauthenticated peer can heartbeat. The deadline
\* action abstracts time passing without a heartbeat.
Beat == Put(phase,log,FALSE,2,IF Fault=2 THEN <<1>> ELSE <<11>>)
Ask == Put(phase,log,TRUE,3,<<1>>)
Timeout == phase # 0 /\ IF Fault=7 THEN Reply(4,1) ELSE End(4,FALSE,<<4000>>)
\* I1,C1. Fresh authentication starts a different stream.
Identify == IF phase=2 THEN End(5,FALSE,<<4005>>)
            ELSE Put(2,<<1>>,owed,5,IF Fault=3 THEN <<>> ELSE <<101>>)
\* S1,S2. A dispatch can happen while there is no connection.
Event == /\ n > 0 /\ n < Bound
         /\ Put(phase,Append(log,2),owed,6,
                IF phase=2 THEN <<200+n+1>> ELSE <<>>)
Replay(k) == [j \in 1..(n-k) |-> Packet(log,k+j)]
Resume(k) ==
    IF phase=2 THEN End(20+k,FALSE,<<4005>>)
    ELSE IF n=0 THEN Reply(20+k,-9)
    ELSE IF k=0 \/ k>n THEN End(20+k,TRUE,<<4007>>)
    ELSE /\ n < Bound
         /\ Put(2,Append(log,3),owed,20+k,
                Append(IF Fault=4 THEN <<>> ELSE Replay(k),300+n+1))
\* C2,C3. A client close affects only its own session.
Close == \/ End(7,phase=2 /\ Fault#5,<<>>)
         \/ End(8,FALSE,<<>>)
         \/ End(9,phase=2,<<4009>>)
\* S3. Signals are distinct from later close frames.
Signal == \/ Reply(10,7)
          \/ phase=2 /\ Reply(11,9)
          \/ phase=2 /\ Put(1,IF Fault=6 THEN log ELSE <<>>,owed,12,<<-9>>)
\* C1. Unknown opcode or a command without a session.
Bad == End(13,FALSE,<<4001>>) \/ (phase=1 /\ End(14,FALSE,<<4003>>))
Next == \/ Open \/ Event
        \/ /\ phase # 0
           /\ (Beat \/ Ask \/ Timeout \/ Identify \/ Close \/ Signal \/ Bad
               \/ \E k \in 0..(Bound+1): Resume(k))
\* H3. A heartbeat resets the timer. Require time to advance only if
\* no heartbeat arrives. Healthy connections may remain open forever.
Timer == phase # 0 /\ (Beat \/ Timeout)
Spec == Init /\ [][Next]_x /\ WF_x(Timer)
\* H1, H2, I1
Greeting == input=1 => output= <<10>>
Acknowledged == input=2 => output= <<11>> /\ ~owed
Ready == input=5 /\ phase=2 => output= <<101>> /\ log= <<1>>
\* S2. Check exact length and each replayed sequence against the OLD log.
Ordered == [][(input'>=20 /\ phase'=2) =>
    LET k == input'-20 IN
       /\ Len(output')=n-k+1
       /\ output'[Len(output')]=300+n+1
       /\ \A j \in (k+1)..n: output'[j-k]=Packet(log,j)]_x
\* C2,S3
Logout == [][(phase=2 /\ input'=7) => log'= <<>>]_x
Invalidated == input=12 => log= <<>>
\* H3. A silent client cannot keep an outstanding request forever.
Progress == owed ~> (~owed)
=============================================================================
