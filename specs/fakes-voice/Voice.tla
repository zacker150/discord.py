----------------------------- MODULE Voice -----------------------------
EXTENDS Integers, Sequences
CONSTANT Fault
VARIABLES area, s, before, input, out
vars == <<area, s, before, input, out>>
Zero == <<0,0,0,0,0>>
Init == /\ area \in {"place","session","group","dave"}
        /\ s = Zero /\ before = Zero /\ input = "start" /\ out = <<>>

Step(i,target,replies) ==
    /\ UNCHANGED area /\ before' = s /\ input' = i
    /\ s' = target /\ out' = replies
Bad(f) == Fault = f \/ (Fault = "combined" /\ f \in {"order","ready","epoch","recovery","retain"})

\* G1-G4. Channel, undelivered state and server, voice socket (0 absent,
\* 1 current, 2 stale), endpoint (0 original, 1 null, 2 replacement).
Pair(i,c) == Step(i,<<c,1,1,IF s[4]=1 THEN 2 ELSE s[4],0>>,
                IF Bad("join") THEN <<2>> ELSE IF i="reverse" /\ ~Bad("order") THEN <<2,1>> ELSE <<1,2>>)
Place ==
    /\ area = "place"
    /\ \/ Step("full",s,IF Bad("full") THEN <<1>> ELSE <<>>)
       \/ /\ s[2]=1 /\ Step("state",[s EXCEPT ![2]=0],<<1>>)
       \/ /\ s[3]=1 /\ Step("server",[s EXCEPT ![3]=0],<<2>>)
       \/ /\ s[2]=0 /\ s[3]=0
          /\ \/ /\ s[1]=0 /\ \E i \in {"join","reverse","override"} : Pair(i,1)
             \/ /\ s[1]#0 /\ Step("leave",Zero,<<1>>)
             \/ /\ s[1]#0 /\ Step("same",s,<<1>>)
             \/ /\ s[1]=1 /\ s[4]=1 /\ s[5]=0 /\ \E i \in {"move","reverse"} : Pair(i,2)
             \/ /\ s[1]#0 /\ s[4]=0 /\ s[5]#1 /\ Step("attach",[s EXCEPT ![4]=1],<<8,2>>)
             \/ /\ s[4]=1 /\ s[5]=0 /\ Step("null",[s EXCEPT ![4]=2,![5]=1,![3]=1],<<2>>)
             \/ /\ s[5]=1 /\ Step("host",[s EXCEPT ![5]=2,![3]=1],<<2>>)
       \/ /\ s[4]=2
          /\ \/ Step("oldBeat",[s EXCEPT ![4]=0],<<4006>>)
             \/ Step("oldResume",[s EXCEPT ![4]=0],IF Bad("stale") THEN <<4015,8,9>> ELSE <<4015,8,4006>>)
             \/ Step("oldToken",[s EXCEPT ![4]=0],<<4015,8,IF s[5]=1 THEN 4006 ELSE 4004>>)
       \/ /\ s[5]=1 /\ s[4]=0 /\ Step("unavailable",s,<<8,4006>>)

\* A1-A4, H1-H2, R1-R3, U2, S1. Phase, sent, evicted, acknowledged,
\* accepted media. 0 unopened, 1 Hello, 2..4 ready/selected/speaking,
\* 5..7 the corresponding detached phases after another Hello, 8 closed.
P == s[1]
Sent == s[2]
Floor == s[3]
Ack == s[4]
Phase(n) == [s EXCEPT ![1]=n]
Reject(i,c) == Step(i,Phase(8),<<c>>)
Names == <<"none","one","two","three">>
Replay(a) == IF a < Floor \/ a < Ack THEN Reject(Names[a+1],4006)
             ELSE Step(Names[a+1],
                  IF Bad("retain") THEN <<P-3,0,0,0,s[5]>>
                  ELSE [s EXCEPT ![1]=IF Bad("resume") THEN 2 ELSE P-3,![3]=a,![4]=a],
                  IF Bad("buffer") THEN <<9>> ELSE <<9>> \o [j \in 1..(Sent-a) |-> j+a])
Session ==
    /\ area="session"
    /\ \/ /\ P=0 /\ Step("open",Phase(1),<<8>>)
       \/ /\ P=8 /\ Step("restart",<<2,0,0,0,0>>,<<8,2>>)
       \/ /\ P=1
          /\ \/ Step("identify",Phase(2),<<2>>)
             \/ Reject("premature",4003)
             \/ Reject("unknown",4001)
             \/ Reject("token",IF Bad("auth") THEN 4002 ELSE 4004)
             \/ Reject("legacy",IF Bad("legacy") THEN 4002 ELSE 4017)
             \/ Reject("missing",4006)
       \/ /\ P=2
          /\ \/ Reject("duplicate",4005)
             \/ Reject("tcp",4012)
             \/ Reject("mode",4016)
             \/ Reject("speak",4020)
             \/ Step("select",Phase(3),<<4>>)
       \/ /\ P=3
          /\ \/ Step("speak",Phase(4),<<>>)
             \/ IF Bad("audio") THEN Step("audio",s,<<100>>) ELSE Reject("audio",4020)
       \/ /\ P=4 /\ s[5]<2 /\ Step("audio",[s EXCEPT ![5]=@+1],<<100>>)
       \/ /\ P \in 2..4
          /\ \/ Step("cut",Phase(P+3),<<4015,8>>)
             \/ /\ P>2 /\ Reject("again",IF Bad("select") THEN 4016 ELSE 4006)
             \/ Step("beat",[s EXCEPT ![4]=Sent],IF Bad("beat") THEN <<>> ELSE <<6>>)
       \/ /\ P \in {4,7}
          /\ \/ /\ Sent<3 /\ Step("emit",[s EXCEPT ![2]=@+1],<<Sent+1>>)
             \/ /\ Floor<Sent /\ Step("evict",[s EXCEPT ![3]=@+1],<<>>)
       \/ /\ P \in 5..7 /\ \E a \in 0..Sent : Replay(a)

