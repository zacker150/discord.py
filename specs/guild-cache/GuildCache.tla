----------------------------- MODULE GuildCache -----------------------------
(***************************************************************************)
(* What the library knows about one server, compared with the server.      *)
(*                                                                         *)
(* Discord sends a full snapshot of a server when the bot logs in, joins   *)
(* it, or when an outage ends: GUILD_CREATE. After that it sends single    *)
(* changes. Changes during an outage, or while the bot had no session,     *)
(* aren't sent. The next snapshot has their result.                        *)
(*                                                                         *)
(* Each handler (`parse_...` in discord/state.py) runs without an `await`, *)
(* and the events of a server come in order. So "Discord changes something *)
(* and the library handles the event" is one action: what the library      *)
(* knows after the first k events doesn't depend on when they arrive. Only *)
(* the reply to an HTTP request is on its own. The members are in          *)
(* MemberCache.tla.                                                        *)
(***************************************************************************)
EXTENDS Naturals, TLC

CONSTANTS
    Sharded,     \* AutoShardedConnectionState. It keeps messages when a new session starts.
    Thread,      \* The server has a channel with a thread from the start.
    MaxChanges,  \* How often something changes on the server.
    MaxGaps,     \* Outages, lost sessions and removals of the bot.
    MaxReads,    \* HTTP replies, full thread lists, messages and the like.
    Fixed,       \* Names of the bugs treated as fixed.
    Mutant       \* A mistake made on purpose, to see a property fail. "" is none.

Fix(b) == b \in Fixed

VARIABLES
    d,        \* The server, as it is: see Empty.
    net,      \* "live", "out": an outage, "lost": no session, "ready": READY came, the snapshot didn't.
    c,        \* What the library has for the server: see Nothing.
    global,   \* The emoji is in ConnectionState._emojis, which Client.get_emoji uses.
    msg,      \* One message in ConnectionState._messages.
    rest,     \* "none", or whether the emoji is in the reply to fetch_guild that is on its way.
    changes, gaps, reads,
    ev        \* The last action, for the conformance test.

vars == <<d, net, c, global, msg, rest, changes, gaps, reads, ev>>

(* The server has one channel with one thread, one stage that may belong to one scheduled event, one emoji, and one *)
(* user who may be in voice. A deleted channel or event doesn't come back: IDs aren't used twice. *)
Empty ==
    [ in     |-> TRUE,     \* The bot is in the server.
      chan   |-> "no",     \* "no", "a" and "b": its name, "gone".
      thread |-> FALSE,    \* There is an active thread.
      me     |-> FALSE,    \* The bot is in the thread.
      event  |-> "no",     \* "no", "yes", "gone".
      stage  |-> "no",     \* "no", "alone", "linked" to the event.
      emoji  |-> FALSE,
      voice  |-> FALSE ]   \* The user is in voice.

Nothing ==
    [ here   |-> FALSE,    \* The Guild is in the cache.
      chan   |-> "no",
      thread |-> FALSE,
      me     |-> FALSE,    \* Thread.me is set.
      self   |-> FALSE,    \* The bot is in Thread.members.
      event  |-> FALSE,
      stage  |-> "no",
      link   |-> "unread", \* StageInstance.scheduled_event once it was read: "none" or "event".
      emoji  |-> FALSE,    \* In Guild.emojis.
      voice  |-> "no" ]    \* "no", "yes", "empty": an entry without a channel.

NoMsg == [at |-> "no", ref |-> "", guild |-> TRUE, author |-> TRUE]

Live == net = "live" /\ d.in

Init ==
    /\ d = [Empty EXCEPT !.chan = IF Thread THEN "a" ELSE "no", !.thread = Thread] /\ net = "live"
    /\ c = [Nothing EXCEPT !.here = TRUE, !.chan = d.chan, !.thread = d.thread]
    /\ global = FALSE /\ msg = NoMsg /\ rest = "none"
    /\ changes = 0 /\ gaps = 0 /\ reads = 0 /\ ev = "Init"

-----------------------------------------------------------------------------
(* What a message's `channel` is: *)
(* "cached": the object in the cache. "left": it has left the cache, and a thread may have come back as a new object *)
(* since, when it was taken out of the archive. "old": another object has taken its place while it was cached. *)
(* "partial": a PartialMessageable. *)
Left(m, where)     == IF m.at \in where /\ m.ref # "partial" THEN [m EXCEPT !.ref = "left"] ELSE m
Replaced(m, where) == IF m.at \in where /\ m.ref = "cached" THEN [m EXCEPT !.ref = "old"] ELSE m

-----------------------------------------------------------------------------
(* Changes of the server. If the bot can't hear of one, only `d` changes. *)

Change(name, new, known) ==
    /\ changes < MaxChanges
    /\ d.in
    /\ changes' = changes + 1
    /\ d' = new
    /\ c' = IF Live THEN known ELSE c
    /\ ev' = name
    /\ UNCHANGED <<net, rest, gaps, reads>>

Same == UNCHANGED <<global, msg>>

ChannelCreate == d.chan = "no" /\ Change("ChannelCreate", [d EXCEPT !.chan = "a"], [c EXCEPT !.chan = "a"]) /\ Same
ChannelRename == d.chan = "a"  /\ Change("ChannelRename", [d EXCEPT !.chan = "b"], [c EXCEPT !.chan = "b"]) /\ Same

ChannelDelete ==  \* parse_channel_delete also drops the channel's threads
    /\ d.chan \in {"a", "b"}
    /\ Change("ChannelDelete", [d EXCEPT !.chan = "gone", !.thread = FALSE, !.me = FALSE],
              [c EXCEPT !.chan = "no", !.thread = FALSE, !.me = FALSE, !.self = FALSE])
    /\ msg' = IF Live THEN Left(msg, {"channel", "thread"}) ELSE msg
    /\ UNCHANGED global

ThreadStart ==  \* It is created, or taken out of the archive. An archived thread isn't in the cache.
    /\ d.chan \in {"a", "b"} /\ ~d.thread
    /\ Change("ThreadStart", [d EXCEPT !.thread = TRUE], [c EXCEPT !.thread = TRUE, !.me = FALSE, !.self = FALSE])
    /\ Same

ThreadEnd ==  \* It is deleted or archived.
    /\ d.thread
    /\ Change("ThreadEnd", [d EXCEPT !.thread = FALSE, !.me = FALSE],
              [c EXCEPT !.thread = FALSE, !.me = FALSE, !.self = FALSE])
    /\ msg' = IF Live THEN Left(msg, {"thread"}) ELSE msg
    /\ UNCHANGED global

(* Discord sends THREAD_MEMBERS_UPDATE and THREAD_CREATE, and doesn't say in which order. THREAD_CREATE needn't say *)
(* that the bot is a member. parse_thread_create made a new Thread, parse_thread_members_update sets `me`. *)
SelfJoins(createLast) ==
    /\ d.thread /\ ~d.me
    /\ Change(IF createLast THEN "SelfJoinsCreateLast" ELSE "SelfJoinsCreateFirst", [d EXCEPT !.me = TRUE],
              [c EXCEPT !.me = Fix("ReplacedObjects") \/ ~createLast,
                        !.self = Fix("ReplacedObjects") /\ c.self])
    /\ msg' = IF Live /\ ~Fix("ReplacedObjects") THEN Replaced(msg, {"thread"}) ELSE msg
    /\ UNCHANGED global

SelfLeaves ==  \* parse_thread_members_update
    /\ d.me
    /\ Change("SelfLeaves", [d EXCEPT !.me = FALSE],
              IF Fix("SelfInThread") THEN [c EXCEPT !.me = FALSE, !.self = FALSE] ELSE c)
    /\ Same

EventCreate == d.event = "no" /\ Change("EventCreate", [d EXCEPT !.event = "yes"], [c EXCEPT !.event = TRUE]) /\ Same
EventDelete == d.event = "yes" /\ Change("EventDelete", [d EXCEPT !.event = "gone"], [c EXCEPT !.event = FALSE]) /\ Same

StageStart ==
    /\ d.stage = "no"
    /\ LET kind == IF d.event = "yes" THEN "linked" ELSE "alone"
       IN Change("StageStart", [d EXCEPT !.stage = kind], [c EXCEPT !.stage = kind, !.link = "unread"])
    /\ Same
StageEnd ==
    /\ d.stage # "no"
    /\ Change("StageEnd", [d EXCEPT !.stage = "no"], [c EXCEPT !.stage = "no", !.link = "unread"])
    /\ Same

EmojiChange ==  \* parse_guild_emojis_update takes the emoji of Guild.emojis out of the global table, then adds the new ones
    /\ Change("EmojiChange", [d EXCEPT !.emoji = ~@], [c EXCEPT !.emoji = ~d.emoji])
    /\ global' = IF Live THEN ~d.emoji \/ (global /\ ~c.emoji) ELSE global
    /\ UNCHANGED msg

VoiceJoin == ~d.voice /\ Change("VoiceJoin", [d EXCEPT !.voice = TRUE], [c EXCEPT !.voice = "yes"]) /\ Same
VoiceLeave ==  \* Guild._update_voice_state
    /\ d.voice
    /\ Change("VoiceLeave", [d EXCEPT !.voice = FALSE],
              [c EXCEPT !.voice = IF c.voice # "no" \/ Fix("EmptyVoiceState") THEN "no" ELSE "empty"])
    /\ Same

-----------------------------------------------------------------------------
(* Events without a change of the server, and what the bot's own code does. *)

Read(name) == reads < MaxReads /\ reads' = reads + 1 /\ ev' = name /\ UNCHANGED <<d, net, changes, gaps>>

Message(where) ==  \* parse_message_create
    /\ Live /\ msg.at = "no" /\ IF where = "channel" THEN c.chan # "no" ELSE c.thread
    /\ Read(IF where = "channel" THEN "MessageInChannel" ELSE "MessageInThread")
    /\ msg' = [NoMsg EXCEPT !.at = where, !.ref = "cached"]
    /\ UNCHANGED <<c, global, rest>>

ThreadListSync ==  \* parse_thread_list_sync. The bot's own memberships are in `members`.
    /\ Live /\ d.chan \in {"a", "b"}
    /\ Read("ThreadListSync")
    /\ c' = [c EXCEPT !.thread = d.thread, !.self = d.me,
                      !.me = IF Fix("SelfInThread") THEN d.me ELSE Fix("ReplacedObjects") /\ c.me]
    /\ msg' = IF d.thread /\ c.thread /\ ~Fix("ReplacedObjects") THEN Replaced(msg, {"thread"}) ELSE msg
    /\ UNCHANGED <<global, rest>>

LeftWithoutVoice ==  \* A voice state without a channel, for a user who isn't in voice
    /\ Live /\ ~d.voice
    /\ Read("LeftWithoutVoice")
    /\ c' = [c EXCEPT !.voice = IF Fix("EmptyVoiceState") THEN "no" ELSE IF @ = "no" THEN "empty" ELSE "no"]
    /\ UNCHANGED <<global, msg, rest>>

ReadLink ==  \* StageInstance.scheduled_event, a cached_slot_property
    /\ c.stage # "no" /\ c.link = "unread"
    /\ Read("ReadLink")
    /\ c' = IF Fix("StageLink") THEN c ELSE [c EXCEPT !.link = IF c.stage = "linked" /\ c.event THEN "event" ELSE "none"]
    /\ UNCHANGED <<global, msg, rest>>

FetchStart ==  \* Client.fetch_guild: Discord makes the reply now
    /\ Live /\ rest = "none"
    /\ Read("FetchStart")
    /\ rest' = IF d.emoji THEN "emoji" ELSE "empty"
    /\ UNCHANGED <<c, global, msg>>

FetchReply ==  \* It becomes a Guild of its own, whose _from_data called store_emoji
    /\ rest # "none"
    /\ rest' = "none" /\ ev' = "FetchReply"
    /\ global' = (global \/ (rest = "emoji" /\ ~Fix("RestStores")))
    /\ UNCHANGED <<d, net, c, msg, changes, gaps, reads>>

-----------------------------------------------------------------------------
(* Gaps. *)

Gap(name) == gaps < MaxGaps /\ gaps' = gaps + 1 /\ ev' = name /\ UNCHANGED <<changes, reads, rest>>

Outage ==  \* parse_guild_delete with "unavailable"
    /\ Live /\ Gap("Outage") /\ net' = "out" /\ UNCHANGED <<d, c, global, msg>>

SessionLost == net # "lost" /\ Gap("SessionLost") /\ net' = "lost" /\ UNCHANGED <<d, c, global, msg>>

(* Without the guild nothing of it is known. *)
Forget(m) == IF m.at = "no" \/ Fix("OldGuild") THEN NoMsg ELSE [m EXCEPT !.guild = FALSE, !.author = FALSE]

Kicked ==  \* parse_guild_delete. Discord sends nothing to a bot without a session.
    /\ d.in /\ Gap("Kicked")
    /\ d' = [d EXCEPT !.in = FALSE]
    /\ IF net = "live"
       THEN /\ c' = Nothing /\ msg' = NoMsg
            /\ global' = (global /\ ~c.emoji)  \* _remove_guild goes by Guild.emojis
       ELSE UNCHANGED <<c, global, msg>>
    /\ UNCHANGED net

(* parse_ready. Without shards everything starts empty. With shards the Guild objects of the shard are replaced *)
(* and _update_message_references gives messages the new guild. It has no channels yet. *)
Ready ==
    /\ net = "lost"
    /\ net' = "ready" /\ ev' = "Ready"
    /\ c' = [Nothing EXCEPT !.here = d.in]
    /\ global' = (Sharded /\ global /\ ~c.emoji)
    /\ msg' = IF ~Sharded \/ msg.at = "no" THEN NoMsg
              ELSE IF ~d.in THEN Forget(msg)
              ELSE [msg EXCEPT !.guild = TRUE, !.ref = "partial", !.author = FALSE]
    /\ UNCHANGED <<d, rest, changes, gaps, reads>>

(* Guild._from_data with the snapshot `d`. `old` is what the Guild object had. *)
Keep(old, new, no) == IF new # no \/ Fix("Leftovers") THEN new ELSE old
Snapshot(old) ==
    LET thread == Keep(old.thread, d.thread, FALSE) IN
    [ here   |-> TRUE,
      chan   |-> IF d.chan \in {"a", "b"} THEN d.chan ELSE IF Fix("Leftovers") THEN "no" ELSE old.chan,
      thread |-> thread,
      me     |-> IF d.thread THEN d.me ELSE thread /\ old.me,
      self   |-> ~d.thread /\ thread /\ old.self,  \* Who else is in a thread may have changed, so its members start empty
      event  |-> Keep(old.event, d.event = "yes", FALSE),
      stage  |-> Keep(old.stage, d.stage, "no"),
      link   |-> IF d.stage = "no" /\ ~Fix("Leftovers") THEN old.link ELSE "unread",
      emoji  |-> d.emoji,
      voice  |-> Keep(old.voice, IF d.voice THEN "yes" ELSE "no", "no") ]

(* A message's channel after the snapshot. *)
Rebound(m, old, new) ==
    LET now == IF m.at = "channel" THEN new.chan # "no" ELSE new.thread
        sent == IF m.at = "channel" THEN d.chan \in {"a", "b"} ELSE d.thread
    IN  IF m.at = "no" THEN m
        ELSE IF m.ref = "partial"
        THEN IF Fix("OldGuild") THEN [m EXCEPT !.ref = IF now THEN "cached" ELSE "left", !.author = TRUE] ELSE m
        ELSE IF m.ref # "cached" THEN m
        ELSE IF ~now THEN [m EXCEPT !.ref = "left"]
        ELSE IF sent /\ ~Fix("ReplacedObjects") THEN [m EXCEPT !.ref = "old"]
        ELSE m

Create(old, name) ==
    /\ net' = "live" /\ ev' = name
    /\ c' = Snapshot(old)
    /\ msg' = Rebound(msg, old, Snapshot(old))
    /\ global' = (d.emoji \/ (global /\ ~(Fix("GlobalLeftovers") /\ old.emoji)))
    /\ UNCHANGED <<rest, reads>>

GuildCreate ==  \* After READY, or when the outage ends
    /\ net \in {"out", "ready"} /\ d.in
    /\ Create(c, "GuildCreate") /\ UNCHANGED <<d, changes, gaps>>

(* A snapshot without the field `unavailable`. If the library didn't hear that the bot was removed, the guild is still *)
(* cached. _get_create_guild then made a new Guild, and the old one's emoji stayed in the global table. *)
Rejoin ==
    /\ ~d.in /\ changes < MaxChanges /\ net # "lost"
    /\ changes' = changes + 1
    /\ d' = [d EXCEPT !.in = TRUE, !.me = FALSE]
    /\ net' = "live" /\ ev' = "Rejoin"
    /\ LET reuse == c.here /\ Fix("SecondGuild")
           old == IF reuse THEN c ELSE Nothing
           emoji == d.emoji
           snap == [Snapshot(old) EXCEPT !.me = FALSE, !.self = FALSE]
       IN /\ c' = IF reuse THEN snap ELSE [snap EXCEPT !.link = "unread"]
          /\ global' = (emoji \/ (global /\ ~(reuse /\ Fix("GlobalLeftovers") /\ c.emoji)))
          /\ msg' = IF msg.at = "no" THEN msg
                    ELSE IF reuse THEN Rebound(msg, old, snap)
                    ELSE IF c.here THEN [msg EXCEPT !.guild = FALSE, !.author = FALSE]
                    ELSE msg
    /\ UNCHANGED <<rest, gaps, reads>>

Next ==
    \/ ChannelCreate \/ ChannelRename \/ ChannelDelete
    \/ ThreadStart \/ ThreadEnd \/ SelfJoins(TRUE) \/ SelfJoins(FALSE) \/ SelfLeaves
    \/ EventCreate \/ EventDelete \/ StageStart \/ StageEnd \/ EmojiChange \/ VoiceJoin \/ VoiceLeave
    \/ Message("channel") \/ Message("thread") \/ ThreadListSync \/ LeftWithoutVoice \/ ReadLink
    \/ FetchStart \/ FetchReply
    \/ Outage \/ SessionLost \/ Kicked \/ Ready \/ GuildCreate \/ Rejoin

(* A lost session is replaced, and an outage ends. Nothing else has to happen. *)
Spec == Init /\ [][Next]_vars /\ WF_vars(Ready) /\ WF_vars(GuildCreate) /\ WF_vars(FetchReply)

-----------------------------------------------------------------------------
(* Properties. They speak about the time when the library has heard everything. *)

TypeOK ==
    /\ c.chan \in {"no", "a", "b"} /\ c.stage \in {"no", "alone", "linked"} /\ c.voice \in {"no", "yes", "empty"}
    /\ c.link \in {"unread", "none", "event"} /\ global \in BOOLEAN /\ rest \in {"none", "emoji", "empty"}
    /\ msg.ref \in {"", "cached", "left", "old", "partial"} /\ net \in {"live", "out", "lost", "ready"}

CacheMatchesServer == Live =>
    /\ c.here
    /\ c.chan = IF d.chan \in {"a", "b"} THEN d.chan ELSE "no"
    /\ c.thread = d.thread
    /\ c.event = (d.event = "yes")
    /\ c.stage = d.stage
    /\ c.emoji = d.emoji
    /\ (c.voice = "yes") = d.voice

GlobalMatchesGuild == global = (c.here /\ c.emoji)            \* Client.get_emoji
OnlyVoiceHasEntry  == c.voice # "empty"                         \* Member.voice
ThreadSelfIsTrue   == Live => c.me = d.me /\ (c.self => d.me) \* Thread.me and Thread.members
StageLinkIsTrue    == c.link # "unread" => c.link = IF c.stage = "linked" /\ c.event THEN "event" ELSE "none"
MessageFollows     == Live /\ msg.at # "no" => msg.ref \notin {"old", "partial"}  \* Message.channel
MessageGuildIsCached == msg.at # "no" => c.here /\ msg.guild
AuthorGuildIsCached  == Live /\ msg.at # "no" => msg.author

(* Once nothing changes any more, the cache is right and stays so. *)
EventuallyRight == <>[](Live => CacheMatchesServer /\ GlobalMatchesGuild)
BackOnline      == [](d.in => <>(net = "live" \/ ~d.in))

(* Outside of a new session the library never loses what is on the server and was known. *)
NothingValidLost == [][ (ev' \in {"GuildCreate", "ThreadListSync", "SelfJoinsCreateLast", "SelfJoinsCreateFirst"} /\ c.here) =>
    /\ (c.chan # "no" /\ d.chan \in {"a", "b"}) => c'.chan # "no"
    /\ (c.thread /\ d.thread) => c'.thread ]_vars

=============================================================================
