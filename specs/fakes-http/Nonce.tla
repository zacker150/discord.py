------------------------------- MODULE Nonce -------------------------------
EXTENDS Integers, TLC

\* One bot and one nonce. binding is 0 after expiry, 1 for an existing
\* message, or 2 for a deleted message whose nonce is still reserved.
CONSTANT Fault
VARIABLES channel, binding, op, reply
vars == <<channel, binding, op, reply>>

Init == /\ channel = 0 /\ binding = 0 /\ op = 0 /\ reply = 0

Send(i, enforce, action) ==
    /\ op' = action
    /\ IF binding # 0 /\ enforce
       THEN /\ binding' = binding
            /\ reply' = IF binding = 1 /\ (channel = i \/ Fault = 1) THEN 2 ELSE 3
            /\ channel' = IF reply' = 3 /\ Fault = 3 THEN i ELSE channel
       ELSE /\ channel' = i /\ binding' = 1 /\ reply' = 1

Clear(action) ==
    /\ op' = action /\ reply' = 0
    /\ IF (action = 5 /\ Fault # 5) \/ Fault = 2
       THEN /\ channel' = 0 /\ binding' = 0
       ELSE /\ UNCHANGED channel
            /\ binding' = IF action = 5 \/ binding = 0 THEN binding ELSE 2

InvalidSend(action) ==
    /\ op' = action
    /\ UNCHANGED <<channel, binding>>
    /\ reply' = IF Fault = 4 /\ binding = 1 /\ channel = 1 THEN 2 ELSE 4

Next == \/ Send(1, TRUE, 1)
        \/ Send(2, TRUE, 2)
        \/ Send(1, FALSE, 3)
        \/ Send(2, FALSE, 4)
        \/ Clear(5)  \* Time passes beyond the fake's reuse interval.
        \/ Clear(6)  \* Delete the original, if present.
        \/ InvalidSend(7)

Spec == Init /\ [][Next]_vars

TypeOK == /\ channel \in 0..2 /\ binding \in 0..2
          /\ ((channel = 0) <=> (binding = 0))
          /\ op \in 0..7 /\ reply \in 0..4

SameChannel ==
    [][(op' \in 1..2 /\ binding = 1 /\ channel = op') => reply' = 2]_vars

WrongChannel ==
    [][(op' \in 1..2 /\ binding = 1 /\ channel # op') => reply' = 3]_vars

DeletedMessage ==
    [][(op' \in 1..2 /\ binding = 2) => reply' = 3]_vars

Fresh ==
    [][(op' \in 1..4 /\ (binding = 0 \/ op' \in 3..4)) => reply' = 1]_vars

DeleteKeepsBinding ==
    [][(op' = 6 /\ binding # 0) => (channel' = channel /\ binding' = 2)]_vars

ReplayKeepsBinding ==
    [][(op' \in 1..2 /\ binding # 0) => UNCHANGED <<channel, binding>>]_vars

ExpiryClearsBinding ==
    [][op' = 5 => (channel' = 0 /\ binding' = 0)]_vars

InvalidBody ==
    [][op' = 7 => (reply' = 4 /\ UNCHANGED <<channel, binding>>)]_vars

=============================================================================
