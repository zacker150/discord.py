--------------------------- MODULE ShardSupervisor ---------------------------
(***************************************************************************)
(* How discord.AutoShardedClient keeps its shards connected.               *)
(* Models discord/shard.py. See README.md.                                 *)
(*                                                                         *)
(* A shard is one connection to Discord. Each has a worker task that reads *)
(* its socket. When the socket fails, the worker puts an event in a shared *)
(* queue and ends. The supervisor, AutoShardedClient.connect(), takes      *)
(* events from the queue one at a time and opens a new socket for each.    *)
(* The user can also disconnect or connect a shard, or close the client.   *)
(*                                                                         *)
(* Everything runs on one event loop thread, so an action is everything    *)
(* one task does between two awaits that suspend.                          *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    Shards,       \* 1..n. Launched in this order.
    Healthy,      \* Shards whose attempts to connect sometimes succeed.
                  \* The others may fail forever, once launched.
    Users,        \* User tasks. Each makes one call on one ShardInfo.
    MaxSock,      \* Socket ids per shard. Ids are reused.
    MaxWork,      \* Worker task slots per shard. Slots are reused.
    MaxDepth,     \* Launch retries before Python's recursion limit.
    Fixed         \* The names of the bugs that are fixed.

VARIABLES
    sup,          \* The task running connect().
    ws,           \* Shard.ws: the id of the shard's socket. 0 before launch.
    sock,         \* The state of each socket.
    task,         \* Shard._task: a worker slot, or 0 if that task is done.
    work,         \* The worker tasks, also those that Shard._task forgot.
    queue,        \* AutoShardedClient.__queue
    want,         \* FALSE while the user wants the shard to be down.
    user,         \* The user tasks.
    lock,         \* The proposed lock of each shard: who holds it.
    closing,      \* AutoShardedClient._closing_task
    closer,       \* Is a user task waiting in close()?
    cancelled     \* Was the task running connect() cancelled?

vars == <<sup, ws, sock, task, work, queue, want, user, lock, closing,
          closer, cancelled>>

Is(bug) == bug \in Fixed

Socks == 1..MaxSock
Slots == 1..MaxWork
Nobody == "nobody"
Sup == "supervisor"
Last == Cardinality(Shards)

(***************************************************************************)
(* A socket is "open"; "closed" by the library; or "cut": http.close()     *)
(* took its transport away, but nobody closed the DiscordWebSocket, so its *)
(* heartbeat thread still runs.                                            *)
(***************************************************************************)
SockStates == {"open", "cut", "closed"}

\* EventType, in order of priority. EventType.close is left out: connect()
\* handles it like "terminate", only ahead of everything else.
EventTypes == {"reconnect", "resume", "identify", "terminate", "clean_close"}
Priority(type) == CASE type = "reconnect"   -> 1
                    [] type = "resume"      -> 2
                    [] type = "identify"    -> 3
                    [] type = "terminate"   -> 4
                    [] type = "clean_close" -> 5

\* Why connect() stops the bot: Discord said so ("fatal"), or an exception
\* that the library caused itself ("internal").
Event(type, s, id, why) == [type |-> type, shard |-> s, sid |-> id, why |-> why]

NoWork == [pc |-> "none", sid |-> 0]
Reading(id) == [pc |-> "read", sid |-> id]
Sleeping(id) == [pc |-> "backoff", sid |-> id]

\* `kind` tells Shard.reidentify() from Shard.reconnect().
\* `depth` is how many launch_shard() calls are nested.
SupIdle == [pc |-> "get", shard |-> 0, kind |-> "", sid |-> 0, depth |-> 0,
            why |-> ""]
SupDone(why) == [SupIdle EXCEPT !.pc = "done", !.why = why]
SupAt(pc, s) == [SupIdle EXCEPT !.pc = pc, !.shard = s]

UserIdle == [pc |-> "idle", op |-> "", shard |-> 0]
UserDone == [pc |-> "done", op |-> "", shard |-> 0]

IsClosed == closing # "no"                  \* Client.is_closed()
HttpClosed == closing \in {"http", "done"}
CloseRunning == closing \in {"voice", "shards", "http"}

Init ==
    /\ sup = SupAt("launch", 1)
    /\ ws = [s \in Shards |-> 0]
    /\ sock = [s \in Shards |-> [i \in Socks |-> "closed"]]
    /\ task = [s \in Shards |-> 0]
    /\ work = [s \in Shards |-> [w \in Slots |-> NoWork]]
    /\ queue = <<>>
    /\ want = [s \in Shards |-> TRUE]
    /\ user = [u \in Users |-> UserIdle]
    /\ lock = [s \in Shards |-> Nobody]
    /\ closing = "no"
    /\ closer = FALSE
    /\ cancelled = FALSE

-----------------------------------------------------------------------------
(* Helpers *)

IsOpen(s) == ws[s] # 0 /\ sock[s][ws[s]] # "closed"   \* not ShardInfo.is_closed()

\* Ids that nothing refers to any more.
FreeSocks(s) == {i \in Socks : /\ sock[s][i] = "closed"
                               /\ ws[s] # i
                               /\ \A w \in Slots : work[s][w].sid # i
                               /\ \A q \in 1..Len(queue) :
                                     queue[q].shard = s => queue[q].sid # i
                               /\ ~(sup.shard = s /\ sup.sid = i)}
FreeSlots(s) == {w \in Slots : work[s][w].pc = "none"}
Min(S) == CHOOSE x \in S : \A y \in S : x <= y

Put(event) == queue' = Append(queue, event)

\* What a socket that can be replaced leaves behind. "identify" differs from
\* "resume" only in its priority, so a queue without priorities needs one.
Dropped == IF Is("QueueStarvation") THEN {"resume"} ELSE {"resume", "identify"}

\* The next event, first come first served among equals. Python's heap keeps
\* that order for up to three equal events, and not beyond (see README).
Next1 == IF Is("QueueStarvation") THEN 1
         ELSE CHOOSE i \in 1..Len(queue) : \A j \in 1..Len(queue) :
                LET p == Priority(queue[i].type) r == Priority(queue[j].type)
                IN p < r \/ (p = r /\ i <= j)
Without(q, i) == SubSeq(q, 1, i - 1) \o SubSeq(q, i + 1, Len(q))

\* Shard._cancel_task(). A cancelled worker ends without putting an event.
CancelTask(s) ==
    /\ work' = IF task[s] = 0 THEN work ELSE [work EXCEPT ![s][task[s]] = NoWork]
    /\ task' = [task EXCEPT ![s] = 0]

EndWork(s, w) ==
    /\ work' = [work EXCEPT ![s][w] = NoWork]
    /\ task' = IF task[s] = w THEN [task EXCEPT ![s] = 0] ELSE task

\* connect() goes back to `while not self.is_closed()`.
SupContinue == sup' = IF IsClosed THEN SupDone("closed") ELSE SupIdle

\* The caller of reidentify() or reconnect() gets control back.
Return(a) ==
    IF a = Sup
    THEN SupContinue /\ UNCHANGED user
    ELSE user' = [user EXCEPT ![a] = UserDone] /\ UNCHANGED sup

Unlock(a, s) == lock' = IF lock[s] = a THEN [lock EXCEPT ![s] = Nobody] ELSE lock

-----------------------------------------------------------------------------
(* AutoShardedClient.launch_shards() and launch_shard() *)

LaunchNext(s) ==
    sup' = IF s = Last
           THEN (IF IsClosed THEN SupDone("closed") ELSE SupIdle)
           ELSE SupAt("launch", s + 1)

\* DiscordWebSocket.from_client() returned: store it and start the worker.
LaunchOk ==
    LET s == sup.shard
        i == Min(FreeSocks(s))
        w == Min(FreeSlots(s))
    IN  /\ sup.pc = "launch"
        /\ ~HttpClosed
        /\ LaunchNext(s)
        /\ IF IsClosed /\ Is("SocketOpenedDuringClose")
           THEN UNCHANGED <<ws, sock, work, task>>        \* Closed again.
           ELSE /\ ws' = [ws EXCEPT ![s] = i]
                /\ sock' = [sock EXCEPT ![s][i] = "open"]
                \* The worker's first step is `while not is_closed()`.
                /\ IF IsClosed
                   THEN UNCHANGED <<work, task>>
                   ELSE /\ work' = [work EXCEPT ![s][w] = Reading(i)]
                        /\ task' = [task EXCEPT ![s] = w]
        /\ UNCHANGED <<queue, want, user, lock, closing, closer, cancelled>>

\* `except Exception:` then `await asyncio.sleep(5.0)`
LaunchFails ==
    /\ sup.pc = "launch"
    /\ sup' = [sup EXCEPT !.pc = "launch_sleep"]
    /\ UNCHANGED <<ws, sock, task, work, queue, want, user, lock, closing,
                   closer, cancelled>>

\* `return await self.launch_shard(...)`: calls itself once per retry.
LaunchRetries ==
    /\ sup.pc = "launch_sleep"
    /\ sup' = CASE IsClosed /\ Is("LaunchIgnoresClose") -> SupDone("closed")
                [] Is("LaunchRecursion") -> [sup EXCEPT !.pc = "launch"]
                [] sup.depth = MaxDepth -> SupDone("internal")
                [] OTHER -> [sup EXCEPT !.pc = "launch", !.depth = @ + 1]
    /\ UNCHANGED <<ws, sock, task, work, queue, want, user, lock, closing,
                   closer, cancelled>>

-----------------------------------------------------------------------------
(* Shard.reidentify() and Shard.reconnect(), called by the supervisor or   *)
(* by a user task. `a` is the caller.                                      *)

\* Runs up to `await DiscordWebSocket.from_client(...)`.
StartAttempt(a, s, kind, id) ==
    /\ CancelTask(s)
    /\ IF a = Sup
       THEN /\ sup' = [SupAt("attempt", s) EXCEPT !.kind = kind, !.sid = id]
            /\ UNCHANGED user
       ELSE /\ user' = [user EXCEPT ![a].pc = "attempt"]
            /\ UNCHANGED sup

InAttempt(a, s) == IF a = Sup THEN sup.pc = "attempt" /\ sup.shard = s
                              ELSE user[a].pc = "attempt" /\ user[a].shard = s
Kind(a) == IF a = Sup THEN sup.kind ELSE "reconnect"

\* The socket is open, and `self.ws` is replaced whatever it was.
AttemptOk(a, s) ==
    LET i == Min(FreeSocks(s))
        w == Min(FreeSlots(s))
    IN  /\ InAttempt(a, s)
        /\ ~HttpClosed
        /\ IF IsClosed /\ Is("SocketOpenedDuringClose")
           THEN UNCHANGED <<ws, sock, work, task>>
           ELSE /\ ws' = [ws EXCEPT ![s] = i]
                /\ sock' = [sock EXCEPT ![s][i] = "open"]
                /\ IF IsClosed
                   THEN task' = [task EXCEPT ![s] = 0] /\ UNCHANGED work
                   ELSE /\ work' = [work EXCEPT ![s][w] = Reading(i)]
                        /\ task' = [task EXCEPT ![s] = w]
        /\ Return(a)
        /\ Unlock(a, s)
        /\ UNCHANGED <<queue, want, closing, closer, cancelled>>

\* A handled exception: `await self._handle_disconnect(e)` sleeps right here.
AttemptErrors(a, s) ==
    /\ InAttempt(a, s)
    /\ ~HttpClosed
    /\ CASE IsClosed ->
              Return(a) /\ Unlock(a, s) /\ UNCHANGED <<work, task>>
         [] ~IsClosed /\ Is("BackoffInSupervisor") ->
              LET w == Min(FreeSlots(s))
              IN  /\ work' = [work EXCEPT ![s][w] = Sleeping(ws[s])]
                  /\ task' = [task EXCEPT ![s] = w]
                  /\ Return(a)
                  /\ Unlock(a, s)
         [] OTHER ->
              /\ IF a = Sup
                 THEN sup' = [sup EXCEPT !.pc = "backoff"] /\ UNCHANGED user
                 ELSE user' = [user EXCEPT ![a].pc = "backoff"] /\ UNCHANGED sup
              /\ UNCHANGED <<work, task, lock>>
    /\ UNCHANGED <<ws, sock, queue, want, closing, closer, cancelled>>

InBackoff(a, s) == IF a = Sup THEN sup.pc = "backoff" /\ sup.shard = s
                              ELSE user[a].pc = "backoff" /\ user[a].shard = s

\* The end of that sleep.
AttemptBackoffEnds(a, s) ==
    /\ InBackoff(a, s)
    /\ Put(Event("reconnect", s, ws[s], ""))
    /\ Return(a)
    /\ Unlock(a, s)
    /\ UNCHANGED <<ws, sock, task, work, want, closing, closer, cancelled>>

\* Discord closed the socket before it was set up: ReconnectWebSocket.
\* Only reidentify() has an `except` for it. In reconnect() it falls through
\* to `except Exception`, which stops the bot.
AttemptDropped(a, s, type) ==
    /\ InAttempt(a, s)
    /\ ~HttpClosed
    /\ type \in Dropped
    /\ IF Kind(a) = "reidentify" \/ Is("ReconnectErrorKillsBot")
       THEN Put(Event(type, s, ws[s], ""))
       ELSE Put(Event("terminate", s, ws[s], "internal"))
    /\ Return(a)
    /\ Unlock(a, s)
    /\ UNCHANGED <<ws, sock, task, work, want, closing, closer, cancelled>>

\* The HTTP session is closed: RuntimeError or AssertionError from aiohttp.
AttemptAfterClose(a, s) ==
    /\ InAttempt(a, s)
    /\ HttpClosed
    /\ Put(Event("terminate", s, ws[s], "internal"))
    /\ Return(a)
    /\ Unlock(a, s)
    /\ UNCHANGED <<ws, sock, task, work, want, closing, closer, cancelled>>

-----------------------------------------------------------------------------
(* Shard.worker() *)

\* The socket failed. poll_event() closes it and raises.
SocketFails(s, w, type) ==
    LET id == work[s][w].sid
    IN  /\ work[s][w].pc = "read"
        /\ sock[s][id] = "open"
        /\ sock' = [sock EXCEPT ![s][id] = "closed"]
        /\ CASE type = "error" ->     \* _handle_disconnect(): back off first
                  /\ IF IsClosed
                     THEN EndWork(s, w)
                     ELSE work' = [work EXCEPT ![s][w] = Sleeping(id)] /\ UNCHANGED task
                  /\ UNCHANGED queue
             [] type \in Dropped ->
                  EndWork(s, w) /\ Put(Event(type, s, id, ""))
             [] type = "terminate" ->
                  EndWork(s, w) /\ Put(Event(type, s, id, "fatal"))
        /\ UNCHANGED <<sup, ws, want, user, lock, closing, closer, cancelled>>

\* Somebody else closed or cut the socket this worker reads.
SocketGone(s, w) ==
    LET id == work[s][w].sid
    IN  /\ work[s][w].pc = "read"
        /\ sock[s][id] # "open"
        /\ sock' = [sock EXCEPT ![s][id] = "closed"]
        /\ EndWork(s, w)
        /\ Put(Event("resume", s, id, ""))
        /\ UNCHANGED <<sup, ws, want, user, lock, closing, closer, cancelled>>

\* A message arrived. The loop goes round and reads `self.ws`, which may be
\* another socket by now. Two readers of one socket: RuntimeError.
WorkerLoops(s, w) ==
    LET id == work[s][w].sid
        others == {v \in Slots \ {w} : work[s][v] = Reading(ws[s])}
    IN  /\ work[s][w].pc = "read"
        /\ sock[s][id] = "open"
        /\ IsClosed \/ id # ws[s]
        /\ CASE IsClosed -> EndWork(s, w) /\ UNCHANGED queue
             [] ~IsClosed /\ others # {} ->
                  /\ EndWork(s, w)
                  /\ Put(Event("terminate", s, id, "internal"))
             [] OTHER ->
                  /\ work' = [work EXCEPT ![s][w] = Reading(ws[s])]
                  /\ UNCHANGED <<task, queue>>
        /\ UNCHANGED <<sup, ws, sock, want, user, lock, closing, closer,
                       cancelled>>

\* The end of the sleep in _handle_disconnect(), when a task of its own.
BackoffEnds(s, w) ==
    /\ work[s][w].pc = "backoff"
    /\ EndWork(s, w)
    /\ Put(Event("reconnect", s, work[s][w].sid, ""))
    /\ UNCHANGED <<sup, ws, sock, want, user, lock, closing, closer, cancelled>>

\* KeepAliveHandler.run() closes a socket that nobody reads, after a minute.
HeartbeatTimeout(s, i) ==
    /\ sock[s][i] = "open"
    /\ \A w \in Slots : work[s][w] # Reading(i)
    /\ sock' = [sock EXCEPT ![s][i] = "closed"]
    /\ UNCHANGED <<sup, ws, task, work, queue, want, user, lock, closing,
                   closer, cancelled>>

-----------------------------------------------------------------------------
(* The loop in AutoShardedClient.connect() *)

\* `item = await self.__queue.get()`, up to the next await.
SupTakesEvent ==
    /\ sup.pc = "get"
    /\ queue # <<>>
    /\ LET e == queue[Next1]
       IN  /\ queue' = Without(queue, Next1)
           /\ CASE e.type = "clean_close" \/ (IsClosed /\ Is("ErrorAfterClose")) ->
                     /\ sup' = SupDone("closed")
                     /\ UNCHANGED <<task, work, lock, closing>>
                [] e.type = "terminate" /\ ~(IsClosed /\ Is("ErrorAfterClose")) ->
                     /\ sup' = [SupIdle EXCEPT !.pc = "close", !.why = e.why]
                     /\ closing' = IF IsClosed THEN closing ELSE "voice"
                     /\ UNCHANGED <<task, work, lock>>
                [] OTHER ->
                     /\ LET kind == IF e.type = "reconnect" THEN "reconnect"
                                    ELSE "reidentify"
                        IN  IF Is("ConcurrentConnects")
                            THEN /\ sup' = [SupAt("lock", e.shard)
                                              EXCEPT !.kind = kind, !.sid = e.sid]
                                 /\ UNCHANGED <<task, work>>
                            ELSE IF Is("StaleEvent") /\ e.sid # ws[e.shard]
                            THEN SupContinue /\ UNCHANGED <<task, work>>
                            ELSE /\ CancelTask(e.shard)
                                 /\ sup' = [SupAt("attempt", e.shard)
                                              EXCEPT !.kind = kind, !.sid = e.sid]
                     /\ UNCHANGED <<lock, closing>>
    /\ UNCHANGED <<ws, sock, want, user, closer, cancelled>>

