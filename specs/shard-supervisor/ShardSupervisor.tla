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
    N,            \* The shards are 1..N, launched in this order.
    Openings,     \* 2 to let the client be closed, cleared and started again.
    Reconnect,    \* The argument `reconnect` of start().
    Healthy,      \* Shards that Discord lets log in, if they keep trying.
                  \* The others may fail forever, once launched.
    DeadHosts,    \* Shards whose resume URL never works.
    Users,        \* User tasks. Each makes one call on one ShardInfo.
    MaxSock,      \* Socket ids per shard. Ids are reused.
    MaxWork,      \* Worker task slots per shard. Slots are reused.
    MaxDepth,     \* Launch retries before Python's recursion limit.
    Auto,         \* TRUE: no shard_count is given, so the client asks Discord.
    Changers,     \* Tasks that each call change_presence() once.
    Fixed         \* The names of the bugs that are fixed.

ASSUME Cardinality(Changers) <= 2     \* For Arrives.

VARIABLES
    cur,          \* The current opening of the client. clear() starts the next.
    sup,          \* For each opening, the task running connect().
    ws,           \* Shard.ws: the id of the shard's socket. 0 before launch.
    sock,         \* The state of each socket.
    conn,         \* What the DiscordWebSocket in Shard.ws knows.
    task,         \* Shard._task: a worker slot, or 0 if that task is done.
    work,         \* The worker tasks, also those that Shard._task forgot.
    queue,        \* For each opening, AutoShardedClient.__queue
    want,         \* FALSE while the user wants the shard to be down.
    user,         \* The user tasks.
    lock,         \* The lock of each shard, which is a fix: is it held?
    closing,      \* For each opening, AutoShardedClient._closing_task
    closer,       \* Is a user task waiting in close()?
    cancelled,    \* The opening whose connect() was cancelled, or 0.
    count,        \* AutoShardedClient.shard_count, or 0 for None.
    told,         \* For each opening, how many shards its connect() launches.
    changer,      \* The tasks in change_presence().
    shown,        \* The last presence that Discord got from each shard.
    cached,       \* The one that guild.me has in the guilds of each shard. The library remembers it for those that come later.
    newest        \* The last task in change_presence() that wrote to each shard.

\* What only change_presence(), a new session and clear() change.
presence == <<changer, shown, cached, newest>>
\* Everything that launching, reconnecting and closing leave alone.
extra == <<count, told, presence>>

vars == <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
          closing, closer, cancelled, extra>>

Is(bug) == bug \in Fixed

(***************************************************************************)
(* Each opening makes new Shard objects. Object o belongs to opening       *)
(* Gen(o) and stands for the shard Id(o). A ShardInfo that the user kept   *)
(* still leads to the old object.                                          *)
(***************************************************************************)
Objs == 1..(N * Openings)
Gens == 1..Openings
Gen(o) == ((o - 1) \div N) + 1
Id(o) == ((o - 1) % N) + 1
First(g) == N * (g - 1) + 1
Last(g) == N * g

Socks == 1..MaxSock
Slots == 1..MaxWork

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

