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

\* G1-G4. Channel, undelivered state and server, voice socket (0 absent, 1 current,
\* 2 stale, 3 stale after a move by request), endpoint (0 regular, 1 null, 2 replacement).
\* The session ID never changes. A move by request keeps the token, too.
Pair(i,c) == Step(i,<<c,1,1,IF s[4]=1 THEN 2 ELSE s[4],0>>,
                IF Bad("join") THEN <<2>> ELSE IF i="reverse" /\ ~Bad("order") THEN <<2,1>> ELSE <<1,2>>)
Lost == [s EXCEPT ![4]=0]
Place ==
    /\ area = "place"
    /\ \/ Step("full",s,IF Bad("full") THEN <<1>> ELSE <<>>)
       \/ /\ s[2]=1 /\ Step("state",[s EXCEPT ![2]=0],<<1>>)
       \/ /\ s[3]=1 /\ Step("server",[s EXCEPT ![3]=0],<<2>>)
       \/ /\ s[2]=0 /\ s[3]=0
          /\ \/ /\ s[1]=0 /\ \E i \in {"join","reverse","override"} : Pair(i,1)
             \/ /\ s[1]#0 /\ Step("leave",Zero,<<1>>)
             \/ /\ s[1]#0 /\ Step("same",s,<<1>>)
             \/ /\ s[1]=1 /\ s[4]=1 /\ s[5]=0
                /\ \/ \E i \in {"move","reverse"} : Pair(i,2)
                   \/ Step("push",<<2,1,1,3,0>>,<<1,2>>)
             \/ /\ s[1]#0 /\ s[4]=0 /\ s[5]#1 /\ Step("attach",[s EXCEPT ![4]=1],<<8,2>>)
             \/ /\ s[4]=1 /\ s[5]=0 /\ Step("null",[s EXCEPT ![4]=2,![5]=1,![3]=1],<<2>>)
             \/ /\ s[5]=1 /\ Step("host",[s EXCEPT ![5]=2,![3]=1],<<2>>)
       \/ /\ s[4]=2
          /\ \/ Step("oldBeat",[s EXCEPT ![4]=0],<<4006>>)
             \/ Step("oldResume",[s EXCEPT ![4]=0],IF Bad("stale") THEN <<4015,8,9>> ELSE <<4015,8,IF s[5]=2 THEN 4004 ELSE 4006>>)
             \/ Step("oldToken",[s EXCEPT ![4]=0],<<4015,8,IF s[5]=2 THEN 4004 ELSE 4006>>)
             \/ Step("newResume",[s EXCEPT ![4]=0],<<4015,8,4006>>)
       \/ /\ s[4]=3
          /\ \/ Step("oldBeat",Lost,<<4006>>)
             \/ Step("oldResume",Lost,<<4015,8,4006>>)
             \/ Step("oldToken",[s EXCEPT ![4]=1],IF Bad("push") THEN <<4015,8,4006>> ELSE <<4015,8,2>>)
             \/ Step("newResume",Lost,<<4015,8,4006>>)
       \/ /\ s[5]=1 /\ s[4]=0 /\ Step("unavailable",s,<<8,4006>>)

\* A1-A4, H1-H2, R1-R3, U2, S1. Phase, sent, evicted, acknowledged,
\* media. 0 unopened, 1 Hello, 2..3 ready/selected, 5..6 the same detached
\* after another Hello, 8 closed. Media is the accepted packets (0..2) plus
\* 3 times what the bot said last: 0 nothing, 1 its SSRC, 2 another one.
P == s[1]
Sent == s[2]
Floor == s[3]
Ack == s[4]
Packets == s[5] % 3
Said == s[5] \div 3
Say(n) == [s EXCEPT ![5]=Packets+3*n]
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
             \/ Step("select",Phase(3),<<4>>)
       \* What the bot says counts from Ready on. Other SSRCs only before the first event, to bound the graph.
       \/ /\ P \in 2..3
          /\ \/ /\ Said#1 /\ Step("speak",Say(1),<<>>)
             \/ /\ Said#2 /\ Sent=0 /\ Step("misspeak",Say(2),<<>>)
       \/ /\ P=3
          /\ \/ /\ Said=1 /\ Packets<2 /\ Step("audio",[s EXCEPT ![5]=@+1],<<100>>)
             \/ /\ Said#1
                /\ IF Bad("audio") THEN Step("audio",s,<<100>>) ELSE Reject("audio",4020)
       \/ /\ P \in 2..3
          /\ \/ Step("cut",Phase(P+3),<<4015,8>>)
             \/ /\ P>2 /\ Reject("again",IF Bad("select") THEN 4016 ELSE 4006)
             \/ Step("beat",[s EXCEPT ![4]=Sent],IF Bad("beat") THEN <<>> ELSE <<6>>)
       \/ /\ P \in {3,6} /\ Said=1
          /\ \/ /\ Sent<3 /\ Step("emit",[s EXCEPT ![2]=@+1],<<Sent+1>>)
             \/ /\ Floor<Sent /\ Step("evict",[s EXCEPT ![3]=@+1],<<>>)
       \/ /\ P \in 5..6 /\ \E a \in 0..Sent : Replay(a)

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

