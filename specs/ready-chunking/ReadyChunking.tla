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
    CanClose,       \* Whether Client.close() may be called.
    Fixed

\* Values for ShardOf.
OneShard  == [g \in Guilds |-> CHOOSE s \in Shards : TRUE]
TwoShards == [g \in Guilds |-> IF g = "g1" THEN "s1" ELSE "s2"]

Interchangeable == Permutations(Callers)

AllBugs == {"TaskRef", "GatherCancel", "LateGuild", "SendKillsReady", "SendKillsEvent", "WrongEvent", "Phantom",
            "ShardClear", "OwnedSend", "LostWakeup", "NoAnswer", "Evicted", "QueryLeak", "Closing"}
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
              \*   "sent"    Discord may answer, or never answer, or send only some of the chunks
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
    closed,   \* Client.close() has finished
    changes,  \* counts up to MaxChanges
    \* Only for the properties:
    owed,     \* [Guilds -> BOOLEAN] a GUILD_CREATE arrived and no event about it was dispatched yet
    shown,    \* [Shards -> BOOLEAN] on_ready (on_shard_ready) was dispatched for the shard's last READY
    bad       \* names of wrong things that happened

vars == <<srv, cache, req, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closed, changes, owed,
          shown, bad>>

(***************************************************************************)
(* An entry is a Guild object that a task holds, with its request future.  *)
(*   kind  what the GUILD_CREATE meant: "available" or "join"              *)
(*   old   "no" while this object is the cached one. Otherwise it was      *)
(*         replaced or removed, and this is its final `unavailable`.       *)
(*   fut   "idle"    chunk_guild not called yet                            *)
(*         "unreg"   its own send is in progress, no future registered yet *)
(*         "pend"    a future in the live request's `waiters`              *)
(*         "ok", "err"   that future's result                              *)
(*         "orphan"  the request ended before the future was registered,   *)
(*                   so nobody will ever resolve it                        *)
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
    /\ closed = FALSE
    /\ changes = 0
    /\ owed = [g \in Guilds |-> FALSE]
    /\ shown = [s \in Shards |-> FALSE]
    /\ bad = {}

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
    [c \in Users |-> IF (IF c \in Queriers THEN c ELSE u[c].g) \in K THEN [u[c] EXCEPT !.fut = EndFut(@, res)] ELSE u[c]]

\* The cached objects of the guilds G are replaced or removed.
FreezeE(e, G) == IF e.g \in G /\ e.old = "no" THEN [e EXCEPT !.old = cache[e.g]] ELSE e
FreezeSeq(q, G) == [i \in DOMAIN q |-> FreezeE(q[i], G)]
FreezeRt(r, G) == [n \in Idx |-> [r[n] EXCEPT !.item = FreezeE(@, G), !.states = FreezeSeq(@, G)]]
FreezeEv(v, G) == [i \in Evs |-> [v[i] EXCEPT !.e = FreezeE(@, G)]]
FreezeQueue(q, G) == [n \in Idx |-> FreezeSeq(q[n], G)]

\* What is dispatched for an entry: "available", "join" or "nothing".
\* As written, the ready task derives it from `guild.unavailable` at that moment, `_chunk_and_dispatch` from the payload.
\* Fixed, both use the payload's kind and check that it still holds.
Announce(e, by) ==
    IF Is("WrongEvent")
    THEN CASE e.kind = "available" -> IF e.old = "no" /\ cache[e.g] = "avail" THEN "available" ELSE "nothing"
           [] e.kind = "join"      -> IF cache[e.g] # "absent" THEN "join" ELSE "nothing"
    ELSE IF by = "event" THEN e.kind
         ELSE IF (IF e.old = "no" THEN cache[e.g] ELSE e.old) = "avail" THEN "available" ELSE "join"

\* on_guild_available / on_guild_join for an entry, and what is wrong with it.
Dispatch(e, by) ==
    LET a == Announce(e, by) IN
    /\ owed' = IF a # "nothing" /\ e.old = "no" THEN [owed EXCEPT ![e.g] = FALSE] ELSE owed
    /\ bad' = bad \cup (IF a \notin {"nothing", e.kind} THEN {"wrong kind of guild event"} ELSE {})
                  \cup (IF a # "nothing" /\ cache[e.g] = "absent" THEN {"event for a removed guild"} ELSE {})
                  \cup (IF a = "available" /\ cache[e.g] = "unavail" THEN {"unavailable guild called available"} ELSE {})

\* The first part of chunk_guild, up to its first suspension: join the registered request or start one.
\* fut is the caller's future afterwards; the caller is sending if `Starts`.
Starts(g) == req[g] = "none" /\ ~(Is("Evicted") /\ cache[g] = "absent")
FirstFut(g) ==
    IF Is("Evicted") /\ cache[g] = "absent" THEN "ok"
    ELSE IF req[g] # "none" \/ Is("LostWakeup") THEN "pend" ELSE "unreg"
StartReq(g) == req' = IF Starts(g) THEN [req EXCEPT ![g] = "unsent"] ELSE req

\* The task that is running the send stops doing so. As written that kills the send.
Abandon(k, fut) == IF ~Is("OwnedSend") /\ Live(fut) /\ req[k] = "unsent" THEN {k} ELSE {}
Drop(r, K) == [k \in Keys |-> IF k \in K THEN "dropped" ELSE r[k]]

\* What task.cancel() does to the ready tasks C. One that hasn't started never runs at all. A cancelled task won't use
\* what it holds any more, so that is forgotten here, which saves states.
CancelRt(r, C) == [n \in Idx |-> IF n \notin C THEN r[n]
                                 ELSE IF r[n].st = "new" THEN [r[n] EXCEPT !.st = "done"]
                                 ELSE [NoTask EXCEPT !.st = "get", !.shard = r[n].shard, !.cancel = TRUE]]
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
        C     == viaGather \cup (IF own # 0 /\ Unfinished(own) THEN {own} ELSE {})
        clears == ~Sharded \/ own # 0 \/ Is("ShardClear")
        K     == IF clears THEN KeysOf(mine) ELSE {}
        tasks == [rtasks EXCEPT ![s] = n]
        newq  == ~Sharded \/ curq[s] = 0            \* The sharded state reuses a queue that is still there.
        full  == Sharded /\ \A t \in Shards : tasks[t] # 0
    IN
    /\ ~closed /\ nready < MaxReady /\ L \subseteq mine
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
    /\ owed' = [g \in Guilds |-> owed[g] /\ g \notin mine]
    /\ shown' = [shown EXCEPT ![s] = FALSE]
    /\ bad' = bad \cup (IF \E k \in KeysOf(mine) \ K : req[k] # "none" THEN {"request outlives its session"} ELSE {})
    /\ UNCHANGED <<ready, closed, changes>>

\* parse_guild_create. `needs` is `_guild_needs_chunking`: any value, as it depends on the guild's size and options.
GuildCreate(g, needs) ==
    LET s    == ShardOf[g]
        kind == IF srv[g] = "absent" THEN "join" ELSE "available"
        e    == Entry(g, kind)
        \* A join makes a new Guild object. It replaces one only if a removed guild was still cached.
        G    == IF kind = "join" /\ cache[g] # "absent" THEN {g} ELSE {}
    IN
    /\ ~closed /\ latest[s] # 0 /\ srv[g] \in {"pending", "down", "absent"}
    /\ kind = "join" => changes < MaxChanges
    /\ changes' = IF kind = "join" THEN changes + 1 ELSE changes
    /\ srv' = [srv EXCEPT ![g] = "up"]
    /\ cache' = [cache EXCEPT ![g] = "avail"]
    /\ rt' = FreezeRt(rt, G)
    /\ \/ \* _add_ready_state
          /\ curq[s] # 0 /\ ~needs
          /\ queue' = [FreezeQueue(queue, G) EXCEPT ![curq[s]] = Append(@, e)]
          /\ ev' = FreezeEv(ev, G)
          /\ owed' = [owed EXCEPT ![g] = TRUE]
       \/ /\ curq[s] = 0 /\ needs
          /\ queue' = FreezeQueue(queue, G)
          /\ owed' = [owed EXCEPT ![g] = TRUE]
          /\ \E i \in Evs : /\ ev[i].st = "none" /\ \A j \in 1..(i - 1) : ev[j].st # "none"
                            /\ ev' = [FreezeEv(ev, G) EXCEPT ![i] = [st |-> "new", e |-> e]]
       \/ \* Dispatched at once.
          /\ curq[s] = 0 /\ ~needs
          /\ queue' = FreezeQueue(queue, G)
          /\ ev' = FreezeEv(ev, G)
          /\ owed' = [owed EXCEPT ![g] = FALSE]
    /\ UNCHANGED <<req, nready, latest, curq, rtasks, agg, rtask, user, ready, closed, shown, bad>>

\* parse_guild_delete with unavailable = True.
GuildDown(g) ==
    /\ ~closed /\ srv[g] = "up" /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ srv' = [srv EXCEPT ![g] = "down"]
    /\ cache' = [cache EXCEPT ![g] = "unavail"]
    /\ owed' = [owed EXCEPT ![g] = FALSE]
    /\ UNCHANGED <<req, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closed, shown, bad>>

\* parse_guild_delete, the bot was removed.
GuildGone(g) ==
    LET K == IF Is("Evicted") THEN KeysOf({g}) ELSE {} IN
    /\ ~closed /\ srv[g] # "absent" /\ changes < MaxChanges
    /\ changes' = changes + 1
    /\ srv' = [srv EXCEPT ![g] = "absent"]
    /\ cache' = [cache EXCEPT ![g] = "absent"]
    /\ owed' = [owed EXCEPT ![g] = FALSE]
    /\ queue' = FreezeQueue(queue, {g})
    /\ rt' = EndRt(FreezeRt(rt, {g}), K, "ok")
    /\ ev' = EndEv(FreezeEv(ev, {g}), K, "ok")
    /\ user' = EndUser(user, K, "ok")
    /\ req' = [k \in Keys |-> IF k \in K THEN "none" ELSE req[k]]
    /\ UNCHANGED <<nready, latest, curq, rtasks, agg, rtask, ready, closed, shown, bad>>

\* parse_guild_members_chunk with the last chunk. Chunks for a guild that isn't cached are ignored.
\* Earlier chunks only fill the request's buffer, which changes nothing here. No fairness condition mentions this action,
\* so the answer may also stay away or stop halfway: the request went into a dying connection, Discord refused it
\* (RATE_LIMITED), or the guild is unavailable.
LastChunk(k) ==
    /\ ~closed /\ req[k] = "sent" /\ cache[GuildOf(k)] # "absent"
    /\ req' = [req EXCEPT ![k] = "none"]
    /\ rt' = EndRt(rt, {k}, "ok") /\ ev' = EndEv(ev, {k}, "ok") /\ user' = EndUser(user, {k}, "ok")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closed, changes, owed, shown, bad>>

-----------------------------------------------------------------------------
(* The send in ConnectionState.chunker / query_members *)

\* request_chunks wrote the message. The `await` may still not have returned.
SendWritten(k) ==
    /\ ~closed /\ req[k] = "unsent"
    /\ req' = [req EXCEPT ![k] = "sent"]
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, user, ready, closed, changes, owed,
                   shown, bad>>

\* Fix "OwnedSend": the send runs in a task of the request. If it raises, the request ends for everybody.
OwnedSendFails(g) ==
    /\ Is("OwnedSend") /\ req[g] = "unsent"
    /\ req' = [req EXCEPT ![g] = "none"]
    /\ rt' = EndRt(rt, {g}, "err") /\ ev' = EndEv(ev, {g}, "err") /\ user' = EndUser(user, {g}, "err")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closed, changes, owed, shown, bad>>

\* Fix "NoAnswer": a sent request ends with TimeoutError if no chunk arrives for a while.
RequestTimeout(g) ==
    /\ Is("NoAnswer") /\ req[g] = "sent"
    /\ req' = [req EXCEPT ![g] = "none"]
    /\ rt' = EndRt(rt, {g}, "err") /\ ev' = EndEv(ev, {g}, "err") /\ user' = EndUser(user, {g}, "err")
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, agg, rtask, ready, closed, changes, owed, shown, bad>>

\* The awaited send returned, so the task goes on to `request.wait()` or `request.get_future()`.
SendReturned(k, fut) == ~Live(fut) \/ req[k] # "unsent"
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
UserRest == UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, ev, ready, closed, changes, owed,
                        shown, bad>>
\* query_members leaves. As written its request stays registered unless the answer removed it.
QueryLeaves(c) == [req EXCEPT ![c] = IF Is("QueryLeak") THEN "none" ELSE IF @ = "unsent" THEN "dropped" ELSE @]

UserCall(c, g) ==
    /\ user[c].st = "idle" /\ cache[g] # "absent"
    /\ IF c \in Queriers
       THEN /\ req' = [req EXCEPT ![c] = "unsent"]
            /\ user' = [user EXCEPT ![c] = [st |-> "send", g |-> g, fut |-> IF Is("LostWakeup") THEN "pend" ELSE "unreg"]]
       ELSE /\ StartReq(g)
            /\ user' = [user EXCEPT ![c] = [st |-> IF Starts(g) THEN "send" ELSE "wait", g |-> g, fut |-> FirstFut(g)]]
    /\ UserRest

UserSendReturns(c) ==
    /\ user[c].st = "send" /\ SendReturned(Key(c), user[c].fut)
    /\ SetUser(c, "wait", Registered(user[c].fut))
    /\ UNCHANGED req /\ UserRest

\* The send raises, or (from outside) the caller is cancelled or its own timeout fires.
UserStops(c) ==
    /\ user[c].st \in {"send", "wait"}
    /\ req' = IF c \in Queriers THEN QueryLeaves(c)
              ELSE IF user[c].st = "send" THEN Drop(req, Abandon(user[c].g, user[c].fut)) ELSE req
    /\ UserOver(c)
    /\ UserRest
UserSendRaises(c) == user[c].st = "send" /\ SendRaises(Key(c)) /\ UserStops(c)

\* The future resolved. query_members also gives up after 30 seconds.
UserFinishes(c) ==
    /\ user[c].st = "wait" /\ (user[c].fut \in {"ok", "err"} \/ c \in Queriers)
    /\ req' = IF c \in Queriers THEN QueryLeaves(c) ELSE req
    /\ UserOver(c)
    /\ UserRest

-----------------------------------------------------------------------------
(* _chunk_and_dispatch *)

EvRest == UNCHANGED <<srv, cache, nready, latest, queue, curq, rt, rtasks, agg, rtask, user, ready, closed, changes, shown>>
EvOver(i) == ev' = [ev EXCEPT ![i] = [st |-> "done", e |-> NoEntry]]
\* chunk_guild raised something other than TimeoutError. As written the task dies.
EvRaised(i) == IF Is("SendKillsEvent") THEN Dispatch(ev[i].e, "event") ELSE UNCHANGED <<owed, bad>>

EvStart(i) ==
    LET g == ev[i].e.g IN
    /\ ev[i].st = "new"
    /\ StartReq(g)
    /\ ev' = [ev EXCEPT ![i].st = IF Starts(g) THEN "send" ELSE "wait", ![i].e.fut = FirstFut(g)]
    /\ UNCHANGED <<owed, bad>> /\ EvRest

EvSendReturns(i) ==
    /\ ev[i].st = "send" /\ SendReturned(ev[i].e.g, ev[i].e.fut)
    /\ ev' = [ev EXCEPT ![i].st = "wait", ![i].e.fut = Registered(@)]
    /\ UNCHANGED <<req, owed, bad>> /\ EvRest

EvSendRaises(i) ==
    /\ ev[i].st = "send" /\ SendRaises(ev[i].e.g)
    /\ req' = Drop(req, Abandon(ev[i].e.g, ev[i].e.fut))
    /\ EvRaised(i) /\ EvOver(i) /\ EvRest

\* The future resolved.
EvFinishes(i) ==
    /\ ev[i].st = "wait" /\ ev[i].e.fut \in {"ok", "err"}
    /\ IF ev[i].e.fut = "ok" THEN Dispatch(ev[i].e, "event") ELSE EvRaised(i)
    /\ EvOver(i) /\ UNCHANGED req /\ EvRest

\* asyncio.wait_for(self.chunk_guild(guild), timeout) cancels chunk_guild wherever it is.
EvTimeout(i) ==
    /\ ev[i].st \in {"send", "wait"} /\ ev[i].e.fut \notin {"ok", "err"}
    /\ req' = IF ev[i].st = "send" THEN Drop(req, Abandon(ev[i].e.g, ev[i].e.fut)) ELSE req
    /\ Dispatch(ev[i].e, "event") /\ EvOver(i) /\ EvRest

-----------------------------------------------------------------------------
(* _delay_ready (unsharded) and _delay_shard_ready (sharded): ready task n *)

RtRest == UNCHANGED <<srv, cache, nready, latest, rtasks, agg, ev, user, closed, changes>>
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
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ RtRest

\* `await wait_for(self._ready_state.get(), ...)` returned a guild.
RtGet(n, needs) ==
    LET q == rt[n].q
        e == Head(queue[q])
        g == e.g
    IN
    /\ Running(n, "get") /\ queue[q] # <<>>
    /\ queue' = [queue EXCEPT ![q] = Tail(@)]
    /\ IF needs
       THEN /\ StartReq(g)
            /\ LET f == [e EXCEPT !.fut = FirstFut(g)] IN
               IF Starts(g) THEN rt' = [rt EXCEPT ![n].st = "send", ![n].item = f] /\ UNCHANGED rtask
               ELSE Loop(n, Append(rt[n].states, f))
            /\ UNCHANGED <<owed, bad>>
       ELSE Dispatch(e, "ready") /\ Loop(n, rt[n].states) /\ UNCHANGED req
    /\ UNCHANGED <<curq, shown, ready>> /\ RtRest

RtSendReturns(n) ==
    /\ Running(n, "send") /\ SendReturned(rt[n].item.g, rt[n].item.fut)
    /\ Loop(n, Append(rt[n].states, [rt[n].item EXCEPT !.fut = Registered(@)]))
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ RtRest

\* chunk_guild raised. As written the task dies: no on_ready, and the queue stays with nobody reading it.
RtSendRaises(n) ==
    /\ Running(n, "send") /\ SendRaises(rt[n].item.g)
    /\ req' = Drop(req, Abandon(rt[n].item.g, rt[n].item.fut))
    /\ IF Is("SendKillsReady") THEN Loop(n, Append(rt[n].states, [rt[n].item EXCEPT !.fut = "err"]))
       ELSE RtOver(n, "failed") /\ ForgetTask(n)
    /\ UNCHANGED <<queue, curq, owed, shown, bad, ready>> /\ RtRest

\* No guild for guild_ready_timeout seconds. The timer can win against a guild that arrived in the same loop iteration.
\* Fix "LateGuild": take such a guild anyway, and delete the queue here, so that later guilds are handled as usual.
RtGetTimeout(n) ==
    /\ Running(n, "get")
    /\ Is("LateGuild") => queue[rt[n].q] = <<>>
    /\ rt' = [rt EXCEPT ![n].st = "wait"]
    /\ curq' = IF Is("LateGuild") THEN [curq EXCEPT ![rt[n].shard] = 0] ELSE curq
    /\ UNCHANGED <<rtask, req, queue, owed, shown, bad, ready>> /\ RtRest

\* `for guild, future in states`: the future resolved, or its timeout fired.
RtNext(n) ==
    LET e == Head(rt[n].states) IN
    /\ Running(n, "wait") /\ rt[n].states # <<>>
    /\ IF e.fut = "err" /\ ~Is("SendKillsReady")
       THEN RtOver(n, "failed") /\ ForgetTask(n) /\ UNCHANGED <<owed, bad>>
       ELSE Dispatch(e, "ready") /\ rt' = [rt EXCEPT ![n].states = Tail(@)] /\ UNCHANGED rtask
    /\ UNCHANGED <<req, queue, curq, shown, ready>> /\ RtRest

\* Sets Client._ready and dispatches on_ready.
BecomeReady(early) ==
    /\ ready' = TRUE
    /\ bad' = bad \cup (IF early THEN {"ready too early"} ELSE {}) \cup (IF closed THEN {"ready after close"} ELSE {})

RtFinish(n) ==
    LET s == rt[n].shard IN
    /\ Running(n, "wait") /\ rt[n].states = <<>>
    /\ RtOver(n, "done") /\ ForgetTask(n)
    /\ curq' = IF Is("LateGuild") THEN curq ELSE [curq EXCEPT ![s] = 0]
    /\ queue' = IF Is("LateGuild") \/ curq[s] = 0 THEN queue ELSE [queue EXCEPT ![curq[s]] = <<>>]
    /\ shown' = IF latest[s] = n THEN [shown EXCEPT ![s] = TRUE] ELSE shown
    /\ IF Sharded THEN UNCHANGED <<ready, bad>> ELSE BecomeReady(latest[s] # n)
    /\ UNCHANGED <<req, owed>> /\ RtRest

\* CancelledError arrives and is swallowed.
RtCancelled(n) ==
    /\ rt[n].cancel /\ Unfinished(n)
    /\ RtOver(n, "done") /\ ForgetTask(n)
    /\ UNCHANGED <<req, queue, curq, owed, shown, bad, ready>> /\ RtRest

-----------------------------------------------------------------------------
(* AutoShardedConnectionState._delay_ready. Fix "GatherCancel": asyncio.wait instead of asyncio.gather. *)

AggRest == UNCHANGED <<srv, cache, req, nready, latest, queue, curq, rt, ev, user, closed, changes, owed, shown>>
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
\* The end of Client.close() / AutoShardedClient.close(): the sockets are closed. Only Client clears `_ready`.
\* Fix "Closing": both clear it, cancel the ready tasks and end all requests, in one step after the sockets are closed.
Close ==
    /\ CanClose /\ ~closed
    /\ closed' = TRUE
    /\ IF Is("Closing")
       THEN LET C == {n \in Idx : Unfinished(n)} IN
            /\ ready' = FALSE
            /\ rt' = EndRt(CancelRt(rt, C), Keys, "ok")
            /\ agg' = CancelAgg(agg, Idx)
            /\ ev' = EndEv(ev, Keys, "ok") /\ user' = EndUser(user, Keys, "ok")
            /\ req' = [k \in Keys |-> "none"]
       ELSE /\ ready' = (ready /\ Sharded)
            /\ UNCHANGED <<rt, agg, ev, user, req>>
    /\ UNCHANGED <<srv, cache, nready, latest, queue, curq, rtasks, rtask, changes, owed, shown, bad>>

Discord ==
    \/ \E s \in Shards, L \in SUBSET Guilds : ReadyEvent(s, L)
    \/ \E g \in Guilds, needs \in BOOLEAN : GuildCreate(g, needs)
    \/ \E g \in Guilds : GuildDown(g) \/ GuildGone(g)
    \/ \E k \in Keys : LastChunk(k)

UserCode ==
    \/ \E c \in Users, g \in Guilds : UserCall(c, g)
    \/ \E c \in Users : UserStops(c)
    \/ Close

\* What happens by itself: the library's own tasks and timers, and sends, which succeed or raise.
Library ==
    \/ \E k \in Keys : SendWritten(k)
    \/ \E g \in Guilds : OwnedSendFails(g) \/ RequestTimeout(g)
    \/ \E c \in Users : UserSendReturns(c) \/ UserSendRaises(c) \/ UserFinishes(c)
    \/ \E i \in Evs : EvStart(i) \/ EvSendReturns(i) \/ EvSendRaises(i) \/ EvFinishes(i) \/ EvTimeout(i)
    \/ \E n \in Idx : \/ RtStart(n) \/ RtSendReturns(n) \/ RtSendRaises(n) \/ RtGetTimeout(n)
                      \/ RtNext(n) \/ RtFinish(n) \/ RtCancelled(n)
                      \/ AggStart(n) \/ AggFinish(n) \/ AggFails(n) \/ AggCancelled(n)
    \/ \E n \in Idx, needs \in BOOLEAN : RtGet(n, needs)

Next == Discord \/ UserCode \/ Library

\* Every behavior is finite, because READYs, changes and callers are. So this one condition means: no library step,
\* timer or send stays possible forever without happening. Discord and user code owe nothing.
Spec == Init /\ [][Next]_vars /\ WF_vars(Library)

-----------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ srv \in [Guilds -> {"absent", "pending", "up", "down"}]
    /\ cache \in [Guilds -> {"absent", "unavail", "avail"}]
    /\ req \in [Keys -> {"none", "unsent", "dropped", "sent"}]
    /\ curq \in [Shards -> 0..MaxReady] /\ rtasks \in [Shards -> 0..MaxReady] /\ rtask \in 0..MaxReady
    /\ \A n \in Idx : rt[n].st \in {"none", "new", "get", "send", "wait", "done", "failed"}
    /\ \A n \in Idx : agg[n].st \in {"none", "new", "gather", "done", "failed"}
    /\ \A i \in Evs : ev[i].st \in {"none", "new", "send", "wait", "done"}
    /\ \A c \in Users : user[c].st \in {"idle", "send", "wait", "done"}

GuildEventsAreTrue == bad \cap {"wrong kind of guild event", "event for a removed guild",
                                "unavailable guild called available"} = {}
ReadyIsNotEarly == "ready too early" \notin bad
OneReadyTask == \A s \in Shards : Cardinality({n \in Idx : rt[n].shard = s /\ Unfinished(n) /\ ~rt[n].cancel}) <= 1
NotReadyWhenClosed == closed => ~ready /\ "ready after close" \notin bad
CacheMatchesDiscord == \A g \in Guilds : ~closed => (cache[g] = "absent" <=> srv[g] = "absent")
NoRequestFromOldSession == "request outlives its session" \notin bad
NoRequestForRemovedGuild == \A k \in Keys : req[k] # "none" => cache[GuildOf(k)] # "absent"
NoRequestWithoutSend == \A g \in Guilds : req[g] # "dropped"
NoQueryLeft == \A c \in Queriers : user[c].st = "done" => req[c] = "none"
\* Nobody waits for a future that nothing will ever resolve.
NoOrphan == /\ \A c \in Users : ~(user[c].st = "wait" /\ user[c].fut = "orphan")
            /\ \A i \in Evs : ~(ev[i].st = "wait" /\ ev[i].e.fut = "orphan")
            /\ \A n \in Idx : \A i \in DOMAIN rt[n].states : rt[n].states[i].fut # "orphan"

-----------------------------------------------------------------------------
(* Liveness *)

\* wait_until_ready() ends once every shard has had a READY.
ClientBecomesReady == (\A s \in Shards : latest[s] # 0) ~> (ready \/ closed)
\* Every READY leads to on_ready (sharded: on_shard_ready), or to a newer READY that does.
SessionBecomesReady == \A s \in Shards : (latest[s] # 0 /\ ~shown[s]) ~> (shown[s] \/ closed)
\* Every GUILD_CREATE leads to a guild event, unless the guild goes away again or a new session starts.
GuildsAreAnnounced == \A g \in Guilds : owed[g] ~> (~owed[g] \/ closed)
\* Guild.chunk() and query_members() end.
CallsEnd == \A c \in Users : (user[c].st \in {"send", "wait"}) ~> (user[c].st = "done")

\* The same four as invariants, which TLC checks much faster. Behaviors are finite, and Discord and user code owe
\* nothing, so a behavior may end exactly where the library has nothing left to do. Whatever is still open there stays
\* open forever. Liveness.cfg checks the real temporal formulas on a smaller instance.
AtRest == ~ENABLED Library
RestClientReady  == ((\A s \in Shards : latest[s] # 0) /\ ~ready /\ ~closed) => ~AtRest
RestSessionReady == ((\E s \in Shards : latest[s] # 0 /\ ~shown[s]) /\ ~closed) => ~AtRest
RestAnnounced    == ((\E g \in Guilds : owed[g]) /\ ~closed) => ~AtRest
RestCallsEnd     == (\E c \in Users : user[c].st \in {"send", "wait"}) => ~AtRest
=============================================================================