(***************************************************************************)
(* `why` says why connect() has to stop: Discord said so ("fatal"), the    *)
(* connection was lost with reconnect=False ("lost"), or the library made  *)
(* the exception itself ("internal"). On other events it marks what should *)
(* not happen: "rushed", a new attempt with no pause after one that didn't *)
(* log in, and "unwanted", an attempt despite reconnect=False.             *)
(***************************************************************************)
Event(type, o, id, why) == [type |-> type, shard |-> o, sid |-> id, why |-> why]

NoWork == [pc |-> "none", sid |-> 0, then |-> ""]
Reading(id) == [pc |-> "read", sid |-> id, then |-> ""]
Pausing(id, then) == [pc |-> "backoff", sid |-> id, then |-> then]

(***************************************************************************)
(* A task inside connect(). `dial` is what an attempt sends and where:     *)
(* "identify" at the default gateway, or a RESUME at the "default" gateway *)
(* or the resume "url". `net` is the opening whose HTTP session or queue   *)
(* it uses. `depth` is how many launch_shard() calls are nested.           *)
(***************************************************************************)
SupNone == [pc |-> "none", shard |-> 0, kind |-> "", dial |-> "", sid |-> 0,
            net |-> 0, depth |-> 0, then |-> "", why |-> ""]
SupDone(why) == [SupNone EXCEPT !.pc = "done", !.why = why]
SupLaunch(o, net) == [SupNone EXCEPT !.pc = "launch", !.shard = o, !.net = net]
SupGets == [SupNone EXCEPT !.pc = "get", !.net = cur]

SupAsks(net) == [SupNone EXCEPT !.pc = "discover", !.net = net]
\* What launch_shards() does first.
SupStarts(g, known) == IF known = 0 THEN SupAsks(g) ELSE SupLaunch(First(g), g)

UserNone == [pc |-> "idle", op |-> "", shard |-> 0, net |-> 0, then |-> ""]
UserDone == [UserNone EXCEPT !.pc = "done"]

(***************************************************************************)
(* `logged` is DiscordWebSocket._logged_in, `session` whether it has a     *)
(* session ID, and `gate` is its `gateway`: the address it dialled, until  *)
(* READY names the resume URL. It only matters while there is a session.   *)
(* `fallback`: the resume URL answered with a server error, so this        *)
(* connection asks for a new session. Until READY it also has the old one. *)
(***************************************************************************)
NewConn(dial) == [logged   |-> FALSE,
                  session  |-> dial # "identify",
                  gate     |-> IF dial = "url" THEN "url" ELSE "default",
                  fallback |-> FALSE]

\* Where the next RESUME goes. Proposed: after a connection that didn't log in,
\* around the resume URL, but without forgetting it.
Gate(c) == IF Is("DeadResumeUrl") /\ Is("ResumeUrlForgotten") /\ ~c.logged
           THEN "default" ELSE c.gate

ClientClosed == closing[cur] # "no"         \* Client.is_closed()
\* "late": the closing of opening g closed the HTTP session of the next one.
HttpClosed(g) == \/ closing[g] \in {"http", "done"}
                 \/ \E p \in Gens : p < g /\ closing[p] = "late"
Closes(g) == closing[g] \in {"voice", "shards", "http", "stuck"}
CloseRunning == Closes(cur)

\* What connect() of opening g, and Shard object o, take for "is closed".
\* As written, clear() makes that false again for everybody.
SupSees(g) == IF Is("OldOpeningSurvives") THEN closing[g] # "no" ELSE ClientClosed
ShardSees(o) == IF Is("OldShardSurvives") THEN closing[Gen(o)] # "no" ELSE ClientClosed

\* `at` is where the presence is that was written to the socket `sid`.
ChangeNone == [pc |-> "idle", todo |-> <<>>, sent |-> {}, at |-> "", sid |-> 0]
ChangeDone == [ChangeNone EXCEPT !.pc = "done"]
WroteTo(c, o) == changer[c].pc = "sent" /\ Head(changer[c].todo) = o

Init ==
    /\ cur = 1
    /\ count = IF Auto THEN 0 ELSE N
    /\ told = [g \in Gens |-> IF g = 1 THEN count ELSE 0]
    /\ sup = [g \in Gens |-> IF g = 1 THEN SupStarts(1, count) ELSE SupNone]
    /\ changer = [c \in Changers |-> ChangeNone]
    /\ shown = [i \in 1..N |-> "first"]
    /\ cached = [i \in 1..N |-> "first"]
    /\ newest = [o \in Objs |-> "first"]
    /\ ws = [o \in Objs |-> 0]
    /\ sock = [o \in Objs |-> [i \in Socks |-> "closed"]]
    /\ conn = [o \in Objs |-> NewConn("identify")]
    /\ task = [o \in Objs |-> 0]
    /\ work = [o \in Objs |-> [w \in Slots |-> NoWork]]
    /\ queue = [g \in Gens |-> <<>>]
    /\ want = [o \in Objs |-> TRUE]
    /\ user = [u \in Users |-> UserNone]
    /\ lock = [o \in Objs |-> FALSE]
    /\ closing = [g \in Gens |-> "no"]
    /\ closer = FALSE
    /\ cancelled = 0

-----------------------------------------------------------------------------
(* Helpers *)

IsOpen(o) == ws[o] # 0 /\ sock[o][ws[o]] # "closed"   \* not ShardInfo.is_closed()

\* Ids that nothing refers to any more.
FreeSocks(o) == {i \in Socks : /\ sock[o][i] = "closed"
                               /\ ws[o] # i
                               /\ \A w \in Slots : work[o][w].sid # i
                               /\ \A g \in Gens : \A q \in 1..Len(queue[g]) :
                                     queue[g][q].shard = o => queue[g][q].sid # i
                               /\ \A g \in Gens : ~(sup[g].shard = o /\ sup[g].sid = i)
                               /\ \A c \in Changers : WroteTo(c, o) => changer[c].sid # i}
FreeSlots(o) == {w \in Slots : work[o][w].pc = "none"}
Min(S) == CHOOSE x \in S : \A y \in S : x <= y

\* Proposed: a new event or attempt makes the shard's older events out of date.
\* connect() skips those, so here they leave the queue at once.
Outdated(q, o) ==
    IF Is("PauseCutShort")
    THEN SelectSeq(q, LAMBDA e : ~(e.shard = o /\ e.type \in {"reconnect", "resume", "identify"}))
    ELSE q

Put(o, event) ==
    queue' = [queue EXCEPT ![Gen(o)] =
                Append(IF event.type = "terminate" THEN @ ELSE Outdated(@, o), event)]

\* INVALID_SESSION makes an "identify" event. It differs from "resume" in its
\* priority and in what a null session ID does, so the fixed design needs only
\* one of the two.
Identify == IF Is("QueueStarvation") /\ Is("ResumeWithoutSession")
            THEN "resume" ELSE "identify"

\* The next event, first come first served among equals. Python's heap keeps
\* that order for up to three equal events, and not beyond (see README).
Next1(q) == IF Is("QueueStarvation") THEN 1
            ELSE CHOOSE i \in 1..Len(q) : \A j \in 1..Len(q) :
                   LET p == Priority(q[i].type) r == Priority(q[j].type)
                   IN p < r \/ (p = r /\ i <= j)
Without(q, i) == SubSeq(q, 1, i - 1) \o SubSeq(q, i + 1, Len(q))

\* Shard._cancel_task(). A cancelled worker ends without putting an event.
CancelTask(o) ==
    /\ work' = IF task[o] = 0 THEN work ELSE [work EXCEPT ![o][task[o]] = NoWork]
    /\ task' = [task EXCEPT ![o] = 0]

EndWork(o, w) ==
    /\ work' = [work EXCEPT ![o][w] = NoWork]
    /\ task' = IF task[o] = w THEN [task EXCEPT ![o] = 0] ELSE task

\* connect() returns because the client is closed. Proposed: once the closing
\* has ended, so that clear() can follow.
SupReturns(g) == IF Is("ReturnsWhileClosing") /\ Closes(g)
                 THEN [SupNone EXCEPT !.pc = "wait"] ELSE SupDone("closed")

\* connect() goes back to `while not self.is_closed()`.
SupContinue(g) ==
    sup' = [sup EXCEPT ![g] = IF SupSees(g) THEN SupReturns(g) ELSE SupGets]

(* A caller of reidentify() or reconnect() is <<"sup", g>> or <<"user", u>>. *)
Callers == {<<"sup", g>> : g \in Gens} \cup {<<"user", u>> : u \in Users}
IsSup(a) == a[1] = "sup"
CallerPc(a) == IF IsSup(a) THEN sup[a[2]].pc ELSE user[a[2]].pc
CallerShard(a) == IF IsSup(a) THEN sup[a[2]].shard ELSE user[a[2]].shard
CallerNet(a) == IF IsSup(a) THEN sup[a[2]].net ELSE user[a[2]].net
\* As written, a user's attempt always starts a new session.
Dial(a) == IF IsSup(a) THEN sup[a[2]].dial
           ELSE LET c == conn[CallerShard(a)]
                IN IF Is("SessionGivenUp") /\ c.session THEN Gate(c) ELSE "identify"
Kind(a) == IF IsSup(a) THEN sup[a[2]].kind ELSE "reconnect"

\* The caller gets control back, and gives up the lock.
Return(a, o) ==
    /\ IF IsSup(a)
       THEN SupContinue(a[2]) /\ UNCHANGED user
       ELSE user' = [user EXCEPT ![a[2]] = UserDone] /\ UNCHANGED sup
    /\ lock' = [lock EXCEPT ![o] = FALSE]

-----------------------------------------------------------------------------
(* AutoShardedClient.launch_shards() and launch_shard() *)

\* Discord says how many shards to use. As in login(), HTTPClient.request may
\* have slept before it repeated the request, so the reply can come in a later
\* opening. As written, the number is stored before the look at the closing.
\* clear() doesn't forget the number, so a later opening doesn't ask again.
Discovered(g, number) ==
    LET over == SupSees(g) /\ Is("LaunchIgnoresClose")
    IN  /\ sup[g].pc = "discover"
        /\ ~HttpClosed(cur)
        /\ IF over /\ Is("OldDiscoveryCounts")
           THEN UNCHANGED <<count, told>>
           ELSE count' = number /\ told' = [told EXCEPT ![g] = number]
        /\ sup' = [sup EXCEPT ![g] = IF over THEN SupReturns(g) ELSE SupLaunch(First(g), cur)]
        /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                       closing, closer, cancelled, presence>>

\* GatewayNotFound, or what aiohttp raises once the HTTP session is closed. connect() raises it, also while the client closes.
DiscoveryFails(g) ==
    /\ sup[g].pc = "discover"
    /\ sup' = [sup EXCEPT ![g] = SupDone("refused")]
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled, extra>>

LaunchNext(g) ==
    LET o == sup[g].shard
    IN  IF o = First(g) + told[g] - 1 \/ (SupSees(g) /\ Is("LaunchIgnoresClose")) THEN SupContinue(g)
        ELSE sup' = [sup EXCEPT ![g] = SupLaunch(o + 1, cur)]

\* DiscordWebSocket.from_client() returned: store it and start the worker.
LaunchOk(g) ==
    LET o == sup[g].shard
        i == Min(FreeSocks(o))
        w == Min(FreeSlots(o))
    IN  /\ sup[g].pc = "launch"
        /\ ~HttpClosed(sup[g].net)
        /\ LaunchNext(g)
        /\ IF SupSees(g) /\ Is("SocketOpenedDuringClose")
           THEN UNCHANGED <<ws, sock, conn, work, task>>   \* Closed again.
           ELSE /\ ws' = [ws EXCEPT ![o] = i]
                /\ sock' = [sock EXCEPT ![o][i] = "open"]
                /\ conn' = [conn EXCEPT ![o] = NewConn("identify")]
                \* The worker's first step is `while not is_closed()`.
                /\ IF ShardSees(o)
                   THEN UNCHANGED <<work, task>>
                   ELSE /\ work' = [work EXCEPT ![o][w] = Reading(i)]
                        /\ task' = [task EXCEPT ![o] = w]
        /\ UNCHANGED <<cur, queue, want, user, lock, closing, closer, cancelled>>

\* `except Exception:` then `await asyncio.sleep(5.0)`. `asked` means that
\* Discord asked for a reconnect, which reconnect=False doesn't rule out.
LaunchFails(g, asked) ==
    /\ sup[g].pc = "launch"
    /\ Reconnect => ~asked
    /\ IF Reconnect \/ asked \/ ~Is("ReconnectFalseIgnored") \/ SupSees(g)
       THEN /\ sup' = [sup EXCEPT ![g].pc = "launch_sleep",
                                  ![g].why = IF Reconnect \/ asked \/ SupSees(g)
                                             THEN "" ELSE "unwanted"]
            /\ UNCHANGED closing
       ELSE /\ sup' = [sup EXCEPT ![g] = [SupNone EXCEPT !.pc = "close", !.why = "lost"]]
            /\ closing' = [closing EXCEPT ![cur] = "voice"]
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                   closer, cancelled>>

\* `return await self.launch_shard(...)`: calls itself once per retry.
LaunchRetries(g) ==
    LET again(depth) == [SupLaunch(sup[g].shard, cur) EXCEPT !.depth = depth]
    IN  /\ sup[g].pc = "launch_sleep"
        /\ sup' = [sup EXCEPT ![g] =
                     CASE SupSees(g) /\ Is("LaunchIgnoresClose") -> SupReturns(g)
                       [] Is("LaunchRecursion") -> again(0)
                       [] sup[g].depth = MaxDepth -> SupDone("internal")
                       [] OTHER -> again(sup[g].depth + 1)]
        /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                       closing, closer, cancelled>>