\* Proposed: one attempt per shard at a time, and only if the event is about
\* the socket that the shard still has.
SupLocks ==
    LET s == sup.shard
    IN  /\ sup.pc = "lock"
        /\ lock[s] = Nobody
        /\ IF Is("StaleEvent") /\ sup.sid # ws[s]
           THEN SupContinue /\ UNCHANGED <<task, work, lock, user>>
           ELSE StartAttempt(Sup, s, sup.kind, sup.sid)
                /\ lock' = [lock EXCEPT ![s] = Sup]
        /\ UNCHANGED <<ws, sock, queue, want, closing, closer, cancelled>>

\* `await self.close()` came back, then `raise item.error`.
SupClosed ==
    /\ sup.pc = "close"
    /\ ~CloseRunning
    /\ sup' = SupDone(sup.why)
    /\ UNCHANGED <<ws, sock, task, work, queue, want, user, lock, closing,
                   closer, cancelled>>

\* The user cancels the task that runs connect(), or presses Ctrl+C.
\* reidentify() and reconnect() catch CancelledError and return.
CancelConnect ==
    /\ ~cancelled
    /\ sup.pc # "done"
    /\ cancelled' = TRUE
    /\ IF sup.pc = "attempt" /\ ~Is("SwallowedCancel")
       THEN SupContinue
       ELSE sup' = SupDone("cancelled")
    \* Cancelling `await self._closing_task` cancels the closing task.
    /\ closing' = IF sup.pc = "close" /\ CloseRunning /\ ~Is("CancelledCloseStopsHalfway")
                  THEN "broken" ELSE closing
    /\ IF sup.shard = 0 THEN UNCHANGED lock ELSE Unlock(Sup, sup.shard)
    /\ UNCHANGED <<ws, sock, task, work, queue, want, user, closer>>

