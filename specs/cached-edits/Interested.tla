------------------------------ MODULE Interested ------------------------------
(* The number of users who are interested in a scheduled event of a server.
   Discord tells the number in some messages about the event and leaves it out in
   others. Between them it sends one event for each user who joins or leaves the
   list, also for users that the library doesn't know.

   Fixed   names of the bugs that are treated as fixed, see README.md
   Break   "GuessUnknown": count from 0 although the number was never told *)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS Fixed, Break, MaxToggles, MaxTouches

Users == {"cached", "unknown"}
None == -1

VARIABLES in,    \* the interested users
          net,   \* events on their way: a step of 1 or -1, or a number or None
          count, \* what the library shows
          known, \* whether that was ever told
          toggles, touches
vars == <<in, net, count, known, toggles, touches>>

(* The library meets the event when somebody creates it (nobody is interested yet), or
   when it logs in, with or without the number. *)
Init == /\ net = <<>> /\ toggles = 0 /\ touches = 0
        /\ \/ in = {} /\ count = 0 /\ known = TRUE
           \/ in \in SUBSET Users /\ count = Cardinality(in) /\ known = TRUE
           \/ in \in SUBSET Users /\ count = 0 /\ known = FALSE

Toggle(u) ==
  /\ toggles < MaxToggles /\ toggles' = toggles + 1
  /\ in' = IF u \in in THEN in \ {u} ELSE in \cup {u}
  /\ net' = Append(net, [kind |-> "step", n |-> IF u \in in THEN -1 ELSE 1, user |-> u])
  /\ UNCHANGED <<count, known, touches>>

(* Somebody renames the event, for example. *)
Touch ==
  /\ touches < MaxTouches /\ touches' = touches + 1
  /\ \E n \in {Cardinality(in), None} : net' = Append(net, [kind |-> "update", n |-> n, user |-> "cached"])
  /\ UNCHANGED <<in, count, known, toggles>>

Arrive ==
  /\ net # <<>> /\ net' = Tail(net)
  /\ LET e == Head(net) IN
     IF e.kind = "step"
     THEN /\ known' = known
          /\ count' = IF /\ "StepsIgnored" \in Fixed
                         /\ known \/ "GuessUnknown" \in Break
                         /\ e.user = "cached" \/ "OnlyCachedUsers" \notin Break
                      THEN count + e.n ELSE count
     ELSE IF e.n # None THEN count' = e.n /\ known' = TRUE
     ELSE count' = (IF "MissingIsZero" \in Fixed THEN count ELSE 0) /\ known' = known
  /\ UNCHANGED <<in, toggles, touches>>

Next == (\E u \in Users : Toggle(u)) \/ Touch \/ Arrive
Spec == Init /\ [][Next]_vars /\ WF_vars(Arrive)

-----------------------------------------------------------------------------
(* When all has arrived, a number that was told once is right. *)
RightNumber == net = <<>> /\ known => count = Cardinality(in)
(* Otherwise it is 0, as documented. *)
UnknownIsZero == ~known => count = 0
Converges == <>[](known => count = Cardinality(in))
=============================================================================