-----------------------------------------------------------------------------
(* Shard.reidentify() and Shard.reconnect(), called by connect() or by a   *)
(* user task.                                                              *)

InAttempt(a, o) == CallerPc(a) = "attempt" /\ CallerShard(a) = o

\* A send that Discord has got returns within a round of the event loop. A new
\* connection takes longer than that.
SendsReturned(o) == \A c \in Changers : WroteTo(c, o) => changer[c].at # "arrived"

\* The socket is open, and `self.ws` is replaced whatever it was.
Connects(a, o, fallback) ==
    LET i == Min(FreeSocks(o))
        w == Min(FreeSlots(o))
    IN  /\ SendsReturned(o)
        /\ ~HttpClosed(CallerNet(a))
        /\ IF ShardSees(o) /\ Is("SocketOpenedDuringClose")
           THEN UNCHANGED <<ws, sock, conn, work, task>>
           ELSE /\ ws' = [ws EXCEPT ![o] = i]
                /\ sock' = [sock EXCEPT ![o][i] = "open"]
                /\ conn' = [conn EXCEPT ![o] =
                              [NewConn(Dial(a)) EXCEPT
                                 !.fallback = fallback,
                                 !.gate = CASE Is("ResumeUrlForgotten") /\ Dial(a) # "identify" -> conn[o].gate
                                            [] ~Is("ResumeUrlForgotten") /\ fallback -> "default"
                                            [] OTHER -> @]]
                /\ IF ShardSees(o)
                   THEN task' = [task EXCEPT ![o] = 0] /\ UNCHANGED work
                   ELSE /\ work' = [work EXCEPT ![o][w] = Reading(i)]
                        /\ task' = [task EXCEPT ![o] = w]
        /\ Return(a, o)
        /\ UNCHANGED <<cur, queue, want, closing, closer, cancelled>>

AttemptOk(a, o) ==
    InAttempt(a, o) /\ ~(Dial(a) = "url" /\ Id(o) \in DeadHosts) /\ Connects(a, o, FALSE)

\* The resume URL answers with a server error (5xx). from_client() then sends an IDENTIFY to the default gateway, in the same
\* attempt. Without the fix, the library forgets the presence with that, and not only once READY has come.
AttemptFallsBack(a, o) ==
    /\ InAttempt(a, o) /\ Dial(a) = "url" /\ Connects(a, o, TRUE)
    /\ cached' = IF Is("ForgetsAtLogin") \/ Gen(o) # cur \/ ~conn'[o].fallback THEN cached
                 ELSE [cached EXCEPT ![Id(o)] = "first"]
    /\ UNCHANGED <<count, told, changer, shown, newest>>

\* A connection that failed before it logged in was no use at the resume URL, so
\* the next attempt goes to the default gateway. The simplest way to do that is
\* to write the default gateway over the URL, and loses it.
AvoidUrl(o) ==
    LET c == [conn[o] EXCEPT !.fallback = FALSE]
    IN  [conn EXCEPT ![o] = CASE ~Is("DeadResumeUrl") -> c
                              [] Is("DeadResumeUrl") /\ ~Is("ResumeUrlForgotten") -> [c EXCEPT !.gate = "default"]
                              [] OTHER -> [c EXCEPT !.logged = FALSE]]
GiveUpUrl(o) == conn' = AvoidUrl(o)

\* Back off, then put this event. As written, the caller sleeps right here.
PauseThen(a, o, then) ==
    LET w == Min(FreeSlots(o))
    IN  IF Is("BackoffInSupervisor")
        THEN /\ work' = [work EXCEPT ![o][w] = Pausing(ws[o], then)]
             /\ task' = [task EXCEPT ![o] = w]
             /\ Return(a, o)
        ELSE /\ IF IsSup(a)
                THEN sup' = [sup EXCEPT ![a[2]].pc = "backoff", ![a[2]].then = then]
                     /\ UNCHANGED user
                ELSE user' = [user EXCEPT ![a[2]].pc = "backoff", ![a[2]].then = then]
                     /\ UNCHANGED sup
             /\ UNCHANGED <<work, task, lock>>

\* The end of that sleep.
AttemptBackoffEnds(a, o) ==
    /\ CallerPc(a) = "backoff"
    /\ CallerShard(a) = o
    /\ Put(o, Event(IF IsSup(a) THEN sup[a[2]].then ELSE user[a[2]].then, o, ws[o], ""))
    /\ Return(a, o)
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, want, closing, closer, cancelled>>

\* A handled exception: Shard._handle_disconnect().
AttemptErrors(a, o) ==
    /\ InAttempt(a, o)
    /\ CASE ShardSees(o) ->
              Return(a, o) /\ UNCHANGED <<work, task, queue, conn>>
         [] ~ShardSees(o) /\ ~Reconnect ->
              /\ Put(o, Event("terminate", o, ws[o], "lost"))
              /\ Return(a, o)
              /\ UNCHANGED <<work, task, conn>>
         [] OTHER ->
              PauseThen(a, o, "reconnect") /\ GiveUpUrl(o) /\ UNCHANGED queue
    /\ UNCHANGED <<cur, ws, sock, want, closing, closer, cancelled>>

\* The connection closed before it was set up: ReconnectWebSocket.
\* Only reidentify() has an `except` for it. In reconnect() it falls through
\* to `except Exception`, which stops the bot.
AttemptDropped(a, o, asked) ==
    /\ InAttempt(a, o)
    /\ Reconnect => ~asked
    /\ LET stop == ~Reconnect /\ ~asked
       IN CASE Kind(a) = "reconnect" /\ ~Is("ReconnectErrorKillsBot") ->
                  /\ Put(o, Event("terminate", o, ws[o], "internal"))
                  /\ Return(a, o)
                  /\ UNCHANGED <<work, task, conn>>
            [] ~(Kind(a) = "reconnect" /\ ~Is("ReconnectErrorKillsBot"))
               /\ stop /\ Is("ReconnectFalseIgnored") ->
                  /\ IF ShardSees(o) THEN UNCHANGED queue
                     ELSE Put(o, Event("terminate", o, ws[o], "lost"))
                  /\ Return(a, o)
                  /\ UNCHANGED <<work, task, conn>>
            [] OTHER ->
                  /\ GiveUpUrl(o)
                  /\ CASE ~Is("NoBackoff") ->
                            /\ Put(o, Event("resume", o, ws[o],
                                            IF stop THEN "unwanted" ELSE "rushed"))
                            /\ Return(a, o)
                            /\ UNCHANGED <<work, task>>
                       [] Is("NoBackoff") /\ ShardSees(o) ->
                            Return(a, o) /\ UNCHANGED <<work, task, queue>>
                       [] OTHER ->
                            PauseThen(a, o, "resume") /\ UNCHANGED queue
    /\ UNCHANGED <<cur, ws, sock, want, closing, closer, cancelled>>

\* The HTTP session is closed: RuntimeError or AssertionError from aiohttp.
AttemptAfterClose(a, o) ==
    /\ InAttempt(a, o)
    /\ HttpClosed(CallerNet(a))
    /\ Put(o, Event("terminate", o, ws[o], "internal"))
    /\ Return(a, o)
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, want, closing, closer, cancelled>>

-----------------------------------------------------------------------------
(* Shard.worker() *)

\* READY or RESUMED arrives. Only READY names a resume URL. After RESUMED the
\* connection keeps the address that it has.
LogsIn(o) ==
    LET resumed == conn[o].session /\ ~conn[o].fallback IN
    /\ ws[o] # 0
    /\ ~conn[o].logged
    /\ sock[o][ws[o]] = "open"
    /\ \E w \in Slots : work[o][w] = Reading(ws[o])
    /\ conn' = [conn EXCEPT ![o] = [logged |-> TRUE, session |-> TRUE, fallback |-> FALSE,
                                    gate |-> IF resumed THEN conn[o].gate ELSE "url"]]
    \* A new session has new Member objects and the presence of its IDENTIFY.
    /\ IF resumed \/ Gen(o) # cur THEN UNCHANGED <<shown, cached>>
       ELSE /\ shown' = [shown EXCEPT ![Id(o)] = "first"]
            /\ cached' = [cached EXCEPT ![Id(o)] = "first"]
    /\ UNCHANGED <<cur, sup, ws, sock, task, work, queue, want, user, lock,
                   closing, closer, cancelled, count, told, changer, newest>>

