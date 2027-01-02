--------------------------- MODULE ReadyChunking ---------------------------
(***************************************************************************)
(* How discord/state.py decides that the client is ready, and how it asks  *)
(* Discord for the members of a guild ("chunking"). See README.md.         *)
(*                                                                         *)
(* Everything runs on one event loop thread, so an action is one stretch   *)
(* of Python between two `await`s that suspend. `Fixed` names the bugs     *)
(* that are treated as fixed; with Fixed = {} this is the code as written. *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Sharded,        \* FALSE: ConnectionState. TRUE: AutoShardedConnectionState.
    Shards,         \* Shard ids. One if not Sharded.
    Guilds,
    ShardOf,        \* [Guilds -> Shards]
    Callers,        \* Tasks that call Guild.chunk() once each.
    Queriers,       \* Tasks that call Guild.query_members() once each.
    MaxReady,       \* How many READY events arrive in total.
    MaxEvents,      \* How many `_chunk_and_dispatch` tasks can be started.
    MaxChanges,     \* How often a guild goes down, is left or is joined.
    MaxFaults,      \* How often a connection dies or Discord refuses a request.
    CanClose,       \* Whether Client.close() may be called.
    CanReopen,      \* Whether Client.clear() may follow it, and new logins.
    CanEnd,         \* Whether connect() may end before that: a fatal close code, or run() cancels it on Ctrl+C.
    CanStop,        \* Whether the bot may disconnect a shard, and connect it again.
    Hooks,          \* The Callers whose call a cleanup waits for: cog_unload in Bot.close(), or Translator.unload in Client.close().
    OldPython,      \* Python 3.8 to 3.11, where asyncio.wait_for can ignore a cancellation.
    CacheCallers,   \* The Callers that pass cache=True while the member cache is off. Usually {}, which skips this part.
    Fixed

\* Values for ShardOf.
OneShard  == [g \in Guilds |-> CHOOSE s \in Shards : TRUE]
TwoShards == [g \in Guilds |-> IF g = "g1" THEN "s1" ELSE "s2"]

Interchangeable == Permutations(Callers)

AllBugs == {"TaskRef", "GatherCancel", "LateGuild", "SendKillsReady", "SendKillsEvent", "WrongEvent", "Phantom",
            "ShardClear", "OwnedSend", "LostWakeup", "NoAnswer", "Evicted", "QueryLeak", "Closing", "CacheIgnored",
            "SwallowedCancel", "QueuesKept", "CloseWaits", "ReaderGone", "StoppedShard",
            "HeldQuery"}
ASSUME Fixed \subseteq AllBugs
ASSUME Sharded \/ Cardinality(Shards) = 1

Is(bug) == bug \in Fixed
Idx  == 1..MaxReady        \* READY number n starts ready task n, and maybe gather task n.
Evs  == 1..MaxEvents
Users == Callers \cup Queriers
Keys == Guilds \cup Queriers   \* `_chunk_requests` is keyed by guild ID for chunk() and by nonce for query_members().

VARIABLES
    srv,      \* [Guilds -> ...] Discord's side: "absent", "pending" (listed in READY, GUILD_CREATE to come), "up", "down"
    cache,    \* [Guilds -> ...] `_guilds`: "absent", or the cached Guild object's `unavailable`: "unavail", "avail"
    req,      \* [Keys -> ...] `_chunk_requests`:
              \*   "none"    no entry
              \*   "unsent"  registered, the send is in progress
              \*   "dropped" registered, but its send was given up: Discord never saw it
              \*   "sent"    Discord has it
              \*   "lost"    sent, but it went into a dead connection or an outage, or Discord refused it: no answer
              \*   "again"   with "NoAnswer" fixed: it will be sent again. Until then an answer still counts.
              \*   "resend"  with "NoAnswer" fixed: that send is in progress
              \*   "failed"  the send raised, but the library needs the members, so the request waits for a RESUMED
    nready,   \* READY events so far
    latest,   \* [Shards -> 0..MaxReady] the shard's last READY
    queue,    \* [Idx -> Seq(entry)] the asyncio.Queue objects
    curq,     \* [Shards -> 0..MaxReady] `_ready_state` / `_ready_states`: which queue, 0 if deleted
    rt,       \* [Idx -> record] `_delay_ready` / `_delay_shard_ready` tasks
    rtasks,   \* [Shards -> 0..MaxReady] `_ready_tasks` (sharded)
    agg,      \* [Idx -> record] the sharded `_delay_ready` tasks, which gather the shards' tasks
    rtask,    \* `_ready_task`, 0 for None
    ev,       \* [Evs -> record] `_chunk_and_dispatch` tasks
    user,     \* [Users -> record]
    ready,    \* `Client._ready`
    closing,  \* Client.close() was called, so is_closed() is true. Its sockets may still be open.
    closed,   \* The sockets are closed too
    reopened, \* Client.clear() was called after that
    changes,  \* counts up to MaxChanges
    conn,     \* [Shards -> ...]
              \*   "up"      somebody reads it
              \*   "dead"    the peer is gone, and the session will be resumed or replaced, if connect() still runs
              \*   "shut"    its socket is closed, and nothing opens another one by itself. A send raises.
              \*   "unread"  its socket is open, but nobody reads it: connect() was cancelled
    ending,   \* Bot.close() runs the cleanups of cogs. The client doesn't count as closed yet.
    over,     \* connect() has ended, so nothing connects any more
    faults,   \* counts up to MaxFaults
    uncached, \* the guilds whose request was started with cache=False
    lacks,    \* [Guilds -> SUBSET {"ready", "event"}] which tasks asked for the guild's members, if those haven't come yet
              \* ChunkRequest.needed is true if this isn't empty.
    \* Only for the properties, except for the "join" in `owed`:
    owed,     \* [Guilds -> SUBSET {"event", "join"}]
              \*   "event"  a GUILD_CREATE arrived in this session, and no event about it was dispatched yet
              \*   "join"   the bot joined the guild, and on_guild_join wasn't dispatched yet. A new session doesn't end that.
              \*            With "WrongEvent" fixed, the library knows it too: `_joined_guilds`.
    shown,    \* [Shards -> BOOLEAN] on_ready (on_shard_ready) was dispatched for the shard's last READY
    bad       \* names of wrong things that happened

vars == <<srv, cache, req, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing, closed, reopened,
          changes, conn, faults, uncached, lacks, owed, shown, bad, ending, over>>

(***************************************************************************)
(* An entry is a Guild object that a task holds, with its request future.  *)
(*   kind  what the GUILD_CREATE said: "available" or "join". With         *)
(*         "WrongEvent" fixed no task keeps that, so it's always "any".    *)
(*   old   "no" while this object is the cached one. Otherwise it was      *)
(*         replaced or removed, and this is its final `unavailable`.       *)
(*   fut   "idle"    chunk_guild not called yet                            *)
(*         "unreg"   its own send is in progress, no future registered yet *)
(*         "pend"    a future in the live request's `waiters`              *)
(*         "ok", "err"   that future's result                              *)
(*         "orphan"  the request ended before the future was registered,   *)
(*                   so nobody will ever resolve it                        *)
(*         "held"    only without the fix "HeldQuery": the request of a    *)
(*                   query has ended, but the send limit still holds its   *)
(*                   message                                               *)
(***************************************************************************)
Entry(g, kind) == [g |-> g, kind |-> kind, old |-> "no", fut |-> "idle"]
NoEntry == [g |-> "none", kind |-> "none", old |-> "no", fut |-> "idle"]
NoTask  == [st |-> "none", shard |-> "none", cancel |-> FALSE, q |-> 0, item |-> NoEntry, states |-> <<>>]
NoAgg   == [st |-> "none", cancel |-> FALSE, kids |-> {}]

Init ==
    /\ srv = [g \in Guilds |-> "absent"]
    /\ cache = [g \in Guilds |-> "absent"]
    /\ req = [k \in Keys |-> "none"]
    /\ nready = 0
    /\ latest = [s \in Shards |-> 0]
    /\ queue = [n \in Idx |-> <<>>]
    /\ curq = [s \in Shards |-> 0]
    /\ rt = [n \in Idx |-> NoTask]
    /\ rtasks = [s \in Shards |-> 0]
    /\ agg = [n \in Idx |-> NoAgg]
    /\ rtask = 0
    /\ ev = [i \in Evs |-> [st |-> "none", e |-> NoEntry]]
    /\ user = [c \in Users |-> [st |-> "idle", g |-> "none", fut |-> "idle"]]
    /\ ready = FALSE
    /\ closing = FALSE
    /\ closed = FALSE
    /\ lacks = [g \in Guilds |-> {}]
    /\ reopened = FALSE
    /\ changes = 0
    /\ conn = [s \in Shards |-> "up"]
    /\ faults = 0
    /\ uncached = {}
    /\ owed = [g \in Guilds |-> {}]
    /\ shown = [s \in Shards |-> FALSE]
    /\ bad = {}
    /\ ending = FALSE
    /\ over = FALSE

-----------------------------------------------------------------------------
(* Helpers *)

Over(st) == st \in {"done", "failed"}
Unfinished(n) == rt[n].st \notin {"none", "done", "failed"}
Live(fut) == fut \in {"unreg", "pend"}       \* It belongs to the request that is registered now.
GuildOf(k) == IF k \in Guilds THEN k ELSE user[k].g
KeysOf(G) == {k \in Keys : GuildOf(k) \in G}

\* ChunkRequest.done(): resolves the futures that are registered at this moment.
EndFut(fut, res) == CASE fut = "pend" -> res [] fut = "unreg" -> "orphan" [] OTHER -> fut
EndE(e, K, res)  == IF e.g \in K THEN [e EXCEPT !.fut = EndFut(@, res)] ELSE e
EndSeq(q, K, res) == [i \in DOMAIN q |-> EndE(q[i], K, res)]
EndRt(r, K, res) == [n \in Idx |-> [r[n] EXCEPT !.item = EndE(@, K, res), !.states = EndSeq(@, K, res)]]
EndEv(v, K, res) == [i \in Evs |-> [v[i] EXCEPT !.e = EndE(@, K, res)]]
EndUser(u, K, res) ==
    [c \in Users |->
        IF (IF c \in Queriers THEN c ELSE u[c].g) \notin K THEN u[c]
        ELSE IF c \in Queriers /\ req[c] = "unsent" /\ u[c].st = "send" /\ Is("LostWakeup") /\ ~Is("HeldQuery")
        THEN [u[c] EXCEPT !.fut = "held"]
        ELSE [u[c] EXCEPT !.fut = EndFut(@, res)]]

\* The cached objects of the guilds G are replaced or removed.
FreezeE(e, G) == IF e.g \in G /\ e.old = "no" THEN [e EXCEPT !.old = cache[e.g]] ELSE e
FreezeSeq(q, G) == [i \in DOMAIN q |-> FreezeE(q[i], G)]
FreezeRt(r, G) == [n \in Idx |-> [r[n] EXCEPT !.item = FreezeE(@, G), !.states = FreezeSeq(@, G)]]
FreezeEv(v, G) == [i \in Evs |-> [v[i] EXCEPT !.e = FreezeE(@, G)]]
FreezeQueue(q, G) == [n \in Idx |-> FreezeSeq(q[n], G)]

\* What is dispatched for an entry: "available", "join" or "nothing".
\* As written, the ready task derives it from `guild.unavailable` at that moment, `_chunk_and_dispatch` from the payload.
\* Fixed, both ask whether a join is still to be announced, and leave a replaced object to the next GUILD_CREATE.
Announce(e, by) ==
    IF closing /\ Is("Closing") THEN "nothing"
    ELSE IF Is("WrongEvent")
    THEN IF e.old # "no" THEN "nothing"
         ELSE IF "join" \in owed[e.g] THEN "join"
         ELSE IF cache[e.g] = "avail" THEN "available" ELSE "nothing"
    ELSE IF by = "event" THEN e.kind
         ELSE IF (IF e.old = "no" THEN cache[e.g] ELSE e.old) = "avail" THEN "available" ELSE "join"

\* on_guild_available / on_guild_join for an entry, and what is wrong with it.
Dispatch(e, by) ==
    LET a == Announce(e, by) IN
    /\ owed' = IF a = "nothing" \/ e.old # "no" THEN owed
               ELSE [owed EXCEPT ![e.g] = IF a = "join" THEN {} ELSE @ \ {"event"}]
    /\ bad' = bad \cup (IF a # "nothing" /\ (a = "join") # ("join" \in owed[e.g]) THEN {"wrong kind of guild event"} ELSE {})
                  \cup (IF a # "nothing" /\ e.old # "no" THEN {"event with an old Guild object"} ELSE {})
                  \cup (IF a # "nothing" /\ cache[e.g] = "absent" THEN {"event for a removed guild"} ELSE {})
                  \cup (IF a # "nothing" /\ closing THEN {"event after close"} ELSE {})
                  \cup (IF a = "available" /\ cache[e.g] = "unavail" THEN {"unavailable guild called available"} ELSE {})

\* The first part of chunk_guild, up to its first suspension: join the registered request or start one.
\* fut is the caller's future afterwards; the caller is sending if `Starts`. A failed request is sent again at once.
\* Fixes "CloseWaits" and "ReaderGone": a request on an open connection whose answer nobody would handle ends at once.
Ignored(g) == LET c == conn[ShardOf[g]] IN
    \/ Is("CloseWaits") /\ closing /\ ~closed /\ c # "shut"
    \/ Is("ReaderGone") /\ c = "unread"
EndsAtOnce(g) == Ignored(g) \/ (Is("Evicted") /\ cache[g] = "absent")
Starts(g) == req[g] \in {"none", "failed"} /\ ~EndsAtOnce(g)
FirstFut(g) ==
    IF EndsAtOnce(g) THEN "ok"
    ELSE IF ~Starts(g) \/ Is("LostWakeup") THEN "pend" ELSE "unreg"
\* `by` is "user", or the kind of the library's own task: "ready" or "event".
StartReq(g, cacheIt, by) ==
    /\ req' = IF Starts(g) THEN [req EXCEPT ![g] = "unsent"] ELSE req
    /\ uncached' = IF CacheCallers = {} THEN {}
                   ELSE IF req[g] = "none" THEN (IF cacheIt THEN uncached \ {g} ELSE uncached \cup {g})
                   ELSE IF cacheIt /\ Is("CacheIgnored") THEN uncached \ {g} ELSE uncached
    /\ lacks' = IF by = "user" \/ cache[g] = "absent" THEN lacks ELSE [lacks EXCEPT ![g] = @ \cup {by}]
\* Fixes "SendKillsReady" and "SendKillsEvent": the library keeps a request that failed to send, for the next RESUMED,
\* unless the client is closed.
Needed(g) == ~closing /\ \/ "ready" \in lacks[g] /\ Is("SendKillsReady")
                         \/ "event" \in lacks[g] /\ Is("SendKillsEvent")
Without(G) == [g \in Guilds |-> IF g \in G THEN {} ELSE lacks[g]]

\* Requests of chunk_guild that may not have an answer coming.
SendAgain(r, K) == [k \in Keys |-> IF Is("NoAnswer") /\ k \in K \cap Guilds /\ r[k] \in {"sent", "lost", "failed"}
                                 THEN "again" ELSE r[k]]

\* The task that is running the send stops doing so. As written that kills the send.
Abandon(k, fut) == IF ~Is("OwnedSend") /\ Live(fut) /\ req[k] = "unsent" THEN {k} ELSE {}
Drop(r, K) == [k \in Keys |-> IF k \in K THEN "dropped" ELSE r[k]]

\* What task.cancel() does to the ready tasks C. One that hasn't started never runs at all. A cancelled task won't use
\* what it holds any more, so that is forgotten here, which saves states.
CancelRt(r, C) == [n \in Idx |-> IF n \notin C THEN r[n]
                                 ELSE IF r[n].st = "new" THEN [r[n] EXCEPT !.st = "done"]
                                 ELSE [NoTask EXCEPT !.st = "get", !.shard = r[n].shard, !.cancel = TRUE]]
\* Before Python 3.12, wait_for ignores a cancellation if what it waits for is done already: a guild is in the queue, or
\* the request has ended. K are the requests that end in the same step, before the task runs again.
Swallows(n, K) ==
    LET e == Head(rt[n].states) IN
    /\ OldPython /\ ~Is("SwallowedCancel") /\ ~rt[n].cancel
    /\ \/ rt[n].st = "get" /\ queue[rt[n].q] # <<>>
       \/ rt[n].st = "wait" /\ rt[n].states # <<>> /\ (e.fut \in {"ok", "err"} \/ (e.fut = "pend" /\ e.g \in K))
CancelAgg(a, C) == [n \in Idx |-> IF n \notin C \/ a[n].st \notin {"new", "gather"} THEN a[n]
                                  ELSE IF a[n].st = "new" THEN [a[n] EXCEPT !.st = "done"]
                                  ELSE [a[n] EXCEPT !.cancel = TRUE]]
Abandoned(C) == UNION {IF rt[n].st = "send" THEN Abandon(rt[n].item.g, rt[n].item.fut) ELSE {} : n \in C}

-----------------------------------------------------------------------------
(* Events from Discord, each handled by one parse_* call *)

\* parse_ready. L is the set of guilds it lists.
ReadyEvent(s, L) ==
    LET n     == nready + 1
        mine  == {g \in Guilds : ShardOf[g] = s}
        keep  == Sharded /\ ~Is("Phantom")          \* Only clear() forgets guilds, and only unsharded calls it.
        gone  == IF keep THEN L ELSE mine
        \* `_ready_task.cancel()` on a gather cancels every shard's task that is still running.
        viaGather == IF Sharded /\ rtask # 0 /\ agg[rtask].st = "gather" /\ ~Is("GatherCancel")
                     THEN {k \in agg[rtask].kids : Unfinished(k)} ELSE {}
        own   == IF Sharded THEN rtasks[s] ELSE rtask
        clears == ~Sharded \/ own # 0 \/ Is("ShardClear")
        K     == IF clears THEN KeysOf(mine) ELSE {}
        C     == {k \in viaGather \cup (IF own # 0 /\ Unfinished(own) THEN {own} ELSE {}) : ~Swallows(k, K)}
        tasks == [rtasks EXCEPT ![s] = n]
        newq  == ~Sharded \/ curq[s] = 0 \/ Is("WrongEvent")  \* The sharded state reuses a queue that is still there.
        full  == Sharded /\ \A t \in Shards : tasks[t] # 0
    IN
    /\ ~closed /\ nready < MaxReady /\ L \subseteq mine
    /\ \/ conn[s] \in {"up", "dead"} /\ ~over
       \/ conn[s] = "shut" /\ CanStop /\ ~closing    \* The bot has called ShardInfo.connect().
    /\ conn' = [conn EXCEPT ![s] = "up"]
    /\ nready' = n
    /\ latest' = [latest EXCEPT ![s] = n]
    /\ srv' = [g \in Guilds |-> IF g \notin mine THEN srv[g] ELSE IF g \in L THEN "pending" ELSE "absent"]
    /\ cache' = [g \in Guilds |-> IF g \in L THEN "unavail" ELSE IF g \in gone THEN "absent" ELSE cache[g]]
    /\ rt' = [EndRt(FreezeRt(CancelRt(rt, C), gone), K, "ok") EXCEPT ![n] = [NoTask EXCEPT !.st = "new", !.shard = s]]
    /\ ev' = EndEv(FreezeEv(ev, gone), K, "ok")
    /\ user' = EndUser(user, K, "ok")
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE Drop(req, Abandoned(C))[k]]
    /\ queue' = LET q == FreezeQueue(queue, gone)      \* Forget a queue that nobody will read.
                    old == curq[s]
                IN IF newq /\ old # 0 /\ \A m \in Idx \ C : ~(rt[m].st = "get" /\ rt[m].q = old)
                   THEN [q EXCEPT ![old] = <<>>] ELSE q
    /\ curq' = IF newq THEN [curq EXCEPT ![s] = n] ELSE curq
    /\ rtasks' = IF Sharded THEN tasks ELSE rtasks
    /\ agg' = LET a == IF Sharded /\ rtask # 0 THEN CancelAgg(agg, {rtask}) ELSE agg
              IN IF full THEN [a EXCEPT ![n] = [NoAgg EXCEPT !.st = "new"]] ELSE a
    /\ rtask' = IF ~Sharded \/ full THEN n ELSE rtask
    /\ owed' = [g \in Guilds |-> IF g \notin mine THEN owed[g] ELSE IF g \in L THEN owed[g] \ {"event"} ELSE {}]
    /\ lacks' = Without(mine)
    /\ shown' = [shown EXCEPT ![s] = FALSE]
    /\ bad' = bad \cup (IF \E k \in KeysOf(mine) \ K : req[k] # "none" THEN {"request outlives its session"} ELSE {})
    /\ UNCHANGED <<ready, closing, closed, changes, faults, reopened, uncached, ending, over>>

\* parse_guild_create. `needs` is `_guild_needs_chunking`: any value, as it depends on the guild's size and options.
GuildCreate(g, needs) ==
    LET s    == ShardOf[g]
        kind == IF srv[g] = "absent" THEN "join" ELSE "available"
        e    == Entry(g, IF Is("WrongEvent") THEN "any" ELSE kind)
        new  == IF kind = "join" THEN {"event", "join"} ELSE owed[g] \cup {"event"}
        \* A join makes a new Guild object. It replaces one only if a removed guild was still cached.
        G    == IF kind = "join" /\ cache[g] # "absent" THEN {g} ELSE {}
    IN
    /\ ~closed /\ latest[s] # 0 /\ conn[s] = "up" /\ srv[g] \in {"pending", "down", "absent"}
    \* Fix "NoAnswer": the outage that ends here may have swallowed a request.
    /\ req' = SendAgain(req, {g})
    /\ kind = "join" => changes < MaxChanges
    /\ changes' = IF kind = "join" THEN changes + 1 ELSE changes
    /\ srv' = [srv EXCEPT ![g] = "up"]
    /\ cache' = [cache EXCEPT ![g] = "avail"]
    /\ rt' = FreezeRt(rt, G)
    /\ \/ \* _add_ready_state
          /\ curq[s] # 0 /\ ~needs /\ UNCHANGED bad
          /\ queue' = [FreezeQueue(queue, G) EXCEPT ![curq[s]] = Append(@, e)]
          /\ ev' = FreezeEv(ev, G)
          /\ owed' = [owed EXCEPT ![g] = new]
       \/ /\ curq[s] = 0 /\ needs /\ UNCHANGED bad
          /\ queue' = FreezeQueue(queue, G)
          /\ owed' = [owed EXCEPT ![g] = new]
          /\ \E i \in Evs : /\ ev[i].st = "none" /\ \A j \in 1..(i - 1) : ev[j].st # "none"
                            /\ ev' = [FreezeEv(ev, G) EXCEPT ![i] = [st |-> "new", e |-> e]]
       \/ \* Dispatched at once.
          /\ curq[s] = 0 /\ ~needs
          /\ queue' = FreezeQueue(queue, G)
          /\ ev' = FreezeEv(ev, G)
          /\ LET joins == IF Is("WrongEvent") THEN "join" \in new ELSE kind = "join" IN
             /\ owed' = [owed EXCEPT ![g] = IF joins THEN {} ELSE new \ {"event"}]
             /\ bad' = bad \cup (IF joins # ("join" \in new) THEN {"wrong kind of guild event"} ELSE {})
                           \cup (IF closing /\ ~Is("Closing") THEN {"event after close"} ELSE {})
    /\ UNCHANGED <<nready, latest, curq, rtasks, agg, rtask, user, ready, closing, closed, shown, conn, faults, reopened,
                   uncached, lacks, ending, over>>

\* parse_guild_delete with unavailable = True. The outage may swallow the requests X.
GuildDown(g, X) ==
    /\ X \subseteq KeysOf({g}) /\ \A k \in X : req[k] = "sent"
    /\ req' = [k \in Keys |-> IF k \in X THEN "lost" ELSE req[k]]
    /\ ~closed /\ conn[ShardOf[g]] = "up" /\ srv[g] = "up" /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ srv' = [srv EXCEPT ![g] = "down"]
    /\ cache' = [cache EXCEPT ![g] = "unavail"]
    /\ owed' = [owed EXCEPT ![g] = @ \ {"event"}]
    /\ UNCHANGED <<nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing, closed, shown, bad,
                   conn, faults, reopened, uncached, lacks, ending, over>>

\* parse_guild_delete, the bot was removed.
GuildGone(g) ==
    LET K == IF Is("Evicted") THEN KeysOf({g}) ELSE {} IN
    /\ ~closed /\ conn[ShardOf[g]] = "up" /\ srv[g] # "absent" /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ srv' = [srv EXCEPT ![g] = "absent"]
    /\ cache' = [cache EXCEPT ![g] = "absent"]
    /\ owed' = [owed EXCEPT ![g] = {}]
    /\ queue' = FreezeQueue(queue, {g})
    /\ rt' = EndRt(FreezeRt(rt, {g}), K, "ok")
    /\ ev' = EndEv(FreezeEv(ev, {g}), K, "ok")
    /\ user' = EndUser(user, K, "ok")
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ lacks' = Without({g})
    /\ UNCHANGED <<nready, latest, curq, rtasks, agg, rtask, ready, closing, closed, shown, bad, conn, faults, reopened,
                   uncached, ending, over>>

\* parse_guild_members_chunk with the last chunk. Chunks for a guild that isn't cached are ignored.
\* Earlier chunks only fill the request's buffer, which changes nothing here.
LastChunk(k) ==
    /\ ~closed /\ req[k] \in {"sent", "again"} /\ cache[GuildOf(k)] # "absent" /\ conn[ShardOf[GuildOf(k)]] = "up"
    /\ req' = [req EXCEPT ![k] = "none"]
    /\ rt' = EndRt(rt, {k}, "ok") /\ ev' = EndEv(ev, {k}, "ok") /\ user' = EndUser(user, {k}, "ok")
    /\ lacks' = Without({k})
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closing, closed, changes, conn,
                   faults, reopened, uncached, owed, shown, bad, ending, over>>

\* RATE_LIMITED: Discord allows one request for all members of a guild every 30 seconds. As written nobody handles it.
\* Fix "NoAnswer": parse_rate_limited sends the request again after `retry_after`.
Refuse(g) ==
    /\ ~closed /\ req[g] = "sent" /\ conn[ShardOf[g]] = "up" /\ faults < MaxFaults
    /\ faults' = faults + 1
    /\ req' = [req EXCEPT ![g] = IF Is("NoAnswer") THEN "again" ELSE "lost"]
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing,
                   closed, reopened, changes, lacks, conn, uncached, owed, shown, bad, ending, over>>

\* The connection dies. The requests X never reached Discord.
ConnectionDies(s, X) ==
    /\ ~closed /\ latest[s] # 0 /\ conn[s] = "up" /\ faults < MaxFaults
    /\ \A k \in X : req[k] = "sent" /\ ShardOf[GuildOf(k)] = s
    /\ faults' = faults + 1
    /\ conn' = [conn EXCEPT ![s] = "dead"]
    /\ req' = [k \in Keys |-> IF k \in X THEN "lost" ELSE req[k]]
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing,
                   closed, reopened, changes, lacks, uncached, owed, shown, bad, ending, over>>

\* parse_resumed, on the new connection. As written it only dispatches an event.
\* Fix "NoAnswer": unfinished requests from the old connection are sent again, 30 seconds after they were sent.
Resumed(s) ==
    /\ ~closed /\ conn[s] = "dead" /\ ~over
    /\ conn' = [conn EXCEPT ![s] = "up"]
    /\ req' = SendAgain(req, {g \in Guilds : ShardOf[g] = s})
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing,
                   closed, reopened, changes, lacks, faults, uncached, owed, shown, bad, ending, over>>

\* ShardInfo.disconnect(). Only the bot connects this shard again.
\* Fix "StoppedShard": its requests end.
ShardStops(s) ==
    LET K == IF Is("StoppedShard") THEN KeysOf({g \in Guilds : ShardOf[g] = s}) ELSE {} IN
    /\ CanStop /\ Sharded /\ ~closing /\ latest[s] # 0 /\ conn[s] = "up"
    /\ conn' = [conn EXCEPT ![s] = "shut"]
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ rt' = EndRt(rt, K, "ok") /\ ev' = EndEv(ev, K, "ok") /\ user' = EndUser(user, K, "ok")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closing, closed, reopened, changes,
                   lacks, faults, uncached, owed, shown, bad, ending, over>>

\* connect() ends, and then Bot.close() or Client.close() follows. Without shards, either the connection was closed with a
\* fatal code, or run() has cancelled the only reader. A shard has a reader of its own, which goes on. Only F have a fatal code.
\* Fix "ReaderGone": the requests end that only a reader or a new connection would have ended.
GatewayEnds(F) ==
    LET to(s) == IF s \in F \/ conn[s] = "shut" THEN "shut" ELSE IF Sharded THEN conn[s] ELSE "unread"
        K == IF Is("ReaderGone") THEN KeysOf({g \in Guilds : to(ShardOf[g]) \in {"shut", "unread"}}) ELSE {}
    IN
    /\ CanEnd /\ ~over /\ ~closing /\ ~reopened
    /\ over' = TRUE /\ ending' = TRUE
    /\ conn' = [s \in Shards |-> to(s)]
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ rt' = EndRt(rt, K, "ok") /\ ev' = EndEv(ev, K, "ok") /\ user' = EndUser(user, K, "ok")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closing, closed, reopened, changes,
                   lacks, faults, uncached, owed, shown, bad>>

\* A shard notices that its connection is lost, and nobody connects it again.
LossNoticed(s) ==
    LET K == IF over /\ Is("ReaderGone") THEN KeysOf({g \in Guilds : ShardOf[g] = s}) ELSE {} IN
    /\ conn[s] = "dead" /\ (over \/ closing) /\ ~closed
    /\ conn' = [conn EXCEPT ![s] = "shut"]
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ rt' = EndRt(rt, K, "ok") /\ ev' = EndEv(ev, K, "ok") /\ user' = EndUser(user, K, "ok")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closing, closed, reopened, changes,
                   lacks, faults, uncached, owed, shown, bad, ending, over>>

-----------------------------------------------------------------------------
(* The send in ConnectionState.chunker / query_members *)

\* request_chunks wrote the message. The `await` may still not have returned.
\* A dead connection swallows it, and so may an outage of the guild.
SendWritten(k) ==
    LET g == GuildOf(k) IN
    /\ ~closed /\ req[k] \in {"unsent", "resend"}
    /\ \/ conn[ShardOf[g]] \in {"up", "unread"} /\ req' = [req EXCEPT ![k] = "sent"]
       \/ (conn[ShardOf[g]] = "dead" \/ (srv[g] # "up" /\ conn[ShardOf[g]] # "shut")) /\ req' = [req EXCEPT ![k] = "lost"]
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing,
                   closed, reopened, changes, lacks, conn, faults, uncached, owed, shown, bad, ending, over>>

\* Fix "OwnedSend": the send runs in a task of the request. If it raises, the request ends for everybody.
\* The sends that fix "NoAnswer" adds always work like that.
\* If the library needs the members, only the callers of Guild.chunk get the error, and the request stays. A send raises
\* because the connection is lost, so a RESUMED or a READY follows.
OwnedSendFails(g) ==
    LET s == ShardOf[g] IN
    /\ (req[g] = "unsent" /\ Is("OwnedSend")) \/ req[g] = "resend"
    /\ user' = EndUser(user, {g}, "err")
    /\ IF Needed(g)
       THEN /\ conn[s] # "up" \/ faults < MaxFaults
            /\ faults' = IF conn[s] # "up" THEN faults ELSE faults + 1
            /\ conn' = [conn EXCEPT ![s] = IF @ = "up" THEN "dead" ELSE @]
            /\ req' = [req EXCEPT ![g] = "failed"]
            /\ UNCHANGED <<rt, ev>>
       ELSE /\ req' = [req EXCEPT ![g] = "none"]
            /\ rt' = EndRt(rt, {g}, "err") /\ ev' = EndEv(ev, {g}, "err")
            /\ UNCHANGED <<conn, faults>>
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closing, closed, reopened, changes,
                   uncached, lacks, owed, shown, bad, ending, over>>

\* The wait that Discord asked for is over. The new send has a new nonce, so an old answer doesn't count any more.
SendAgainNow(g) ==
    /\ req[g] = "again"
    /\ req' = [req EXCEPT ![g] = "resend"]
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing,
                   closed, reopened, changes, lacks, conn, faults, uncached, owed, shown, bad, ending, over>>

\* The awaited send returned, so the task goes on to `request.wait()` or `request.get_future()`.
SendReturned(k, fut) == fut # "held" /\ (~Live(fut) \/ req[k] # "unsent")
Registered(fut) == IF fut = "unreg" THEN "pend" ELSE fut
\* The awaited send raised. With "OwnedSend" only OwnedSendFails does that.
SendRaises(k) == k \in Queriers \/ ~Is("OwnedSend")

-----------------------------------------------------------------------------
(* Guild.chunk() and Guild.query_members(), called by user code *)

Key(c) == IF c \in Queriers THEN c ELSE user[c].g
SetUser(c, st, fut) == user' = [user EXCEPT ![c].st = st, ![c].fut = fut]
\* c is done. Its guild matters no more, except for a query's request that is still registered.
UserOver(c) == user' = [user EXCEPT ![c] = [st |-> "done", fut |-> "idle",
                                            g |-> IF c \in Queriers /\ req'[c] # "none" THEN @.g ELSE "none"]]
UserRest == UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, ready, closing, closed,
                        reopened, changes, conn, faults, lacks, owed, shown, ending, over>>
\* query_members leaves. As written its request stays registered unless the answer removed it.
QueryLeaves(c) == [req EXCEPT ![c] = IF Is("QueryLeak") THEN "none" ELSE IF @ = "unsent" THEN "dropped" ELSE @]

UserCall(c, g) ==
    /\ user[c].st = "idle" /\ cache[g] # "absent"
    /\ IF c \in Queriers
       THEN /\ req' = [req EXCEPT ![c] = "unsent"]
            /\ user' = [user EXCEPT ![c] = [st |-> "send", g |-> g, fut |-> IF Is("LostWakeup") THEN "pend" ELSE "unreg"]]
            /\ UNCHANGED <<uncached, bad>>
       ELSE /\ StartReq(g, c \in CacheCallers, "user")
            /\ UNCHANGED bad
            /\ user' = [user EXCEPT ![c] = [st |-> IF Starts(g) THEN "send" ELSE "wait", g |-> g, fut |-> FirstFut(g)]]
    /\ UserRest

UserSendReturns(c) ==
    /\ user[c].st = "send" /\ SendReturned(Key(c), user[c].fut)
    /\ SetUser(c, "wait", Registered(user[c].fut))
    /\ UNCHANGED <<req, uncached, bad>> /\ UserRest

\* The turn of a message whose request has ended: it goes out, or raises because the connection is closed.
LateSend(c) ==
    /\ user[c].st = "send" /\ user[c].fut = "held"
    /\ SetUser(c, "wait", "ok")
    /\ bad' = bad \cup {"send of a request that has ended"}
    /\ UNCHANGED <<req, uncached>> /\ UserRest

\* The send raises, or (from outside) the caller is cancelled or its own timeout fires.
UserStops(c) ==
    /\ user[c].st \in {"send", "wait"}
    /\ req' = IF c \in Queriers THEN QueryLeaves(c)
              ELSE IF user[c].st = "send" THEN Drop(req, Abandon(user[c].g, user[c].fut)) ELSE req
    /\ UserOver(c)
    /\ UNCHANGED <<uncached, bad>> /\ UserRest
UserSendRaises(c) == user[c].st = "send" /\ user[c].fut # "held" /\ SendRaises(Key(c)) /\ UserStops(c)

\* The future resolved. query_members also gives up after 30 seconds.
UserFinishes(c) ==
    /\ user[c].st = "wait" /\ (user[c].fut \in {"ok", "err"} \/ c \in Queriers)
    /\ req' = IF c \in Queriers THEN QueryLeaves(c) ELSE req
    /\ UserOver(c)
    /\ UNCHANGED <<uncached, bad>> /\ UserRest

-----------------------------------------------------------------------------
(* _chunk_and_dispatch *)

EvRest == UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, user, ready, closing, closed,
                      reopened, changes, conn, faults, shown, ending, over>>
EvOver(i) == ev' = [ev EXCEPT ![i] = [st |-> "done", e |-> NoEntry]]
\* chunk_guild raised something other than TimeoutError. As written the task dies.
EvRaised(i) == IF Is("SendKillsEvent") THEN Dispatch(ev[i].e, "event") ELSE UNCHANGED <<owed, bad>>

EvStart(i) ==
    LET g == ev[i].e.g IN
    /\ ev[i].st = "new"
    /\ StartReq(g, FALSE, "event")
    /\ ev' = [ev EXCEPT ![i].st = IF Starts(g) THEN "send" ELSE "wait", ![i].e.fut = FirstFut(g)]
    /\ UNCHANGED <<owed, bad>> /\ EvRest

EvSendReturns(i) ==
    /\ ev[i].st = "send" /\ SendReturned(ev[i].e.g, ev[i].e.fut)
    /\ ev' = [ev EXCEPT ![i].st = "wait", ![i].e.fut = Registered(@)]
    /\ UNCHANGED <<req, uncached, owed, bad>> /\ UNCHANGED lacks /\ EvRest

EvSendRaises(i) ==
    /\ ev[i].st = "send" /\ SendRaises(ev[i].e.g)
    /\ req' = Drop(req, Abandon(ev[i].e.g, ev[i].e.fut))
    /\ EvRaised(i) /\ EvOver(i) /\ UNCHANGED uncached /\ UNCHANGED lacks /\ EvRest

\* The future resolved.
EvFinishes(i) ==
    /\ ev[i].st = "wait" /\ ev[i].e.fut \in {"ok", "err"}
    /\ IF ev[i].e.fut = "ok" THEN Dispatch(ev[i].e, "event") ELSE EvRaised(i)
    /\ EvOver(i) /\ UNCHANGED <<req, uncached>> /\ UNCHANGED lacks /\ EvRest

\* asyncio.wait_for(self.chunk_guild(guild), timeout) cancels chunk_guild wherever it is.
EvTimeout(i) ==
    /\ ev[i].st \in {"send", "wait"} /\ ev[i].e.fut \notin {"ok", "err"}
    /\ req' = IF ev[i].st = "send" THEN Drop(req, Abandon(ev[i].e.g, ev[i].e.fut)) ELSE req
    /\ Dispatch(ev[i].e, "event") /\ EvOver(i) /\ UNCHANGED uncached /\ UNCHANGED lacks /\ EvRest

-----------------------------------------------------------------------------
(* _delay_ready (unsharded) and _delay_shard_ready (sharded): ready task n *)

RtRest == UNCHANGED <<srv, cache, nready, latest, rtasks, agg, ev, user, closing, closed, reopened, changes, conn, faults, ending, over>>
Running(n, st) == rt[n].st = st /\ ~rt[n].cancel
\* The task ends. Unsharded, `finally: self._ready_task = None` runs, whichever task that field holds by now.
RtOver(n, st) == rt' = [rt EXCEPT ![n] = [NoTask EXCEPT !.st = st, !.shard = rt[n].shard]]
ForgetTask(n) == rtask' = IF Sharded \/ (Is("TaskRef") /\ rtask # n) THEN rtask ELSE 0
\* Back to the top of `while True`: self._ready_state is looked up again. If it's gone, that raises.
\* `states` is what the task holds from here on.
Loop(n, states) ==
    LET q == curq[rt[n].shard] IN
    IF q = 0 THEN RtOver(n, "failed") /\ ForgetTask(n)
    ELSE rt' = [rt EXCEPT ![n].st = "get", ![n].q = q, ![n].item = NoEntry, ![n].states = states] /\ UNCHANGED rtask

RtStart(n) ==
    /\ Running(n, "new") /\ Loop(n, <<>>)
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* `await wait_for(self._ready_state.get(), ...)` returned a guild.
RtGet(n, needs) ==
    LET q == rt[n].q
        e == Head(queue[q])
        g == e.g
    IN
    /\ Running(n, "get") /\ queue[q] # <<>>
    /\ queue' = [queue EXCEPT ![q] = Tail(@)]
    /\ IF needs
       THEN /\ StartReq(g, FALSE, "ready")
            /\ LET f == [e EXCEPT !.fut = FirstFut(g)] IN
               IF Starts(g) THEN rt' = [rt EXCEPT ![n].st = "send", ![n].item = f] /\ UNCHANGED rtask
               ELSE Loop(n, Append(rt[n].states, f))
            /\ UNCHANGED <<owed, bad>>
       ELSE Dispatch(e, "ready") /\ Loop(n, rt[n].states) /\ UNCHANGED <<req, uncached, lacks>>
    /\ UNCHANGED <<curq, shown, ready>> /\ RtRest

RtSendReturns(n) ==
    /\ Running(n, "send") /\ SendReturned(rt[n].item.g, rt[n].item.fut)
    /\ Loop(n, Append(rt[n].states, [rt[n].item EXCEPT !.fut = Registered(@)]))
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* chunk_guild raised. As written the task dies: no on_ready, and the queue stays with nobody reading it.
RtSendRaises(n) ==
    /\ Running(n, "send") /\ SendRaises(rt[n].item.g)
    /\ req' = Drop(req, Abandon(rt[n].item.g, rt[n].item.fut))
    /\ IF Is("SendKillsReady") THEN Loop(n, Append(rt[n].states, [rt[n].item EXCEPT !.fut = "err"]))
       ELSE RtOver(n, "failed") /\ ForgetTask(n)
    /\ UNCHANGED <<queue, curq, owed, shown, bad, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* No guild for guild_ready_timeout seconds. The timer can win against a guild that arrived in the same loop iteration.
\* Fix "LateGuild": take such a guild anyway, and delete the queue here, so that later guilds are handled as usual.
RtGetTimeout(n) ==
    /\ Running(n, "get")
    /\ Is("LateGuild") => queue[rt[n].q] = <<>>
    /\ rt' = [rt EXCEPT ![n].st = "wait"]
    /\ curq' = IF Is("LateGuild") THEN [curq EXCEPT ![rt[n].shard] = 0] ELSE curq
    /\ UNCHANGED <<rtask, req, queue, owed, shown, bad, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* `for guild, future in states`: the future resolved, or its timeout fired.
RtNext(n) ==
    LET e == Head(rt[n].states) IN
    /\ Running(n, "wait") /\ rt[n].states # <<>>
    /\ IF e.fut = "err" /\ ~Is("SendKillsReady")
       THEN RtOver(n, "failed") /\ ForgetTask(n) /\ UNCHANGED <<owed, bad>>
       ELSE Dispatch(e, "ready") /\ rt' = [rt EXCEPT ![n].states = Tail(@)] /\ UNCHANGED rtask
    /\ UNCHANGED <<req, queue, curq, shown, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* Fix "Closing": on_ready and on_shard_ready aren't dispatched once close() was called.
Silent == closing /\ Is("Closing")
\* Sets Client._ready and dispatches on_ready.
BecomeReady(early) ==
    IF Silent THEN UNCHANGED <<ready, bad>>
    ELSE /\ ready' = TRUE
         /\ bad' = bad \cup (IF early THEN {"ready too early"} ELSE {}) \cup (IF closing THEN {"ready after close"} ELSE {})

RtFinish(n) ==
    LET s == rt[n].shard IN
    /\ Running(n, "wait") /\ rt[n].states = <<>>
    /\ RtOver(n, "done") /\ ForgetTask(n)
    /\ curq' = IF Is("LateGuild") THEN curq ELSE [curq EXCEPT ![s] = 0]
    /\ queue' = IF Is("LateGuild") \/ curq[s] = 0 THEN queue ELSE [queue EXCEPT ![curq[s]] = <<>>]
    /\ shown' = IF latest[s] = n /\ ~Silent THEN [shown EXCEPT ![s] = TRUE] ELSE shown
    /\ IF ~Sharded THEN BecomeReady(latest[s] # n)
       ELSE UNCHANGED ready /\ bad' = IF closing /\ ~Silent THEN bad \cup {"ready after close"} ELSE bad
    /\ UNCHANGED <<req, owed>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

\* CancelledError arrives and is swallowed.
RtCancelled(n) ==
    /\ rt[n].cancel /\ Unfinished(n)
    /\ RtOver(n, "done") /\ ForgetTask(n)
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ UNCHANGED <<uncached, lacks>> /\ RtRest

-----------------------------------------------------------------------------
(* AutoShardedConnectionState._delay_ready. Fix "GatherCancel": asyncio.wait instead of asyncio.gather. *)

AggRest == UNCHANGED <<srv, cache, req, nready, latest, queue, curq, rt, ev, user, closing, closed, changes, conn,
                       faults, reopened, uncached, lacks, owed, shown, ending, over>>
KidsOver(n) == \A k \in agg[n].kids : Over(rt[k].st)

AggStart(n) ==
    /\ agg[n].st = "new"
    /\ agg' = [agg EXCEPT ![n].st = "gather", ![n].kids = {rtasks[s] : s \in Shards}]
    /\ UNCHANGED <<rtasks, rtask, ready, bad>> /\ AggRest

AggFinish(n) ==
    /\ agg[n].st = "gather" /\ ~agg[n].cancel /\ KidsOver(n)
    /\ Is("GatherCancel") \/ \A k \in agg[n].kids : rt[k].st = "done"
    /\ agg' = [agg EXCEPT ![n] = [NoAgg EXCEPT !.st = "done"]]
    /\ rtask' = 0 /\ rtasks' = [s \in Shards |-> 0]
    /\ BecomeReady(\E s \in Shards : ~Over(rt[latest[s]].st))
    /\ AggRest

\* gather raises as soon as one shard's task did. `_ready_task` and `_ready_tasks` stay as they are.
AggFails(n) ==
    /\ agg[n].st = "gather" /\ ~agg[n].cancel /\ ~Is("GatherCancel")
    /\ \E k \in agg[n].kids : rt[k].st = "failed"
    /\ agg' = [agg EXCEPT ![n] = [NoAgg EXCEPT !.st = "failed"]]
    /\ UNCHANGED <<rtasks, rtask, ready, bad>> /\ AggRest

\* A cancelled gather ends when all its children have.
AggCancelled(n) ==
    /\ agg[n].st = "gather" /\ agg[n].cancel /\ (Is("GatherCancel") \/ KidsOver(n))
    /\ agg' = [agg EXCEPT ![n] = [NoAgg EXCEPT !.st = "done"]]
    /\ UNCHANGED <<rtasks, rtask, ready, bad>> /\ AggRest

-----------------------------------------------------------------------------
\* A cleanup waits for a call of Guild.chunk().
HookWaits == \E c \in Hooks : user[c].st \in {"send", "wait"}

\* Somebody calls Bot.close().
BotCloseStarts ==
    /\ CanClose /\ Hooks # {} /\ ~ending /\ ~closing /\ ~reopened
    /\ ending' = TRUE
    /\ UNCHANGED <<srv, cache, req, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closing, closed,
                   reopened, changes, conn, faults, uncached, lacks, owed, shown, bad, over>>

\* Client.close() / AutoShardedClient.close(). It waits for the sockets, and until then everything goes on.
\* Fix "CloseWaits": it ends all requests first.
ClosingBegins ==
    LET K == IF Is("CloseWaits") THEN Keys ELSE {} IN
    /\ ~closing /\ ~reopened
    /\ closing' = TRUE /\ ending' = FALSE
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ rt' = EndRt(rt, K, "ok") /\ ev' = EndEv(ev, K, "ok") /\ user' = EndUser(user, K, "ok")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closed, reopened,
                   changes, conn, faults, uncached, lacks, owed, shown, bad, over>>
\* Called by the bot, or by Bot.close() after the cleanups of cogs.
CloseStarts == CanClose /\ ClosingBegins
CogsUnloaded == ending /\ ~HookWaits /\ ClosingBegins

\* Its end: the sockets are closed. Only Client clears `_ready`.
\* Fix "Closing": both clear it, forget and cancel the ready tasks and end all requests, in one step after the sockets are
\* closed. That leaves the queues, with the guilds that no task has taken yet. Fix "QueuesKept": forget those, too.
\* Before that it waits for the cleanups.
CloseEnds ==
    /\ closing /\ ~closed /\ ~HookWaits
    /\ closed' = TRUE
    /\ lacks' = Without(Guilds)
    /\ IF Is("Closing")
       THEN LET C == {n \in Idx : Unfinished(n) /\ ~Swallows(n, Keys)} IN
            /\ ready' = FALSE
            /\ rt' = EndRt(CancelRt(rt, C), Keys, "ok")
            /\ agg' = CancelAgg(agg, Idx)
            /\ ev' = EndEv(ev, Keys, "ok") /\ user' = EndUser(user, Keys, "ok")
            /\ req' = [k \in Keys |-> "none"]
            /\ IF Is("QueuesKept") THEN queue' = [n \in Idx |-> <<>>] /\ curq' = [s \in Shards |-> 0]
               ELSE UNCHANGED <<queue, curq>>
            /\ rtasks' = [s \in Shards |-> 0] /\ rtask' = 0
       ELSE /\ ready' = (ready /\ Sharded)
            /\ UNCHANGED <<rt, agg, ev, user, req, queue, curq, rtasks, rtask>>
    /\ UNCHANGED <<srv, cache, nready, latest, closing, changes, conn, faults, reopened, uncached, owed, shown, bad, ending, over>>

\* Client.clear() after close(). It empties the cache, but doesn't touch the ready tasks. Then the client logs in anew.
\* Fix "Closing": it also ends the requests that were started since close().
Reopen ==
    /\ CanReopen /\ closed /\ ~reopened
    /\ closing' = FALSE /\ closed' = FALSE /\ reopened' = TRUE /\ ready' = FALSE
    /\ srv' = [g \in Guilds |-> "absent"] /\ cache' = [g \in Guilds |-> "absent"]
    /\ latest' = [s \in Shards |-> 0] /\ shown' = [s \in Shards |-> FALSE]
    /\ conn' = [s \in Shards |-> "up"] /\ over' = FALSE
    /\ owed' = [g \in Guilds |-> {}] /\ lacks' = Without(Guilds)
    /\ queue' = FreezeQueue(queue, Guilds)
    /\ LET K == IF Is("Closing") THEN Keys ELSE {} IN
       /\ rt' = EndRt(FreezeRt(rt, Guilds), K, "ok") /\ ev' = EndEv(FreezeEv(ev, Guilds), K, "ok")
       /\ user' = EndUser(user, K, "ok")
       /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ UNCHANGED <<nready, curq, rtasks, agg, rtask, changes, faults, uncached, bad, ending>>

Discord ==
    \/ \E s \in Shards, L \in SUBSET Guilds : ReadyEvent(s, L)
    \/ \E g \in Guilds, needs \in BOOLEAN : GuildCreate(g, needs)
    \/ \E g \in Guilds, X \in SUBSET Keys : GuildDown(g, X)
    \/ \E g \in Guilds : GuildGone(g) \/ Refuse(g)
    \/ \E k \in Keys : LastChunk(k)
    \/ \E s \in Shards, X \in SUBSET Keys : ConnectionDies(s, X)
    \/ \E s \in Shards : Resumed(s)

UserCode ==
    \/ \E c \in Users, g \in Guilds : UserCall(c, g)
    \/ \E c \in Users : UserStops(c)
    \/ BotCloseStarts \/ CloseStarts \/ Reopen
    \/ \E F \in SUBSET Shards : GatewayEnds(F)
    \/ \E s \in Shards : ShardStops(s)

\* What happens by itself: the library's own tasks and timers, and sends, which succeed or raise.
Library ==
    \/ \E k \in Keys : SendWritten(k)
    \/ \E g \in Guilds : OwnedSendFails(g) \/ SendAgainNow(g)
    \/ \E c \in Users : UserSendReturns(c) \/ UserSendRaises(c) \/ UserFinishes(c) \/ LateSend(c)
    \/ \E i \in Evs : EvStart(i) \/ EvSendReturns(i) \/ EvSendRaises(i) \/ EvFinishes(i) \/ EvTimeout(i)
    \/ \E n \in Idx : \/ RtStart(n) \/ RtSendReturns(n) \/ RtSendRaises(n) \/ RtGetTimeout(n)
                      \/ RtNext(n) \/ RtFinish(n) \/ RtCancelled(n)
                      \/ AggStart(n) \/ AggFinish(n) \/ AggFails(n) \/ AggCancelled(n)
    \/ \E n \in Idx, needs \in BOOLEAN : RtGet(n, needs)
    \/ \E s \in Shards : LossNoticed(s)
    \/ CogsUnloaded \/ CloseEnds

Next == Discord \/ UserCode \/ Library

\* What Discord is assumed to do. It answers a request that it has, if the connection and the guild are up.
\* A dead connection is noticed, and the session is then resumed (or replaced by a READY). Once close() was called, that only
\* happens if the new connection was already on its way.
DiscordOwes ==
    \/ \E k \in Keys : req[k] = "sent" /\ srv[GuildOf(k)] = "up" /\ LastChunk(k)
    \/ \E s \in Shards : ~closing /\ Resumed(s)

\* Every behavior is finite, because READYs, changes, faults and callers are. So this one condition means: nothing that
\* the library or Discord owes stays possible forever without happening. User code owes nothing.
Spec == Init /\ [][Next]_vars /\ WF_vars(Library \/ DiscordOwes)

-----------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ srv \in [Guilds -> {"absent", "pending", "up", "down"}]
    /\ cache \in [Guilds -> {"absent", "unavail", "avail"}]
    /\ req \in [Keys -> {"none", "unsent", "dropped", "sent", "lost", "again", "resend", "failed"}]
    /\ owed \in [Guilds -> SUBSET {"event", "join"}]
    /\ lacks \in [Guilds -> SUBSET {"ready", "event"}] /\ (closed => closing)
    /\ conn \in [Shards -> {"up", "dead", "shut", "unread"}] /\ ending \in BOOLEAN /\ over \in BOOLEAN
    /\ curq \in [Shards -> 0..MaxReady] /\ rtasks \in [Shards -> 0..MaxReady] /\ rtask \in 0..MaxReady
    /\ \A n \in Idx : rt[n].st \in {"none", "new", "get", "send", "wait", "done", "failed"}
    /\ \A n \in Idx : agg[n].st \in {"none", "new", "gather", "done", "failed"}
    /\ \A i \in Evs : ev[i].st \in {"none", "new", "send", "wait", "done"}
    /\ \A c \in Users : user[c].st \in {"idle", "send", "wait", "done"}

GuildEventsAreTrue == bad \cap {"wrong kind of guild event", "event for a removed guild",
                                "unavailable guild called available", "event with an old Guild object"} = {}
ReadyIsNotEarly == "ready too early" \notin bad
OneReadyTask == \A s \in Shards : Cardinality({n \in Idx : rt[n].shard = s /\ Unfinished(n) /\ ~rt[n].cancel}) <= 1
NotReadyWhenClosed == (closed => ~ready) /\ "ready after close" \notin bad
\* Nothing keeps the guilds of a client that was closed: a queue belongs to a READY of this opening.
NoOldQueue == \A s \in Shards : curq[s] # 0 => ~closed /\ latest[s] # 0
NoEventAfterClose == "event after close" \notin bad
\* Nobody who passed cache=True waits for a request that doesn't cache its members.
CacheIsHonored == \A c \in CacheCallers : Live(user[c].fut) => user[c].g \notin uncached
CacheMatchesDiscord == \A g \in Guilds : ~closed => (cache[g] = "absent" <=> srv[g] = "absent")
NoRequestFromOldSession == "request outlives its session" \notin bad
NoRequestForRemovedGuild == \A k \in Keys : req[k] # "none" => cache[GuildOf(k)] # "absent"
NoRequestWithoutSend == \A g \in Guilds : req[g] # "dropped"
\* Nothing is sent for a guild that the bot has left, or after the end of the client.
NoLateSend == "send of a request that has ended" \notin bad
NoQueryLeft == \A c \in Queriers : user[c].st = "done" => req[c] = "none"
\* Nobody waits for a future that nothing will ever resolve.
NoOrphan == /\ \A c \in Users : ~(user[c].st = "wait" /\ user[c].fut = "orphan")
            /\ \A i \in Evs : ~(ev[i].st = "wait" /\ ev[i].e.fut = "orphan")
            /\ \A n \in Idx : \A i \in DOMAIN rt[n].states : rt[n].states[i].fut # "orphan"

-----------------------------------------------------------------------------
(* Liveness *)

\* wait_until_ready() ends once every shard has had a READY.
ClientBecomesReady == (\A s \in Shards : latest[s] # 0) ~> (ready \/ closing)
\* Every READY leads to on_ready (sharded: on_shard_ready), or to a newer READY that does.
SessionBecomesReady == \A s \in Shards : (latest[s] # 0 /\ ~shown[s]) ~> (shown[s] \/ closing)
\* Every GUILD_CREATE leads to a guild event, unless the guild goes away again or a new session starts.
Owed(g) == "event" \in owed[g]
GuildsAreAnnounced == \A g \in Guilds : Owed(g) ~> (~Owed(g) \/ closing)
\* Guild.chunk() and query_members() end, unless the guild is unavailable from some moment on. Once the client closes or
\* nobody reads the connection, they end even then.
Hopeless(g) == closed \/ closing \/ conn[ShardOf[g]] \in {"shut", "unread"}
Waiting(c) == user[c].st \in {"send", "wait"} /\ (Hopeless(user[c].g) \/ srv[user[c].g] \notin {"pending", "down"})
CallsEnd == \A c \in Users : Waiting(c) ~> ~Waiting(c)

\* If the library asked for the members of a guild, they arrive, unless the guild goes away. The guild may have been
\* announced before that, because the library waits only for some time.
Lacks(g) == lacks[g] # {} /\ srv[g] = "up" /\ ~closing /\ ~over /\ conn[ShardOf[g]] # "shut"
MembersArrive == \A g \in Guilds : Lacks(g) ~> ~Lacks(g)

\* close() ends, although it waits for cleanups that wait for members. One in cog_unload may still wait as long as the guild is
\* unavailable, if the client is connected.
HookMayWait == ending /\ \E c \in Hooks : user[c].st \in {"send", "wait"} /\ ~Waiting(c)
MustClose == (ending \/ closing) /\ ~closed /\ ~HookMayWait
CloseReturns == MustClose ~> ~MustClose

\* The same six as invariants, which TLC checks much faster. Behaviors are finite, so one may end exactly where
\* neither the library nor Discord owes anything. Whatever is still open there stays
\* open forever. Liveness.cfg checks the real temporal formulas on a smaller instance.
AtRest == ~ENABLED (Library \/ DiscordOwes)
RestClientReady  == ((\A s \in Shards : latest[s] # 0) /\ ~ready /\ ~closing) => ~AtRest
RestSessionReady == ((\E s \in Shards : latest[s] # 0 /\ ~shown[s]) /\ ~closing) => ~AtRest
RestAnnounced    == ((\E g \in Guilds : Owed(g)) /\ ~closing) => ~AtRest
RestCallsEnd     == (\E c \in Users : Waiting(c)) => ~AtRest
RestCloses       == MustClose => ~AtRest
RestMembers      == (\E g \in Guilds : Lacks(g)) => ~AtRest
=============================================================================
