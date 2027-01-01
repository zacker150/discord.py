---------------------------- MODULE VoiceCleared ----------------------------
(***************************************************************************)
(* VoiceSessions without two things that it takes for granted: that the    *)
(* cache has every guild that the bot is in, and that disconnect() takes   *)
(* one step. Client.clear() on a connected client empties the cache, and a *)
(* disconnect() can wait for a minute until it may send the leave. See     *)
(* README.md.                                                              *)
(***************************************************************************)
EXTENDS VoiceSessions

CONSTANTS
    FindsCalls,     \* FALSE: as the library was written, an event of a guild that isn't cached is dropped before the voice
                    \* client hears of it. TRUE: the fix.
    CloseTakesOver  \* FALSE: a disconnect() while another one still runs does nothing, also when close() calls it. TRUE: the fix.

VARIABLES
    forgot,         \* [Guilds -> BOOLEAN] clear() has taken the guild out of the cache, and the bot is still in it
    cleared         \* clear() was called on this connected client. Once is enough.

\* A client whose disconnect() waits to send the leave is "ending".
clearedVars == <<allVars, forgot, cleared>>

ClearedInit == VoiceInit /\ forgot = NoClient /\ cleared = FALSE

\* What the step of ReadyChunking does to the voice client of g here.
Deaf(g) == ~FindsCalls /\ forgot[g] /\ ~NewSession(g) /\ ~AllClosed /\ Vanishes(g)
AfterAll(g) ==
    IF Deaf(g) THEN [Now(g) EXCEPT !.inVoice = FALSE]
    ELSE IF client[g] # "ending" THEN After(g)
    ELSE IF AllClosed THEN IF CloseTakesOver /\ sweep[g] THEN Ended ELSE [client |-> "ending", listed |-> FALSE, inVoice |-> FALSE]
    ELSE IF Reopens THEN [Now(g) EXCEPT !.listed = FALSE]
    ELSE IF NewSession(g) \/ Vanishes(g) THEN [Now(g) EXCEPT !.inVoice = FALSE]
    ELSE Now(g)

ClearedFollows ==
    /\ client'  = [g \in Guilds |-> AfterAll(g).client]
    /\ listed'  = [g \in Guilds |-> AfterAll(g).listed]
    /\ inVoice' = [g \in Guilds |-> AfterAll(g).inVoice]
    /\ sweep'   = [g \in Guilds |-> IF Closes THEN listed[g] ELSE sweep[g] /\ AfterAll(g).client # "none"]
    /\ forgot'  = [g \in Guilds |-> forgot[g] /\ ~NewSession(g) /\ ~Appears(g) /\ ~Vanishes(g) /\ ~AllClosed]
    /\ UNCHANGED <<wants, calls, cleared>>

Clears ==
    /\ ~closing /\ ~cleared /\ cleared' = TRUE
    /\ forgot' = [g \in Guilds |-> cache[g] # "absent"]
    /\ UNCHANGED allVars

\* A moderator takes the bot out of voice. The event about that is for the voice client.
Kicked(g) ==
    /\ inVoice[g] /\ ~closed /\ conn[ShardOf[g]] = "up" /\ srv[g] = "up"
    /\ inVoice' = [inVoice EXCEPT ![g] = FALSE]
    /\ IF client[g] = "on" /\ (FindsCalls \/ ~forgot[g])
       THEN client' = [client EXCEPT ![g] = "none"] /\ listed' = [listed EXCEPT ![g] = FALSE]
            /\ sweep' = [sweep EXCEPT ![g] = FALSE]
       ELSE UNCHANGED <<client, listed, sweep>>
    /\ UNCHANGED <<vars, wants, calls, forgot, cleared>>

\* disconnect(), if the leave has to wait for its turn, and the end of that wait.
Disconnecting(g) ==
    /\ client[g] \in {"on", "lost", "back"}
    /\ client' = [client EXCEPT ![g] = "ending"]
    /\ UNCHANGED <<vars, wants, listed, inVoice, sweep, calls, forgot, cleared>>
Leaves(g) ==
    /\ client[g] = "ending"
    /\ client' = [client EXCEPT ![g] = "none"] /\ listed' = [listed EXCEPT ![g] = FALSE]
    /\ inVoice' = [inVoice EXCEPT ![g] = FALSE] /\ sweep' = [sweep EXCEPT ![g] = FALSE]
    /\ UNCHANGED <<vars, wants, calls, forgot, cleared>>

ClearedNext ==
    \/ Next /\ ClearedFollows
    \/ Clears
    \/ \E g \in Guilds :
        \/ Kicked(g) \/ Disconnecting(g) \/ Leaves(g)
        \/ /\ (client[g] # "ending" /\ Disconnect(g)) \/ Rejoins(g) \/ (~forgot[g] /\ \E w \in BOOLEAN : Connect(g, w))
           /\ UNCHANGED <<forgot, cleared>>

ClearedSpec ==
    /\ ClearedInit /\ [][ClearedNext]_clearedVars
    /\ WF_clearedVars((Library \/ DiscordOwes \/ \E g \in Guilds : Arrives(g)) /\ ClearedFollows)
    /\ \A g \in Guilds : /\ WF_clearedVars(Rejoins(g) /\ UNCHANGED <<forgot, cleared>>)
                         /\ WF_clearedVars(Leaves(g))

-----------------------------------------------------------------------------
ClearedTypeOK ==
    /\ client \in [Guilds -> {"none", "on", "lost", "back", "ending"}]
    /\ wants \in [Guilds -> BOOLEAN] /\ listed \in [Guilds -> BOOLEAN] /\ inVoice \in [Guilds -> BOOLEAN]
    /\ forgot \in [Guilds -> BOOLEAN] /\ cleared \in BOOLEAN /\ sweep \in [Guilds -> BOOLEAN] /\ calls \in 0..MaxCalls
    /\ \A g \in Guilds : forgot[g] => cache[g] # "absent"

\* A call only ends if somebody or something ended it, as EndsForAReason says without clear().
StillEndsForAReason ==
    [][\A g \in Guilds : client[g] \in {"on", "lost", "back"} /\ client'[g] = "none" =>
        ~wants[g] \/ closing \/ cache'[g] = "absent" \/ Disconnect(g) \/ Kicked(g)]_clearedVars
=============================================================================