(***************************************************************************)
(* The connection fails: poll_event() raises.                              *)
(*   "lost"     it was lost, or silent for a minute                        *)
(*   "asked"    Discord sent RECONNECT                                     *)
(*   "invalid"  Discord sent INVALID_SESSION: the session is gone          *)
(*   "error"    a handled exception, such as a send that failed            *)
(*   "fatal"    a close code that no reconnect can help                    *)
(* poll_event() has closed the socket, except when a send failed.          *)
(***************************************************************************)
SocketFails(o, w, type, left) ==
    LET id == work[o][w].sid
        current == id = ws[o]
        rushed == current /\ ~conn[o].logged
        stop == ~Reconnect /\ type = "lost"
        next == IF type = "invalid" THEN Identify ELSE "resume"
        end(event) == EndWork(o, w) /\ Put(o, event)
        quiet == EndWork(o, w) /\ UNCHANGED queue
    IN  /\ work[o][w].pc = "read"
        /\ sock[o][id] = "open"
        /\ type = "asked" => ~Reconnect       \* Else it is the same as "lost".
        /\ left => type = "error" /\ ~Is("OrphanConnection")
        /\ sock' = IF left THEN sock ELSE [sock EXCEPT ![o][id] = "closed"]
        /\ conn' = CASE type = "invalid" /\ current ->
                          [conn EXCEPT ![o] = NewConn("identify")]
                     [] rushed /\ type # "invalid" -> AvoidUrl(o)
                     [] OTHER -> conn
        /\ CASE type = "fatal" ->
                  end(Event("terminate", o, id, "fatal"))
             [] type = "error" ->     \* _handle_disconnect(): back off first
                  IF ShardSees(o) THEN quiet
                  ELSE IF ~Reconnect THEN end(Event("terminate", o, id, "lost"))
                  ELSE /\ work' = [work EXCEPT ![o][w] = Pausing(id, "reconnect")]
                       /\ UNCHANGED <<task, queue>>
             [] type \in {"lost", "asked", "invalid"} ->
                  IF stop /\ Is("ReconnectFalseIgnored")
                  THEN IF ShardSees(o) THEN quiet
                       ELSE end(Event("terminate", o, id, "lost"))
                  ELSE IF rushed /\ Is("NoBackoff")
                  THEN IF ShardSees(o) THEN quiet
                       ELSE /\ work' = [work EXCEPT ![o][w] = Pausing(id, next)]
                            /\ UNCHANGED <<task, queue>>
                  ELSE \/ end(Event(next, o, id, CASE stop -> "unwanted"
                                                   [] ~stop /\ rushed -> "rushed"
                                                   [] OTHER -> ""))
                       \* It had logged in, but didn't hold for long enough.
                       \/ /\ ~stop /\ current /\ ~rushed /\ Is("NoBackoff") /\ ~ShardSees(o)
                          /\ work' = [work EXCEPT ![o][w] = Pausing(id, next)]
                          /\ UNCHANGED <<task, queue>>
        /\ UNCHANGED <<cur, sup, ws, want, user, lock, closing, closer, cancelled>>

\* Somebody else closed or cut the socket this worker reads.
SocketGone(o, w) ==
    LET id == work[o][w].sid
    IN  /\ work[o][w].pc = "read"
        /\ sock[o][id] # "open"
        /\ sock' = [sock EXCEPT ![o][id] = "closed"]
        /\ EndWork(o, w)
        /\ Put(o, Event("resume", o, id, ""))
        /\ UNCHANGED <<cur, sup, ws, conn, want, user, lock, closing, closer, cancelled>>

\* A message arrived. The loop goes round and reads `self.ws`, which may be
\* another socket by now. Two readers of one socket: RuntimeError.
\* With the fix for OldShardSurvives, a worker reads on until close() cancels
\* it. That is allowed here, too, because nothing forces this step.
WorkerLoops(o, w) ==
    LET id == work[o][w].sid
        others == {v \in Slots \ {w} : work[o][v] = Reading(ws[o])}
    IN  /\ work[o][w].pc = "read"
        /\ sock[o][id] = "open"
        /\ ShardSees(o) \/ id # ws[o]
        /\ CASE ShardSees(o) -> EndWork(o, w) /\ UNCHANGED queue
             [] ~ShardSees(o) /\ others # {} ->
                  /\ EndWork(o, w)
                  /\ Put(o, Event("terminate", o, id, "internal"))
             [] OTHER ->
                  /\ work' = [work EXCEPT ![o][w] = Reading(ws[o])]
                  /\ UNCHANGED <<task, queue>>
        /\ UNCHANGED <<cur, sup, ws, sock, conn, want, user, lock, closing,
                       closer, cancelled>>

\* The end of a pause in a task of the shard's own.
BackoffEnds(o, w) ==
    /\ work[o][w].pc = "backoff"
    /\ EndWork(o, w)
    /\ Put(o, Event(work[o][w].then, o, work[o][w].sid, ""))
    /\ UNCHANGED <<cur, sup, ws, sock, conn, want, user, lock, closing, closer,
                   cancelled>>

\* KeepAliveHandler.run() closes a socket that nobody reads, after a minute.
\* Too kind to a cancelled disconnect(), which has stopped the heartbeat. But
\* there NoOrphans fails already.
HeartbeatTimeout(o, i) ==
    /\ sock[o][i] = "open"
    /\ \A w \in Slots : work[o][w] # Reading(i)
    /\ sock' = [sock EXCEPT ![o][i] = "closed"]
    /\ UNCHANGED <<cur, sup, ws, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled>>

-----------------------------------------------------------------------------
(* The loop in AutoShardedClient.connect() *)

\* What reidentify() or reconnect() sends for this event.
DialFor(type, o) ==
    IF \/ type = "resume" /\ (conn[o].session \/ ~Is("ResumeWithoutSession"))
       \/ Is("SessionGivenUp") /\ conn[o].session
    THEN Gate(conn[o]) ELSE "identify"

SupAttempts(g, type, o, id) ==
    /\ CancelTask(o)
    /\ sup' = [sup EXCEPT ![g] =
                 [SupNone EXCEPT !.pc = "attempt", !.shard = o, !.sid = id,
                                 !.kind = IF type = "reconnect" THEN "reconnect"
                                          ELSE "reidentify",
                                 !.dial = DialFor(type, o), !.net = cur,
                                 \* The shard was waiting before its next attempt.
                                 !.why = IF task[o] # 0 /\ work[o][task[o]].pc = "backoff"
                                         THEN "cut" ELSE ""]]

\* `item = await self.__queue.get()`, up to the next await.
SupTakesEvent(g) ==
    LET q == queue[sup[g].net]
        e == q[Next1(q)]
        late == SupSees(g) /\ Is("ErrorAfterClose")
    IN  /\ sup[g].pc = "get"
        /\ q # <<>>
        /\ LET rest == Without(q, Next1(q))
           IN queue' = [queue EXCEPT ![sup[g].net] =
                          IF late \/ e.type \in {"terminate", "clean_close"} \/ Is("ConcurrentConnects")
                          THEN rest ELSE Outdated(rest, e.shard)]
        /\ CASE late \/ e.type = "clean_close" ->
                  /\ sup' = [sup EXCEPT ![g] = SupReturns(g)]
                  /\ UNCHANGED <<task, work, closing>>
             [] ~late /\ e.type = "terminate" ->
                  /\ sup' = [sup EXCEPT ![g] = [SupNone EXCEPT !.pc = "close",
                               !.why = e.why,
                               !.then = IF ClientClosed THEN "twice" ELSE ""]]
                  /\ closing' = IF ClientClosed THEN closing
                                ELSE [closing EXCEPT ![cur] = "voice"]
                  /\ UNCHANGED <<task, work>>
             [] OTHER ->
                  /\ IF Is("ConcurrentConnects")
                     THEN /\ sup' = [sup EXCEPT ![g] =
                               [SupNone EXCEPT !.pc = "lock", !.shard = e.shard,
                                               !.kind = e.type, !.sid = e.sid,
                                               !.net = cur]]
                          /\ UNCHANGED <<task, work>>
                     ELSE IF Is("StaleEvent") /\ e.sid # ws[e.shard]
                     THEN SupContinue(g) /\ UNCHANGED <<task, work>>
                     ELSE SupAttempts(g, e.type, e.shard, e.sid)
                  /\ UNCHANGED closing
        /\ UNCHANGED <<cur, ws, sock, conn, want, user, lock, closer, cancelled>>