-----------------------------------------------------------------------------
(* ShardInfo.disconnect(), reconnect() and connect() *)

\* What a call does once it may touch the shard, up to its first await.
UserActs(u, op, s) ==
    IF op # "connect" /\ IsOpen(s)
    THEN \* Shard.close(): cancel the worker, close the socket.
         /\ CancelTask(s)
         /\ sock' = [sock EXCEPT ![s][ws[s]] = "closed"]
         /\ want' = [want EXCEPT ![s] = (op = "reconnect")]
         /\ user' = [user EXCEPT ![u] = [pc |-> "disconnect", op |-> op, shard |-> s]]
    ELSE IF op = "disconnect" \/ (op = "connect" /\ IsOpen(s))
    THEN \* Nothing to do.
         /\ user' = [user EXCEPT ![u] = UserDone]
         /\ UNCHANGED <<task, work, sock, want>>
    ELSE /\ CancelTask(s)
         /\ want' = [want EXCEPT ![s] = TRUE]
         /\ user' = [user EXCEPT ![u] = [pc |-> "attempt", op |-> op, shard |-> s]]
         /\ UNCHANGED sock

UserCalls(u, op, s) ==
    /\ user[u].pc = "idle"
    /\ ws[s] # 0
    /\ IF Is("ConcurrentConnects") /\ op # "disconnect"
       THEN /\ user' = [user EXCEPT ![u] = [pc |-> "lock", op |-> op, shard |-> s]]
            /\ UNCHANGED <<task, work, sock, want>>
       ELSE UserActs(u, op, s)
    /\ UNCHANGED <<sup, ws, queue, lock, closing, closer, cancelled>>

