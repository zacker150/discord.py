--------------------------- MODULE VoiceSessions ---------------------------
(***************************************************************************)
(* What a new gateway session does to the voice calls of its guilds.       *)
(*                                                                         *)
(* This is ReadyChunking with voice added to its steps. READY, GUILD_CREATE*)
(* and GUILD_DELETE are the actions of that model. VoiceFollows says what  *)
(* each of them does to the voice client of a guild. Discord takes the bot *)
(* out of voice when a session ends, and the new session has no event that *)
(* says so. See README.md.                                                 *)
(***************************************************************************)
EXTENDS ReadyChunking

CONSTANTS
    KeepsVoice,     \* FALSE: READY empties `_voice_clients`, as the library was written. TRUE: the fix.
    ByShard,        \* TRUE: a READY only touches the guilds of its own shard.
    RefusesJoins,   \* FALSE: a call can begin while the client closes. TRUE: the fix, connect() raises then.
    MaxCalls        \* How often a call can begin.

VARIABLES
    client,     \* [Guilds -> ...] the voice client that was made last for the guild:
                \*   "none"
                \*   "on"    its call runs
                \*   "lost"  with the fix: the session of its call is gone, and it waits for the guild (`_lost_voice_clients`)
                \*   "back"  with the fix: it is joining again
    wants,      \* [Guilds -> BOOLEAN] it was connected with reconnect=True
    listed,     \* [Guilds -> BOOLEAN] it is in `_voice_clients`, so it gets events and close() ends it
    inVoice,    \* [Guilds -> BOOLEAN] Discord has the bot in voice there, in the session of today
    sweep,      \* [Guilds -> BOOLEAN] close() ends it. close() goes through the clients that are listed when it begins.
    calls       \* counts up to MaxCalls

voice == <<client, wants, listed, inVoice, sweep, calls>>
allVars == <<vars, voice>>

NoClient == [g \in Guilds |-> FALSE]
VoiceInit ==
    /\ Init
    /\ client = [g \in Guilds |-> "none"]
    /\ wants = NoClient /\ listed = NoClient /\ inVoice = NoClient /\ sweep = NoClient
    /\ calls = 0

-----------------------------------------------------------------------------
(* What the step of ReadyChunking was for the guild g *)

NewSession(g) == latest'[ShardOf[g]] # latest[ShardOf[g]]
SomeSession   == \E s \in Shards : latest'[s] # latest[s] /\ latest'[s] # 0
Appears(g)    == ~NewSession(g) /\ cache[g] # "avail" /\ cache'[g] = "avail"
Vanishes(g)   == cache[g] # "absent" /\ cache'[g] = "absent"
Closes        == closing' /\ ~closing
AllClosed     == closed' /\ ~closed
Reopens       == closed /\ ~closed'

\* The voice client of g ends, and Discord hears of it.
Ended == [client |-> "none", listed |-> FALSE, inVoice |-> FALSE]
Now(g) == [client |-> client[g], listed |-> listed[g], inVoice |-> inVoice[g]]

After(g) ==
    IF AllClosed
    THEN \* The sockets are closed, so Discord ends the session.
         IF sweep[g] THEN Ended ELSE [Now(g) EXCEPT !.inVoice = FALSE]
    ELSE IF Reopens
    THEN \* clear() empties `_voice_clients`.
         [Now(g) EXCEPT !.listed = FALSE]
    ELSE IF NewSession(g)
    THEN IF ~KeepsVoice THEN [Now(g) EXCEPT !.listed = FALSE, !.inVoice = FALSE]
         ELSE IF ~listed[g] \/ Vanishes(g) THEN Ended
         ELSE [client |-> "lost", listed |-> TRUE, inVoice |-> FALSE]
    ELSE IF SomeSession /\ (IF KeepsVoice THEN ~ByShard ELSE ~Sharded)
    THEN \* Another shard's READY. Nothing of this guild has changed at Discord.
         IF listed[g] THEN [Now(g) EXCEPT !.client = "lost"] ELSE Now(g)
    ELSE IF Vanishes(g)
    THEN IF KeepsVoice THEN Ended ELSE [Now(g) EXCEPT !.inVoice = FALSE]
    ELSE IF Appears(g) /\ client[g] = "lost"
    THEN IF wants[g] THEN [Now(g) EXCEPT !.client = "back"] ELSE Ended
    ELSE Now(g)