\* Proposed: one attempt per shard at a time, and only if the event is about
\* the socket that the shard still has. Shard.reconnect() returns at once if
\* the shard belongs to a closed client.
SupLocks(g) ==
    LET o == sup[g].shard
    IN  /\ sup[g].pc = "lock"
        /\ ~lock[o]
        /\ CASE Is("StaleEvent") /\ sup[g].sid # ws[o] ->
                  SupContinue(g) /\ UNCHANGED <<task, work, lock, queue>>
             [] ~(Is("StaleEvent") /\ sup[g].sid # ws[o]) /\ ShardSees(o) ->
                  /\ SupContinue(g)
                  /\ CancelTask(o)
                  /\ queue' = [queue EXCEPT ![Gen(o)] = Outdated(@, o)]
                  /\ UNCHANGED lock
             [] OTHER ->
                /\ SupAttempts(g, sup[g].kind, o, sup[g].sid)
                /\ queue' = [queue EXCEPT ![Gen(o)] = Outdated(@, o)]
                /\ lock' = [lock EXCEPT ![o] = TRUE]
        /\ UNCHANGED <<cur, ws, sock, conn, want, user, closing, closer, cancelled>>

\* Proposed: close() ends that wait. A user call can hold the lock for as long as
\* a before_identify_hook takes, and close() doesn't end the calls of others.
SupStopsWaiting(g) ==
    /\ Is("LockWaitIgnoresClose")
    /\ sup[g].pc = "lock"
    /\ SupSees(g)
    /\ SupContinue(g)
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled>>

\* `await self.close()` came back, then `raise item.error`. As written, an
\* error that isn't a ConnectionClosed is dropped.
SupClosed(g) ==
    /\ sup[g].pc = "close"
    /\ ~CloseRunning
    /\ sup' = [sup EXCEPT ![g] =
                 SupDone(IF sup[g].why = "lost" /\ ~Is("HiddenError")
                         THEN "hidden" ELSE sup[g].why)]
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled>>

SupWaited(g) ==
    /\ sup[g].pc = "wait"
    /\ ~Closes(g)
    /\ sup' = [sup EXCEPT ![g] = SupDone("closed")]
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled>>

\* The user cancels the task that runs connect(), or presses Ctrl+C.
\* reidentify() and reconnect() catch CancelledError and return.
CancelConnect(g) ==
    /\ cancelled = 0
    /\ sup[g].pc \notin {"none", "done"}
    /\ cancelled' = g
    /\ IF sup[g].pc = "attempt" /\ ~Is("SwallowedCancel")
       THEN SupContinue(g)
       ELSE sup' = [sup EXCEPT ![g] = SupDone("cancelled")]
    \* Cancelling `await self._closing_task` cancels the closing task.
    /\ closing' = IF sup[g].pc = "close" /\ CloseRunning /\ ~Is("CancelledCloseStopsHalfway")
                  THEN [closing EXCEPT ![cur] = "broken"] ELSE closing
    /\ lock' = IF sup[g].pc \in {"attempt", "backoff"}
               THEN [lock EXCEPT ![sup[g].shard] = FALSE] ELSE lock
    /\ UNCHANGED <<cur, ws, sock, conn, task, work, queue, want, user, closer>>

-----------------------------------------------------------------------------
(* ShardInfo.disconnect(), reconnect() and connect() *)

\* Up to `await DiscordWebSocket.from_client(...)`. FALSE if there is no
\* attempt because the shard belongs to a closed client.
UserAttempts(u, op, o) ==
    /\ CancelTask(o)
    /\ queue' = [queue EXCEPT ![Gen(o)] = Outdated(@, o)]
    \* Also the event that connect() has taken while it waits for the lock.
    /\ sup' = [g \in Gens |-> IF Is("PauseCutShort") /\ sup[g].pc = "lock" /\ sup[g].shard = o
                              THEN [sup[g] EXCEPT !.sid = 0] ELSE sup[g]]
    /\ IF ShardSees(o) /\ Is("OldShardSurvives")
       THEN user' = [user EXCEPT ![u] = UserDone] /\ UNCHANGED want
       ELSE /\ user' = [user EXCEPT ![u] = [UserNone EXCEPT !.pc = "attempt",
                                      !.op = op, !.shard = o, !.net = cur]]
            /\ want' = [want EXCEPT ![o] = TRUE]

\* What a call does once it may touch the shard, up to its first await.
UserActs(u, op, o) ==
    IF op # "connect" /\ IsOpen(o)
    THEN \* Shard.close(): cancel the worker, close the socket. That waits for
         \* the worker to end first, with the socket still open.
         /\ CancelTask(o)
         /\ want' = [want EXCEPT ![o] = (op = "reconnect")]
         \* Discord ends the session when the client closes it with 1000.
         /\ conn' = [conn EXCEPT ![o] = NewConn("identify")]
         /\ UNCHANGED <<queue, sup>>
         /\ sock' = IF Is("CancelledDisconnect")
                    THEN [sock EXCEPT ![o][ws[o]] = "closed"] ELSE sock
         /\ user' = [user EXCEPT ![u] = [UserNone EXCEPT !.op = op, !.shard = o,
                       !.pc = IF Is("CancelledDisconnect") THEN "disconnect" ELSE "shut"]]
    ELSE IF op = "disconnect" \/ (op = "connect" /\ IsOpen(o))
    THEN \* Nothing to do.
         /\ user' = [user EXCEPT ![u] = UserDone]
         /\ UNCHANGED <<task, work, sock, want, conn, queue, sup>>
    ELSE UserAttempts(u, op, o) /\ UNCHANGED <<sock, conn>>

UserCalls(u, op, o) ==
    /\ user[u].pc = "idle"
    /\ ws[o] # 0
    /\ IF Is("ConcurrentConnects") /\ op # "disconnect"
       THEN /\ user' = [user EXCEPT ![u] = [UserNone EXCEPT !.pc = "lock",
                                                     !.op = op, !.shard = o]]
            /\ UNCHANGED <<task, work, sock, want, conn, queue, sup>>
       ELSE UserActs(u, op, o)
    /\ UNCHANGED <<cur, ws, lock, closing, closer, cancelled>>

UserLocks(u) ==
    LET o == user[u].shard
    IN  /\ user[u].pc = "lock"
        /\ ~lock[o]
        /\ UserActs(u, user[u].op, o)
        /\ lock' = [lock EXCEPT ![o] = user'[u].pc # "done"]
        /\ UNCHANGED <<cur, ws, closing, closer, cancelled>>

UserShuts(u) ==
    LET o == user[u].shard
    IN  /\ user[u].pc = "shut"
        /\ sock' = [sock EXCEPT ![o][ws[o]] = "closed"]
        /\ user' = [user EXCEPT ![u].pc = "disconnect"]
        /\ UNCHANGED <<cur, sup, ws, conn, task, work, queue, want, lock,
                       closing, closer, cancelled>>

\* `await self.ws.close()` came back.
UserDisconnected(u) ==
    LET o == user[u].shard
    IN  /\ user[u].pc = "disconnect"
        /\ IF user[u].op = "disconnect"
           THEN /\ user' = [user EXCEPT ![u] = UserDone]
                /\ UNCHANGED <<task, work, want, lock, queue, sup>>
           ELSE /\ UserAttempts(u, "reconnect", o)
                /\ lock' = IF user'[u].pc = "done" THEN [lock EXCEPT ![o] = FALSE]
                           ELSE lock
        /\ UNCHANGED <<cur, ws, sock, conn, closing, closer, cancelled>>

\* A timeout around the call, for example. The attempt ends, and nobody
\* starts another one.
UserCancelled(u) ==
    LET o == user[u].shard
        holds == user[u].op # "disconnect" /\ user[u].pc # "lock"
    IN  /\ user[u].pc \in {"lock", "shut", "disconnect", "attempt", "backoff"}
        /\ user' = [user EXCEPT ![u] = UserDone]
        /\ lock' = IF holds THEN [lock EXCEPT ![o] = FALSE] ELSE lock
        /\ IF Is("CancelledCallLosesShard") /\ holds
           THEN Put(o, Event("reconnect", o, ws[o], ""))
           ELSE UNCHANGED queue
        /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, want, closing,
                       closer, cancelled>>

