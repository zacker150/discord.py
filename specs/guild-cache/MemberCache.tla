---------------------------- MODULE MemberCache ----------------------------
(***************************************************************************)
(* Who the library thinks is in a server, compared with who is.            *)
(*                                                                         *)
(* The snapshot of a server, GUILD_CREATE, often has only some of its      *)
(* members: on big servers, and without the presences intent on all. So a  *)
(* member who isn't in it may still be there. The library can ask for all  *)
(* of them (`chunk_guild`), and the answer takes a while.                  *)
(*                                                                         *)
(* As in GuildCache.tla, a change and the library's handler for its event  *)
(* are one action. The answer to a request for all members is made by      *)
(* Discord at one moment and arrives at a later one. How such requests get *)
(* lost and are sent again is in ../ready-chunking.                        *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    Users, Bot,   \* Bot is one of Users. It never leaves.
    Presences,    \* The presences intent: the snapshot has the members who are online.
    Joined,       \* member_cache_flags.joined
    Voice,        \* member_cache_flags.voice
    Chunk,        \* chunk_guilds_at_startup
    Large,        \* From this many members on, the snapshot has only some of them.
    Kinds,        \* What can change besides who is there: "role", "name", "online", "voice". "elsewhere" is a new name
                  \* that the library hears through another server.
    MaxChanges, MaxGaps, MaxAsks,
    Fixed, Mutant

Fix(b) == b \in Fixed
Size(s) == Cardinality(s)

VARIABLES
    in, role, name, online, voice,  \* The server: who is there, and what they are like.
    net,        \* "live", "out": an outage, "lost": no session.
    has,        \* The IDs in Guild._members.
    crole, con, \* Their roles, and who of them is shown as online.
    cname,      \* The names of the User objects, which all Member objects of a user share.
    open,       \* The cached members of whom nobody knows whether they are still there. Without the fix, none.
    named,      \* Those of `open` whose name an event has told since. An answer made before that mustn't undo it.
    ghosts,     \* The cached members who left without the library hearing it, also if they came back since.
    count,      \* Guild.member_count
    large,      \* Guild.large
    req,        \* The request for all members.
    part,       \* The last snapshot had only some of the members.
    look,       \* After a new session, the library has yet to look whether it needs a request.
    missed,     \* on_member_join didn't come for somebody who joined.
    raised,     \* A handler raised an exception.
    changes, gaps, asks,
    ev

server == <<in, role, name, online, voice>>
cache  == <<has, crole, con, cname, open, named, ghosts, count, large>>
marks  == <<missed, raised>>
load   == <<part, look>>
vars   == <<server, net, cache, req, load, marks, changes, gaps, asks, ev>>

NoReq == [on |-> FALSE, made |-> FALSE, who |-> {}, role |-> [u \in Users |-> 0], name |-> [u \in Users |-> 0],
          left |-> {}, joined |-> {}, again |-> FALSE, keep |-> FALSE]
Asked(keep) == [NoReq EXCEPT !.on = TRUE, !.keep = keep \/ Joined]

Init ==
    /\ in = {Bot} \cup Users /\ role = [u \in Users |-> 0] /\ name = [u \in Users |-> 0]
    /\ online = {Bot} /\ voice = {} /\ net = "live"
    /\ has = IF Joined THEN Users ELSE {Bot}  \* They have all been loaded
    /\ crole = role /\ cname = name /\ con = {Bot} /\ open = {} /\ named = {} /\ ghosts = {}
    /\ count = Size(Users) /\ large = (Size(Users) >= Large)
    /\ req = NoReq /\ part = FALSE /\ look = FALSE /\ missed = FALSE /\ raised = FALSE
    /\ changes = 0 /\ gaps = 0 /\ asks = 0 /\ ev = "Init"

Live      == net = "live"
VoiceOnly == Voice /\ ~Joined
Chunked   == count = Size(has) /\ (Mutant = "ChunkedByCount" \/ open = {})  \* Guild.chunked
IsLarge(n) == n >= Large

-----------------------------------------------------------------------------
Change(what) == changes < MaxChanges /\ changes' = changes + 1 /\ ev' = what /\ UNCHANGED <<net, load, gaps, asks>>

NoteRequest(j, l) ==  \* ChunkRequest.member_joined and member_left. Who joins has no roles.
    req' = IF Live /\ req.on
           THEN [req EXCEPT !.joined = (@ \cup j) \ l, !.left = (@ \cup l) \ j,
                            !.role = [u \in Users |-> IF u \in j THEN 0 ELSE @[u]],
                            !.name = [u \in Users |-> IF u \in j THEN name[u] ELSE @[u]]]
           ELSE req

Join(u) ==  \* parse_guild_member_add
    /\ u \notin in /\ Change("Join")
    /\ in' = in \cup {u} /\ role' = [role EXCEPT ![u] = 0]
    /\ online' = online \ {u} /\ voice' = voice \ {u}
    /\ NoteRequest({u}, {})
    /\ IF ~Live THEN UNCHANGED <<cache, missed>>
       ELSE IF u \in has \ open
       THEN missed' = TRUE /\ UNCHANGED cache
       ELSE /\ has' = IF Joined \/ (req.on /\ req.keep) THEN has \cup {u} ELSE has \ {u}
            /\ crole' = [crole EXCEPT ![u] = 0] /\ con' = con \ {u}
            /\ cname' = [cname EXCEPT ![u] = IF Fix("StaleUser") \/ u \notin has THEN name[u] ELSE @]
            /\ open' = open \ {u} /\ named' = named \ {u} /\ ghosts' = ghosts \ {u}
            /\ count' = count + 1 /\ large' = IF Fix("StuckLarge") THEN IsLarge(count + 1) ELSE large
            /\ UNCHANGED missed
    /\ UNCHANGED <<name, raised>>

Leave(u) ==  \* parse_guild_member_remove
    /\ u \in in \ {Bot} /\ Change("Leave")
    /\ in' = in \ {u} /\ online' = online \ {u} /\ voice' = voice \ {u}
    /\ NoteRequest({}, {u})
    /\ IF ~Live THEN ghosts' = (ghosts \cup ({u} \cap has)) /\ UNCHANGED <<has, crole, con, cname, open, named, count, large>>
       ELSE /\ has' = has \ {u} /\ con' = con \ {u}
            /\ open' = open \ {u} /\ named' = named \ {u} /\ ghosts' = ghosts \ {u}
            /\ count' = count - 1 /\ large' = IF Fix("StuckLarge") THEN IsLarge(count - 1) ELSE large
            /\ UNCHANGED <<crole, cname>>
    /\ UNCHANGED <<role, name, marks>>

(* parse_guild_member_update, which has the whole user *)
Updated(u, r, n) ==
    IF ~Live \/ (u \notin has /\ ~Joined) THEN UNCHANGED cache
    ELSE /\ has' = has \cup {u} /\ crole' = [crole EXCEPT ![u] = r] /\ cname' = [cname EXCEPT ![u] = n]
         /\ open' = open \ {u} /\ named' = named \ {u} /\ ghosts' = ghosts \ {u}
         /\ UNCHANGED <<con, count, large>>

NewRole(u) ==
    /\ "role" \in Kinds /\ u \in in /\ Change("NewRole")
    /\ role' = [role EXCEPT ![u] = 1 - @] /\ Updated(u, 1 - role[u], name[u])
    /\ UNCHANGED <<in, name, online, voice, req, marks>>

NewName(u) ==
    /\ "name" \in Kinds /\ u \in in /\ Change("NewName")
    /\ name' = [name EXCEPT ![u] = 1 - @] /\ Updated(u, role[u], 1 - name[u])
    /\ UNCHANGED <<in, role, online, voice, req, marks>>

(* parse_presence_update, whose user may have only the ID and what changed. A new name of somebody who isn't cached is *)
(* dropped. If the answer that brings them is already made, it has the old one: a limit of ../ready-chunking. None came *)
(* about the bot itself. The library shows the presence that it has sent, see ../gateway-limiter. Here it is online.   *)
Presence(u, renamed) ==
    /\ ~(renamed /\ u \notin has /\ req.made)
    /\ Presences /\ "online" \in Kinds /\ u \in in \ {Bot} /\ Change(IF renamed THEN "PresenceWithName" ELSE "Presence")
    /\ online' = (online \ {u}) \cup ({u} \ online)
    /\ name' = IF renamed THEN [name EXCEPT ![u] = 1 - @] ELSE name
    /\ IF Live /\ u \in has
       THEN /\ con' = (con \ {u}) \cup (online' \cap {u})
            /\ cname' = IF renamed /\ Fix("PartialUser") THEN [cname EXCEPT ![u] = name'[u]] ELSE cname
            /\ named' = IF renamed /\ Mutant # "AnswerUndoesName" THEN named \cup ({u} \cap open) ELSE named
            /\ raised' = (raised \/ (renamed /\ ~Fix("PartialUser")))  \* KeyError: 'discriminator'
       ELSE UNCHANGED <<con, cname, named, raised>>
    /\ UNCHANGED <<in, role, voice, has, crole, open, ghosts, count, large, req, missed>>

(* The members share their User with those of another server. An event there, such as an update, a join or a snapshot, *)
(* has the new name, also during an outage here. Discord may send nothing about it here. It matters for the answer to a *)
(* request that was sent before: the answer to a later one has that name, too. *)
NameElsewhere(u) ==
    /\ "elsewhere" \in Kinds /\ u \in in \cap has /\ Change("NameElsewhere")
    /\ name' = [name EXCEPT ![u] = 1 - @] /\ cname' = [cname EXCEPT ![u] = name'[u]]
    /\ named' = IF Mutant = "ForgetsElsewhere" THEN named ELSE named \cup ({u} \cap open)
    /\ UNCHANGED <<in, role, online, voice, has, crole, con, open, ghosts, count, large, req, marks>>

VoiceJoin(u) ==  \* parse_voice_state_update, which has the member
    /\ "voice" \in Kinds /\ u \in in \ voice /\ Change("VoiceJoin")
    /\ voice' = voice \cup {u}
    /\ IF Live /\ Voice /\ u \notin has
       THEN has' = has \cup {u} /\ crole' = [crole EXCEPT ![u] = role[u]] /\ con' = con \ {u}
            /\ cname' = [cname EXCEPT ![u] = name[u]]
       ELSE UNCHANGED <<has, crole, con, cname>>
    /\ UNCHANGED <<in, role, name, online, open, named, ghosts, count, large, req, marks>>

VoiceLeave(u) ==
    /\ "voice" \in Kinds /\ u \in voice /\ Change("VoiceLeave")
    /\ voice' = voice \ {u}
    /\ IF Live /\ VoiceOnly /\ u # Bot
       THEN has' = has \ {u} /\ con' = con \ {u}
            /\ open' = open \ {u} /\ named' = named \ {u} /\ ghosts' = ghosts \ {u}
       ELSE UNCHANGED <<has, con, open, named, ghosts>>
    /\ UNCHANGED <<in, role, name, online, crole, cname, count, large, req, marks>>

-----------------------------------------------------------------------------
Gap(what, to) == gaps < MaxGaps /\ gaps' = gaps + 1 /\ ev' = what /\ net' = to
                 /\ look' = (look /\ to # "lost")
                 /\ UNCHANGED <<server, cache, req, part, marks, changes, asks>>
Outage      == Live /\ Gap("Outage", "out")
SessionLost == net # "lost" /\ Gap("SessionLost", "lost")

(* Guild._from_data. Discord's promise: with the presences intent a small server sends all members, and a big one those *)
(* who are online, in voice, or have a role (or nickname). Without it, only the bot and those in voice. *)
Sent == IF Presences /\ ~IsLarge(Size(in)) THEN in
        ELSE {Bot} \cup voice \cup (IF Presences THEN online \cup {u \in in : role[u] = 1} ELSE {})
Wanted(u) == Joined \/ u = Bot \/ (Voice /\ u \in voice)

(* `old` is who was cached, `heard` who of them was known to be in voice *)
Snapshot(old, oldOpen, oldCon) ==
    LET all   == Size(Sent) = Size(in)     \* As many as member_count says
        quit  == IF VoiceOnly THEN old \ (voice \cup {Bot}) ELSE {}  \* They left voice, as in VoiceLeave
        fresh == {u \in Sent : Wanted(u) \/ (Fix("Ghosts") /\ u \in old \ quit)}
        rest  == old \ Sent
        kept  == IF ~Fix("Ghosts") THEN old
                 ELSE IF all \/ Mutant = "TrustSnapshot" THEN {} ELSE rest \ quit
    IN  /\ has' = fresh \cup kept
        /\ open' = IF Fix("Ghosts") /\ Mutant # "NotOpen" THEN kept \ {Bot} ELSE {}
        /\ crole' = [u \in Users |-> IF u \in fresh THEN role[u] ELSE crole[u]]
        /\ con' = (fresh \cap (IF Presences THEN online ELSE {Bot})) \cup (IF Fix("Ghosts") THEN {} ELSE (oldCon \cap old) \ fresh)
        /\ cname' = [u \in Users |-> IF u \in fresh /\ (Fix("StaleUser") \/ u \notin old) THEN name[u] ELSE cname[u]]
        /\ named' = {} /\ ghosts' = (ghosts \cap kept) \ fresh
        /\ count' = Size(in) /\ large' = IsLarge(Size(in)) /\ part' = ~all

(* _guild_needs_chunking. As written it trusted a small server to have sent everybody, and `large` was that of the *)
(* snapshot. If `large` follows the number of members, then it may have changed before the library looks. *)
Needs == Chunk /\ ~Chunked /\ IF Fix("StuckLarge") /\ Mutant # "LargeWhenLooking" THEN part ELSE ~(Presences /\ ~large)

Recover ==  \* The outage ends. An unfinished request is sent again. An answer that came before that still counted.
    /\ net = "out" /\ net' = "live" /\ ev' = "Recover"
    /\ Snapshot(has, open, con)
    /\ req' = IF req.on
              THEN IF Fix("OldAnswer") THEN Asked(req.keep) ELSE [req EXCEPT !.again = TRUE]
              ELSE IF Needs' /\ ~look THEN Asked(FALSE) ELSE NoReq
    /\ UNCHANGED <<server, look, marks, changes, gaps, asks>>

NewSession ==  \* READY, which ends all requests and makes a new Guild, and then GUILD_CREATE
    /\ net = "lost" /\ net' = "live" /\ ev' = "NewSession"
    /\ Snapshot({}, {}, {})
    /\ req' = NoReq /\ look' = Chunk
    /\ UNCHANGED <<server, marks, changes, gaps, asks>>

Look ==  \* _delay_ready takes the server from its queue. Other events may have come since the snapshot.
    /\ net # "lost" /\ look /\ look' = FALSE /\ ev' = "Look"
    /\ req' = IF ~req.on /\ Needs THEN Asked(FALSE) ELSE req
    /\ UNCHANGED <<server, net, cache, part, marks, changes, gaps, asks>>

-----------------------------------------------------------------------------
Ask(keep) ==  \* Guild.chunk(cache=...). If a request without it is on its way, it now caches who has joined since.
    /\ Live /\ asks < MaxAsks /\ asks' = asks + 1 /\ ev' = IF keep THEN "AskCache" ELSE "Ask"
    /\ req' = IF req.on THEN [req EXCEPT !.keep = @ \/ keep] ELSE Asked(keep)
    /\ LET new == IF req.on /\ keep /\ ~req.keep THEN req.joined \ has ELSE {}
       IN  /\ has' = has \cup new /\ con' = con \ new
           /\ crole' = [u \in Users |-> IF u \in new THEN req.role[u] ELSE crole[u]]
           /\ cname' = [u \in Users |-> IF u \in new THEN req.name[u] ELSE cname[u]]
    /\ UNCHANGED <<server, net, open, named, ghosts, count, large, load, marks, changes, gaps>>

AnswerAgain ==  \* The second send. It has a new nonce, so an old answer no longer counts.
    /\ Live /\ req.on /\ req.again
    /\ req' = Asked(req.keep) /\ ev' = "AnswerAgain"
    /\ UNCHANGED <<server, net, cache, load, marks, changes, gaps, asks>>

AnswerMade ==
    /\ Live /\ req.on /\ ~req.made /\ ~req.again
    /\ req' = [req EXCEPT !.made = TRUE, !.who = in,
                            !.role = [u \in Users |-> IF u \in req.joined THEN @[u] ELSE role[u]],
                            !.name = [u \in Users |-> IF u \in req.joined THEN @[u] ELSE name[u]]]
    /\ ev' = "AnswerMade"
    /\ UNCHANGED <<server, net, cache, load, marks, changes, gaps, asks>>

AnswerArrives ==  \* parse_guild_members_chunk, process_chunk_requests
    /\ net # "lost" /\ req.on /\ req.made
    /\ LET there == (req.who \ req.left) \cup req.joined
           add   == IF req.keep THEN there \ has ELSE {}
           gone  == IF Mutant = "AnswerKeepsGhosts" THEN {} ELSE open \ there
           again == open \cap there
           known == add \cup again
       IN  /\ has' = (has \cup add) \ gone
           /\ crole' = [u \in Users |-> IF u \in known THEN req.role[u] ELSE crole[u]]
           /\ con' = con \ (gone \cup add)
           /\ cname' = [u \in Users |-> IF u \in add \/ (u \in again \ named /\ Fix("StaleUser")) THEN req.name[u]
                                        ELSE cname[u]]
           /\ open' = {} /\ named' = {}
           /\ ghosts' = IF Live THEN {} ELSE ghosts \cap has'  \* Made before the outage, it doesn't know who left in it
    /\ req' = NoReq /\ ev' = "AnswerArrives"
    /\ UNCHANGED <<server, net, count, large, load, marks, changes, gaps, asks>>

Next ==
    \/ \E u \in Users : Join(u) \/ Leave(u) \/ NewRole(u) \/ NewName(u) \/ Presence(u, TRUE) \/ Presence(u, FALSE)
                        \/ NameElsewhere(u) \/ VoiceJoin(u) \/ VoiceLeave(u)
    \/ Outage \/ SessionLost \/ Recover \/ NewSession \/ Look
    \/ Ask(TRUE) \/ Ask(FALSE) \/ AnswerAgain \/ AnswerMade \/ AnswerArrives

Spec == Init /\ [][Next]_vars
        /\ WF_vars(Recover) /\ WF_vars(NewSession) /\ WF_vars(Look)
        /\ WF_vars(AnswerAgain) /\ WF_vars(AnswerMade) /\ WF_vars(AnswerArrives)

-----------------------------------------------------------------------------
TypeOK ==
    /\ has \subseteq Users /\ open \subseteq has /\ named \subseteq open /\ ghosts \subseteq has /\ con \subseteq has
    /\ Bot \in in /\ count \in 0..Size(Users)
    /\ net \in {"live", "out", "lost"} /\ req.on \in BOOLEAN /\ part \in BOOLEAN /\ look \in BOOLEAN

(* A cached member is in the server, or the library knows that it doesn't know. *)
GhostsAreKnown == Live => \A u \in has : u \in in \/ u \in open
ChunkedIsTrue  == Live /\ Chunked => has = in                       \* Guild.chunked
CountIsRight   == Live => count = Size(in)                            \* Guild.member_count
LargeIsRight   == Live => large = IsLarge(count)                      \* Guild.large
JoinIsHeard    == ~missed                                             \* on_member_join
NothingRaises  == ~raised
BotIsCached    == Bot \in has                                         \* Guild.me
RolesAreRight  == Live => \A u \in (has \cap in) \ open : crole[u] = role[u]
NamesAreRight  == Live => \A u \in (has \cap in) \ open : cname[u] = name[u]
ListIsLoaded   == Live /\ Chunk /\ Joined /\ ~look /\ ~req.on => Chunked  \* If not, nothing would ever load it
NobodyFalselyOnline == Live /\ Presences => con \subseteq online    \* Member.status
BotIsOnline == Bot \in con                                          \* Guild.me.status

(* The library never drops somebody who is there, except with a new session, or for leaving voice if only members in *)
(* voice are cached. *)
ValidMembersStay == [][ ev' # "NewSession" => \A u \in (has \cap in \cap in') \ ghosts :
    u \in has' \/ (VoiceOnly /\ u \notin voice') ]_vars

(* If the library loads all members, its list becomes right. *)
MembersSettle == Chunk /\ Joined => <>[](Live => has = in /\ open = {})
=============================================================================
