---------------------------- MODULE LoginSpacing ----------------------------
(***************************************************************************)
(* How far apart a client's logins are. Discord takes one IDENTIFY in 5    *)
(* seconds from a bot, and refuses the next one.                           *)
(* Models Client.before_identify_hook in discord/client.py. See README.md. *)
(*                                                                         *)
(* ShardSupervisor has an attempt to connect as one step, and no time. So  *)
(* it can't see that two attempts log in at the same moment. Here only the *)
(* logins are left, with a clock.                                          *)
(*                                                                         *)
(* Everything runs on one event loop thread, so an action is what one task *)
(* does between two awaits that suspend. Time goes in ticks of half a      *)
(* second. Only the time since the last login matters, so the model has    *)
(* ages instead of dates, and a run can go on forever.                     *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Callers,   \* Tasks that log in again and again: the supervisor or the launch, and calls of ShardInfo.reconnect().
    Old,       \* Callers from before clear() and start(). Each opening of the client has a lock of its own.
    First,     \* Callers that may log in with initial=True. That is the first login of an opening.
    Space,     \* The 5 seconds.
    Extra,     \* How much longer than that a caller waits if it has to wait.
    Work,      \* How long a bot's own hook can go on after it has called the library's hook.
    Fixed      \* The names of the bugs that are fixed.

ASSUME Fixed \subseteq {"LoginsTogether", "NoTurns", "LooksOnce", "MarksAtSendOnly", "MarksInHookOnly"}
Is(bug) == bug \in Fixed

VARIABLES
    pc,        \* "idle", "sleep" (the 5 seconds), "lock", "wait", or "work" in the bot's own hook.
    left,      \* How long a caller still sleeps.
    line,      \* For each opening, who has the lock, and then who waits for it.
    age,       \* The time since Client._last_identify.
    gap,       \* The time since Discord got an IDENTIFY.
    refused    \* Discord got one too soon after the one before.

vars == <<pc, left, line, age, gap, refused>>

Opening == [c \in Callers |-> IF c \in Old THEN 1 ELSE 2]
Openings == 1..2
Long == Space + Extra
Capped(n) == IF n > Long THEN Long ELSE n

Init ==
    /\ pc = [c \in Callers |-> "idle"]
    /\ left = [c \in Callers |-> 0]
    /\ line = [o \in Openings |-> <<>>]
    /\ age = Long
    /\ gap = Long
    /\ refused = FALSE

-----------------------------------------------------------------------------
Goes(c, state, time) == pc' = [pc EXCEPT ![c] = state] /\ left' = [left EXCEPT ![c] = time]

\* identify() sends. The client notes the time then, also after a hook of the bot's own.
Sends ==
    /\ refused' = (refused \/ gap < Space)
    /\ gap' = 0

\* before_identify_hook of the library returns.
Returns(c) ==
    \/ Goes(c, "idle", 0) /\ Sends /\ age' = 0
    \/ \E time \in 1..Work : /\ Goes(c, "work", time)
                             /\ age' = IF Is("MarksAtSendOnly") THEN 0 ELSE age
                             /\ UNCHANGED <<gap, refused>>

\* The caller has the lock. `line` is without it if it goes on at once.
Looks(c, before) ==
    LET o == Opening[c]
    IN  IF age < Space
        THEN /\ Goes(c, "wait", Space + Extra - age)
             /\ line' = [line EXCEPT ![o] = before]
             /\ UNCHANGED <<age, gap, refused>>
        ELSE Returns(c) /\ line' = [line EXCEPT ![o] = SelectSeq(before, LAMBDA d : d # c)]

\* After the 5 seconds.
Asks(c) ==
    LET o == Opening[c]
    IN  CASE ~Is("LoginsTogether") -> Returns(c) /\ UNCHANGED line
          [] Is("LoginsTogether") /\ ~Is("NoTurns") -> Looks(c, <<>>)
          [] OTHER -> IF line[o] = <<>> THEN Looks(c, <<c>>)
                      ELSE /\ Goes(c, "lock", 0)
                           /\ line' = [line EXCEPT ![o] = Append(@, c)]
                           /\ UNCHANGED <<age, gap, refused>>

-----------------------------------------------------------------------------
\* Discord has said HELLO on a new connection.
Starts(c, initial) ==
    /\ pc[c] = "idle"
    /\ initial => c \in First
    /\ IF initial THEN Asks(c)
       ELSE Goes(c, "sleep", Space) /\ UNCHANGED <<line, age, gap, refused>>

Locks(c) ==
    /\ pc[c] = "lock"
    /\ Head(line[Opening[c]]) = c
    /\ Looks(c, line[Opening[c]])

\* A sleep ends.
Wakes(c) ==
    /\ left[c] = 0
    /\ \/ pc[c] = "sleep" /\ Asks(c)
       \/ /\ pc[c] = "wait"
          /\ IF Is("LooksOnce") THEN Looks(c, line[Opening[c]])
             ELSE Returns(c) /\ line' = [line EXCEPT ![Opening[c]] = SelectSeq(@, LAMBDA d : d # c)]
       \/ /\ pc[c] = "work"
          /\ Goes(c, "idle", 0) /\ Sends
          /\ age' = IF Is("MarksInHookOnly") THEN 0 ELSE age
          /\ UNCHANGED line

\* The caller is cancelled, or its 60 seconds are over.
Cancels(c) ==
    /\ pc[c] # "idle"
    /\ Goes(c, "idle", 0)
    /\ line' = [line EXCEPT ![Opening[c]] = SelectSeq(@, LAMBDA d : d # c)]
    /\ UNCHANGED <<age, gap, refused>>

Sleeping(c) == pc[c] \in {"sleep", "wait", "work"}
Ready(c) == (Sleeping(c) /\ left[c] = 0) \/ (pc[c] = "lock" /\ Head(line[Opening[c]]) = c)

\* Time goes on when no task can run.
Tick ==
    /\ \A c \in Callers : ~Ready(c)
    /\ left' = [c \in Callers |-> IF Sleeping(c) THEN left[c] - 1 ELSE 0]
    /\ age' = Capped(age + 1)
    /\ gap' = Capped(gap + 1)
    /\ UNCHANGED <<pc, line, refused>>

Next ==
    \/ \E c \in Callers : Starts(c, TRUE) \/ Starts(c, FALSE) \/ Locks(c) \/ Wakes(c) \/ Cancels(c)
    \/ Tick

\* Tasks run, and time goes on. Nobody has to log in or to be cancelled.
Spec == Init /\ [][Next]_vars /\ WF_vars(Tick) /\ \A c \in Callers : WF_vars(Locks(c) \/ Wakes(c))

-----------------------------------------------------------------------------
TypeOK ==
    /\ pc \in [Callers -> {"idle", "sleep", "lock", "wait", "work"}]
    /\ left \in [Callers -> 0..Long]
    /\ DOMAIN line = Openings
    /\ \A o \in Openings : \A i \in 1..Len(line[o]) : line[o][i] \in Callers
    /\ age \in 0..Long /\ gap \in 0..Long
    /\ refused \in BOOLEAN

\* Discord never gets a login less than 5 seconds after the one before.
LoginsApart == ~refused

\* Whoever waits for its turn has the lock.
OneWaits ==
    Is("NoTurns") => \A c \in Callers : pc[c] = "wait" =>
        line[Opening[c]] # <<>> /\ Head(line[Opening[c]]) = c

\* Nobody waits for longer than until the last login is 5.5 seconds ago.
NoNeedlessWait == \A c \in Callers : pc[c] = "wait" => left[c] <= Space + Extra - age

\* Everybody gets a turn, however often the others log in.
EverybodyGoes == \A c \in Callers : (pc[c] # "idle") ~> (pc[c] = "idle")
=============================================================================