-----------------------------------------------------------------------------
(* AutoShardedClient.close() and clear() *)

\* The user calls close().
UserCloses ==
    /\ closing[cur] = "no"
    /\ closing' = [closing EXCEPT ![cur] = "voice"]
    /\ closer' = TRUE
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   cancelled>>

\* `async with client:` ends once connect() has.
ExitCloses ==
    /\ sup[cur].pc = "done"
    /\ closing[cur] = "no"
    /\ closing' = [closing EXCEPT ![cur] = "voice"]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   closer, cancelled>>

\* self.__shards: the newest object of each shard. Proposed: clear() empties it
\* once the client is closed.
InShards(o) ==
    /\ ws[o] # 0
    /\ IF Is("OldShardSurvives") THEN Gen(o) = cur
       ELSE \A p \in Objs : Id(p) = Id(o) /\ ws[p] # 0 => p <= o

\* The closing of opening g uses whatever client.__shards, client.http and
\* client.__queue are by then. After a clear(), those are the next opening's.

\* `await self._connection.close()` came back: close every shard there is.
CloseShards(g) ==
    /\ closing[g] = "voice"
    /\ closing' = [closing EXCEPT ![g] = "shards"]
    /\ sock' = [o \in Objs |-> IF InShards(o)
                               THEN [sock[o] EXCEPT ![ws[o]] = "closed"] ELSE sock[o]]
    /\ work' = [o \in Objs |-> IF InShards(o) /\ task[o] # 0
                               THEN [work[o] EXCEPT ![task[o]] = NoWork] ELSE work[o]]
    /\ task' = [o \in Objs |-> IF InShards(o) THEN 0 ELSE task[o]]
    /\ UNCHANGED <<cur, sup, ws, conn, queue, want, user, lock, closer, cancelled>>

\* ... or raised, from the user's Translator.unload(). As written, that is
\* also what happens if unload() awaits client.close().
CloseRaises ==
    /\ closing[cur] = "voice"
    /\ ~Is("CloseStopsOnError")
    /\ closing' = [closing EXCEPT ![cur] = "broken"]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   closer, cancelled>>

\* unload() awaits client.close(). Behind asyncio.shield, the closing task
\* would wait for itself. Fixed, that call returns at once.
CloseWaitsForItself ==
    /\ closing[cur] = "voice"
    /\ Is("CancelledCloseStopsHalfway")
    /\ ~Is("CloseWaitsForItself")
    /\ closing' = [closing EXCEPT ![cur] = "stuck"]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   closer, cancelled>>

\* The start of `await self.http.close()`. From here on every attempt fails.
CloseHttp(g) ==
    /\ closing[g] = "shards"
    /\ closing' = [closing EXCEPT ![g] = IF g = cur THEN "http" ELSE "late"]
    /\ sock' = [o \in Objs |-> [i \in Socks |->
                    IF sock[o][i] = "open" THEN "cut" ELSE sock[o][i]]]
    /\ UNCHANGED <<cur, sup, ws, conn, task, work, queue, want, user, lock,
                   closer, cancelled>>

\* It came back: wake connect() with a clean_close event.
CloseEnds ==
    /\ closing[cur] = "http"
    /\ closing' = [closing EXCEPT ![cur] = "done"]
    /\ closer' = FALSE
    /\ queue' = [queue EXCEPT ![cur] = Append(@, Event("clean_close", 0, 0, ""))]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, want, user, lock, cancelled>>

\* A timeout around the user's close() cancels the closing task itself.
CancelClose ==
    /\ closer
    /\ CloseRunning
    /\ closer' = FALSE
    /\ closing' = IF Is("CancelledCloseStopsHalfway") THEN closing
                  ELSE [closing EXCEPT ![cur] = "broken"]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   cancelled>>

\* The user calls clear() and start() after close() was called. As written, the
\* closing may still run, and then goes on in the reopened client. Fixed,
\* clear() raises until it has ended. Logging in makes a new queue. After the
\* closing, this works only with the gateway model's ReopenClosedConnector.
\* On a client that nobody closed, clear() changes nothing that is modeled.
\* Nothing reads the old queue once the old connect() has ended, nor how it
\* ended, nor the old `conn`. Forgetting them saves TLC a lot of states.
Reopens ==
    LET over == sup[cur].pc = "done"
    IN  /\ closing[cur] # "no"
        /\ Is("ClearDuringClose") => ~CloseRunning
        /\ cur < Openings
        /\ \A o \in Objs : SendsReturned(o)
        /\ cur' = cur + 1
        /\ told' = [told EXCEPT ![cur + 1] = count]
        /\ shown' = [i \in 1..N |-> "first"]
        /\ cached' = [i \in 1..N |-> "first"]
        /\ sup' = [sup EXCEPT ![cur + 1] = SupStarts(cur + 1, count),
                              ![cur] = IF over THEN SupDone("closed") ELSE @]
        /\ queue' = IF over THEN [queue EXCEPT ![cur] = <<>>] ELSE queue
        /\ conn' = IF over THEN [o \in Objs |-> NewConn("identify")] ELSE conn
        /\ UNCHANGED <<ws, sock, task, work, want, user, lock, closing, closer,
                       cancelled, count, changer, newest>>

-----------------------------------------------------------------------------
(* AutoShardedClient.change_presence() *)

\* `list(self.__shards.values())`. Each send can take a minute, because of the
\* limit on sending.
ChangeStarts(c) ==
    /\ changer[c].pc = "idle"
    /\ \/ \E o \in Objs : Gen(o) = cur /\ ws[o] # 0
                          /\ changer' = [changer EXCEPT ![c].pc = "send", ![c].todo = <<o>>]
       \/ /\ \E o \in Objs : Gen(o) = cur /\ ws[o] # 0
          /\ changer' = [changer EXCEPT ![c].pc = "send",
                            ![c].todo = SelectSeq([i \in 1..N |-> First(cur) + i - 1], LAMBDA o : ws[o] # 0)]
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled, count, told, shown, cached, newest>>

\* `guild.me` in the guilds of these shards. As written, in one go at the end.
Caches(c, ids) == cached' = [i \in 1..N |-> IF i \in ids THEN c ELSE cached[i]]
\* Nobody asks for it any more. Forgetting it saves TLC a lot of states.
Forgotten(c, o) == newest' = [newest EXCEPT ![o] = IF \E d \in Changers \ {c} : WroteTo(d, o) THEN @ ELSE "first"]
\* The send failed, so the one before it is the last one again.
Failed(c, o) == newest' = [newest EXCEPT ![o] = IF @ = c /\ \E d \in Changers \ {c} : WroteTo(d, o)
                                               THEN CHOOSE d \in Changers \ {c} : WroteTo(d, o) ELSE @]
ChangeOver(c) == changer' = [changer EXCEPT ![c] = ChangeDone]

\* The send has its turn: the presence of the next shard goes to the socket.
\* Either Discord gets it at once, or it is "stuck" behind others because the
\* network is slow.
ChangeWrites(c, at) ==
    LET o == Head(changer[c].todo)
    IN  /\ changer[c].pc = "send"
        /\ sock[o][ws[o]] = "open" /\ conn[o].logged
        /\ at = "arrived" => \A d \in Changers : WroteTo(d, o) /\ changer[d].sid = ws[o] => changer[d].at # "stuck"
        /\ changer' = [changer EXCEPT ![c].pc = "sent", ![c].at = at, ![c].sid = ws[o]]
        /\ newest' = [newest EXCEPT ![o] = c]
        /\ shown' = IF at = "arrived" THEN [shown EXCEPT ![Id(o)] = c] ELSE shown
        /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                       closing, closer, cancelled, count, told, cached>>

\* Discord gets it later, in the order of writing.
Arrives(c) ==
    LET o == Head(changer[c].todo)
    IN  /\ changer[c].pc = "sent" /\ changer[c].at = "stuck"
        /\ sock[o][changer[c].sid] = "open"
        /\ newest[o] = c => \A d \in Changers \ {c} :
                             WroteTo(d, o) /\ changer[d].sid = changer[c].sid => changer[d].at # "stuck"
        /\ changer' = [changer EXCEPT ![c].at = "arrived"]
        /\ shown' = [shown EXCEPT ![Id(o)] = c]
        /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                       closing, closer, cancelled, count, told, cached, newest>>