UserLocks(u) ==
    LET s == user[u].shard
    IN  /\ user[u].pc = "lock"
        /\ lock[s] = Nobody
        /\ UserActs(u, user[u].op, s)
        /\ lock' = IF user'[u].pc = "done" THEN lock ELSE [lock EXCEPT ![s] = u]
        /\ UNCHANGED <<sup, ws, queue, closing, closer, cancelled>>

\* `await self.ws.close()` came back.
UserDisconnected(u) ==
    LET s == user[u].shard
    IN  /\ user[u].pc = "disconnect"
        /\ IF user[u].op = "disconnect"
           THEN /\ user' = [user EXCEPT ![u] = UserDone]
                /\ UNCHANGED <<sup, task, work, want>>
           ELSE /\ StartAttempt(u, s, "reconnect", ws[s])
                /\ want' = [want EXCEPT ![s] = TRUE]
        /\ UNCHANGED <<ws, sock, queue, lock, closing, closer, cancelled>>

\* A timeout around the call, for example. The attempt ends, and nobody
\* starts another one.
UserCancelled(u) ==
    LET s == user[u].shard
    IN  /\ user[u].pc \in {"lock", "disconnect", "attempt", "backoff"}
        /\ user' = [user EXCEPT ![u] = UserDone]
        /\ Unlock(u, s)
        /\ IF /\ Is("CancelledCallLosesShard")
              /\ user[u].op # "disconnect"
              /\ user[u].pc # "lock"
              /\ ~IsClosed
           THEN Put(Event("reconnect", s, ws[s], ""))
           ELSE UNCHANGED queue
        /\ UNCHANGED <<sup, ws, sock, task, work, want, closing, closer, cancelled>>