\* D3-D5. A downgrade waiting for the client or for a held peer.
Expire == /\ area="dave" /\ P \in {1,2}
          /\ Step("timeout",IF Bad("live") THEN s ELSE Phase(3),<<22>>)
Dave == /\ area="dave"
        /\ \/ /\ P=0 /\ Step("downgrade",Phase(1),<<8,2,4,21>>)
           \/ /\ P=1 /\ Step("ready",IF Bad("ready") THEN s ELSE Phase(3),
                                      IF Bad("ready") THEN <<>> ELSE <<22>>)
           \/ /\ P=1 /\ Step("hold",Phase(2),<<>>)
           \/ /\ P=2 /\ Step("duplicateReady",s,<<>>)
           \/ /\ P=2 /\ Step("release",Phase(3),<<22>>)
           \/ /\ P \in {1,2} /\ Step("overlap",s,<<-1>>)
           \/ /\ P=3 /\ Step("upgrade",Phase(4),<<24,21>>)
           \/ /\ P=4 /\ Step("wrong",Zero,IF Bad("wrong") THEN <<22>> ELSE <<4020>>)
           \/ Expire

\* D6-D8. The gateway advances the MLS epoch on a winning commit.
\* Execution changes the sender, not the epoch. 1 pending, 2 executed,
\* 3 must re-add. A report can arrive on either side of execution.
Group ==
    /\ area="group"
    /\ \/ /\ P=0 /\ Step("welcome",<<1,1,0,0,0>>,<<8,2,4,30>>)
       \/ /\ P=0 /\ Step("commit",<<1,1,0,0,0>>,<<8,2,4,27,29>>)
       \/ /\ P=1 /\ Step("accept",Phase(2),IF Bad("execute") THEN <<>> ELSE <<22>>)
       \/ /\ P=1 /\ Step("expire",Phase(2),<<22>>)
       \/ /\ P \in {1,2}
          /\ Step("invalid",<<IF Bad("readd") THEN 2 ELSE 3,IF Bad("recovery") THEN 1 ELSE s[2],0,0,0>>,<<>>)
       \/ /\ P=3 /\ s[2]<3 /\ Step("replace",<<1,IF Bad("epoch") THEN 1 ELSE s[2]+1,0,0,0>>,<<30>>)
       \/ /\ P=2 /\ Step("sole",<<4,0,0,0,0>>,<<24,21>>)
       \/ /\ P=4 /\ Step("fresh",<<1,1,0,0,0>>,<<30>>)
       \/ /\ P \in {2,3} /\ Step("unknownID",Zero,<<4020>>)

Next == Place \/ Session \/ Dave \/ Group
Spec == Init /\ [][Next]_vars /\ WF_vars(Expire)

JoinPair == input \in {"join","move","reverse","override"} => Len(out)=2 /\ s[2]=1 /\ s[3]=1
FullSilent == input="full" => s=before /\ out= <<>>
Authenticate == input="token" => out= <<4004>>
RequireDave == input="legacy" => out= <<4017>>
OneSelection == input="again" => out= <<4006>>
Echo == input="beat" => out= <<6>> /\ Ack=before[2]
Restored == \E a \in 0..3 : input=Names[a+1] /\ a>=before[3] /\ a>=before[4]
Restore == Restored => P=before[1]-3 /\ s[5]=before[5]
Suffix == \A a \in 0..3 : input=Names[a+1] =>
    IF a<before[3] \/ a<before[4] THEN out= <<4006>> ELSE
    /\ Len(out)=1+before[2]-a /\ out[1]=9 /\ \A j \in 2..Len(out) : out[j]=a+j-1
NoEarlySwitch == input="wrong" => out= <<4020>>
SpeakingFirst == input="audio" /\ out= <<100>> => before[1]=4
ReAdd == input="invalid" => P=3 /\ out= <<>>
Execute == input \in {"accept","expire"} => out= <<22>> /\ P=2 /\ s[2]=before[2]
EventOrder == input="reverse" => out= <<2,1>>
Readiness == input \in {"ready","release"} => P=3 /\ out= <<22>>
AdvanceEpoch == input="replace" => s[2]=before[2]+1 /\ P=1
RecoveryEpoch == input="invalid" => s[2]=before[2]
Retain == Restored => Sent=before[2] /\ Ack=Floor /\ input=Names[Ack+1]
StaleAllocation == input="oldResume" => out= <<4015,8,4006>>
EventuallyExecute == (area="dave" /\ P \in {1,2}) ~> (P=3 /\ out= <<22>>)
=========================================================================