JoinPair == input \in {"join","move","push","reverse","override"} => Len(out)=2 /\ s[2]=1 /\ s[3]=1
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
SpeakingFirst == input="audio" /\ out= <<100>> => before[1]=3 /\ before[5] \in 3..4
ReAdd == input="invalid" => P=3 /\ out= <<>>
Execute == input \in {"accept","expire"} => out= <<22>> /\ P=2 /\ s[2]=before[2]
EventOrder == input="reverse" => out= <<2,1>>
Readiness == input \in {"ready","release"} => P=3 /\ out= <<22>>
AdvanceEpoch == input="replace" => s[2]=before[2]+1 /\ P=1
RecoveryEpoch == input="invalid" => s[2]=before[2]
Retain == Restored => Sent=before[2] /\ Ack=Floor /\ input=Names[Ack+1]
SameToken == input="oldToken" /\ before[4]=3 => out= <<4015,8,2>> /\ s[4]=1
StaleAllocation == input="oldResume" => out= <<4015,8,IF before[5]=2 THEN 4004 ELSE 4006>>
EventuallyExecute == (area="dave" /\ P \in {1,2}) ~> (P=3 /\ out= <<22>>)

\* Check availability in both directions and every successor, including self-loops.
\* The contracts do not call Step, Reject, Pair, Replay or Phase.
Matches(i, guard, target, reply) ==
    /\ (ENABLED (Next /\ input'=i)) = guard
    /\ ~ENABLED (Next /\ input'=i /\ <<area',before',s',out'>> # <<area,s,target,reply>>)

Idle == s[2]=0 /\ s[3]=0
Move == P=1 /\ s[4]=1 /\ s[5]=0
AfterJoin == <<P+1,1,1,IF P=0 THEN 0 ELSE 2,0>>
Detached == [s EXCEPT ![4]=0]
PlaceContracts ==
    /\ Matches("full", TRUE, s, <<>>)
    /\ Matches("state", s[2]=1, [s EXCEPT ![2]=0], <<1>>)
    /\ Matches("server", s[3]=1, [s EXCEPT ![3]=0], <<2>>)
    /\ Matches("join", Idle /\ P=0, AfterJoin, <<1,2>>)
    /\ Matches("override", Idle /\ P=0, AfterJoin, <<1,2>>)
    /\ Matches("reverse", Idle /\ (P=0 \/ Move), AfterJoin, <<2,1>>)
    /\ Matches("move", Idle /\ Move, AfterJoin, <<1,2>>)
    /\ Matches("push", Idle /\ Move, <<2,1,1,3,0>>, <<1,2>>)
    /\ Matches("leave", Idle /\ P#0, Zero, <<1>>)
    /\ Matches("same", Idle /\ P#0, s, <<1>>)
    /\ Matches("attach", Idle /\ P#0 /\ s[4]=0 /\ s[5]#1, [s EXCEPT ![4]=1], <<8,2>>)
    /\ Matches("null", Idle /\ s[4]=1 /\ s[5]=0, <<P,0,1,2,1>>, <<2>>)
    /\ Matches("host", Idle /\ s[5]=1, <<P,0,1,s[4],2>>, <<2>>)
    /\ Matches("oldBeat", s[4]>1, Detached, <<4006>>)
    /\ Matches("oldResume", s[4]>1, Detached, <<4015,8,IF s[5]=2 THEN 4004 ELSE 4006>>)
    /\ Matches("oldToken", s[4]>1, IF s[4]=3 THEN [s EXCEPT ![4]=1] ELSE Detached,
               IF s[4]=3 THEN <<4015,8,2>> ELSE <<4015,8,IF s[5]=2 THEN 4004 ELSE 4006>>)
    /\ Matches("newResume", s[4]>1, Detached, <<4015,8,4006>>)
    /\ Matches("unavailable", s[5]=1 /\ s[4]=0, s, <<8,4006>>)

At(n) == <<n,Sent,Floor,Ack,s[5]>>
Denied(i,guard,code) == Matches(i,guard,At(8),<<code>>)
ResumeContract(a) ==
    LET ok == a>=Ack /\ a>=Floor
        suffix == SubSeq(<<1,2,3>>, a+1, Sent)
    IN Matches(Names[a+1], P \in {5,6} /\ a<=Sent,
               IF ok THEN <<P-3,Sent,a,a,s[5]>> ELSE At(8),
               IF ok THEN <<9>> \o suffix ELSE <<4006>>)
SessionContracts ==
    /\ Matches("open", P=0, At(1), <<8>>)
    /\ Matches("restart", P=8, <<2,0,0,0,0>>, <<8,2>>)
    /\ Matches("identify", P=1, At(2), <<2>>)
    /\ Denied("premature", P=1, 4003)
    /\ Denied("unknown", P=1, 4001)
    /\ Denied("token", P=1, 4004)
    /\ Denied("legacy", P=1, 4017)
    /\ Denied("missing", P=1, 4006)
    /\ Denied("duplicate", P=2, 4005)
    /\ Denied("tcp", P=2, 4012)
    /\ Denied("mode", P=2, 4016)
    /\ Matches("select", P=2, At(3), <<4>>)
    /\ Matches("speak", P \in {2,3} /\ s[5]\notin 3..5, <<P,Sent,Floor,Ack,3+Packets>>, <<>>)
    /\ Matches("misspeak", P \in {2,3} /\ s[5]<6 /\ Sent=0, <<P,0,0,0,6+Packets>>, <<>>)
    /\ Matches("audio", P=3 /\ s[5]#5, IF s[5] \in {3,4} THEN [s EXCEPT ![5]=@+1] ELSE At(8),
               IF s[5] \in {3,4} THEN <<100>> ELSE <<4020>>)
    /\ Matches("cut", P \in {2,3}, At(P+3), <<4015,8>>)
    /\ Denied("again", P=3, 4006)
    /\ Matches("beat", P \in {2,3}, [s EXCEPT ![4]=s[2]], <<6>>)
    /\ Matches("emit", P \in {3,6} /\ Said=1 /\ Sent<3, [s EXCEPT ![2]=@+1], <<Sent+1>>)
    /\ Matches("evict", P \in {3,6} /\ Said=1 /\ Floor<Sent, [s EXCEPT ![3]=Floor+1], <<>>)
    /\ \A a \in 0..3 : ResumeContract(a)

DaveContracts ==
    /\ Matches("downgrade", P=0, At(1), <<8,2,4,21>>)
    /\ Matches("ready", P=1, At(3), <<22>>)
    /\ Matches("hold", P=1, At(2), <<>>)
    /\ Matches("duplicateReady", P=2, s, <<>>)
    /\ Matches("release", P=2, At(3), <<22>>)
    /\ Matches("overlap", P \in {1,2}, s, <<-1>>)
    /\ Matches("upgrade", P=3, At(4), <<24,21>>)
    /\ Matches("wrong", P=4, Zero, <<4020>>)
    /\ Matches("timeout", P \in {1,2}, At(3), <<22>>)
GroupContracts ==
    /\ Matches("welcome", P=0, <<1,1,0,0,0>>, <<8,2,4,30>>)
    /\ Matches("commit", P=0, <<1,1,0,0,0>>, <<8,2,4,27,29>>)
    /\ Matches("accept", P=1, At(2), <<22>>)
    /\ Matches("expire", P=1, At(2), <<22>>)
    /\ Matches("invalid", P \in {1,2}, At(3), <<>>)
    /\ Matches("replace", P=3 /\ s[2]<3, <<1,s[2]+1,0,0,0>>, <<30>>)
    /\ Matches("sole", P=2, <<4,0,0,0,0>>, <<24,21>>)
    /\ Matches("fresh", P=4, <<1,1,0,0,0>>, <<30>>)
    /\ Matches("unknownID", P \in {2,3}, Zero, <<4020>>)
Contracts == CASE area="place" -> PlaceContracts
               [] area="session" -> SessionContracts
               [] area="group" -> GroupContracts
               [] area="dave" -> DaveContracts
=========================================================================