-----------------------------------------------------------------------------
(* AutoShardedClient.close() *)

\* The user calls close().
UserCloses ==
    /\ closing = "no"
    /\ closing' = "voice"
    /\ closer' = TRUE
    /\ UNCHANGED <<sup, ws, sock, task, work, queue, want, user, lock, cancelled>>

\* `async with client:` ends once connect() has.
ExitCloses ==
    /\ sup.pc = "done"
    /\ closing = "no"
    /\ closing' = "voice"
    /\ UNCHANGED <<sup, ws, sock, task, work, queue, want, user, lock, closer,
                   cancelled>>

\* `await self._connection.close()` came back: close every shard there is.
CloseShards ==
    /\ closing = "voice"
    /\ closing' = "shards"
    /\ sock' = [s \in Shards |-> IF ws[s] = 0 THEN sock[s]
                                 ELSE [sock[s] EXCEPT ![ws[s]] = "closed"]]
    /\ work' = [s \in Shards |-> IF task[s] = 0 THEN work[s]
                                 ELSE [work[s] EXCEPT ![task[s]] = NoWork]]
    /\ task' = [s \in Shards |-> 0]
    /\ UNCHANGED <<sup, ws, queue, want, user, lock, closer, cancelled>>

\* ... or raised, from the user's Translator.unload().
CloseRaises ==
    /\ closing = "voice"
    /\ ~Is("CloseStopsOnError")
    /\ closing' = "broken"
    /\ UNCHANGED <<sup, ws, sock, task, work, queue, want, user, lock, closer,
                   cancelled>>