\* `await socket.send_str()` came back. aiohttp waits there now and then until
\* its buffer is empty, and a later send need not do so. If the connection was
\* closed meanwhile, it can come back without an error, long after that.
ChangeReturns(c) ==
    LET o == Head(changer[c].todo)
        mine == ws[o] = changer[c].sid /\ Gen(o) = cur
        sent == changer[c].sent \cup {Id(o)}
        last == Len(changer[c].todo) = 1
        \* A later one that is still being sent can fail, and then this is the last one.
        skip == \/ Is("OvertakenPresence") /\ mine /\ newest[o] # c /\ ~WroteTo(newest[o], o)
                \/ Is("PresenceOfOldConnection") /\ ~mine
    IN  /\ changer[c].pc = "sent"
        /\ changer[c].at = "arrived" \/ ~mine
        /\ IF Is("LatePresence") THEN IF skip THEN UNCHANGED cached ELSE Caches(c, {Id(o)})
           ELSE IF last THEN Caches(c, sent) ELSE UNCHANGED cached
        /\ IF last THEN ChangeOver(c)
           ELSE changer' = [changer EXCEPT ![c] = [ChangeNone EXCEPT !.pc = "send", !.todo = Tail(changer[c].todo),
                                                     !.sent = IF Is("LatePresence") THEN @ ELSE sent]]
        /\ Forgotten(c, o)
        /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                       closing, closer, cancelled, count, told, shown>>

\* The shard is down, or the caller is cancelled before the presence is written.
\* As written, the shards before it are still written down, whatever happened to
\* the client meanwhile.
ChangeStops(c) ==
    /\ \/ changer[c].pc = "send"
       \/ changer[c].pc = "sent" /\ changer[c].at = "stuck"
          /\ sock[Head(changer[c].todo)][changer[c].sid] # "open"
    /\ IF Is("LatePresence") THEN UNCHANGED cached ELSE Caches(c, changer[c].sent)
    /\ ChangeOver(c)
    /\ LET o == Head(changer[c].todo) IN
       IF changer[c].pc = "sent" /\ \E d \in Changers \ {c} : WroteTo(d, o) THEN Failed(c, o) ELSE Forgotten(c, o)
    /\ UNCHANGED <<cur, sup, ws, sock, conn, task, work, queue, want, user, lock,
                   closing, closer, cancelled, count, told, shown>>

-----------------------------------------------------------------------------
Attempts(a, o) ==
    \/ AttemptOk(a, o)
    \/ AttemptErrors(a, o)
    \/ \E asked \in BOOLEAN : AttemptDropped(a, o, asked)
    \/ AttemptAfterClose(a, o)
    \/ AttemptBackoffEnds(a, o)

SupStep(g) ==
    \/ (\E number \in 1..N : Discovered(g, number)) \/ DiscoveryFails(g)
    \/ /\ \/ LaunchOk(g) \/ LaunchRetries(g) \/ \E asked \in BOOLEAN : LaunchFails(g, asked)
          \/ SupTakesEvent(g) \/ SupStopsWaiting(g) \/ SupClosed(g) \/ SupWaited(g)
          \/ \E o \in Objs : Attempts(<<"sup", g>>, o)
       /\ UNCHANGED extra
    \/ \E o \in Objs : AttemptFallsBack(<<"sup", g>>, o)
UserStep(u) ==
    \/ /\ \/ UserShuts(u) \/ UserDisconnected(u)
          \/ \E o \in Objs : Attempts(<<"user", u>>, o)
       /\ UNCHANGED extra
    \/ \E o \in Objs : AttemptFallsBack(<<"user", u>>, o)
CloseStep ==
    /\ \/ \E g \in Gens : CloseShards(g) \/ CloseHttp(g)
       \/ CloseRaises \/ CloseWaitsForItself \/ CloseEnds
    /\ UNCHANGED extra

Failures == {"lost", "asked", "invalid", "error", "fatal"}

Next ==
    \/ \E g \in Gens : SupStep(g)
    \/ \E u \in Users : UserStep(u)
    \/ \E o \in Objs : LogsIn(o)
    \/ \E c \in Changers :
          \/ ChangeStarts(c) \/ ChangeWrites(c, "arrived") \/ ChangeWrites(c, "stuck") \/ Arrives(c)
          \/ ChangeReturns(c) \/ ChangeStops(c)
    \/ CloseStep \/ Reopens
    \/ /\ \/ \E g \in Gens : SupLocks(g) \/ CancelConnect(g)
          \/ \E u \in Users :
                \/ UserLocks(u) \/ UserCancelled(u)
                \/ \E o \in Objs, op \in {"disconnect", "connect", "reconnect"} :
                      UserCalls(u, op, o)
          \/ \E o \in Objs, w \in Slots :
                \/ \E type \in Failures, left \in BOOLEAN : SocketFails(o, w, type, left)
                \/ SocketGone(o, w) \/ WorkerLoops(o, w) \/ BackoffEnds(o, w)
          \/ \E o \in Objs, i \in Socks : HeartbeatTimeout(o, i)
          \/ UserCloses \/ ExitCloses \/ CancelClose
       /\ UNCHANGED extra

(***************************************************************************)
(* Fairness: what has to happen sooner or later.                           *)
(* - A task that can run, runs. Sleeps end. An attempt ends, one way or    *)
(*   the other: from_client() has a 60 second timeout.                     *)
(* - A lock is handed out in turn, as asyncio.Lock does.                   *)
(* - A launch that is retried forever succeeds in the end. So does an      *)
(*   attempt for a healthy shard, unless it goes to a dead resume URL, and *)
(*   a healthy shard that connects again and again is logged in.           *)
(*   Nothing is assumed about the other shards.                            *)
(* Sockets need not fail, users need not call, and nobody needs to close.  *)
(***************************************************************************)
TasksRun ==
    /\ \A g \in Gens : WF_vars(SupStep(g))
    /\ \A o \in Objs : /\ WF_vars((\E w \in Slots : SocketGone(o, w) \/ BackoffEnds(o, w)) /\ UNCHANGED extra)
                       /\ Id(o) \in Healthy =>
                            /\ SF_vars((\E a \in Callers : AttemptOk(a, o)) /\ UNCHANGED extra)
                            /\ SF_vars(LogsIn(o))
    /\ WF_vars((ExitCloses /\ UNCHANGED extra) \/ CloseStep)
UserCallsRun == \A u \in Users : WF_vars(UserStep(u))
LocksInTurn == /\ \A g \in Gens : SF_vars(SupLocks(g) /\ UNCHANGED extra)
               /\ \A u \in Users : SF_vars(UserLocks(u) /\ UNCHANGED extra)
LaunchSucceeds == \A g \in Gens : SF_vars(LaunchOk(g) /\ UNCHANGED extra)
Fairness == TasksRun /\ UserCallsRun /\ LocksInTurn /\ LaunchSucceeds

Spec == Init /\ [][Next]_vars /\ Fairness

\* Two wrong worlds, which show that LaunchFinishes and UserCallsEnd can fail.
SpecLaunchNeverSucceeds == Init /\ [][Next]_vars /\ TasksRun /\ UserCallsRun /\ LocksInTurn
SpecLockNeverComes == Init /\ [][Next]_vars /\ TasksRun /\ UserCallsRun /\ LaunchSucceeds

\* A harsher world, where a call on a shard may stop forever in the middle. The
\* 60 seconds that an attempt can take are long for a client that is closed.
SpecUserCallsHang == Init /\ [][Next]_vars /\ TasksRun /\ LocksInTurn /\ LaunchSucceeds

\* User tasks are interchangeable. Only used where no liveness is checked.
Symmetry == Permutations(Users)

-----------------------------------------------------------------------------
(* Safety *)

\* The shard is connected and logged in, and its worker reads the connection.
Up(o) == /\ IsOpen(o)
         /\ conn[o].logged
         /\ \E w \in Slots : work[o][w] = Reading(ws[o])

\* What a record can hold, field by field. An action that writes a misspelled
\* value breaks this, also where nothing else would notice.
SupTypes == [pc    : {"none", "discover", "launch", "launch_sleep", "get", "lock", "attempt",
                      "backoff", "close", "wait", "done"},
             shard : {0} \cup Objs,
             kind  : {"", "reconnect", "reidentify", "resume", "identify"},
             dial  : {"", "identify", "default", "url"},
             sid   : {0} \cup Socks,
             net   : {0} \cup Gens,
             depth : 0..MaxDepth,
             then  : {"", "reconnect", "resume", "twice"},
             why   : {"", "closed", "cancelled", "fatal", "lost", "hidden",
                      "internal", "unwanted", "cut", "refused"}]
