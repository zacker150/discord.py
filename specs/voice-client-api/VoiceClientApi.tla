--------------------------- MODULE VoiceClientApi ---------------------------
(***************************************************************************)
(* discord.py's voice clients, as a program that uses them sees them:      *)
(* connect(), move_to(), disconnect() and Client.close(), called by        *)
(* several tasks at once and cancelled at any time, for one guild.         *)
(*                                                                         *)
(* One event loop runs all of it, so a step of this model is what the      *)
(* library does between two awaits that really suspend.                    *)
(*                                                                         *)
(* All state is in one record, s, because most steps are a few functions   *)
(* of the library run one after the other. Operators named after a         *)
(* function take a state and return the next one, or a set of them.        *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS
    N,          \* Voice clients that can exist. A dead one is reused.
    Tasks,      \* User tasks: 1..n
    MaxOps,     \* Calls to the library, in total.
    MaxFaults,  \* Faults in total, not counting those in Endless.
    Ops,        \* What tasks call: "connect", "move", "disconnect", "close"
    (* What can go wrong:
         "cancel"  a task is cancelled while it waits for the library
         "kick"    a moderator disconnects the bot
         "move"    a moderator moves the bot to the other channel
         "mute"    a moderator mutes the bot, which tells it its channel again
         "drop"    the network closes a voice websocket
         "reject"  the voice server closes a handshake (ConnectionClosed)
         "final"   it does so with a code that forbids reconnecting
         "refuse"  another error: the gateway can't send a join or a move, or
                   the voice server can't be reached or doesn't answer
         "ignore"  Discord ignores a join or a move, as for a channel that the bot may not connect to.
                   If the bot isn't in voice, a full channel is the same. If it is, Discord takes it out
                   of voice, which is a "kick" right after an ignored move.
         "barred"  Discord ignores every request for channel 2. This one doesn't count as a fault.
         "server"  the bot gets another voice server in the same channel
         "drain"   a send to the gateway writes its message, but returns only
                   after the answers have arrived
         "session" Discord ends the gateway session, which takes the bot out of voice
         "removed" the client's channel isn't in the new session
         "clear"   the program calls Client.clear() while the client is connected
         "limit"   the library has sent as much as it may for now, so a join or a move waits
                   in the send queue of the gateway
         "hang"    the voice server takes the connection, and then doesn't answer *)
    Faults,
    Endless,    \* Faults that never stop.
    Reconnect,  \* connect(reconnect=...)
    (* The two events of a join or a move, which Discord promises no order for:
         "state"   the state event comes first
         "either"  the server event can come first, too
         "any"     and events of the next move can come between them. Events of one
                   kind stay in order, and none passes a leave.
         "pass"    and server events can pass leaves. Only a leave passes no server
                   event. *)
    Order,
    Fixed       \* Bugs treated as fixed: see the README.

AllBugs == {"cancel", "restart", "joining", "handler", "force", "evict", "stale",
            "swallow", "oldpython", "silent", "movestate", "arrive",
            "pending", "gone", "clock", "late", "early", "shutdown", "rejoin",
            "halves", "older", "wiped", "codes",
            "kept", "anew", "deaf", "outlast", "target", "guild", "persist",
            "cleared", "overlap", "deadline", "unsent", "surviving", "opening", "overtaken", "once", "own"}

ASSUME /\ Fixed \subseteq AllBugs /\ Endless \subseteq Faults
       /\ Reconnect \in BOOLEAN /\ 0 \notin Tasks
       /\ Order \in {"state", "either", "any", "pass"}

VARIABLE s

Clients == 1..N
Channels == {1, 2}
Fix(bug) == bug \in Fixed

(* s.owner, s.place   the client whose join Discord serves, and the channel it
                      has the bot in. Both 0 if the bot isn't in voice.
   s.fresh            the client that knows the current voice server's token
   s.last             the task whose move_to put the bot there, or 0
   s.asked            the task whose move_to asked for something last, or 0
   s.ignored          Discord has ignored that request
   s.ev               voice events on their way from Discord, in order
   s.reg              the guild's entry in ConnectionState._voice_clients, or 0
   s.k[c]             a voice client; see Client
   s.u[t]             a user task; see Task
   s.closing          Client.close() has been called.  s.exited: it's done.
   s.reads            somebody still reads the gateway
   s.ops, s.faults    how many there have been
   s.crossed          a request and an event passed each other; see NoStaleKick
   s.swap             1 if the bot has got another voice server in the same channel,
                      2 if that was mixed up with a move, or if a client may take the
                      server event of an earlier client for its own; see HonestMove
   s.gw               the gateway: "up", "silent" (its session is over, and the library
                      hasn't noticed), "away" (it has), or "login" (READY has come, and
                      the guild hasn't)
   s.ghost            the channel in which Discord still has the bot because of a session
                      that is over, or 0
   s.want             the channel that the program asked for last, or 0 if that call failed
   s.cached           the guild is in the cache
   s.closer           the task that called Client.close(), or 0
   s.line             the tasks that wait in move_to(), the latest last. Without those that a
                      later move_to() has overruled, because it took the bot elsewhere
   s.bad              what has gone wrong; see the properties *)

(* An event: 1 or 2 is a VOICE_STATE_UPDATE with that channel after a join or a move,
   and Same(1) or Same(2) one that changes nothing. Server is the VOICE_SERVER_UPDATE
   of a join or a move, and Swap that of another voice server in the same channel. The
   library can't tell Server from Swap, or 1 from Same(1). Asked(c) and Kicked(c) are a VOICE_STATE_UPDATE
   without a channel, because client c left or because a moderator did it. Ghosts is one
   because Discord has noticed that an old session is over. *)
Server == 3
Swap == 4
Same(ch) == 4 + ch
Asked(c) == 10 + c
Kicked(c) == 20 + c
Ghosts == 30
IsLeave(e) == e > 10

(* A VoiceConnectionState and its VoiceClient:
   st     _state: "disc" disconnected, "guild" set_guild_voice_state, "gotS"
          got_voice_state_update, "gotV" got_voice_server_update, "both"
          got_both_voice_updates, "ws" every later one, "conn" connected
   chan   VoiceClient.channel
   conf   the channel that Discord last told it of, or that of its connect(). With the "own" fix, chan is the same. This is
          for checking that, see Unwanted, and it's 0 without that fix
   drv    what the task that runs the connection is doing; see Drivers
   role   that task is the _connector or the _runner
   res    how the _connector ended: "none" (it hasn't), "ok", "error", "timeout"
   ws     its websocket: "none" (or closed by us), "open", "c14" (closed with
          4014) or "c06" (closed with another code)
   due    _expecting_disconnect: it expects to hear of a leave
   told   _disconnected is set
   heard  session_id is set: Discord has told it of a channel
   req    the channel the last move_to() asked for since the client last left, 0 if
          there was none, or Unsure if Discord may not have got that request
          (_requested_channel_id, which the "pending" fix adds)
   at     the channel Discord last told it of, 0 if none. This and the next four are
          VoiceEvents, which the "halves" fix adds.
   bal    voice servers minus channels that Discord has told it of, without old
   srv    voice servers that came without a channel, as of the last move_to()
   old    the same for those from before it last left
   pre    for each leave of its own that it hasn't heard of, <<n>> if it has asked to join
          since: n is the servers from before that join minus the channels until now.
          <<>> if it hasn't.
   mis    the last move_to() took the first half of a move for a new voice server;
          see NoFalseTimeout
   ban    Discord has refused it with a final code; see HeedsRefusal
   out    the gateway session was replaced, and it hasn't asked to join again (_out_of_voice)
   lost   and the guild of the new session hasn't come (_awaits_guild)
   hold   its next join waits for the gateway: every join but the first attempt of connect()
   asked  it may have asked to join in this gateway session (_asked_to_join, which the "unsent"
          fix adds)
   to     the channel of the join that waits in the send queue, or 0
   fol    the task whose move_to() its last join was for (_followed), or 0
   goal   the same for the join that waits in the send queue. Until that one is written, Discord can't have ignored it
   over   somebody has called disconnect(cleanup=True) on it (_closed, which
          the fixes add)
   gone   its cleanup is done (_cleaned_up)
   hs     event handlers waiting for a websocket to close: "restart" the
          connection, "setV" the state, or "clean" up *)
Client(ch) ==
    [st |-> "disc", chan |-> ch, conf |-> IF Fix("own") THEN ch ELSE 0, drv |-> "join", role |-> "conn", res |-> "none",
     ws |-> "none", due |-> FALSE, told |-> FALSE, heard |-> FALSE,
     req |-> 0, at |-> 0, bal |-> 0, srv |-> 0, old |-> 0, pre |-> <<>>,
     mis |-> FALSE, ban |-> FALSE, out |-> FALSE, lost |-> FALSE, hold |-> FALSE, asked |-> FALSE, to |-> 0, fol |-> 0, goal |-> 0, over |-> FALSE, gone |-> FALSE, hs |-> {}]
Unsure == 3
Unused == [Client(1) EXCEPT !.drv = "none", !.gone = TRUE, !.over = TRUE]

(* Drivers:
     none    no such task
     join    about to send a join. The task may not have started yet.
     queued  the join waits in the send queue of the gateway ("limit")
     sent    the join is written, but the send hasn't returned ("drain")
     wait    _wait_for_state(got_both_voice_updates)
     open    _connect_websocket
     shake   _handshake_websocket
     held    rejected. It waits for the gateway, to leave.
     back    rejected. It has left, and sleeps for 1 to 7 s.
     refused rejected with 4014 or 4022. It waits for the events of a move.
     poll    the runner polls the websocket
     newsrv  _wait_for_new_server
     fopen, fshake   _follow_to_new_server
     stuck   it waits for a voice server that doesn't answer, without a timeout of its own ("hang").
             aiohttp gives up after 5 minutes. The model takes that for never.
     lost    _reconnect_until_connected sleeps
     left    ... and has written its leave, but the send hasn't returned
     fclose  it called disconnect(), which closes the websocket *)
Drivers == {"none", "join", "queued", "stuck", "sent", "wait", "open", "shake", "held", "back", "refused",
            "poll", "newsrv", "fopen", "fshake", "lost", "left", "fclose"}

(* pc: idle; conn waits for connect(); mqueue for its turn to send a move; mwait for a move; dclose and dwait for
   disconnect() to close the websocket and to hear that it left. djoin waits
   for a disconnect() that somebody else has called.
   exc: a CancelledError is on its way up while disconnect() finishes.
   tmo: the move has a timeout.  late: that has passed.  prev: the state it goes back to. *)
Idle == [pc |-> "idle", c |-> 0, ch |-> 0, exc |-> FALSE, tmo |-> FALSE, late |-> FALSE, prev |-> "disc"]

Init == s = [owner |-> 0, place |-> 0, fresh |-> 0, last |-> 0, asked |-> 0,
             ignored |-> FALSE, ev |-> <<>>, reg |-> 0,
             k |-> [c \in Clients |-> Unused], u |-> [t \in Tasks |-> Idle],
             closing |-> FALSE, exited |-> FALSE, reads |-> TRUE,
             gw |-> "up", ghost |-> 0, want |-> 0, cached |-> TRUE, closer |-> 0, line |-> <<>>,
             ops |-> 0, faults |-> 0, crossed |-> FALSE, swap |-> 0, bad |-> {}]

K(z, c, r) == [z EXCEPT !.k[c] = r]
Say(z, cond, what) == IF cond THEN [z EXCEPT !.bad = @ \cup {what}] ELSE z
Pending(ev) == \E i \in 1..Len(ev) : ev[i] \in {Server, Swap}
Max(a, b) == IF a > b THEN a ELSE b
Min(a, b) == IF a < b THEN a ELSE b
\* Every event that is going to arrive has. Timeouts are much longer than that takes, and
\* longer than the library takes to notice that the gateway is gone.
Quiet(z) == (z.ev = <<>> /\ z.gw # "silent") \/ ~z.reads
Reaches(z) == z.gw \in {"up", "login"}  \* What the library sends gets to Discord.
Away(z, c) == z.gw = "away" \/ z.k[c].lost  \* A join has to wait.
Connecting(z, c) == \E t \in Tasks : z.u[t].pc = "conn" /\ z.u[t].c = c
\* The move_to() calls on client c whose requests wait in the send queue, and those that decide where it joins.
Queued(z, c) == {t \in Tasks : z.u[t].pc = "mqueue" /\ z.u[t].c = c}
Line(z, c) == SelectSeq(z.line, LAMBDA t : z.u[t].c = c)
Last(seq) == seq[Len(seq)]
Can(f) == f \in Faults /\ (f \in Endless \/ s.faults < MaxFaults)
Hurt(z, f) == IF f \in Endless THEN z ELSE [z EXCEPT !.faults = @ + 1]

-----------------------------------------------------------------------------
(* Discord *)

EndSocket(z, c, how) == IF c # 0 /\ z.k[c].ws = "open" THEN [z EXCEPT !.k[c].ws = how] ELSE z

Out(z, event) ==
    IF z.owner = 0 THEN z
    ELSE [EndSocket(z, z.owner, "c14") EXCEPT
            !.owner = 0, !.place = 0, !.fresh = 0, !.last = 0, !.ev = Append(@, event)]

\* The ways to put event e behind all events of its kind, and behind all leaves unless it passes them.
Put(ev, kind, e, passes) ==
    LET behind == {i \in 1..Len(ev) : ev[i] \in kind \/ (IsLeave(ev[i]) /\ ~passes)} IN
    {SubSeq(ev, 1, i) \o <<e>> \o SubSeq(ev, i + 1, Len(ev)) :
        i \in {j \in 0..Len(ev) : \A b \in behind : b <= j}}

Both(ev, ch) ==
    CASE Order = "state" -> {ev \o <<ch, Server>>}
      [] Order = "either" -> {ev \o <<ch, Server>>, ev \o <<Server, ch>>}
      [] OTHER -> UNION {Put(w, {Server, Swap}, Server, Order = "pass") :
                            w \in Put(ev, {1, 2, Same(1), Same(2)}, ch, FALSE)}

(* Discord may close the old websocket after a move, or leave that to the client.
   Joining the channel it's already in changes nothing, so there's no new server.
   If Discord still has the bot in voice because of an old session, a join takes the call over:
   the end of that session brings nothing then. This was measured, see discord-behaviour.md. *)
In(z, c, ch, t) ==
    LET w(ev) == [z EXCEPT !.owner = c, !.place = ch, !.fresh = 0, !.last = t, !.ev = ev, !.ghost = 0] IN
    IF ~Reaches(z) THEN {z}
    ELSE IF "barred" \in Faults /\ ch = 2 THEN {[z EXCEPT !.ignored = TRUE]}
    ELSE IF z.owner = c /\ z.place = ch THEN {[z EXCEPT !.last = t, !.ev = Append(@, Same(ch))]}
    ELSE IF z.owner = c THEN UNION {{w(ev), EndSocket(w(ev), c, "c14")} : ev \in Both(z.ev, ch)}
    ELSE {EndSocket(w(ev), z.owner, "c14") : ev \in Both(z.ev, ch)}

-----------------------------------------------------------------------------
(* Parts of VoiceConnectionState *)

\* change_voice_state(channel=None), and what _voice_disconnect does around it. A client whose session was replaced isn't
\* in voice, so it sends nothing. "pointless": it can't have asked to join. "zombie": it says nothing, though the request of a
\* move_to() that waits in the send queue will bring the bot into voice.
Leave(z, c, records) ==
    LET k == z.k[c]
        w == Say(Say([z EXCEPT !.crossed = @ \/ z.ev # <<>>], z.owner \notin {0, c}, "evict"), ~k.asked, "pointless")
        \* If it can't be sent, there is nothing to wait for.
        fails == z.gw = "away"
        out(y, e) == IF ~Reaches(y) THEN y
                     ELSE IF y.ghost # 0 THEN y ELSE Out(y, e) IN  \* Only the session that joined can leave.
    IF k.out \/ (Fix("unsent") /\ ~k.asked)
    THEN K(Say(z, ~k.out /\ Queued(z, c) # {}, "zombie"), c, [k EXCEPT !.st = "disc", !.req = IF Fix("pending") THEN 0 ELSE @])
    ELSE out(K(w, c, [k EXCEPT !.st = "disc", !.due = ~fails /\ (records \/ @),
                          !.told = (~records /\ @) \/ (fails /\ k.over),
                          !.req = IF Fix("pending") THEN 0 ELSE @,
                          !.pre = IF ~Fix("wiped") \/ (@ # <<>> /\ @[Len(@)] = <<>>) THEN @
                                  ELSE Append(@, <<>>)]), Asked(c))

(* disconnect(cleanup=True) up to its first await. A task that isn't c's own stops
   c's runner. The "joining" fix stops its connector too. *)
Begin(z, c, own) ==
    LET k == z.k[c]
        stops == ~own /\ (Fix("joining") \/ k.role = "run")
        r == [k EXCEPT !.over = TRUE,
                       !.drv = IF stops THEN "none" ELSE @, !.to = IF stops THEN 0 ELSE @, !.goal = IF stops THEN 0 ELSE @,
                       !.res = IF stops /\ k.role = "conn" /\ @ = "none" THEN "error" ELSE @]
    IN Leave(K(z, c, r), c, TRUE)

\* The rest of disconnect(), and VoiceProtocol.cleanup().
Finish(z, c) ==
    LET w == K(z, c, [z.k[c] EXCEPT !.st = "disc", !.gone = TRUE, !.ws = "none"]) IN
    IF Fix("evict") THEN [w EXCEPT !.reg = IF @ = c THEN 0 ELSE @]
    ELSE [Say(w, z.reg \notin {0, c}, "evict") EXCEPT !.reg = 0]

\* With the "evict" fix, disconnect() does nothing on a client that has been closed.
Done(z, c) == Fix("evict") /\ z.k[c].over

IsOpen(z, c) == z.k[c].ws = "open"   \* Closing it takes a while.
\* disconnect(wait=True) has something to wait for.
Waits(z, c) == z.reg = c /\ ~z.k[c].told /\ ~z.k[c].out /\ (Fix("unsent") => z.k[c].asked) /\ ~(Fix("shutdown") /\ z.closing)

\* The connector or the runner disconnects by itself.
OwnFinish(z, c, res) ==
    K(Finish(z, c), c, [Finish(z, c).k[c] EXCEPT !.drv = "none", !.res = res])
OwnDisconnect(z, c, res) ==
    LET w == Begin(z, c, TRUE) IN
    IF Done(z, c) THEN K(z, c, [z.k[c] EXCEPT !.drv = "none", !.res = res])
    ELSE IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.drv = "fclose", !.res = res, !.ws = "none"])
    ELSE OwnFinish(w, c, res)

(* What _inner_connect or _connect raised ends connect(), but not the runner. A client that
   was moved has a connector and no connect(). With the "persist" fix, that connector goes on
   as the runner. *)
Fails(z, c, res) ==
    IF Reconnect /\ (z.k[c].role = "run" \/ (Fix("persist") /\ ~Connecting(z, c)))
    THEN K(z, c, [z.k[c] EXCEPT !.drv = "lost", !.role = "run", !.ws = "none",
                                !.res = IF @ = "none" THEN "ok" ELSE @])
    ELSE OwnDisconnect(z, c, res)

(* connect(wait=False), from an event handler. With the "handler" fix, it does
   nothing if the client was closed, or restarted by another handler. *)
Restart(z, c) ==
    IF Fix("handler") /\ (z.k[c].over \/ z.k[c].drv # "none") THEN z
    ELSE K(z, c, [z.k[c] EXCEPT !.drv = "join", !.to = 0, !.goal = 0, !.role = "conn", !.res = "none", !.hold = FALSE])

(* soft_disconnect and connect(wait=False). Cancelling the connector raises
   CancelledError in a task that awaits connect(). *)
StartOver(z, c, st) ==
    LET k == z.k[c]
        hit == {t \in Tasks : z.u[t].pc = "conn" /\ z.u[t].c = c /\ k.res = "none"}
        w == IF Fix("restart") \/ hit = {} THEN z
             ELSE [z EXCEPT !.u = [t \in Tasks |-> IF t \in hit THEN Idle ELSE z.u[t]],
                            !.bad = @ \cup {"restart"}]
        v == K(w, c, [k EXCEPT !.st = st, !.drv = "none", !.to = 0, !.goal = 0, !.ws = "none", !.ban = FALSE]) IN
    IF IsOpen(z, c) THEN K(v, c, [v.k[c] EXCEPT !.hs = @ \cup {"restart"}])
    ELSE Restart(v, c)

-----------------------------------------------------------------------------
(* The connector and the runner *)

Count(ev, kind) == Cardinality({i \in 1..Len(ev) : ev[i] \in kind})

(* The exception that HonestMove makes for voice server changes ends when client c joins
   or hears of a leave, if it has the right count by then. *)
Heal(z, c) == [z EXCEPT !.swap =
    IF Count(z.ev, {Swap}) = 0 /\ z.k[c].bal = z.k[c].srv + Count(z.ev, Channels) - Count(z.ev, {Server}) THEN 0 ELSE @]

\* Discord ignores a join for another channel than the client's own, or while events of an earlier client can still name
\* another one.
Ignores(z, c, ch) == [z EXCEPT !.ignored = @ \/ (Fix("own") /\ (ch # s.k[c].chan \/ s.crossed))]

(* _voice_connect. With the "early" fix, the state says so before the join is sent.
   A client that starts over because it was moved is in voice already, so with the
   "rejoin" fix it sends nothing. "wrong": the join undoes a move. "older": it asks for
   another channel than a move_to() since the client left. "again": Discord has
   refused the client for good. "early": it is out before the guild of its session has come.
   Discord may still have the bot in voice because of the old session. The join is enough then. *)
Join(c) ==
    LET k == s.k[c]
        \* The "overtaken" fix: a move_to() that still waits may have asked just before the client left.
        \* With the "once" fix, only one join is for that call: Discord ignores it if the bot can't enter the channel.
        follows == Fix("overtaken") /\ Line(s, c) # <<>> /\ (Fix("once") => Last(Line(s, c)) # k.fol)
        fol == IF Fix("overtaken") /\ Fix("once") /\ Line(s, c) # <<>> THEN Last(Line(s, c)) ELSE 0
        \* What the latest move_to() that still waits has asked for. With the "own" fix, one that has given up doesn't count.
        asks == IF Line(s, c) = <<>> THEN 0 ELSE s.u[Last(Line(s, c))].ch
        ch == IF follows THEN asks ELSE k.chan
        before == Say(Say(Say(Say(Say(s, k.lost, "early"), k.over \/ s.reg # c, "zombie"),
                              s.owner = c /\ s.place # ch, "wrong"),
                          IF Fix("own") THEN k.st = "disc" /\ asks \notin {0, ch} /\ Last(Line(s, c)) # k.fol
                          ELSE k.st = "disc" /\ k.req \notin {0, ch} /\ ~follows, "older"),
                      k.ban, "again")
        \* With the "wiped" fix, the count starts anew if all that came was for an earlier client.
        anew == ~k.heard
        ready == [k EXCEPT !.st = IF @ = "disc" THEN "guild" ELSE @, !.drv = "wait", !.out = FALSE, !.asked = TRUE,
                           !.fol = fol,
                           !.bal = IF Fix("wiped") /\ anew THEN 0 ELSE @,
                           !.srv = IF Fix("wiped") /\ anew THEN 0 ELSE @,
                           !.old = IF anew THEN 0 ELSE @,
                           !.mis = @ /\ ~anew,
                           !.pre = IF anew THEN <<>>
                                   ELSE [i \in DOMAIN @ |-> IF i = Len(@) THEN <<k.bal + k.old>> ELSE @[i]]]
        slow == [ready EXCEPT !.st = IF Fix("early") THEN @ ELSE k.st, !.drv = "sent"]
        queued == [ready EXCEPT !.drv = "queued", !.asked = k.asked, !.to = ch, !.fol = k.fol, !.goal = fol]
    IN
    /\ k.drv = "join" /\ Queued(s, c) = {}
    /\ k.hold => s.gw # "away" /\ (Fix("guild") => ~k.lost)
    /\ IF Fix("rejoin") /\ k.st # "disc"
       THEN s' = K(Say(s, k.over \/ s.reg # c, "zombie"), c, [k EXCEPT !.drv = "wait"])
       ELSE IF s.exited \/ s.gw = "away" THEN s' = Fails(s, c, "error")
       ELSE \/ s' \in In(Heal(K(before, c, ready), c), c, ch, 0)
            \/ Can("drain") /\ s' \in In(Hurt(Heal(K(before, c, slow), c), "drain"), c, ch, 0)
            \/ Can("ignore") /\ s' = Hurt(Ignores(Heal(K(before, c, ready), c), c, ch), "ignore")
            \/ Can("refuse") /\ s' = Hurt(Fails(K(s, c, [k EXCEPT !.asked = TRUE]), c, "error"), "refuse")
            \/ Can("limit") /\ s' = Hurt(Heal(K(before, c, queued), c), "limit")

\* The turn of the join has come. With the "own" fix, the move_to() that it was for may have given up meanwhile. Then it's for
\* the latest one of those that still wait and have sent nothing, or for the client's own channel.
JoinGoesOut(c) ==
    LET k == s.k[c]
        line == Line(s, c)
        gone == Fix("own") /\ k.to # k.chan /\ \A i \in DOMAIN line : line[i] # k.goal
        left == SelectSeq(line, LAMBDA t : s.u[t].pc = "mwait")
        fol == IF ~gone THEN k.goal ELSE IF left = <<>> THEN 0 ELSE Last(left)
        ch == IF ~gone THEN k.to ELSE IF fol \in {0, k.fol} THEN k.chan ELSE s.u[fol].ch
        z == K(Say(Say(s, k.over \/ s.reg # c, "zombie"), s.owner = c /\ s.place # ch, "wrong"), c,
               [k EXCEPT !.drv = "wait", !.asked = TRUE, !.to = 0, !.fol = fol, !.goal = 0]) IN
    /\ k.drv = "queued"
    /\ IF s.exited \/ s.gw = "away" THEN s' = Fails(K(s, c, [k EXCEPT !.asked = TRUE, !.to = 0, !.goal = 0]), c, "error")
       ELSE \/ s' \in In(z, c, ch, 0)
            \/ Can("ignore") /\ s' = Hurt(Ignores(z, c, ch), "ignore")

SendReturns(c) ==
    /\ s.k[c].drv = "sent"
    /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "wait", !.st = IF @ = "disc" THEN "guild" ELSE @])

GotBoth(c) ==
    /\ s.k[c].drv = "wait"
    /\ \/ s.k[c].st = "both" /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "open"])
       \/ s.k[c].st = "disc" /\ s' = Fails(s, c, "error")

(* When _connect times out, the client forgets its unconfirmed leaves. It sent them before the
   join, and a timeout is much longer than Discord takes to confirm one, so Discord has
   ignored them. Other events can still be on their way. If a kick came before a leave, the
   event of the kick confirms it. *)
Forget(z, c) == K(z, c, [z.k[c] EXCEPT !.pre = <<>>, !.to = 0, !.goal = 0])
Confirmed(z, c) == ~z.reads \/ z.k[c].pre = <<>> \/ \A i \in 1..Len(z.ev) : ~IsLeave(z.ev[i])

\* The timeout of _connect. "missed": Discord has answered the join.
JoinTimesOut(c) ==
    /\ \/ s.k[c].drv = "wait" /\ s.k[c].st \notin {"both", "disc"}
       \/ s.k[c].drv = "queued"
    /\ Quiet(s)
    /\ s' = Fails(Say(Forget(s, c), s.owner = c /\ s.place = s.k[c].chan, "missed"), c, "timeout")

OpenSocket(c) ==
    /\ s.k[c].drv \in {"open", "fopen"}
    /\ \/ s' = K(s, c, [s.k[c] EXCEPT !.st = "ws", !.ws = "open",
                                      !.drv = IF @ = "open" THEN "shake" ELSE "fshake"])
       \/ /\ Can("refuse")
          /\ s' = Hurt(Fails(s, c, "error"), "refuse")

\* The voice server takes the connection, and then doesn't answer. Every connection but that of _follow_to_new_server has a
\* timeout around it. The "opening" fix moves that one into the timeout of its handshake.
OpenHangs(c) ==
    /\ Can("hang")
    /\ \/ s.k[c].drv = "open" /\ Confirmed(s, c) /\ s' = Hurt(Fails(Forget(s, c), c, "timeout"), "hang")
       \/ /\ s.k[c].drv = "fopen"
          /\ s' = Hurt(IF Fix("opening") THEN Fails(s, c, "timeout") ELSE K(s, c, [s.k[c] EXCEPT !.drv = "stuck"]), "hang")

\* Discord lets client c in. A client that was closed has no UDP socket.
Welcome(c) == s.owner = c /\ s.fresh = c /\ s.k[c].ws = "open" /\ ~s.k[c].gone

Connects(c) ==
    /\ s.k[c].drv \in {"shake", "fshake"} /\ Welcome(c)
    /\ s' = K(s, c, [s.k[c] EXCEPT !.st = "conn", !.due = FALSE, !.told = FALSE, !.drv = "poll",
                                   !.role = "run",
                                   !.res = IF s.k[c].role = "conn" THEN "ok" ELSE @])

(* The voice server closes the handshake. _inner_connect leaves, sleeps and tries
   again, up to five times. The model lets it give up after any of them. *)
Goes(z, c) == LET left == Leave(z, c, TRUE) IN K(left, c, [left.k[c] EXCEPT !.drv = "back", !.hold = TRUE])
Retries(z, c, ban) ==
    LET shut == K(z, c, [z.k[c] EXCEPT !.ws = "none", !.ban = @ \/ ban]) IN
    \/ s' = Fails(shut, c, "error")
    \/ /\ Reconnect /\ s.k[c].drv = "shake" /\ s.k[c].st # "disc"
       /\ s' = IF s.gw = "away" \/ Queued(s, c) # {} THEN K(shut, c, [shut.k[c] EXCEPT !.drv = "held"]) ELSE Goes(shut, c)

HeldGoesOn(c) ==
    /\ s.k[c].drv = "held"
    /\ \/ s.gw # "away" /\ Queued(s, c) = {} /\ s' = Goes(s, c)
       \/ s.gw = "away" /\ s' = Fails(Forget(s, c), c, "timeout")

(* 4021, 4014 or 4022. The client may have got the last two because it was moved, so it
   waits. The events of a move make it start over. The library without the "codes" fix
   does as for any other code. *)
Refused(z, c) ==
    LET shut == K(z, c, [z.k[c] EXCEPT !.ws = "none", !.ban = TRUE]) IN
    IF Fix("codes") THEN s' = K(shut, c, [shut.k[c] EXCEPT !.drv = "refused"])
    ELSE Retries(z, c, TRUE)

Rejected(c) ==
    /\ s.k[c].drv \in {"shake", "fshake"}
    /\ \/ ~Welcome(c) /\ s.k[c].ws # "c14" /\ Retries(s, c, FALSE)
       \/ s.k[c].ws = "c14" /\ Refused(s, c)
       \/ Can("reject") /\ Welcome(c) /\ Retries(Hurt(s, "reject"), c, FALSE)
       \/ /\ Can("final") /\ s.k[c].ws = "open"
          /\ \/ Refused(Hurt(s, "final"), c)
             \/ /\ Fix("codes")  \* 4021
                /\ s' = LET z == Hurt(s, "final") IN
                        OwnDisconnect(K(z, c, [z.k[c] EXCEPT !.ws = "none", !.ban = TRUE]), c, "error")

\* While the gateway is away, only connect() still gives up, because it has a timeout.
Outlasts(c) == Fix("outlast") /\ Reconnect /\ ~Connecting(s, c) /\ Away(s, c)
GivesUp(c) ==
    /\ s.k[c].drv = "refused" /\ ((Quiet(s) /\ ~Outlasts(c)) \/ s.k[c].st = "disc")
    /\ s' = OwnDisconnect(s, c, IF Reconnect /\ Connecting(s, c) /\ Away(s, c) THEN "timeout" ELSE "error")

\* The voice server never answers. _connect or _follow_to_new_server times out.
HandshakeTimesOut(c) ==
    /\ Can("refuse")
    /\ \/ s.k[c].drv = "shake" /\ Confirmed(s, c) /\ s' = Hurt(Fails(Forget(s, c), c, "timeout"), "refuse")
       \/ s.k[c].drv = "fshake" /\ s' = Hurt(Fails(s, c, "timeout"), "refuse")

TriesAgain(c) ==
    /\ s.k[c].drv = "back" /\ (Quiet(s) \/ s.gw = "silent")
    /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "join"])

\* _poll_voice_ws hears that its websocket has closed.
Polls(c) ==
    /\ s.k[c].drv = "poll" /\ s.k[c].ws # "open"
    /\ s' = IF s.k[c].ws = "c06" THEN Fails(s, c, "error")
            ELSE IF s.k[c].told THEN OwnDisconnect(s, c, "ok")
            ELSE K(s, c, [s.k[c] EXCEPT !.drv = "newsrv"])

NewServer(c) ==
    /\ s.k[c].drv = "newsrv"
    /\ \/ /\ s.k[c].st \in {"gotV", "both"}
          /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "fopen"])
       \/ /\ s.k[c].st = "disc"
          /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "none"])
       \/ /\ s.k[c].st \notin {"gotV", "both", "disc"} /\ Quiet(s) /\ ~Outlasts(c)
          /\ s' = OwnDisconnect(s, c, "ok")

\* The runner sleeps, then leaves and joins again. Its leave and its join come after what waits in the send queue. hold keeps this join from failing while the
\* gateway is away. The code tries it and fails, then leaves again.
Reconnects(c) ==
    /\ s.k[c].drv = "lost" /\ s.gw # "away" /\ Queued(s, c) = {}
    /\ LET now == Leave(s, c, TRUE)
           slow == Leave(s, c, Fix("early")) IN
       \/ s' = K(now, c, [now.k[c] EXCEPT !.drv = "join", !.hold = TRUE])
       \/ Can("drain") /\ s' = Hurt(K(slow, c, [slow.k[c] EXCEPT !.drv = "left"]), "drain")

LeaveReturns(c) ==
    /\ s.k[c].drv = "left"
    /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "join", !.st = "disc",
                                   !.due = @ \/ ~Fix("early"),
                                   !.told = Fix("early") /\ @])

OwnCloses(c) ==
    /\ s.k[c].drv = "fclose"
    /\ s' = OwnFinish(s, c, s.k[c].res)

-----------------------------------------------------------------------------
(* voice_state_update and voice_server_update, for the registered client *)

(* With the "older" fix, a client that is out of voice ignores the channel of an event
   if a move_to() has chosen one since it left. With the "own" fix, move_to() doesn't change the client's own channel, so the
   event does count. *)
StateArrives(z, c, ch) ==
    LET k == z.k[c]
        old == Fix("older") /\ ~Fix("own") /\ k.st = "disc" /\ k.req = k.chan
        moved == ch # k.chan /\ ~old
        told == IF Fix("halves") /\ ch # k.at
                THEN [k EXCEPT !.at = ch, !.bal = @ - 1,
                                        !.pre = [i \in DOMAIN @ |-> [n \in DOMAIN @[i] |-> @[i][n] - 1]]] ELSE k
        there == [told EXCEPT !.heard = TRUE, !.chan = IF old THEN @ ELSE ch, !.conf = IF Fix("own") THEN ch ELSE @]
        first == Fix("halves") /\ there.bal >= 0  \* The new server's event came first.
    IN
    CASE k.st = "guild" -> K(z, c, [there EXCEPT !.st = "gotS"])
      [] k.st = "gotV" -> K(z, c, [there EXCEPT !.st = "both"])
      [] k.st \in {"conn", "disc"} -> K(z, c, there)
      [] OTHER -> IF moved THEN StartOver(K(z, c, there), c, IF first THEN "both" ELSE "gotS")
                  ELSE K(z, c, there)

(* The library remembers the token whatever its state. A connected client closes
   its websocket with 4014, which wakes its runner. *)
ServerArrives(z, c) ==
    LET k == [z.k[c] EXCEPT !.bal = IF Fix("halves") THEN @ + 1 ELSE @]
        w == [K(z, c, k) EXCEPT !.fresh = IF Pending(z.ev) \/ z.owner # c THEN @ ELSE c]
        set == [k EXCEPT !.st = "gotV", !.ws = IF @ = "open" THEN "c14" ELSE @] IN
    CASE k.st = "guild" -> K(w, c, [k EXCEPT !.st = "gotV"])
      [] k.st = "gotS" -> K(w, c, [k EXCEPT !.st = "both"])
      [] k.st = "disc" -> w
      [] k.st = "conn" ->
            IF Fix("late") \/ k.ws # "open" THEN K(w, c, set)
            ELSE K(w, c, [set EXCEPT !.st = "conn", !.hs = @ \cup {"setV"}])
      [] OTHER -> StartOver(w, c, IF Fix("rejoin") /\ k.heard THEN "both" ELSE "gotV")

(* "stale": a client takes a leave for a kick, though it's an answer to a client
   that left. "wiped": it forgets the server of the next join, if that has passed the
   leave. *)
LeaveArrives(y0, c, e) ==
    LET j == y0.k[c]
        \* All events from before it left have come, and maybe the server of the next join.
        most == j.bal + j.old
        least == IF j.pre = <<>> \/ Head(j.pre) = <<>> THEN most ELSE Head(j.pre)[1]
        old == IF Fix("wiped") THEN Max(least, Min(j.old + j.srv, most)) ELSE 0
        bal == IF Fix("wiped") THEN most - old ELSE 0
        k == [j EXCEPT !.at = 0, !.srv = 0, !.old = old, !.bal = bal,
                       !.pre = IF @ = <<>> THEN @ ELSE Tail(@),
                       !.mis = @ /\ bal < Count(y0.ev, Channels) - Count(y0.ev, {Server})]
        z == Heal(K(y0, c, k), c) IN
    IF Fix("stale") /\ ~k.heard THEN IF Fix("wiped") THEN y0 ELSE z
    ELSE IF k.due THEN K(z, c, [k EXCEPT !.due = FALSE, !.told = TRUE])
    ELSE IF Done(z, c) THEN K(z, c, [k EXCEPT !.told = TRUE])
    ELSE LET y == K(z, c, [k EXCEPT !.told = TRUE])
             w == Begin(Say(y, e # Kicked(c) /\ ~k.over, "stale"), c, FALSE) IN
         IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.hs = @ \cup {"clean"}, !.ws = "none"])
         ELSE Finish(w, c)

Deliver ==
    /\ s.ev # <<>> /\ s.reads
    /\ LET e == Head(s.ev)
           z == [s EXCEPT !.ev = Tail(@)] IN
       \* Without the "cleared" fix, the state event is for a guild that the library doesn't know any more.
       s' = IF s.reg = 0 \/ (~s.cached /\ ~Fix("cleared") /\ e \notin {Server, Swap}) THEN z
            ELSE IF e \in {Server, Swap} THEN ServerArrives(z, s.reg)
            ELSE IF IsLeave(e) THEN LeaveArrives(z, s.reg, e)
            ELSE StateArrives(z, s.reg, IF e > 4 THEN e - 4 ELSE e)

\* The websocket an event handler was closing has closed.
HandlerGoesOn(c) == \E h \in s.k[c].hs :
    LET z == K(s, c, [s.k[c] EXCEPT !.hs = @ \ {h}]) IN
    s' = CASE h = "restart" -> Restart(z, c)
           [] h = "setV" -> K(z, c, [z.k[c] EXCEPT !.st = "gotV"])
           [] h = "clean" -> Finish(z, c)

-----------------------------------------------------------------------------
(* User tasks *)

Busy(t) == s.u[t].pc # "idle"
Return(z, t) == [z EXCEPT !.u[t] = Idle, !.line = SelectSeq(@, LAMBDA i : i # t)]
Call(t, op) == op \in Ops /\ ~Busy(t) /\ ~s.closing /\ s.ops < MaxOps
Called == [s EXCEPT !.ops = @ + 1]

(* A client whose record can be used for a new one: only the program may still refer
   to it. If another record is used instead, the program still has the old client. *)
Free(c) == /\ s.k[c].gone /\ s.k[c].drv = "none" /\ s.k[c].hs = {} /\ s.reg # c
           /\ \A t \in Tasks : s.u[t].c # c
           /\ s.owner # c

(* Connectable.connect. If a client is registered, it raises and changes nothing. *)
Connect(t, ch) ==
    /\ Call(t, "connect") /\ s.reg = 0
    /\ \E c \in Clients :
        /\ Free(c)
        /\ s' = [Called EXCEPT !.reg = c, !.k[c] = Client(ch), !.want = ch,
                               !.swap = IF Count(s.ev, {Server}) > Count(s.ev, Channels) THEN 2 ELSE @,
                               !.crossed = @ \/ \E i \in 1..Len(s.ev) : ~IsLeave(s.ev[i]),
                               !.u[t] = [Idle EXCEPT !.pc = "conn", !.c = c]]

\* "left": connect() has raised, but its client is still there, and nobody closes it.
Left(z, c) == ~z.k[c].over \/ (z.k[c].gone /\ z.reg = c)

ConnectReturns(t) ==
    LET c == s.u[t].c IN
    /\ s.u[t].pc = "conn"
    /\ s.k[c].res = "ok" \/ (s.k[c].res # "none" /\ s.k[c].drv = "none")
    /\ \/ s.k[c].res = "ok" /\ s' = Return(s, t)
       \* Connectable.connect catches the TimeoutError and disconnects again.
       \/ /\ s.k[c].res = "timeout"
          /\ s' = Return(IF Done(s, c) THEN s ELSE Finish(Begin(s, c, FALSE), c), t)
       \/ s.k[c].res = "error" /\ s.k[c].gone /\ s' = Return(Say(s, Left(s, c), "left"), t)

\* disconnect(wait=True) once the websocket is closed.
Wait(z, t, c) ==
    IF Waits(z, c) THEN [z EXCEPT !.u[t].pc = "dwait"]
    ELSE Return(Finish(z, c), t)

Disconnects(z, t, c, exc, wait) ==
    LET u == [Idle EXCEPT !.pc = "dclose", !.c = c, !.exc = exc]
        w == [Begin(z, c, FALSE) EXCEPT !.u[t] = u] IN
    IF Done(z, c)
    THEN IF ~z.k[c].gone /\ wait /\ Fix("shutdown") /\ z.closing
         \* Client.close() doesn't wait for the other call. The "overlap" fix ends here what that one hasn't got to.
         THEN Return(IF Fix("overlap") THEN Finish(z, c) ELSE [z EXCEPT !.reg = IF @ = c THEN 0 ELSE @], t)
         ELSE IF z.k[c].gone \/ ~wait THEN Return(z, t)
         ELSE [z EXCEPT !.u[t] = [u EXCEPT !.pc = "djoin"]]
    ELSE IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.ws = "none"])
    ELSE IF wait THEN Wait(w, t, c) ELSE Return(Finish(w, c), t)

(* The connector is cancelled with the task that awaits it, unless it's done. It
   closes its websocket and leaves the rest as it is. The "cancel" fix calls
   disconnect() instead, without waiting for Discord's answer. *)
CancelConnect(t) ==
    LET c == s.u[t].c
        k == s.k[c]
        z == Hurt(s, "cancel")
        soft == IF k.res # "none" THEN z
                ELSE K(z, c, [k EXCEPT !.drv = "none", !.to = 0, !.goal = 0, !.ws = "none",
                                       !.st = IF k.drv = "join" THEN @ ELSE "both"])
    IN
    /\ s.u[t].pc = "conn" /\ Can("cancel")
    /\ IF Fix("cancel") THEN s' = Disconnects(z, t, c, TRUE, FALSE)
       ELSE IF k.drv = "fclose"
       THEN s' = Return(K(Finish(z, c), c, [Finish(z, c).k[c] EXCEPT !.drv = "none"]), t)
       ELSE s' = Return(Say(soft, Left(soft, c), "left"), t)

(* VoiceClient.disconnect, on any client the program may still have. *)
Disconnect(t, c, force) ==
    /\ Call(t, "disconnect")
    /\ s.k[c] # Unused
    /\ IF force \/ Fix("force") \/ s.k[c].st = "conn" THEN s' = Disconnects(Called, t, c, FALSE, TRUE)
       ELSE s' = LET w == Called IN
                 [Say(Say(w, s.reg \notin {0, c} /\ ~Fix("evict"), "evict"),
                      s.reg = c /\ ~s.k[c].over, "halfway")
                  EXCEPT !.reg = IF Fix("evict") /\ @ # c THEN @ ELSE 0]

SocketCloses(t) ==
    /\ s.u[t].pc = "dclose"
    /\ s' = IF s.u[t].exc THEN Return(Finish(s, s.u[t].c), t) ELSE Wait(s, t, s.u[t].c)

(* "slow": Client.close() waits for something that can't come.
   On Python 3.8 to 3.10, asyncio.TimeoutError isn't TimeoutError. *)
WaitEnds(t) ==
    LET c == s.u[t].c IN
    /\ s.u[t].pc = "dwait"
    /\ \/ ~Waits(s, c) /\ s' = Return(Finish(s, c), t)
       \/ /\ Waits(s, c) /\ Quiet(s)
          /\ LET z == Say(s, s.closing, "slow") IN
             s' = IF Fix("oldpython") THEN Return(Finish(z, c), t)
                  ELSE Return(Say(z, z.reg = c, "left"), t)

JoinedEnds(t) ==
    /\ s.u[t].pc = "djoin" /\ s.k[s.u[t].c].gone
    /\ s' = Return(s, t)

(* Without the "swallow" fix, a disconnect() cancelled while it closes the websocket
   still waits at the end, and one cancelled there returns normally. *)
CancelDisconnect(t) ==
    LET c == s.u[t].c
        z == [Hurt(s, "cancel") EXCEPT !.u[t].exc = TRUE]
        w == Say(z, ~s.u[t].exc /\ ~Fix("swallow"), "swallowed") IN
    /\ Can("cancel") /\ ~s.closing
    /\ \/ s.u[t].pc = "dclose"
          /\ s' = IF Fix("swallow") THEN Return(Finish(z, c), t) ELSE Wait(z, t, c)
       \/ s.u[t].pc = "dwait" /\ s' = Return(Finish(w, c), t)
       \/ s.u[t].pc = "djoin" /\ s' = Return(z, t)

(* A call of this program has put the bot somewhere else than ch. If Discord ignored
   a later one, the client can't know. *)
Elsewhere(ch) == s.place \notin {0, ch} /\ s.last # 0 /\ ~s.ignored

(* The client has been told of a channel, but the server event of that move is still on
   its way. If it says it's connected, then to the old server. *)
Halfway(z) == Count(z.ev, {Server}) > Count(z.ev, Channels)

\* _connected_to
At(k, ch) == k.st = "conn" /\ (Fix("arrive") => k.chan = ch) /\ (Fix("halves") => k.bal >= k.srv)

(* "lie": move_to returned as if it had worked, but the client isn't connected there,
   or it won't be for long, though nobody has asked for anything else since. *)
Skips(c, ch) == /\ ch = s.k[c].chan
                /\ Fix("pending") => At(s.k[c], ch) /\ s.k[c].req \in {0, ch}

(* The "movestate" fix leaves the state alone. If no join is out, it leaves the
   move to the next one. *)
MoveTo(t, c, ch, tmo) ==
    LET k == s.k[c]
        calm == k.st = "conn" /\ k.req \in {0, k.chan} /\ ch # k.chan
        now == [Called EXCEPT !.swap = IF @ # 0 /\ s.ev # <<>> THEN 2
                                       ELSE IF @ = 2 /\ calm THEN 1 ELSE @]
        r == [k EXCEPT !.st = IF Fix("movestate") THEN @ ELSE "guild",
                       !.req = IF Fix("own") /\ k.st = "disc" THEN @ ELSE ch,  \* Then it sends nothing.
                       !.fol = IF @ = t THEN 0 ELSE @, !.goal = IF @ = t THEN 0 ELSE @,  \* This is another call.
                       !.asked = @ \/ k.st # "disc",  \* Also if it only waits in the send queue; see "zombie" at Leave
                       !.srv = IF Fix("halves") /\ calm THEN Max(k.bal, 0) ELSE @,
                       !.mis = IF Fix("halves") /\ calm THEN Count(s.ev, Channels) > Count(s.ev, {Server}) ELSE @]
        \* It waits with a server that it can't tell the reason for.
        unclear == r.bal > r.srv
        z == Say([now EXCEPT !.swap = IF @ # 0 /\ unclear THEN 2 ELSE @], k.over, "zombie")
        w == [K(z, c, r) EXCEPT !.want = ch, !.crossed = @ \/ \E i \in 1..Len(s.ev) : IsLeave(s.ev[i]),
                                !.asked = t, !.ignored = FALSE, !.line = Append(@, t),
                                !.u[t] = [Idle EXCEPT !.pc = "mwait", !.c = c, !.ch = ch,
                                                      !.tmo = tmo, !.prev = k.st]]
        waits == [w EXCEPT !.u[t].pc = "mqueue"]
        raised == [now EXCEPT !.swap = z.swap, !.k[c].req = Unsure, !.k[c].srv = r.srv, !.k[c].mis = r.mis, !.k[c].asked = r.asked] IN
    /\ Call(t, "move")
    /\ k # Unused
    /\ IF Fix("gone") /\ k.over THEN s' = Called
       ELSE IF Skips(c, ch)
       THEN s' = Say(Say([now EXCEPT !.want = ch, !.line = SelectSeq(@, LAMBDA i : s.u[i].c # c)], Elsewhere(ch), "lie"), k.st = "conn" /\ Halfway(s) /\ now.swap # 2, "soon")
       ELSE IF Fix("movestate") /\ k.st = "disc" THEN s' = [w EXCEPT !.k[c].chan = IF Fix("own") THEN @ ELSE ch]
       ELSE IF k.drv = "queued" \/ Queued(s, c) # {} THEN s' = waits  \* It waits behind what already does.
       ELSE IF s.gw = "away" THEN s' = raised
       ELSE \/ s' \in In(w, c, ch, t)
            \/ Can("ignore") /\ s' = Hurt([w EXCEPT !.ignored = TRUE], "ignore")
            \/ Can("refuse") /\ s' = Hurt(raised, "refuse")
            \/ Can("limit") /\ s' = Hurt(waits, "limit")

Arrived(t) ==
    At(s.k[s.u[t].c], s.u[t].ch)

(* move_to() has given up. With the "own" fix, it is withdrawn unless its request has been sent. So if the client is out of
   voice, or its join still waits in the send queue, the bot has to end up in the channel of the latest call that still
   waits and hasn't had its turn, or in the client's own channel. Otherwise Discord may still move it, so it can be
   anywhere. *)
Unwanted(z, t) ==
    LET u == s.u[t]
        k == s.k[u.c]
        left == SelectSeq(Line(s, u.c), LAMBDA i : i # t)
        withdrawn == Fix("own") /\ ((k.st = "disc" /\ k.drv # "none") \/ k.drv = "queued") /\ s.reg = u.c /\ ~s.crossed IN
    IF z.asked # t THEN z
    ELSE IF ~withdrawn THEN [z EXCEPT !.want = 0]
    ELSE IF left = <<>> \/ Last(left) = k.fol THEN [z EXCEPT !.want = k.conf, !.asked = 0]
    ELSE [z EXCEPT !.want = s.u[Last(left)].ch, !.asked = Last(left)]
\* move_to() raises before its request has gone out, or so that nobody knows whether it has.
MoveRaises(z, t) == Unwanted(Return([z EXCEPT !.k[z.u[t].c].req = Unsure], t), t)

(* The turn of a request has come. If the client was disconnected meanwhile, its leave is right behind
   this request, so the bot doesn't stay. The model leaves out both then. *)
MoveGoesOut(t) ==
    LET u == s.u[t]
        z == [s EXCEPT !.u[t].pc = "mwait"] IN
    /\ u.pc = "mqueue" /\ s.k[u.c].drv # "queued"
    /\ \A o \in Queued(s, u.c) : ~\E i, j \in 1..Len(s.line) : i < j /\ s.line[i] = o /\ s.line[j] = t
    /\ IF s.k[u.c].over THEN s' = z
       ELSE IF s.gw = "away" THEN s' = MoveRaises(s, t)
       ELSE \/ s' \in In(z, u.c, u.ch, t)
            \/ Can("ignore") /\ s' = Hurt([z EXCEPT !.ignored = (s.asked = t) \/ @], "ignore")

\* The timeout of a move_to() that waits in the send queue. Without the "deadline" fix, it only starts after that.
QueueTimesOut(t) ==
    /\ s.u[t].pc = "mqueue" /\ s.u[t].tmo /\ ~s.u[t].late
    /\ s' = IF Fix("deadline") THEN MoveRaises(s, t) ELSE [s EXCEPT !.u[t].late = TRUE]

MoveReturns(t) ==
    LET u == s.u[t]
        \* Those who asked earlier have been overruled, though they may go on waiting.
        rules(z) == [z EXCEPT !.line = SelectSeq(@, LAMBDA i : s.u[i].c # u.c \/
            \E a, b \in 1..Len(s.line) : a < b /\ s.line[a] = t /\ s.line[b] = i)]
        lies == s.k[u.c].chan # u.ch \/ (s.asked = t /\ Elsewhere(u.ch)) IN
    /\ u.pc = "mwait" /\ Arrived(t)
    /\ s' = Return(rules(Say(Say(Say(s, lies, "lie"), Halfway(s) /\ s.swap # 2, "soon"), u.late, "late")), t)

MoveFindsItGone(t) ==
    /\ s.u[t].pc = "mwait" /\ Fix("gone") /\ s.k[s.u[t].c].over
    /\ s' = Return(s, t)

GoesBack(z, t, always) ==
    LET k == z.k[z.u[t].c]
        r == [k EXCEPT !.st = IF always /\ @ = "guild" THEN z.u[t].prev ELSE @] IN
    IF Fix("movestate") THEN z ELSE K(z, z.u[t].c, r)

(* Every change of state restarts move_to's timer, unless "clock" is fixed. So the
   timeout can only pass while the client isn't trying anything. *)
Steady(c) == \/ s.k[c].drv \in {"none", "poll", "newsrv", "fclose", "refused"}
             \/ s.k[c].drv = "wait" /\ s.k[c].st \notin {"both", "disc"}

MoveTimesOut(t) ==
    LET c == s.u[t].c
        k == s.k[c]
        z == GoesBack(s, t, TRUE)
        \* "false": the client is there.
        there == /\ k.st = "conn" /\ k.chan = s.u[t].ch /\ k.ws = "open"
                 /\ s.owner = c /\ s.place = k.chan /\ s.fresh = c /\ s.reg = c IN
    /\ s.u[t].pc = "mwait" /\ s.u[t].tmo /\ ~Arrived(t)
    /\ Quiet(s) /\ (Fix("clock") \/ Steady(c))
    /\ s' = Unwanted(Return(Say(Say(z, ~Fix("silent"), "silent"), there /\ ~k.mis, "false"), t), t)

CancelMove(t) ==
    /\ Can("cancel")
    /\ \/ s.u[t].pc = "mwait" /\ s' = Unwanted(Return(Hurt(s, "cancel"), t), t)
       \/ s.u[t].pc = "mqueue" /\ s' = MoveRaises(Hurt(s, "cancel"), t)

(* Client.close, from a task or because of Ctrl+C. The second has cancelled the task
   that reads the gateway. *)
Close(t, reads) ==
    /\ Call(t, "close")
    /\ LET z == [Called EXCEPT !.closing = TRUE, !.reads = reads, !.closer = t] IN
       s' = IF s.reg = 0 THEN z ELSE Disconnects(z, t, s.reg, FALSE, TRUE)

\* Client.close() returns. A disconnect() that somebody else has called may still be under way.
Exits ==
    /\ s.closing /\ ~s.exited
    /\ s.u[s.closer].pc = "idle"
    /\ s' = [s EXCEPT !.exited = TRUE, !.reads = FALSE, !.closer = 0]

-----------------------------------------------------------------------------
(* A new gateway session *)

(* Discord ends the session. The events on their way are lost. The bot is out of voice, unless
   Discord notices the end only later. Either way, the voice websocket may stay open.
   If a move_to() that goes back to the old channel has returned before the events of an earlier one have arrived, the
   library may not know that the bot is back. It then joins the other channel. So nothing counts as asked for then,
   unless a move_to() still waits. *)
SessionEnds ==
    /\ Can("session") /\ Reaches(s) /\ s.reads /\ ~s.closing
    /\ \E stays \in BOOLEAN, closes \in BOOLEAN :
        /\ stays => s.place # 0
        /\ s' = Hurt([(IF closes THEN EndSocket(s, s.owner, "c14") ELSE s) EXCEPT
                         !.owner = 0, !.place = 0, !.fresh = 0, !.last = 0, !.ev = <<>>, !.gw = "silent",
                         !.want = IF Count(s.ev, Channels) > 0 THEN 0 ELSE @,
                         !.ghost = IF stays THEN s.place ELSE 0], "session")

Notices == s.gw = "silent" /\ s' = [s EXCEPT !.gw = "away"]

(* The channel of the latest move_to() that is still waiting. With the "own" fix, the client keeps its own channel, and its
   next join is for that call: see Join. Before that, the client took the channel for its own. The "target" fix only remembered the last call, and
   forgot it when that one ended, also if an earlier one still waited. With the "surviving" fix, that one counts
   then. *)
Target(c) == IF ~Fix("target") \/ Fix("own") \/ Line(s, c) = <<>> THEN s.k[c].chan
             ELSE IF Fix("surviving") \/ Last(Line(s, c)) = s.asked THEN s.u[Last(Line(s, c))].ch
             ELSE s.k[c].chan

(* READY: ConnectionState._lose_voice_clients and VoiceConnectionState.session_lost. Without the
   "kept" fix, READY forgets the voice clients, as in the original library. *)
Ready ==
    /\ s.gw = "away" /\ s.reads /\ ~s.closing
    /\ LET c == s.reg
           \* Nothing is on its way any more, so the exceptions of the properties end.
           \* What waits in the send queue of the old connection can't be sent any more. The library chooses the channel
           \* now, and the last request of the program that it hasn't given up says which one is right.
           lost == [t \in Tasks |-> s.u[t].pc = "mqueue"]
           line == SelectSeq(s.line, LAMBDA t : ~lost[t])
           mine == SelectSeq(line, LAMBDA t : s.u[t].c = c)
           y == [s EXCEPT !.gw = "login", !.cached = TRUE, !.line = line,
                          !.u = [t \in Tasks |-> IF lost[t] THEN Idle ELSE @[t]]]
           z == IF s.bad = {} THEN [y EXCEPT !.crossed = FALSE, !.swap = 0, !.ignored = FALSE,
                                                 !.want = IF mine # <<>> THEN s.u[Last(mine)].ch
                                                          ELSE IF s.crossed \/ s.ignored \/ (s.asked # 0 /\ lost[s.asked]) THEN 0 ELSE @,
                                                 \* If that one raises as well, nobody wants its channel any more. Before the
                                                 \* "own" fix, the client had taken that channel, and went there nevertheless.
                                                 !.asked = IF Fix("own") /\ mine # <<>> THEN Last(mine) ELSE @]
                ELSE y
           k == s.k[c]
           out == [k EXCEPT !.out = TRUE, !.lost = TRUE, !.heard = FALSE, !.req = 0, !.ban = FALSE,
                                !.asked = FALSE, !.to = 0, !.goal = 0]
           new == IF Fix("anew") THEN [out EXCEPT !.due = FALSE, !.at = 0, !.bal = 0, !.srv = 0, !.old = 0,
                                                  !.pre = <<>>, !.mis = FALSE]
                  ELSE [out EXCEPT !.heard = k.heard]
           again == [new EXCEPT !.st = "disc", !.drv = "join", !.ws = "none", !.hold = TRUE, !.chan = Target(c),
                                !.fol = IF Fix("own") THEN 0 ELSE @,
                                !.role = IF Connecting(s, c) THEN "conn" ELSE "run",
                                !.res = IF Connecting(s, c) THEN "none" ELSE @]
       IN s' = CASE c = 0 -> z
                 [] c # 0 /\ ~Fix("kept") -> [z EXCEPT !.reg = 0]
                 [] c # 0 /\ Fix("kept") /\ k.over -> K(z, c, [new EXCEPT !.told = TRUE])
                 [] OTHER -> IF Reconnect THEN K(z, c, again)
                             ELSE OwnDisconnect(K(z, c, again), c, "error")

\* GUILD_CREATE: _restore_voice_client and VoiceConnectionState.new_session.
GuildComes ==
    /\ s.gw = "login" /\ s.reads
    /\ LET c == s.reg
           z == [s EXCEPT !.gw = "up", !.cached = TRUE]
           w == K(z, c, [z.k[c] EXCEPT !.lost = FALSE])
           ends == Begin(w, c, FALSE)
           lost == c # 0 /\ s.k[c].lost IN
       \/ s' = IF lost THEN w ELSE z
       \/ /\ Can("removed") /\ lost /\ ~s.k[c].over
          \* GUILD_DELETE. Without the "cleared" fix, the library ignores it if it doesn't know the guild any more.
          /\ s' = Hurt(IF s.cached \/ Fix("cleared") THEN Finish(ends, c) ELSE [s EXCEPT !.gw = "up"], "removed")

\* The state events of the old session have its ID. With the fix, the library ignores them, so they aren't sent here.
OfOldSession(e) == IF Fix("deaf") THEN s.ev ELSE Append(s.ev, e)

\* Somebody moves the bot while Discord still has it in voice because of the old session.
GhostMoves ==
    /\ s.ghost # 0 /\ s.gw = "up" /\ Can("move")
    /\ s' = Hurt([s EXCEPT !.ghost = 3 - @, !.ev = OfOldSession(3 - s.ghost)], "move")

\* Discord notices that the old session is over.
GhostEnds ==
    /\ s.ghost # 0
    /\ s' = [s EXCEPT !.ghost = 0, !.ev = IF Reaches(s) THEN OfOldSession(Ghosts) ELSE @]

Gateway == Notices \/ Ready \/ GuildComes

-----------------------------------------------------------------------------
(* Faults that no other step includes *)

Kick == /\ Can("kick") /\ s.owner # 0
        /\ s' = Hurt(Out(s, Kicked(s.owner)), "kick")

ModeratorMoves == /\ Can("move") /\ s.owner # 0
                  /\ s' \in In(Hurt(s, "move"), s.owner, 3 - s.place, 0)

ModeratorMutes == /\ Can("mute") /\ s.owner # 0
                  /\ s' = Hurt([s EXCEPT !.ev = Append(@, Same(s.place))], "mute")

ServerChanges == /\ Can("server") /\ s.owner # 0
                 /\ LET k == s.k[s.owner]
                        mixed == \/ s.ev # <<>> \/ k.req \notin {0, k.chan}
                                 \/ \E t \in Tasks : s.u[t].pc = "mwait"
                        w(ev) == [Hurt(s, "server") EXCEPT !.fresh = 0, !.ev = ev,
                                                           !.swap = IF mixed THEN 2 ELSE Max(@, 1)] IN
                    s' \in UNION {{w(ev), EndSocket(w(ev), s.owner, "c14")} :
                                    ev \in IF Order = "pass" THEN Put(s.ev, {Server, Swap}, Swap, TRUE)
                                           ELSE {Append(s.ev, Swap)}}

\* Client.clear() on a client that is connected: it goes on with an empty cache.
ClearsCache == /\ Can("clear") /\ s.cached /\ ~s.closing
               /\ s' = Hurt([s EXCEPT !.cached = FALSE], "clear")

Drop(c) == /\ Can("drop") /\ s.k[c].ws = "open" /\ s.k[c].drv = "poll"
           /\ s' = Hurt(EndSocket(s, c, "c06"), "drop")

-----------------------------------------------------------------------------

ClientStep(c) ==
    \/ Join(c) \/ JoinGoesOut(c) \/ OpenHangs(c) \/ SendReturns(c) \/ GotBoth(c) \/ JoinTimesOut(c) \/ OpenSocket(c)
    \/ Connects(c) \/ Rejected(c) \/ HeldGoesOn(c) \/ GivesUp(c) \/ HandshakeTimesOut(c) \/ TriesAgain(c) \/ Polls(c) \/ NewServer(c)
    \/ Reconnects(c) \/ LeaveReturns(c) \/ OwnCloses(c)
    \/ HandlerGoesOn(c)

TaskGoesOn(t) ==
    \/ ConnectReturns(t) \/ SocketCloses(t) \/ WaitEnds(t) \/ JoinedEnds(t)
    \/ MoveGoesOut(t) \/ QueueTimesOut(t) \/ MoveReturns(t) \/ MoveFindsItGone(t) \/ MoveTimesOut(t)

Calls(t) ==
    \/ \E ch \in Channels : Connect(t, ch)
    \/ \E c \in Clients, force \in BOOLEAN : Disconnect(t, c, force)
    \/ \E c \in Clients, ch \in Channels, tmo \in BOOLEAN : MoveTo(t, c, ch, tmo)
    \/ \E reads \in BOOLEAN : Close(t, reads)

Cancels(t) == CancelConnect(t) \/ CancelDisconnect(t) \/ CancelMove(t)

Next ==
    \/ SessionEnds \/ Gateway \/ GhostMoves \/ GhostEnds
    \/ Deliver \/ Exits \/ Kick \/ ModeratorMoves \/ ModeratorMutes \/ ServerChanges \/ ClearsCache
    \/ \E c \in Clients : ClientStep(c) \/ Drop(c)
    \/ \E t \in Tasks : TaskGoesOn(t) \/ Calls(t) \/ Cancels(t)

(* The sleeps between attempts to reconnect get longer. So if clients reconnect
   forever, they sometimes sleep until every event on its way has arrived. *)
Reconnecting == \E c \in Clients : Reconnects(c)
BackoffGrows == []<><<Reconnecting>>_s => []<><<Reconnecting /\ Quiet(s)>>_s

(* Whatever can go on eventually does, also if it's only possible on and off.
   Nobody has to call anything, and nothing has to go wrong. A handshake that keeps
   being possible works in the end. The time TLC takes multiplies with each of these,
   so where it's enough that any client goes on, that's all they say. *)
Fairness ==
    /\ WF_s(Deliver) /\ WF_s(Exits) /\ BackoffGrows /\ WF_s(Gateway)
    /\ SF_s(\E c \in Clients : Connects(c))
    /\ SF_s(\E c \in Clients : HandlerGoesOn(c))
    /\ SF_s(\E c \in Clients : JoinTimesOut(c))
    /\ \A c \in Clients : WF_s(ClientStep(c))
    /\ \A t \in Tasks : SF_s(TaskGoesOn(t))

Spec == Init /\ [][Next]_s /\ Fairness

-----------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ s.owner \in 0..N /\ s.place \in 0..2 /\ s.swap \in 0..2 /\ s.fresh \in 0..N /\ s.reg \in 0..N
    /\ (s.owner = 0) = (s.place = 0)
    /\ \A c \in Clients :
        /\ s.k[c].st \in {"disc", "guild", "gotS", "gotV", "both", "ws", "conn"}
        /\ s.k[c].drv \in Drivers /\ s.k[c].ws \in {"none", "open", "c14", "c06"}
        /\ s.k[c].chan \in Channels /\ s.k[c].conf \in 0..2 /\ s.k[c].req \in {0, Unsure} \cup Channels
        /\ s.k[c].at \in 0..2 /\ s.k[c].srv \in Nat /\ s.k[c].bal \in Int
        /\ s.k[c].old \in Int /\ s.k[c].pre \in Seq(Seq(Int)) /\ {s.k[c].mis, s.k[c].ban} \subseteq BOOLEAN
        /\ s.k[c].hs \subseteq {"restart", "setV", "clean"}
        /\ {s.k[c].out, s.k[c].lost, s.k[c].hold, s.k[c].asked} \subseteq BOOLEAN
        /\ {s.k[c].fol, s.k[c].goal} \subseteq Tasks \cup {0} /\ (s.k[c].goal # 0 => s.k[c].drv = "queued")
        /\ s.k[c].to \in 0..2 /\ (s.k[c].to # 0) = (s.k[c].drv = "queued")
    /\ s.gw \in {"up", "silent", "away", "login"} /\ s.ghost \in 0..2 /\ s.want \in 0..2
    /\ \A t \in Tasks : s.u[t].pc \in {"idle", "conn", "mqueue", "mwait", "dclose", "dwait", "djoin"}
    /\ \A i \in 1..Len(s.line) : s.u[s.line[i]].pc \in {"mqueue", "mwait"}

\* An ended client never unregisters its replacement or takes it out of voice.
NoEviction == "evict" \notin s.bad
\* A client never joins, or moves, after somebody disconnected it.
StaysEnded == "zombie" \notin s.bad
\* disconnect() disconnects, whatever the client is doing.
FullDisconnect == "halfway" \notin s.bad
(* A client only takes a leave for a kick if it is one. The events don't say who
   caused a leave, so this isn't promised if one passed a request on the way. *)
NoStaleKick == "stale" \in s.bad => s.crossed
\* When connect() or disconnect() has raised or returned, no client is left over.
NothingLeft == "left" \notin s.bad
\* connect() only raises CancelledError if its task was cancelled.
NoFalseCancel == "restart" \notin s.bad
\* A cancelled task gets its CancelledError.
CancelArrives == "swallowed" \notin s.bad
(* move_to returns only if the client is connected to that channel, through the voice
   server it got for it, and no earlier move of this program leaves it elsewhere. If
   Discord ignores a request to go back while an earlier move is on its way, the client
   can't tell. Nor can it tell another voice server from the first event of a move, if
   both are on their way at once, or if move_to is called before the client has followed
   the change or while an earlier request may be on its way. Those are the two
   exceptions. *)
HonestMove == s.bad \cap {"lie", "silent", "soon"} = {}
(* move_to doesn't time out if the client is there. The exception: the client had got the
   server event of a move, but not its state event, when move_to was called. The client
   takes that for another voice server, until it moves to another channel, or leaves and the
   server event of its next join doesn't pass that leave. *)
NoFalseTimeout == "false" \notin s.bad
\* After Discord has refused a client with a final code, it only joins if it was moved.
HeedsRefusal == "again" \notin s.bad
\* The library never moves the bot back to where it was before a move.
KeepsMoves == "wrong" \notin s.bad
\* A join asks for the channel that move_to() chose since the client left.
KeepsRequest == "older" \notin s.bad
\* A join doesn't time out if Discord has answered it. See NoStaleKick for s.crossed.
NoMissedAnswer == "missed" \in s.bad => s.crossed
\* A client whose session was replaced doesn't join before the guild of the new one is there.
WaitsForGuild == "early" \notin s.bad
\* Client.close() never waits out a timeout.
QuickExit == "slow" \notin s.bad
\* When Client.close() has returned, no voice client has a socket or a thread, whoever began to disconnect it.
ClosedLeavesNothing == s.exited => \A c \in Clients : s.k[c].gone /\ s.k[c].ws = "none"
\* move_to() doesn't return as if all was well after its timeout.
TimelyMove == "late" \notin s.bad
\* A client doesn't ask to leave if Discord can't have got a request to join from it.
NoPointlessLeave == "pointless" \notin s.bad

(* A client only ends because the program ended it, or its connect() raises. This is for
   configs whose faults don't end a client: neither a kick nor a refusal. NoStaleKick says
   when it may take its own leave for a kick. *)
EndsForAReason == [][\A c \in Clients : ~s.k[c].over /\ s'.k[c].over =>
    s'.ops > s.ops \/ s'.faults > s.faults \/ ~Reconnect \/ Connecting(s, c)
    \/ "stale" \in s'.bad]_s

(* Liveness *)

\* Every call ends, except a move without a timeout while its client lives.
CallsEnd == \A t \in Tasks :
    (Busy(t) /\ (s.u[t].pc # "mwait" \/ s.u[t].tmo \/ s.k[s.u[t].c].over)) ~>
        (~Busy(t) \/ (s.u[t].pc = "mwait" /\ ~s.u[t].tmo /\ ~s.k[s.u[t].c].over))

\* A registered client ends up connected where Discord has it, or it is removed.
Truthful == \/ s.reg = 0 \/ s.closing
            \/ /\ s.k[s.reg].st = "conn" /\ s.k[s.reg].ws = "open"
               /\ s.owner = s.reg /\ s.fresh = s.reg /\ s.k[s.reg].chan = s.place
Settles == <>[]Truthful

(* The bot ends up where the program wanted it. This is for configs in which nobody else moves it.
   Without the "overtaken" fix, a client that leaves while the answer to a move is on its way joins the channel from
   before, so Wanted leaves that out. WantedStrictly doesn't. If Discord has ignored
   the last request, because the bot may not enter the channel, the bot stays where it is until the next session. And a session
   can end before Discord has told the library of the last move; see SessionEnds. *)
WantedStrictly == s.reg = 0 \/ s.closing \/ s.ignored \/ s.want \in {0, s.place}
Wanted == s.crossed \/ WantedStrictly
WhereWanted == <>[]Wanted

\* A client that isn't registered ends up out of voice, with no task or socket.
Leftover(c) == s.reg # c /\ (s.owner = c \/ s.k[c].drv # "none" \/ s.k[c].ws # "none")
Vanishes == \A c \in Clients : <>[]~Leftover(c)

(* The same where the bot comes to rest: nothing goes on any more unless somebody calls something, or something goes
   wrong. As invariants, these also work for configs that are too large for the properties above. But they don't
   see a client that never comes to rest. *)
AtRest == ~ENABLED <<Gateway \/ Deliver \/ Exits \/ (\E c \in Clients : ClientStep(c))
                     \/ (\E t \in Tasks : TaskGoesOn(t))>>_s
RestsWell == AtRest => Truthful /\ \A c \in Clients : ~Leftover(c)
RestsWhereWanted == AtRest => Wanted
RestsWhereMoved == AtRest => WantedStrictly
=============================================================================