\* The start of `await self.http.close()`. From here on every attempt fails.
CloseHttp ==
    /\ closing = "shards"
    /\ closing' = "http"
    /\ sock' = [s \in Shards |-> [i \in Socks |->
                    IF sock[s][i] = "open" THEN "cut" ELSE sock[s][i]]]
    /\ UNCHANGED <<sup, ws, task, work, queue, want, user, lock, closer,
                   cancelled>>

\* It came back: wake connect() with a clean_close event.
CloseEnds ==
    /\ closing = "http"
    /\ closing' = "done"
    /\ closer' = FALSE
    /\ Put(Event("clean_close", 0, 0, ""))
    /\ UNCHANGED <<sup, ws, sock, task, work, want, user, lock, cancelled>>

\* A timeout around the user's close() cancels the closing task itself.
CancelClose ==
    /\ closer
    /\ CloseRunning
    /\ closer' = FALSE
    /\ closing' = IF Is("CancelledCloseStopsHalfway") THEN closing ELSE "broken"
    /\ UNCHANGED <<sup, ws, sock, task, work, queue, want, user, lock, cancelled>>

-----------------------------------------------------------------------------
Actors == Users \cup {Sup}

AttemptFails(a, s) ==
    \/ AttemptErrors(a, s)
    \/ \E type \in Dropped : AttemptDropped(a, s, type)
    \/ AttemptAfterClose(a, s)