VoiceFollows ==
    /\ client'  = [g \in Guilds |-> After(g).client]
    /\ listed'  = [g \in Guilds |-> After(g).listed]
    /\ inVoice' = [g \in Guilds |-> After(g).inVoice]
    /\ sweep'   = [g \in Guilds |-> IF Closes THEN listed[g] ELSE sweep[g] /\ After(g).client # "none"]
    /\ UNCHANGED <<wants, calls>>

-----------------------------------------------------------------------------
(* Steps of voice alone *)

\* connect() has joined. Once the client is closed, no call can begin: connect() can't send the join, and raises.
Connect(g, w) ==
    /\ calls < MaxCalls /\ ~closed /\ (closing => ~RefusesJoins)
    /\ cache[g] = "avail" /\ srv[g] = "up" /\ ~listed[g] /\ client[g] = "none"
    /\ client' = [client EXCEPT ![g] = "on"] /\ wants' = [wants EXCEPT ![g] = w]
    /\ listed' = [listed EXCEPT ![g] = TRUE] /\ inVoice' = [inVoice EXCEPT ![g] = TRUE]
    /\ calls' = calls + 1
    /\ UNCHANGED sweep /\ UNCHANGED vars

\* disconnect(), at any moment. Somebody who kept the object can also call it when it isn't listed any more.
Disconnect(g) ==
    /\ client[g] # "none"
    /\ client' = [client EXCEPT ![g] = "none"] /\ listed' = [listed EXCEPT ![g] = FALSE]
    /\ inVoice' = [inVoice EXCEPT ![g] = FALSE] /\ sweep' = [sweep EXCEPT ![g] = FALSE]
    /\ UNCHANGED <<wants, calls>> /\ UNCHANGED vars

\* Discord answers the join of a client that comes back.
Rejoins(g) ==
    /\ client[g] = "back" /\ ~closed /\ conn[ShardOf[g]] = "up" /\ srv[g] = "up"
    /\ client' = [client EXCEPT ![g] = "on"] /\ inVoice' = [inVoice EXCEPT ![g] = TRUE]
    /\ UNCHANGED <<wants, listed, sweep, calls>> /\ UNCHANGED vars

VoiceNext ==
    \/ Next /\ VoiceFollows
    \/ \E g \in Guilds : Disconnect(g) \/ Rejoins(g) \/ \E w \in BOOLEAN : Connect(g, w)

\* Discord also owes the GUILD_CREATE of a guild that READY listed.
Arrives(g) == srv[g] = "pending" /\ \E needs \in BOOLEAN : GuildCreate(g, needs)

VoiceSpec ==
    /\ VoiceInit /\ [][VoiceNext]_allVars
    /\ WF_allVars((Library \/ DiscordOwes \/ \E g \in Guilds : Arrives(g)) /\ VoiceFollows)
    /\ \A g \in Guilds : WF_allVars(Rejoins(g))

-----------------------------------------------------------------------------
VoiceTypeOK ==
    /\ client \in [Guilds -> {"none", "on", "lost", "back"}]
    /\ wants \in [Guilds -> BOOLEAN] /\ listed \in [Guilds -> BOOLEAN] /\ inVoice \in [Guilds -> BOOLEAN]
    /\ sweep \in [Guilds -> BOOLEAN] /\ calls \in 0..MaxCalls

\* A voice client that still has its tasks, thread and sockets is one that gets events and that close() ends.
NoVoiceOrphan == \A g \in Guilds : client[g] # "none" => listed[g]
\* The library doesn't take a call for running that Discord has ended.
NoDeadCall == \A g \in Guilds : client[g] = "on" => inVoice[g]
\* A new session of one shard leaves the calls of the others alone.
OthersKeepTheirCall ==
    [][\A g \in Guilds : client[g] = "on" /\ ~NewSession(g) /\ SomeSession => client'[g] = "on"]_allVars
\* Nothing is left after close().
ClosedMeansNoVoice == closed => \A g \in Guilds : client[g] = "none"

\* A call that lost its session comes back or ends, unless its guild stays unavailable.
Between(g) == client[g] \in {"lost", "back"} /\ srv[g] \notin {"down"}
CallsComeBack == \A g \in Guilds : Between(g) ~> ~Between(g)
\* And it only ends if somebody or something ended it: reconnect=False, disconnect(), close(), or a removed guild.
EndsForAReason ==
    [][\A g \in Guilds : client[g] # "none" /\ client'[g] = "none" =>
        ~wants[g] \/ closing \/ cache'[g] = "absent" \/ Disconnect(g)]_allVars
=============================================================================
