------------------------------- MODULE Nonce -------------------------------
EXTENDS Integers, TLC

\* One bot and one nonce. The live message can be in either channel.
\* seen tracks whether the most recent message for that nonce is still
\* present and within the reuse interval. Mutants are used only in TLC.
CONSTANT Fault
VARIABLES channel, seen, op, reply
vars == <<channel, seen, op, reply>>

Init == /\ channel = 0 /\ seen = FALSE /\ op = 0 /\ reply = 0

Send(i, enforce, action) ==
    /\ op' = action
    /\ IF seen /\ enforce
       THEN /\ UNCHANGED <<channel, seen>>
            /\ reply' = IF channel = i \/ Fault = 1 THEN 2 ELSE 3
       ELSE /\ channel' = i /\ seen' = TRUE /\ reply' = 1

Forget(action) ==
    /\ op' = action /\ reply' = 0
    /\ UNCHANGED channel /\ seen' = FALSE

Next == \/ Send(1, TRUE, 1)
        \/ Send(2, TRUE, 2)
        \/ Send(1, FALSE, 3)
        \/ Send(2, FALSE, 4)
        \/ Forget(5)
        \/ Forget(6)

Spec == Init /\ [][Next]_vars

TypeOK == /\ channel \in 0..2 /\ seen \in BOOLEAN
          /\ op \in 0..6 /\ reply \in 0..3

SameChannel ==
    [][(op' \in 1..2 /\ seen /\ channel = op') => reply' = 2]_vars

WrongChannel ==
    [][(op' \in 1..2 /\ seen /\ channel # op') => reply' = 3]_vars

Fresh ==
    [][(op' \in 1..4 /\ (~seen \/ op' \in 3..4)) => reply' = 1]_vars

=============================================================================