SupStep ==
    \/ LaunchOk \/ LaunchFails \/ LaunchRetries
    \/ SupTakesEvent \/ SupClosed
    \/ \E s \in Shards : AttemptOk(Sup, s) \/ AttemptFails(Sup, s)
                         \/ AttemptBackoffEnds(Sup, s)
UserStep(u) ==
    \/ UserDisconnected(u)
    \/ \E s \in Shards : AttemptOk(u, s) \/ AttemptFails(u, s)
                         \/ AttemptBackoffEnds(u, s)
CloseStep == CloseShards \/ CloseRaises \/ CloseHttp \/ CloseEnds

Next ==
    \/ SupStep \/ SupLocks \/ CancelConnect
    \/ \E u \in Users :
          \/ UserStep(u) \/ UserLocks(u) \/ UserCancelled(u)
          \/ \E s \in Shards, op \in {"disconnect", "connect", "reconnect"} :
                UserCalls(u, op, s)
    \/ \E s \in Shards, w \in Slots :
          \/ \E type \in {"error", "terminate"} \cup Dropped :
                SocketFails(s, w, type)
          \/ SocketGone(s, w) \/ WorkerLoops(s, w) \/ BackoffEnds(s, w)
    \/ \E s \in Shards, i \in Socks : HeartbeatTimeout(s, i)
    \/ UserCloses \/ ExitCloses \/ CloseStep \/ CancelClose

