----------------------------- MODULE Voice -----------------------------
EXTENDS Integers, Sequences
CONSTANT Fault
VARIABLES area, s, before, input, out
vars == <<area, s, before, input, out>>
Init == /\ area \in {"place", "session", "buffer", "dave", "group"}
        /\ s = 0 /\ before = 0 /\ input = "start" /\ out = <<>>

Step(i, target, replies) ==
    /\ UNCHANGED area /\ before' = s /\ input' = i
    /\ s' = target /\ out' = replies

\* G1-G3. Zero means absent. 1 and 2 are two different channels.
Place == /\ area = "place"
         /\ \/ Step("leave", 0, IF s = 0 THEN <<>> ELSE <<1>>)
            \/ Step("full", s, IF Fault = "full" THEN <<1>> ELSE <<>>)
            \/ \E i \in {"join", "reverse", "override"} :
                Step(i, IF s = 1 THEN 2 ELSE 1,
                     IF Fault = "join" THEN <<2>> ELSE IF i = "reverse" THEN <<2,1>> ELSE <<1,2>>)

\* A1-A4, U2, H1, R1. Disconnected states 4..6 keep the old session.
\* 0 unauthenticated, 1 ready, 2 selected, 3 speaking, 7 invalid.
Auth == {"identify", "token", "legacy", "resume"}
Client == Auth \cup {"beat", "select", "speak", "audio", "unknown", "mode", "tcp"}
Reject(i,c) == Step(i, 7, <<c>>)
Session ==
    /\ area = "session"
    /\ \/ /\ s = 7 /\ Step("restart", 0, <<8>>)
       \/ /\ s \in 1..3 /\ Step("cut", s+3, <<8>>)
       \/ /\ s # 7 /\ \E i \in Client :
                         CASE i = "unknown" -> Reject(i, 4001)
                           [] i \in Auth /\ s \in 1..3 -> Reject(i, 4005)
                           [] i = "audio" ->
                               IF s = 3 \/ Fault = "audio" THEN Step(i,s,<<100>>)
                               ELSE Reject(i,IF s \in 1..3 THEN 4020 ELSE 4003)
                           [] i = "resume" ->
                               IF s = 0 THEN Reject(i, 4006)
                               ELSE Step(i, IF Fault = "resume" THEN 1 ELSE s-3, <<9>>)
                           [] i = "token" -> Reject(i, IF Fault = "auth" THEN 4002 ELSE 4004)
                           [] i = "legacy" -> Reject(i, IF Fault = "legacy" THEN 4002 ELSE 4017)
                           [] i = "identify" -> Step(i, 1, <<2>>)
                           [] s \notin 1..3 -> Reject(i, 4003)
                           [] i = "beat" -> Step(i, s, IF Fault = "beat" THEN <<>> ELSE <<6>>)
                           [] i = "speak" -> IF s = 1 THEN Reject(i,4020) ELSE Step(i,3,<<>>)
                           [] s > 1 -> Reject(i, IF Fault = "select" THEN 4016 ELSE 4006)
                           [] i = "mode" -> Reject(i,4016)
                           [] i = "tcp" -> Reject(i,4012)
                           [] OTHER -> Step(i,2,<<4>>)

\* R2. Each item has its sequence as its abstract payload. A resume
\* request covers the whole socket exchange, beginning after Hello.
Sent(n) == n \div 10
Floor(n) == n % 10
Replay(n,a) == IF a < Floor(n) THEN <<4006>> ELSE
    <<9>> \o [j \in 1..(Sent(n)-a) |-> j+a]
Buffer ==
    /\ area = "buffer"
    /\ \/ /\ Sent(s) < 3 /\ Step("emit",s+10,<<Sent(s)+1>>)
       \/ /\ Floor(s) < Sent(s) /\ Step("evict",s+1,<<>>)
       \/ \E a \in 0..Sent(s) :
           Step(<<"none","one","two","three">>[a+1],
                IF a < Floor(s) THEN 0 ELSE 10*Sent(s)+a,
                IF Fault = "buffer" THEN <<9>> ELSE Replay(s,a))

\* D3-D5. A transport-only participant arrives. Client can reply
\* correctly, stay silent or use the wrong ID. Rejection leaves the
\* current transition intact. A test supplies time, including expiry.
Expire == /\ area = "dave" /\ s = 1
          /\ Step("timeout", IF Fault = "live" THEN 1 ELSE 2, <<22>>)
Dave == /\ area = "dave"
        /\ \/ /\ s = 0 /\ Step("downgrade",1,<<21>>)
           \/ /\ s = 1 /\ Step("ready",2,<<22>>)
           \/ Step("wrong",s,IF Fault = "wrong" THEN <<22>> ELSE <<-1>>)
           \/ /\ s = 2 /\ Step("upgrade",3,<<24>>)
           \/ /\ s = 3 /\ Step("reset",0,<<24,21>>)
           \/ Expire

\* D6-D8. One new member, one subsequent membership change.
\* 0 outside, 1 welcome pending, 2 admitted, 3 commit pending,
\* 4/6 must re-add, 5 second epoch, 7 welcome after commit failure. Include duplicate and out-of-order replies.
Group ==
    /\ area = "group"
    /\ \/ /\ s \in {0,4,6} /\ Step("welcome",IF s = 6 THEN 7 ELSE 1,<<30>>)
       \/ /\ s = 2 /\ Step("commit",3,<<29>>)
       \/ /\ s = 5 /\ Step("sole",0,<<24,21>>)
       \/ \E i \in {"accept","invalid","stale"} :
           IF s \notin {1,3,7} \/ i = "stale" THEN Step(i,s,<<-1>>)
           ELSE IF i = "invalid" THEN Step(i,IF Fault = "readd" THEN 2 ELSE IF s = 1 THEN 4 ELSE 6,<<>>)
           ELSE Step(i,IF s = 1 THEN 2 ELSE 5,IF Fault = "execute" THEN <<>> ELSE <<22>>)

Next == Place \/ Session \/ Buffer \/ Dave \/ Group
Spec == Init /\ [][Next]_vars /\ WF_vars(Expire)

JoinPair == input \in {"join","reverse","override"} => out \in {<<1,2>>,<<2,1>>}
FullSilent == input = "full" => s = before /\ out = <<>>
Authenticate == input = "token" /\ before \notin 1..3 => out = <<4004>>
RequireDave == input = "legacy" /\ before \notin 1..3 => out = <<4017>>
OneSelection == input \in {"mode","tcp","select"} /\ before \in {2,3} => out = <<4006>>
Echo == input = "beat" /\ before \in 1..3 => out = <<6>>
Restore == input = "resume" /\ before \in 4..6 => s = before-3 /\ out = <<9>>
Suffix == area = "buffer" /\ input \in {"none","one","two","three"} =>
    LET a == CASE input = "none" -> 0 [] input = "one" -> 1 [] input = "two" -> 2 [] OTHER -> 3
    IN IF a < Floor(before) THEN out = <<4006>> ELSE
          /\ Len(out) = 1+Sent(before)-a /\ out[1] = 9
          /\ \A j \in 2..Len(out) : out[j] = a+j-1
NoEarlySwitch == input = "wrong" => s = before /\ out = <<-1>>
SpeakingFirst == input = "audio" /\ out = <<100>> => before = 3
ReAdd == input = "invalid" /\ before \in {1,3,7} => s \in {4,6} /\ out = <<>>
Execute == input = "accept" /\ before \in {1,3,7} => out = <<22>> /\ s \in {2,5}
EventuallyExecute == (area = "dave" /\ s = 1) ~> (s = 2 /\ out = <<22>>)
=========================================================================