UserTypes == [pc    : {"idle", "lock", "shut", "disconnect", "attempt", "backoff", "done"},
              op    : {"", "disconnect", "connect", "reconnect"},
              shard : {0} \cup Objs,
              net   : {0} \cup Gens,
              then  : {"", "reconnect", "resume"}]
WorkTypes == [pc   : {"none", "read", "backoff"},
              sid  : {0} \cup Socks,
              then : {"", "reconnect", "resume", "identify"}]
ConnTypes == [logged : BOOLEAN, session : BOOLEAN, gate : {"default", "url"}, fallback : BOOLEAN]
EventRecords == [type  : EventTypes,
                 shard : {0} \cup Objs,
                 sid   : {0} \cup Socks,
                 why   : {"", "fatal", "lost", "internal", "rushed", "unwanted"}]

TypeOK ==
    /\ cur \in Gens
    /\ sup \in [Gens -> SupTypes]
    /\ ws \in [Objs -> {0} \cup Socks]
    /\ sock \in [Objs -> [Socks -> SockStates]]
    /\ conn \in [Objs -> ConnTypes]
    /\ task \in [Objs -> {0} \cup Slots]
    /\ work \in [Objs -> [Slots -> WorkTypes]]
    /\ DOMAIN queue = Gens
    /\ \A g \in Gens : \A q \in 1..Len(queue[g]) : queue[g][q] \in EventRecords
    /\ want \in [Objs -> BOOLEAN]
    /\ user \in [Users -> UserTypes]
    /\ lock \in [Objs -> BOOLEAN]
    /\ closing \in [Gens -> {"no", "voice", "shards", "http", "done", "late", "broken", "stuck"}]
    /\ closer \in BOOLEAN
    /\ cancelled \in {0} \cup Gens
    /\ count \in 0..N
    /\ told \in [Gens -> 0..N]
    /\ \A c \in Changers : /\ changer[c].pc \in {"idle", "send", "sent", "done"}
                            /\ changer[c].sent \subseteq 1..N
                            /\ changer[c].at \in {"", "arrived", "stuck"}
                            /\ changer[c].sid \in {0} \cup Socks
    /\ shown \in [1..N -> {"first"} \cup Changers]
    /\ cached \in [1..N -> {"first"} \cup Changers]
    /\ newest \in [Objs -> {"first"} \cup Changers]

\* The bounds never get in the way: there is always a free id and slot.
BoundsAreEnough == \A o \in Objs : FreeSocks(o) # {} /\ FreeSlots(o) # {}

OneSocketPerShard ==
    \A s \in 1..N :
        Cardinality({x \in Objs \X Socks : Id(x[1]) = s /\ sock[x[1]][x[2]] = "open"}) <= 1

OneWorkerPerShard ==
    \A o \in Objs : Cardinality({w \in Slots : work[o][w].pc # "none"}) <= 1

\* An open socket has a reader, unless the client is closing.
NoOrphans ==
    \A o \in Objs, i \in Socks :
        sock[o][i] = "open" =>
            \/ \E w \in Slots : work[o][w] = Reading(i)
            \/ closing[Gen(o)] # "no"
            \/ \E u \in Users : user[u].pc = "shut" /\ user[u].shard = o

\* connect() only raises what Discord or the user caused.
NoSelfInflictedStop == \A g \in Gens : sup[g].pc \in {"close", "done"} => sup[g].why # "internal"

\* ... and when it stops for a lost connection, it says so.
NoHiddenError == \A g \in Gens : sup[g].why # "hidden"

\* connect() doesn't call close() on a client that is being closed.
CloseCalledOnce == \A g \in Gens : sup[g].then # "twice"

\* When connect() returns, the client is closed, and clear() can follow.
ReturnMeansClosed ==
    \A g \in Gens : sup[g].pc = "done" /\ sup[g].why = "closed" => ~Closes(g)

DisconnectSticks ==
    \A o \in Objs : ~want[o] =>
        \A i \in Socks : sock[o][i] # "open" \/ \E u \in Users : user[u].pc = "shut"

InQueue(why) == \E g \in Gens : \E q \in 1..Len(queue[g]) : queue[g][q].why = why
FailuresArePaced == ~InQueue("rushed") /\ \A g \in Gens : sup[g].why # "cut"
ReconnectFalseHolds == ~InQueue("unwanted") /\ \A g \in Gens : sup[g].why # "unwanted"

\* A session is given up only when Discord says so, or when the user closes the
\* connection. No attempt starts a new one while there is one to resume.
SessionsAreKept ==
    \A a \in Callers : CallerPc(a) = "attempt" /\ Dial(a) = "identify"
                      => ~conn[CallerShard(a)].session

\* A shard that is up knows its resume URL, so its next RESUME goes there.
ResumeUrlIsKept == \A o \in Objs : Up(o) => Gate(conn[o]) = "url"

ResumeHasSession ==
    \A g \in Gens : sup[g].dial \in {"url", "default"} => conn[sup[g].shard].session

\* The supervisor doesn't sleep for one shard while another needs it, nor
\* after close() is done.
NobodyWaitsForAnothersBackoff ==
    \A g \in Gens : sup[g].pc = "backoff" =>
        /\ closing[g] # "done"
        /\ \A q \in 1..Len(queue[g]) : queue[g][q].shard \in {0, sup[g].shard}

\* What is left of an opening doesn't touch the next one.
OldConnectIsQuiet ==
    \A g \in Gens : sup[g].pc \notin {"none", "done"} => sup[g].net <= g
OldShardIsQuiet ==
    \A u \in Users : user[u].shard # 0 => user[u].net <= Gen(user[u].shard)

\* A client that nobody closed keeps its HTTP session, and close() is the only
\* one to touch its shards: the closing of the opening before is over.
OpenClientWorks == closing[cur] = "no" => ~HttpClosed(cur)

\* The client finds the shard of a guild with its shard_count. So that has to be
\* the number of shards that were launched.
CountIsLaunched == told[cur] # 0 => count = told[cur]
\* Only Discovered changes the number. So once Discord has said one and no
\* connect() waits for another, it stays. Discovery.cfg stops there.
CountCanChange == count = 0 \/ \E g \in Gens : sup[g].pc = "discover"

\* Once nobody is changing the presence, `guild.me` shows what Discord has. Before READY nobody knows which session that will be.
PresenceIsCurrent ==
    (\A c \in Changers : changer[c].pc \in {"idle", "done"}) =>
        \A o \in Objs : Gen(o) = cur /\ ~conn[o].fallback => cached[Id(o)] = shown[Id(o)]

Quiet(g) == /\ sup[g].pc = "done"
            /\ \A u \in Users : user[u].pc \in {"idle", "done"}
            /\ \A o \in Objs, w \in Slots : Gen(o) = g => work[o][w].pc = "none"
NothingLeftOpen ==
    \A g \in Gens : closing[g] = "done" /\ Quiet(g) =>
        \A o \in Objs, i \in Socks : Gen(o) = g => sock[o][i] = "closed"

(* Liveness *)

Stopping(g) == closing[g] # "no" \/ sup[g].pc = "done"

LaunchFinishes == <>(Stopping(1) \/ \A o \in Objs : Gen(o) = 1 => ws[o] # 0)

ShardsComeBack ==
    \A o \in Objs : Id(o) \in Healthy =>
        ((ws[o] # 0 /\ want[o] /\ ~Up(o)) ~> (Up(o) \/ ~want[o] \/ Stopping(Gen(o))))

FatalErrorsEndConnect ==
    \A g \in Gens :
        (\E q \in 1..Len(queue[g]) : queue[g][q].why = "fatal") ~> (sup[g].pc = "done")

CancelEndsConnect == \A g \in Gens : (cancelled = g) ~> (sup[g].pc = "done")

CloseEndsConnect == \A g \in Gens : (closing[g] # "no") ~> (sup[g].pc = "done")

CloseFinishes == \A g \in Gens : (closing[g] # "no") ~> (closing[g] = "done")

UserCallsEnd == \A u \in Users : (user[u].pc # "idle") ~> (user[u].pc = "done")
=============================================================================