(***************************************************************************)
(* Fairness: what has to happen sooner or later.                           *)
(* - A task that can run, runs. Sleeps end. An attempt ends, one way or    *)
(*   the other: from_client() has a 60 second timeout.                     *)
(* - A lock is handed out in turn, as asyncio.Lock does.                   *)
(* - A launch that is retried forever succeeds in the end, and so does an  *)
(*   attempt for a healthy shard. Nothing is assumed about the others.     *)
(* Sockets need not fail, users need not call, and nobody needs to close.  *)
(***************************************************************************)
Fairness ==
    /\ WF_vars(SupStep)
    /\ SF_vars(SupLocks)
    /\ SF_vars(LaunchOk)
    /\ \A u \in Users : WF_vars(UserStep(u)) /\ SF_vars(UserLocks(u))
    /\ \A s \in Healthy : SF_vars(\E a \in Actors : AttemptOk(a, s))
    /\ \A s \in Shards :
          WF_vars(\E w \in Slots : SocketGone(s, w) \/ BackoffEnds(s, w))
    /\ WF_vars(ExitCloses \/ CloseStep)

Spec == Init /\ [][Next]_vars /\ Fairness

\* User tasks are interchangeable. Only used where no liveness is checked.
Symmetry == Permutations(Users)

-----------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ sup.pc \in {"launch", "launch_sleep", "get", "lock", "attempt",
                   "backoff", "close", "done"}
    /\ sup.why \in {"", "closed", "cancelled", "fatal", "internal"}
    /\ ws \in [Shards -> 0..MaxSock]
    /\ sock \in [Shards -> [Socks -> SockStates]]
    /\ task \in [Shards -> 0..MaxWork]
    /\ \A q \in 1..Len(queue) : queue[q].type \in EventTypes
    /\ want \in [Shards -> BOOLEAN]
    /\ lock \in [Shards -> Actors \cup {Nobody}]
    /\ closing \in {"no", "voice", "shards", "http", "done", "broken"}

\* The bounds never get in the way: there is always a free id and slot.
BoundsAreEnough == \A s \in Shards : FreeSocks(s) # {} /\ FreeSlots(s) # {}

OneSocketPerShard ==
    \A s \in Shards : Cardinality({i \in Socks : sock[s][i] = "open"}) <= 1

OneWorkerPerShard ==
    \A s \in Shards : Cardinality({w \in Slots : work[s][w].pc # "none"}) <= 1

\* connect() only raises what Discord or the user caused.
NoSelfInflictedStop == sup.pc \in {"close", "done"} => sup.why # "internal"

DisconnectSticks ==
    \A s \in Shards : ~want[s] => \A i \in Socks : sock[s][i] # "open"

\* The supervisor doesn't sleep for one shard while another needs it, nor
\* after close() is done.
NobodyWaitsForAnothersBackoff ==
    sup.pc = "backoff" =>
        /\ closing # "done"
        /\ \A q \in 1..Len(queue) : queue[q].shard \in {0, sup.shard}

Quiet == /\ sup.pc = "done"
         /\ \A u \in Users : user[u].pc \in {"idle", "done"}
         /\ \A s \in Shards, w \in Slots : work[s][w].pc = "none"
NothingLeftOpen ==
    closing = "done" /\ Quiet => \A s \in Shards, i \in Socks : sock[s][i] = "closed"

(* Liveness *)

Up(s) == /\ IsOpen(s)
         /\ \E w \in Slots : work[s][w] = Reading(ws[s])
Stopping == IsClosed \/ sup.pc = "done"

LaunchFinishes == <>(Stopping \/ \A s \in Shards : ws[s] # 0)

ShardsComeBack ==
    \A s \in Healthy : (ws[s] # 0 /\ want[s] /\ ~Up(s)) ~> (Up(s) \/ ~want[s] \/ Stopping)

FatalErrorsEndConnect ==
    (\E q \in 1..Len(queue) : queue[q].why = "fatal") ~> (sup.pc = "done")

CancelEndsConnect == cancelled ~> (sup.pc = "done")

CloseEndsConnect == IsClosed ~> (sup.pc = "done")

CloseFinishes == IsClosed ~> (closing = "done")

UserCallsEnd == \A u \in Users : (user[u].pc # "idle") ~> (user[u].pc = "done")
=============================================================================
