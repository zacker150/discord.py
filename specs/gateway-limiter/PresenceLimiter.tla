-------------------------- MODULE PresenceLimiter ---------------------------
(***************************************************************************)
(* PresenceRatelimiter in discord/gateway.py: changes of the presence on   *)
(* one shard, and what others see of them. See README.md.                  *)
(*                                                                         *)
(* A call is known by its number: call 2 was made after call 1. A call for *)
(* all shards can come late to this one, so they come in any order. Only   *)
(* this model has the calls. ../shard-supervisor has the other steps of a  *)
(* shard, and leaves them out.                                             *)
(*                                                                         *)
(* An action is what one task does between two awaits that suspend. Time   *)
(* goes in ticks, and the model has ages instead of dates.                 *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS
    Calls,      \* 1..n.
    Max,        \* How many changes Discord takes in Per ticks. 5 in reality.
    Per,        \* 20 seconds in reality.
    Extra,      \* The library waits for so many ticks longer. Half a second in reality.
    Delay,      \* A message reaches Discord within so many ticks.
    Losses,     \* How often the connection is lost, or comes back after the closing.
    Cancels,    \* Whether calls can be cancelled.
    Closing,    \* Whether the client, or the shard, can be closed.
    Fixed       \* The names of the bugs that are fixed.

Bugs == {"Unlimited", "CountedEarly", "ByArrival", "ReturnsEarly", "ForgetsOnResume", "OutlivesClient",
         "ForgetsFailure", "CallAfterClose", "LostInClosing", "ClosingWhileLost",
         "ArrivesEmpty", "ArrivesWithLogin", "ForgetsAtLogin", "ForgetsEarly", "LoginReplaces",
         "LatePresence", "OvertakenPresence", "PresenceOfOldConnection"}
ASSUME Fixed \subseteq Bugs /\ Calls = 1..Cardinality(Calls)
Is(bug) == bug \in Fixed

VARIABLES
    pc,       \* Each call: "new"; "waits"; "sent" (Discord may have it, but the send hasn't ended);
              \* "over" (a later one was sent, whose send hasn't ended);
              \* "done"; "failed"; "cancelled"; "cut" (the same, but its send goes on).
              \* "old" was done, but the presence was lost later, with the connection or the session.
    by,       \* The later call of an "over" one, as long as it is that. Its outcome is that of both.
    line,     \* The calls that wait.
    turn,     \* There is room for one, and it waits for the limit on all messages. The last one in the line gets it then.
    last,     \* The last call that was sent.
    stale,    \* The same call, if its presence was lost with the connection or the session, and nobody was told.
    log,      \* The ages of the last Max changes, as the library counts them, oldest first.
    wire,     \* What is on its way to Discord, as [call, age].
    window,   \* The age of Discord's window, or Per if there is none.
    used,     \* How many changes Discord has taken in it.
    shown,    \* The call whose presence others see. 0 for the one of the login.
    kept,     \* The one that guild.me has to have, as the limiter knows it.
    here,     \* The server has arrived. Before that there is no guild.me.
    cached,   \* The one that guild.me has. Unknown if nobody has told it.
    unsure,   \* Nobody told the library whether Discord got the last presence.
    late,     \* The sends that haven't ended, although their connection was replaced or closed.
    owes,     \* Only without the fix for LatePresence: calls that are done here, and change guild.me when they are done everywhere.
    losses,   \* How often the connection was lost.
    state,    \* The connection: "up"; "down"; "closing" (the limiter is closed, and the socket not yet); "closed".
    session,  \* There is a session that can be resumed. Not before the first READY, and until then the first connection is "up".
    final     \* Nobody opens another connection by themselves: the client has begun to close, or connect() is over.

vars == <<pc, by, line, turn, last, stale, log, wire, window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

None == 0
Unknown == -1
Init ==
    /\ pc = [c \in Calls |-> "new"] /\ by = [c \in Calls |-> None]
    /\ line = <<>> /\ turn = FALSE /\ last = None /\ stale = None /\ log = <<>>
    /\ wire = <<>> /\ window = Per /\ used = 0
    /\ shown = None /\ kept = None /\ here = FALSE /\ cached = Unknown /\ unsure = FALSE
    /\ late = {} /\ owes = {} /\ losses = 0 /\ state = "up" /\ session = FALSE /\ final = FALSE

Members(s) == {s[i] : i \in 1..Len(s)}
Place(s, c) == CHOOSE i \in 1..Len(s) : s[i] = c
Until(s, c) == SubSeq(s, 1, Place(s, c) - 1)
After(s, c) == SubSeq(s, Place(s, c) + 1, Len(s))
Smaller(s, c) == Cardinality({x \in Members(s) : x < c})
\* insort(), or by arrival.
Joins(s, c) == IF Is("ByArrival") THEN SubSeq(s, 1, Smaller(s, c)) \o <<c>> \o SubSeq(s, Smaller(s, c) + 1, Len(s))
               ELSE Append(s, c)
Counts(l) == Append(IF Len(l) = Max THEN Tail(l) ELSE l, 0)
Waiting == {c \in Calls : pc[c] = "waits"}
Covered(c) == {d \in Calls : by[d] = c}
Sending == {c \in Calls : pc[c] \in {"sent", "cut"}}

(***************************************************************************)
(* The library.                                                            *)
(***************************************************************************)
\* A call comes to this shard. If a later one was sent already, it only waits for the outcome of that.
\* A cancelled send either goes on or ends at once, and then nobody knows whether Discord has the presence.
\* Wrong fixes would let this call, or the ones before it, return at once.
Outcomes(c) ==
    LET over == IF c = stale THEN "old" ELSE "done" IN
    IF ~Is("ForgetsFailure") THEN {over}
    ELSE CASE pc[c] = "sent" -> {"over"}
           [] pc[c] = "cut" -> {"over", over}
           [] pc[c] = "failed" -> {"failed"}
           [] OTHER -> {over}
\* While there is no connection the call fails. But once a new socket is there, it waits until that is logged in, unless
\* nobody would end that.
Starts(c) ==
    LET fails == state \in {"down", "closed"} \/ (state = "closing" /\ Is("CallAfterClose"))
        goes == state = "up" \/ (state = "down" /\ ~(final /\ Is("ClosingWhileLost"))) \/ (state = "closing" /\ ~Is("CallAfterClose"))
        gone == IF Is("ReturnsEarly") THEN {} ELSE Waiting
    IN  /\ pc[c] = "new"
        /\ \/ /\ fails
              /\ pc' = [pc EXCEPT ![c] = "failed"] /\ UNCHANGED <<by, line>>
           \/ /\ goes /\ Is("ByArrival") /\ c < last
              /\ \E end \in Outcomes(last) :
                    /\ pc' = [pc EXCEPT ![c] = end]
                    /\ by' = IF end = "over" THEN [by EXCEPT ![c] = last] ELSE by
              /\ UNCHANGED line
           \/ /\ goes /\ ~(Is("ByArrival") /\ c < last)
              /\ pc' = [d \in Calls |-> IF d = c THEN "waits" ELSE IF d \in gone THEN "done" ELSE pc[d]]
              /\ line' = Joins(IF gone = {} THEN line ELSE <<>>, c) /\ UNCHANGED by
    /\ UNCHANGED <<turn, last, stale, log, wire, window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

Room == IF Is("Unlimited") /\ Len(log) = Max THEN log[1] >= Per + Extra ELSE TRUE
Free == state = "up" /\ line # <<>> /\ ~turn
\* The library does this in the same moment in which it is possible, see Tick.
Turn ==
    /\ Free /\ Room
    /\ turn' = TRUE
    /\ log' = IF Is("CountedEarly") THEN log ELSE Counts(log)
    /\ UNCHANGED <<pc, by, line, last, stale, wire, window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

\* GatewayRatelimiter lets the message go. It is that of the last call in the line, also if that came after the turn.
Writes ==
    LET c == line[Len(line)]
        before == Members(line) \ {c}
    IN  /\ state = "up" /\ turn
        /\ pc' = [d \in Calls |-> IF d = c THEN "sent" ELSE IF d \in before THEN "over" ELSE pc[d]]
        /\ by' = [d \in Calls |-> IF d \in before THEN c ELSE by[d]]
        /\ line' = <<>> /\ turn' = FALSE
        /\ last' = c /\ stale' = None
        /\ log' = IF Is("CountedEarly") THEN Counts(log) ELSE log
        /\ wire' = Append(wire, [call |-> c, age |-> 0])
        /\ UNCHANGED <<window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

\* The send returns, maybe before Discord has the presence, and maybe long after its connection was lost. aiohttp need not report
\* that, and then the presence can be lost. guild.me gets it unless it has a later one, or the connection was replaced or closed.
Over(c) == c \in late \/ state # "up"
Returns(c) ==
    /\ c \in Sending
    /\ LET end == IF Over(c) /\ c > shown THEN "old" ELSE "done"
           shows == /\ pc[c] = "sent"
                    /\ c > kept \/ ~Is("OvertakenPresence")
                    /\ c \notin late \/ ~Is("PresenceOfOldConnection")
       IN  /\ pc' = [d \in Calls |-> IF d \in Covered(c) THEN end ELSE IF d # c THEN pc[d]
                                     ELSE IF pc[c] = "cut" THEN "cancelled" ELSE end]
           /\ kept' = IF shows THEN c ELSE kept
           /\ cached' = IF shows /\ here /\ Is("LatePresence") THEN c ELSE cached
           /\ owes' = IF shows /\ ~Is("LatePresence") THEN owes \cup {c} ELSE owes
    /\ by' = [d \in Calls |-> IF d \in Covered(c) THEN None ELSE by[d]]
    \* If the session goes on and Discord has the presence, guild.me shows it, also if this is before the next connection.
    /\ unsure' = IF c # last \/ (Over(c) /\ ~(state = "down" /\ session /\ shown = c)) THEN unsure ELSE pc[c] = "cut"
    /\ late' = late \ {c}
    /\ UNCHANGED <<line, turn, last, stale, log, wire, window, used, shown, here, losses, state, session, final>>

\* The send raises, for itself and for the calls that it covers. This can also happen just before the connection is lost. The change
\* counts, and Discord can have it. A call that comes later raises, too, also if this one was cancelled meanwhile. So that is "failed".
Fails(c) ==
    /\ c \in Sending
    /\ pc' = [d \in Calls |-> IF d = c \/ d \in Covered(c) THEN "failed" ELSE pc[d]]
    /\ by' = [d \in Calls |-> IF d \in Covered(c) THEN None ELSE by[d]]
    /\ stale' = IF stale = c THEN None ELSE stale
    /\ unsure' = (unsure \/ (c = last /\ c \notin late))
    /\ late' = late \ {c}
    /\ UNCHANGED <<line, turn, last, log, wire, window, used, shown, kept, here, cached, owes, losses, state, session, final>>

\* Without the fix for LatePresence: the call has got through all shards, and changes guild.me without another look.
ChangesLater(c) ==
    /\ c \in owes /\ owes' = owes \ {c}
    /\ cached' = IF here THEN c ELSE cached
    /\ UNCHANGED <<pc, by, line, turn, last, stale, log, wire, window, used, shown, kept, here, unsure, late, losses, state, session, final>>

Cancelled(c) ==
    /\ Cancels
    /\ \/ /\ pc[c] = "waits"
          /\ pc' = [pc EXCEPT ![c] = "cancelled"]
          /\ line' = Until(line, c) \o After(line, c)
          /\ turn' = (turn /\ Len(line) > 1)
       \/ /\ pc[c] \in {"over", "sent"}
          /\ pc' = [pc EXCEPT ![c] = IF pc[c] = "over" THEN "cancelled" ELSE "cut"]
          /\ UNCHANGED <<line, turn>>
    /\ by' = [by EXCEPT ![c] = None]
    /\ UNCHANGED <<last, stale, log, wire, window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

\* READY of the first connection. A presence can be sent before that, and it belongs to this session.
\* A wrong fix would begin to count here, as in every other new session.
FirstReady ==
    /\ state = "up" /\ ~session /\ session' = TRUE
    /\ IF Is("ForgetsEarly") THEN UNCHANGED <<log, kept>> ELSE log' = <<>> /\ kept' = None
    /\ UNCHANGED <<pc, by, line, turn, last, stale, wire, window, used, shown, here, cached, unsure, late, owes, losses, state, final>>

\* GUILD_CREATE: after the login, if the bot joins the server, or after an outage of it. guild.me is a new object then.
\* Of the bot itself Discord sent only the presence of the login, if any. A wrong fix would show that after a change, too.
Comes ==
    /\ state = "up" /\ session /\ here' = TRUE
    /\ cached' = IF ~Is("ArrivesEmpty") THEN Unknown ELSE IF Is("ArrivesWithLogin") THEN kept ELSE None
    /\ UNCHANGED <<pc, by, line, turn, last, stale, log, wire, window, used, shown, kept, unsure, late, owes, losses, state, session, final>>

(***************************************************************************)
(* The connection.                                                         *)
(***************************************************************************)
Running == {"waits", "sent", "over"}
\* It is lost, with everything that is on its way. Calls that wait go on waiting, without the turn.
\* If no other connection comes, they fail. A send that hasn't ended does so later, see Returns and Fails.
Gone(c) == pc[c] = "done" /\ c > shown
Lost ==
    /\ state = "up" /\ losses < Losses
    /\ state' = "down" /\ losses' = losses + 1
    /\ pc' = [c \in Calls |-> CASE pc[c] = "waits" /\ final /\ Is("LostInClosing") -> "failed"
                                [] Gone(c) -> "old"
                                [] OTHER -> pc[c]]
    /\ unsure' = (unsure \/ wire # <<>> \/ Sending \ late # {})
    /\ wire' = <<>> /\ turn' = FALSE
    /\ stale' = IF last > shown /\ pc[last] # "failed" THEN last ELSE stale
    /\ line' = IF final /\ Is("LostInClosing") THEN <<>> ELSE line
    /\ UNCHANGED <<by, last, log, window, used, shown, kept, here, cached, late, owes, session, final>>

\* The session goes on, and Discord goes on counting.
Resumes ==
    /\ state = "down" /\ session /\ state' = "up" /\ late' = Sending
    /\ log' = IF Is("ForgetsOnResume") THEN log ELSE <<>>
    /\ UNCHANGED <<pc, by, line, turn, last, stale, wire, window, used, shown, kept, here, cached, unsure, owes, losses, session, final>>

\* The address for RESUME answers with a server error. So the library sends IDENTIFY to the other one, and this connection ends
\* before its READY. The old session is still there. Nothing has changed, unless the library forgets it with the IDENTIFY.
\* A wrong fix would take this connection for the one that replaces the last, so a send that returns now wouldn't count.
LoginFails ==
    /\ state = "down" /\ session
    /\ late' = IF Is("LoginReplaces") THEN late ELSE Sending
    /\ IF Is("ForgetsAtLogin") THEN UNCHANGED <<log, kept>> ELSE log' = <<>> /\ kept' = None
    /\ UNCHANGED <<pc, by, line, turn, last, stale, wire, window, used, shown, here, cached, unsure, owes, losses, state, session, final>>

\* READY: a new session, with the presence of the login. Both sides count afresh. The servers arrive later.
LogsIn ==
    /\ state = "down" /\ state' = "up" /\ session' = TRUE /\ late' = Sending
    /\ stale' = last /\ log' = <<>> /\ window' = Per /\ used' = 0 /\ shown' = None /\ unsure' = FALSE
    /\ kept' = None /\ here' = FALSE /\ cached' = Unknown
    /\ pc' = [c \in Calls |-> IF pc[c] = "done" THEN "old" ELSE pc[c]]
    /\ UNCHANGED <<by, line, turn, last, wire, owes, losses, final>>

\* close() begins, or connect() is cancelled. Cleanups run from here on. They can call, and wait for any call.
Stops ==
    /\ Closing /\ ~final /\ final' = TRUE
    /\ LET fail == state = "down" /\ Is("ClosingWhileLost") IN
        /\ pc' = [c \in Calls |-> IF pc[c] = "waits" /\ fail THEN "failed" ELSE pc[c]]
        /\ line' = IF fail THEN <<>> ELSE line
    /\ UNCHANGED <<by, turn, last, stale, log, wire, window, used, shown, kept, here, cached, unsure, late, owes, losses, state, session>>

\* First the limiter, and the socket a little later. Calls can come in between. close() waits for the cleanups before this,
\* at worst until no call is left. ShardInfo.disconnect() and reconnect() wait for nobody. They do this only if the shard has an open
\* socket, which may not be logged in yet. Discord ends the session then, and the library forgets it.
Closes ==
    /\ Closing /\ state \in {"up", "down"} /\ state' = "closing" /\ session' = FALSE /\ late' = Sending
    /\ final => \A c \in Calls : pc[c] \notin Running
    /\ pc' = [c \in Calls |-> IF pc[c] = "waits" /\ Is("OutlivesClient") THEN "failed" ELSE pc[c]]
    /\ line' = IF Is("OutlivesClient") THEN <<>> ELSE line
    /\ turn' = FALSE
    /\ UNCHANGED <<by, last, stale, log, wire, window, used, shown, kept, here, cached, unsure, owes, losses, final>>

\* As in Lost, but the presence is gone with the session.
Ends ==
    /\ state = "closing" /\ state' = "closed"
    /\ pc' = [c \in Calls |-> IF pc[c] = "done" THEN "old" ELSE pc[c]]
    /\ wire' = <<>> /\ stale' = last /\ unsure' = TRUE
    /\ UNCHANGED <<by, line, turn, last, log, window, used, shown, kept, here, cached, late, owes, losses, session, final>>

\* ShardInfo.connect(). The shard goes on with the same limiter, and logs in. A client gets a new limiter with its next opening.
Reopens ==
    /\ state = "closed" /\ losses < Losses
    /\ state' = "down" /\ losses' = losses + 1
    /\ UNCHANGED <<pc, by, line, turn, last, stale, log, wire, window, used, shown, kept, here, cached, unsure, late, owes, session, final>>

\* Discord's window begins with the first change after the end of the last one. What is too much is lost.
Arrives ==
    /\ wire # <<>>
    /\ wire' = Tail(wire)
    /\ IF window = Per \/ used < Max
       THEN /\ shown' = Head(wire).call
            /\ used' = IF window = Per THEN 1 ELSE used + 1
            /\ window' = IF window = Per THEN 0 ELSE window
       ELSE UNCHANGED <<shown, used, window>>
    /\ UNCHANGED <<pc, by, line, turn, last, stale, log, kept, here, cached, unsure, late, owes, losses, state, session, final>>

Older(age, end) == IF age = end THEN age ELSE age + 1
Tick ==
    /\ state \in {"up", "down"} /\ ~(Free /\ Room)
    /\ wire # <<>> => Head(wire).age < Delay
    /\ wire' = [i \in 1..Len(wire) |-> [wire[i] EXCEPT !.age = @ + 1]]
    /\ log' = [i \in 1..Len(log) |-> Older(log[i], Per + Extra)]
    /\ window' = Older(window, Per)
    /\ used' = IF window' = Per THEN 0 ELSE used
    /\ UNCHANGED <<pc, by, line, turn, last, stale, shown, kept, here, cached, unsure, late, owes, losses, state, session, final>>

Next ==
    \/ \E c \in Calls : Starts(c) \/ Returns(c) \/ Fails(c) \/ ChangesLater(c) \/ Cancelled(c)
    \/ Turn \/ Writes \/ FirstReady \/ Comes \/ Lost \/ Resumes \/ LoginFails \/ LogsIn
    \/ Stops \/ Closes \/ Ends \/ Reopens \/ Arrives \/ Tick

(* Time goes on, every task that can run does, and the limit on all        *)
(* messages lets everybody through in the end. A lost connection comes     *)
(* back, unless nobody opens another one. An attempt that was under way    *)
(* can still succeed then. close() goes on once the cleanups are over. A   *)
(* send ends, also if its connection is over.                              *)
Rest == WF_vars(Tick) /\ WF_vars(Turn) /\ WF_vars(Arrives) /\ WF_vars(Ends)
        /\ WF_vars(~final /\ (Resumes \/ LogsIn)) /\ WF_vars(final /\ Closes)
        /\ \A c \in Calls : WF_vars(Returns(c) \/ Fails(c))
Spec == Init /\ [][Next]_vars /\ Rest /\ WF_vars(Writes)

\* A wrong world, which shows that EverybodyReturns can fail: the limit on all messages never lets anybody through.
SpecStuck == Init /\ [][Next]_vars /\ Rest

-----------------------------------------------------------------------------
States == {"new", "done", "failed", "cancelled", "cut", "old"} \cup Running
TypeOK ==
    /\ pc \in [Calls -> States] /\ by \in [Calls -> {None} \cup Calls]
    /\ \A c \in Calls : pc[c] = "over" <=> by[c] # None
    /\ Members(line) = {c \in Calls : pc[c] = "waits"} /\ Len(line) = Cardinality(Members(line))
    /\ turn \in BOOLEAN /\ (turn => line # <<>> /\ state = "up")
    /\ last \in {None} \cup Calls /\ stale \in {None, last}
    /\ Len(log) <= Max /\ \A i \in 1..Len(log) : log[i] \in 0..(Per + Extra)
    /\ \A i \in 1..Len(wire) : wire[i].call \in Calls /\ wire[i].age \in 0..Delay
    /\ window \in 0..Per /\ used \in 0..Max
    /\ shown \in {None} \cup Calls /\ unsure \in BOOLEAN
    /\ late \subseteq Sending /\ (state \in {"closing", "closed"} => late = Sending)
    /\ owes \subseteq Calls /\ (Is("LatePresence") => owes = {})
    /\ kept \in {None} \cup Calls /\ here \in BOOLEAN /\ cached \in {Unknown, None} \cup Calls
    /\ losses \in 0..Losses /\ state \in {"up", "down", "closing", "closed"}
    /\ session \in BOOLEAN /\ final \in BOOLEAN

\* A call that is done is followed by its presence, or by that of a later call, as soon as what was sent has arrived.
DoneMeansSeen == wire = <<>> => \A c \in Calls : pc[c] = "done" => shown >= c

\* Nobody sees an older presence after a newer one. A new session begins with that of the login.
NeverOlder == [][shown' >= shown \/ shown' = None]_vars

\* Discord ignores nothing that the library sends.
Delivers == state' = state /\ Len(wire') < Len(wire)
NothingLost == [][Delivers => shown' = Head(wire).call]_vars

\* guild.me has what others see, once the server is there, nothing is on its way, and no send on this connection goes on. Nobody
\* tells the library what became of a presence whose connection was lost, or whose call was cancelled, during the send.
CacheIsRight == state = "up" /\ here /\ wire = <<>> /\ ~unsure /\ Sending = late /\ owes = {} => cached = shown

\* A closed client can be opened again, with new servers. No call from before changes them.
OldCallsAreQuiet == [][cached' # cached => state \in {"up", "down"}]_vars

\* Nobody waits for the next connection of a client that is closed. A send that still goes on ends by itself.
NobodyWaitsForClosed == state = "closed" => Waiting = {}

\* Each call ends.
EverybodyReturns == \A c \in Calls : pc[c] \in Running ~> pc[c] \notin Running

\* close() ends, although a cleanup waits for a call and the connection is lost.
ClosingEnds == final ~> state = "closed"
=============================================================================
