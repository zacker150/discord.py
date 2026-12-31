----------------------------- MODULE Gateway -----------------------------
EXTENDS Integers, Sequences
CONSTANT Bound, Fault
VARIABLES turn, x, sent, low
vars == <<turn,x,sent,low>>
\* The environment records each attempt even when the server ignores it.
\* Phase 0 closed, 1 fresh, 2 authenticated. Opcode 9 false permits a new login.
\* Log entries 1 READY, 2 update, 3 RESUMED. Position is sequence.
p == x[1]
h == x[2]
b == x[3]
n == Len(h)
Init == low = 1 /\ sent = 0 /\ turn = <<0,FALSE>> /\ x = <<0,<<>>,FALSE,<<>>>>
Inputs == (IF p=0 THEN {1} ELSE {2,3,4,5,7,8,9,10,13}
           \cup (IF p=2 THEN {11,12} ELSE {14})
           \cup {20+k : k \in {j \in 0..(Bound+1): p#1 \/ n<Bound \/ j<low \/ j>sent}})
          \cup IF n \in 1..(Bound-1) THEN {6} ELSE {}
Put(q,l,r,o) == x' = <<q,l,r,o>>
Stop(clear,o) == Put(0,IF clear THEN <<>> ELSE h,FALSE,o)
Control(op) == Put(p,h,b,<<op>>)
\* S2. Measurements 4-5. Reject without consuming the session, or replay once.
Restore(k) ==
    IF p=2 THEN Stop(TRUE,<<4005>>)
    ELSE IF k<low \/ k>sent THEN Put(1,h,b,<<-9>>)
    ELSE LET suffix == [j \in 1..(n-k) |-> 100*h[k+j]+k+j]
             success == Put(2,Append(h,3),b,Append(IF Fault=13 THEN <<>> ELSE suffix,300+n+1))
         IN IF Fault=2 THEN Put(1,h,b,<<>>)
            ELSE success \/ (Fault=9 /\ UNCHANGED x)
Serve(i) ==
    CASE i=1 -> IF Fault=11 THEN UNCHANGED x ELSE Put(1,h,FALSE,<<10>>)
      [] i=2 -> IF Fault=12 THEN UNCHANGED x ELSE Put(p,h,FALSE,<<11>>)
      [] i=3 -> IF Fault=4 THEN Put(p,h,FALSE,<<>>) ELSE Put(p,h,TRUE,<<1>>)
      [] i=4 -> IF Fault=5 THEN Put(p,h,FALSE,<<>>) ELSE Stop(FALSE,<<1000>>)
      [] i=5 -> IF p=2 THEN Stop(TRUE,<<4005>>)
                ELSE IF Fault=1 THEN Put(1,h,b,<<>>) ELSE Put(2,<<1>>,b,<<101>>)
      [] i=6 -> Put(p,Append(h,2),b,IF p=2 /\ Fault#3 THEN <<200+n+1>> ELSE <<>>)
      [] i=7 -> IF Fault=8 THEN UNCHANGED x ELSE Stop(p=2,<<>>)
      [] i=8 -> Stop(FALSE,<<>>)
      [] i=9 -> Stop(p=2,<<4009>>)
      [] i=10 -> IF Fault=6 THEN Put(p,h,b,<<>>) ELSE Control(7)
      [] i=11 -> Control(IF Fault=7 THEN -9 ELSE 9)
      [] i=12 -> Put(1,<<>>,b,IF Fault=10 THEN <<>> ELSE <<-9>>)
      [] i=13 -> Stop(p=2,<<4001>>)
      [] i=14 -> Stop(FALSE,<<4003>>)
      [] OTHER -> Restore(i-20)
\* S2. Synchronous delivery exposes a prefix. Offline updates extend only h.
Attempt(i) == /\ turn' = <<i,~turn[2]>>
              /\ Serve(i)
              /\ sent' = IF x'[1]=2 THEN Len(x'[2]) ELSE IF x'[2]= <<>> THEN 0 ELSE sent
              \* H4, S2. Heartbeats confirm the latest dispatch. RESUMED counts too.
              /\ low' = CASE x'[2]= <<>> \/ i=5 -> 1
                          [] p=2 /\ i=2 -> n
                          [] i>=20 /\ x'[1]=2 -> n+1
                          [] OTHER -> low
Next == \E i \in Inputs: Attempt(i)
Timer == p#0 /\ (Attempt(2) \/ Attempt(4))
Spec == Init /\ [][Next]_vars /\ (Fault=14 \/ WF_vars(Timer))

\* The obligations depend on the stimulus and PRE-state, never server success.
\* H1-H3, I1. Control outputs are opcodes, -9 denotes false.
i == turn'[1]
Hello == i=1 => x' = <<1,h,FALSE,<<10>>>>
Heartbeat == i \in {2,3} => x' = <<p,h,i=3,IF i=2 THEN <<11>> ELSE <<1>>>>
Timeout == i=4 => x' = <<0,h,FALSE,<<1000>>>>
Ready == i=5 /\ p=1 => x' = <<2,<<1>>,b,<<101>>>>
\* S1-S3. Dispatch output = kind times 100 plus its original sequence.
Delivery == i=6 => x' = <<p,h \o <<2>>,b,IF p=2 THEN <<201+n>> ELSE <<>>>>
Reconnect == i=10 => x' = <<p,h,b,<<7>>>>
Valid == i=11 => x' = <<2,h,b,<<9>>>>
Invalid ==
    /\ (i=12 => x' = <<1,<<>>,b,<<-9>>>>)
    /\ (i>=20 /\ p=1 /\ i-20 \notin low..sent => x' = <<1,h,b,<<-9>>>>)
Replay == (i>=20 /\ p=1 /\ i-20 \in low..sent) =>
    LET k == i-20
        out == x'[4]
    IN /\ x'[1]=2 /\ x'[2] = h \o <<3>> /\ x'[3]=b
       /\ Len(out)=n-k+1
       /\ out[Len(out)]=301+n
       /\ \A j \in (k+1)..n: out[j-k]=100*h[j]+j
\* C1-C3. Terminal inputs cannot be ignored, including logout.
Logout == i \in {7,8,9} =>
    x' = <<0,IF p=2 /\ i#8 THEN <<>> ELSE h,FALSE,IF i=9 THEN <<4009>> ELSE <<>>>>
Errors ==
    /\ (i=13 => x' = <<0,IF p=2 THEN <<>> ELSE h,FALSE,<<4001>>>>)
    /\ (i=14 => x' = <<0,h,FALSE,<<4003>>>>)
    /\ (p=2 /\ (i=5 \/ i>=20) => x' = <<0,<<>>,FALSE,<<4005>>>>)
\* Independent environment contract, including input availability (H1-S3).
Initial == /\ turn= <<0,FALSE>> /\ sent=0 /\ low=1
           /\ x= <<0,<<>>,FALSE,<<>>>>
Shape == /\ DOMAIN x = 1..4 /\ DOMAIN turn = 1..2
         /\ turn[1] \in (0..14) \cup (20..(21+Bound))
         /\ DOMAIN h = 1..n /\ DOMAIN x[4] = 1..Len(x[4])
         /\ p \in 0..2 /\ b \in BOOLEAN /\ turn[2] \in BOOLEAN
         /\ n \in 0..Bound /\ sent \in 0..n /\ low \in 1..(IF n=0 THEN 1 ELSE sent)
         /\ \A j \in 1..n: h[j] \in 1..3
         /\ (p=2 => sent=n)
Alphabet == (1..14) \cup (20..(21+Bound))
Allowed(k) ==
    CASE k=1 -> p=0
      [] k=6 -> 0<n /\ n<Bound
      [] k \in {11,12} -> p=2
      [] k=14 -> p=1
      [] k>=20 -> p#0 /\ ~(p=1 /\ n=Bound /\ k-20 \in low..sent)
      [] OTHER -> p#0
Available == \A k \in Alphabet:
    Allowed(k) = ENABLED (Next /\ turn' = <<k,~turn[2]>>)
Reported == /\ i \in Alphabet /\ Allowed(i) /\ turn'[2] # turn[2]
            /\ sent' = IF x'[2]= <<>> THEN 0 ELSE
                           IF x'[1]=2 THEN Len(x'[2]) ELSE sent
            /\ low' = IF x'[2]= <<>> THEN 1 ELSE
                        IF i=2 /\ p=2 THEN sent ELSE
                        IF i>=20 /\ x'[1]=2 THEN Len(x'[2]) ELSE
                        IF i=5 THEN 1 ELSE low
Exact == [][Reported /\ Hello /\ Heartbeat /\ Timeout /\ Ready /\ Delivery /\ Reconnect
            /\ Valid /\ Invalid /\ Replay /\ Logout /\ Errors]_vars
\* H3. Healthy connections may remain open indefinitely.
Progress == b ~> (~b)
=============================================================================
