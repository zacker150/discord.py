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
EXTENDS Naturals, Sequences, FiniteSets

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
         "drop"    the network closes a voice websocket
         "reject"  the voice server closes a handshake (ConnectionClosed)
         "refuse"  another error: the gateway can't send a join, or the voice
                   server can't be reached
         "full"    Discord ignores a join, as it does for a full channel
         "drain"   a send to the gateway writes its message, but returns only
                   after the answers have arrived *)
    Faults,
    Endless,    \* Faults that never stop.
    Reconnect,  \* connect(reconnect=...)
    Fixed       \* Bugs treated as fixed: see the README.

AllBugs == {"cancel", "restart", "joining", "handler", "force", "evict", "stale",
            "owed", "swallow", "oldpython", "silent", "movestate", "arrive",
            "pending", "gone", "clock", "channel", "late", "early", "shutdown"}

ASSUME /\ Fixed \subseteq AllBugs /\ Endless \subseteq Faults
       /\ Reconnect \in BOOLEAN /\ 0 \notin Tasks

VARIABLE s

Clients == 1..N
Channels == {1, 2}
Fix(bug) == bug \in Fixed

(* s.owner, s.place   the client whose join Discord serves, and the channel it
                      has the bot in. Both 0 if the bot isn't in voice.
   s.fresh            the client that knows the current voice server's token
   s.last             the task whose move_to put the bot there, or 0
   s.ev               voice events on their way from Discord, in order
   s.reg              the guild's entry in ConnectionState._voice_clients, or 0
   s.k[c]             a voice client; see Client
   s.u[t]             a user task; see Task
   s.closing          Client.close() has been called.  s.exited: it's done.
   s.reads            somebody still reads the gateway
   s.ops, s.faults    how many there have been
   s.bad              what has gone wrong; see the properties *)

(* An event: 1 or 2 is a VOICE_STATE_UPDATE with that channel. Server is a
   VOICE_SERVER_UPDATE. Asked(c) and Kicked(c) are a VOICE_STATE_UPDATE
   without a channel, because client c left or because a moderator did it. *)
Server == 3
Asked(c) == 10 + c
Kicked(c) == 20 + c
IsLeave(e) == e > 10

(* A VoiceConnectionState and its VoiceClient:
   st     _state: "disc" disconnected, "guild" set_guild_voice_state, "gotS"
          got_voice_state_update, "gotV" got_voice_server_update, "both"
          got_both_voice_updates, "ws" every later one, "conn" connected
   chan   VoiceClient.channel
   drv    what the task that runs the connection is doing; see Drivers
   role   that task is the _connector or the _runner
   res    how the _connector ended: "none" (it hasn't), "ok", "error", "timeout"
   ws     its websocket: "none" (or closed by us), "open", "c14" (closed with
          4014) or "c06" (closed with another code)
   due    leaves it expects to hear of. 0 or 1 is _expecting_disconnect.
   told   _disconnected is set
   sent   it has sent a join since it last left (only the "owed" fix uses it)
   heard  it has got a channel from Discord (only the "stale" fix does)
   req    the channel of its last request that Discord hasn't confirmed, or 0
          (only the "pending" fix does)
   over   somebody has called disconnect(cleanup=True) on it
   gone   its cleanup is done
   hs     event handlers waiting for a websocket to close: "restart" the
          connection, "setV" the state, or "clean" up *)
Client(ch) ==
    [st |-> "disc", chan |-> ch, drv |-> "join", role |-> "conn", res |-> "none",
     ws |-> "none", due |-> 0, told |-> FALSE, sent |-> FALSE, heard |-> FALSE,
     req |-> 0, over |-> FALSE, gone |-> FALSE, hs |-> {}]
Unused == [Client(1) EXCEPT !.drv = "none", !.gone = TRUE, !.over = TRUE]

(* Drivers:
     none    no such task
     join    about to send a join. The task may not have started yet.
     sent    the join is written, but the send hasn't returned ("drain")
     wait    _wait_for_state(got_both_voice_updates)
     open    _connect_websocket
     shake   _handshake_websocket
     back    rejected. It has left, and sleeps for 1 to 7 s.
     poll    the runner polls the websocket
     newsrv  _wait_for_new_server
     fopen, fshake   _follow_to_new_server
     lost    _reconnect_until_connected sleeps
     left    ... and has written its leave, but the send hasn't returned
     fclose  it called disconnect(), which closes the websocket
     fwait   ... and waits to hear that it left ("stale" fix) *)
Drivers == {"none", "join", "sent", "wait", "open", "shake", "back", "poll",
            "newsrv", "fopen", "fshake", "lost", "left", "fclose", "fwait"}

(* pc: idle; conn waits for connect(); mwait for a move; dclose and dwait for
   disconnect() to close the websocket and to hear that it left.
   exc: a CancelledError is on its way up while disconnect() finishes.
   tmo: the move has a timeout.  prev: the state it goes back to. *)
Idle == [pc |-> "idle", c |-> 0, ch |-> 0, exc |-> FALSE, tmo |-> FALSE, prev |-> "disc"]

Init == s = [owner |-> 0, place |-> 0, fresh |-> 0, last |-> 0, ev |-> <<>>, reg |-> 0,
             k |-> [c \in Clients |-> Unused], u |-> [t \in Tasks |-> Idle],
             closing |-> FALSE, exited |-> FALSE, reads |-> TRUE,
             ops |-> 0, faults |-> 0, bad |-> {}]

K(z, c, r) == [z EXCEPT !.k[c] = r]
Say(z, cond, what) == IF cond THEN [z EXCEPT !.bad = @ \cup {what}] ELSE z
Pending(ev) == \E i \in 1..Len(ev) : ev[i] = Server
\* Every event that is going to arrive has. Timeouts are much longer than that takes.
Quiet(z) == z.ev = <<>> \/ ~z.reads
Can(f) == f \in Faults /\ (f \in Endless \/ s.faults < MaxFaults)
Hurt(z, f) == IF f \in Endless THEN z ELSE [z EXCEPT !.faults = @ + 1]

-----------------------------------------------------------------------------
(* Discord *)

EndSocket(z, c, how) == IF c # 0 /\ z.k[c].ws = "open" THEN [z EXCEPT !.k[c].ws = how] ELSE z

Out(z, event) ==
    IF z.owner = 0 THEN z
    ELSE [EndSocket(z, z.owner, "c14") EXCEPT
            !.owner = 0, !.place = 0, !.fresh = 0, !.last = 0, !.ev = Append(@, event)]

(* Discord may close the old websocket after a move, or leave that to the client.
   Joining the channel it's already in changes nothing, so there's no new server. *)
In(z, c, ch, t) ==
    LET w == [z EXCEPT !.owner = c, !.place = ch, !.fresh = 0, !.last = t,
                       !.ev = @ \o <<ch, Server>>] IN
    IF z.owner = c /\ z.place = ch THEN {[z EXCEPT !.last = t, !.ev = Append(@, ch)]}
    ELSE IF z.owner = c THEN {w, EndSocket(w, c, "c14")}
    ELSE {EndSocket(w, z.owner, "c14")}

-----------------------------------------------------------------------------
(* Parts of VoiceConnectionState *)

\* change_voice_state(channel=None), and what _voice_disconnect does around it.
Leave(z, c, records) ==
    LET k == z.k[c]
        keep == Fix("evict") /\ z.reg \notin {0, c}
        due == IF Fix("owed") THEN k.due + (IF k.sent THEN 1 ELSE 0) ELSE 1
        w == Say(z, z.owner \notin {0, c}, "evict") IN
    IF keep THEN K(z, c, [k EXCEPT !.st = "disc", !.sent = FALSE])
    ELSE Out(K(w, c, [k EXCEPT !.st = "disc", !.sent = FALSE,
                               !.due = IF records THEN due ELSE @,
                               !.told = IF records THEN FALSE ELSE @]), Asked(c))

(* disconnect(cleanup=True) up to its first await. A task that isn't c's own stops
   c's runner. The "joining" fix stops its connector too, unless c is closing
   itself already. *)
Begin(z, c, own) ==
    LET k == z.k[c]
        stops == ~own /\ (IF Fix("joining") THEN ~k.over ELSE k.role = "run")
        r == [k EXCEPT !.over = TRUE,
                       !.drv = IF stops THEN "none" ELSE @,
                       !.res = IF stops /\ k.role = "conn" /\ @ = "none" THEN "error" ELSE @]
    IN Leave(K(z, c, r), c, TRUE)

\* The rest of disconnect(), and VoiceProtocol.cleanup().
Finish(z, c) ==
    LET w == K(z, c, [z.k[c] EXCEPT !.st = "disc", !.gone = TRUE, !.ws = "none"]) IN
    IF Fix("evict") THEN [w EXCEPT !.reg = IF @ = c THEN 0 ELSE @]
    ELSE [Say(w, z.reg \notin {0, c}, "evict") EXCEPT !.reg = 0]

IsOpen(z, c) == z.k[c].ws = "open"   \* Closing it takes a while.
\* The wait at the end of disconnect(wait=True) is over.
Heard(z, c) == IF Fix("owed") THEN z.k[c].due = 0 ELSE z.k[c].told
Waits(z, c) == /\ z.reg = c /\ ~Heard(z, c)
               /\ ~(Fix("shutdown") /\ z.closing)

\* The connector or the runner disconnects by itself.
OwnFinish(z, c, res) ==
    IF z.k[c].role = "conn" /\ res = "error" /\ Fix("stale") /\ Waits(z, c)
    THEN K(z, c, [z.k[c] EXCEPT !.drv = "fwait", !.res = res])
    ELSE K(Finish(z, c), c, [Finish(z, c).k[c] EXCEPT !.drv = "none", !.res = res])
OwnDisconnect(z, c, res) ==
    LET w == Begin(z, c, TRUE) IN
    IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.drv = "fclose", !.res = res, !.ws = "none"])
    ELSE OwnFinish(w, c, res)

\* What _inner_connect or _connect raised ends connect(), but not the runner.
Fails(z, c, res) ==
    IF z.k[c].role = "run" /\ Reconnect
    THEN K(z, c, [z.k[c] EXCEPT !.drv = "lost", !.ws = "none"])
    ELSE OwnDisconnect(z, c, res)

\* connect(wait=False), from an event handler.
Restart(z, c) ==
    IF Fix("handler") /\ z.k[c].over THEN z
    ELSE K(z, c, [z.k[c] EXCEPT !.drv = "join", !.role = "conn", !.res = "none"])

(* soft_disconnect and connect(wait=False). Cancelling the connector raises
   CancelledError in a task that awaits connect(). *)
StartOver(z, c, st) ==
    LET k == z.k[c]
        hit == {t \in Tasks : z.u[t].pc = "conn" /\ z.u[t].c = c /\ k.res = "none"}
        w == IF Fix("restart") \/ hit = {} THEN z
             ELSE [z EXCEPT !.u = [t \in Tasks |-> IF t \in hit THEN Idle ELSE z.u[t]],
                            !.bad = @ \cup {"restart"}]
        v == K(w, c, [k EXCEPT !.st = st, !.drv = "none", !.ws = "none"]) IN
    IF IsOpen(z, c) THEN K(v, c, [v.k[c] EXCEPT !.hs = @ \cup {"restart"}])
    ELSE Restart(v, c)

-----------------------------------------------------------------------------
(* The connector and the runner *)

(* _voice_connect. With the "early" fix, the state says so before the join is sent.
   "wrong": it puts the bot back where it was, though it was told of the move. *)
Join(c) ==
    LET k == s.k[c]
        before == Say(Say(s, k.over \/ s.reg # c, "zombie"),
                      s.owner = c /\ s.place # k.chan /\ s.last # 0
                        /\ \A i \in 1..Len(s.ev) : s.ev[i] \notin Channels, "wrong")
        ready == [k EXCEPT !.st = IF @ = "disc" THEN "guild" ELSE @, !.drv = "wait",
                           !.sent = TRUE, !.req = k.chan]
        slow == [ready EXCEPT !.st = IF Fix("early") THEN @ ELSE k.st, !.drv = "sent"]
    IN
    /\ k.drv = "join"
    /\ IF s.exited THEN s' = Fails(s, c, "error")
       ELSE \/ s' \in In(K(before, c, ready), c, k.chan, 0)
            \/ Can("drain") /\ s' \in In(Hurt(K(before, c, slow), "drain"), c, k.chan, 0)
            \/ Can("full") /\ s' = Hurt(K(before, c, ready), "full")
            \/ Can("refuse") /\ s' = Hurt(Fails(s, c, "error"), "refuse")

SendReturns(c) ==
    /\ s.k[c].drv = "sent"
    /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "wait", !.st = IF @ = "disc" THEN "guild" ELSE @])

GotBoth(c) ==
    /\ s.k[c].drv = "wait"
    /\ \/ s.k[c].st = "both" /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "open"])
       \/ s.k[c].st = "disc" /\ s' = Fails(s, c, "error")

(* The timeout of _connect. If Discord hasn't said anything, it isn't going to
   confirm a leave either. *)
JoinTimesOut(c) ==
    /\ s.k[c].drv = "wait" /\ s.k[c].st \notin {"both", "disc"}
    /\ Quiet(s)
    /\ s' = Fails(K(s, c, [s.k[c] EXCEPT !.sent = @ /\ s.k[c].st # "guild"]), c, "timeout")

OpenSocket(c) ==
    /\ s.k[c].drv \in {"open", "fopen"}
    /\ \/ s' = K(s, c, [s.k[c] EXCEPT !.st = "ws", !.ws = "open",
                                      !.drv = IF @ = "open" THEN "shake" ELSE "fshake"])
       \/ /\ Can("refuse")
          /\ s' = Hurt(Fails(s, c, "error"), "refuse")

\* Discord lets client c in. A client that was closed has no UDP socket.
Welcome(c) == s.owner = c /\ s.fresh = c /\ s.k[c].ws = "open" /\ ~s.k[c].gone

Connects(c) ==
    /\ s.k[c].drv \in {"shake", "fshake"} /\ Welcome(c)
    /\ s' = K(s, c, [s.k[c] EXCEPT !.st = "conn", !.due = 0, !.told = FALSE, !.drv = "poll",
                                   !.role = "run",
                                   !.res = IF s.k[c].role = "conn" THEN "ok" ELSE @])

(* The voice server closes the handshake. _inner_connect leaves, sleeps and tries
   again, up to five times. The model lets it give up after any of them. *)
Rejected(c) ==
    /\ s.k[c].drv \in {"shake", "fshake"}
    /\ ~Welcome(c) \/ Can("reject")
    /\ LET z == IF Welcome(c) THEN Hurt(s, "reject") ELSE s
           shut == K(z, c, [z.k[c] EXCEPT !.ws = "none"])
           left == Leave(shut, c, TRUE) IN
       \/ s' = Fails(shut, c, "error")
       \/ /\ Reconnect /\ s.k[c].drv = "shake" /\ s.k[c].st # "disc"
          /\ s' = K(left, c, [left.k[c] EXCEPT !.drv = "back"])

TriesAgain(c) ==
    /\ s.k[c].drv = "back" /\ Quiet(s)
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
       \/ /\ s.k[c].st \notin {"gotV", "both", "disc"} /\ Quiet(s)
          /\ s' = OwnDisconnect(s, c, "ok")

\* The runner sleeps, then leaves and joins again.
Reconnects(c) ==
    /\ s.k[c].drv = "lost"
    /\ LET now == Leave(s, c, TRUE)
           slow == Leave(s, c, Fix("early")) IN
       \/ s' = K(now, c, [now.k[c] EXCEPT !.drv = "join"])
       \/ Can("drain") /\ s' = Hurt(K(slow, c, [slow.k[c] EXCEPT !.drv = "left"]), "drain")

LeaveReturns(c) ==
    /\ s.k[c].drv = "left"
    /\ s' = K(s, c, [s.k[c] EXCEPT !.drv = "join", !.st = "disc",
                                   !.due = IF Fix("early") THEN @ ELSE 1,
                                   !.told = IF Fix("early") THEN @ ELSE FALSE])

OwnCloses(c) ==
    /\ s.k[c].drv = "fclose"
    /\ s' = OwnFinish(s, c, s.k[c].res)

OwnWaitEnds(c) ==
    /\ s.k[c].drv = "fwait"
    /\ ~Waits(s, c) \/ Quiet(s)
    /\ s' = K(Finish(s, c), c, [Finish(s, c).k[c] EXCEPT !.drv = "none"])

-----------------------------------------------------------------------------
(* voice_state_update and voice_server_update, for the registered client *)

StateArrives(z, c, ch) ==
    LET k == z.k[c]
        moved == ch # k.chan
        h == [k EXCEPT !.heard = TRUE, !.req = IF @ = ch THEN 0 ELSE @]
        there == [h EXCEPT !.chan = ch] IN
    CASE k.st = "guild" -> K(z, c, [there EXCEPT !.st = "gotS"])
      [] k.st = "gotV" -> K(z, c, [IF Fix("channel") THEN there ELSE h EXCEPT !.st = "both"])
      [] k.st = "conn" -> K(z, c, there)
      [] k.st = "disc" -> K(z, c, IF Fix("channel") /\ ~k.over THEN there ELSE h)
      [] OTHER -> IF moved THEN StartOver(K(z, c, there), c, "gotS") ELSE K(z, c, h)

(* The library remembers the token whatever its state. A connected client closes
   its websocket with 4014, which wakes its runner. *)
ServerArrives(z, c) ==
    LET k == z.k[c]
        w == [z EXCEPT !.fresh = IF Pending(z.ev) \/ z.owner # c THEN @ ELSE c]
        set == [k EXCEPT !.st = "gotV", !.ws = IF @ = "open" THEN "c14" ELSE @] IN
    CASE k.st = "guild" -> K(w, c, [k EXCEPT !.st = "gotV"])
      [] k.st = "gotS" -> K(w, c, [k EXCEPT !.st = "both"])
      [] k.st = "disc" -> w
      [] k.st = "conn" ->
            IF Fix("late") \/ k.ws # "open" THEN K(w, c, set)
            ELSE K(w, c, [set EXCEPT !.st = "conn", !.hs = @ \cup {"setV"}])
      [] OTHER -> StartOver(w, c, "gotV")

(* "stale": a client takes a leave for a kick, though it's an answer to a client
   that left. "cut" is explained at NoStaleKick. *)
LeaveArrives(z, c, e) ==
    LET k == z.k[c] IN
    IF k.due > 0 THEN K(z, c, [k EXCEPT !.due = @ - 1, !.told = TRUE])
    ELSE IF Fix("stale") /\ ~k.heard THEN z
    ELSE LET y == K(z, c, [k EXCEPT !.told = TRUE, !.sent = FALSE])
             w == Begin(Say(y, e # Kicked(c) /\ ~k.over, "stale"), c, FALSE) IN
         IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.hs = @ \cup {"clean"}, !.ws = "none"])
         ELSE Finish(w, c)

Deliver ==
    /\ s.ev # <<>> /\ s.reads
    /\ LET e == Head(s.ev)
           z == [s EXCEPT !.ev = Tail(@)] IN
       s' = IF s.reg = 0 THEN z
            ELSE IF e = Server THEN ServerArrives(z, s.reg)
            ELSE IF IsLeave(e) THEN LeaveArrives(z, s.reg, e)
            ELSE StateArrives(z, s.reg, e)

\* The websocket an event handler was closing has closed.
HandlerGoesOn(c) == \E h \in s.k[c].hs :
    LET z == K(s, c, [s.k[c] EXCEPT !.hs = @ \ {h}]) IN
    s' = CASE h = "restart" -> Restart(z, c)
           [] h = "setV" -> K(z, c, [z.k[c] EXCEPT !.st = "gotV"])
           [] h = "clean" -> Finish(z, c)

-----------------------------------------------------------------------------
(* User tasks *)

Busy(t) == s.u[t].pc # "idle"
Return(z, t) == [z EXCEPT !.u[t] = Idle]
Call(t, op) == op \in Ops /\ ~Busy(t) /\ ~s.closing /\ s.ops < MaxOps
Called == [s EXCEPT !.ops = @ + 1]

\* Nothing refers to a client that can be reused.
Free(c) == /\ s.k[c].gone /\ s.k[c].drv = "none" /\ s.k[c].hs = {} /\ s.reg # c
           /\ \A t \in Tasks : s.u[t].c # c
           /\ s.owner # c

(* Connectable.connect. If a client is registered, it raises and changes nothing. *)
Connect(t, ch) ==
    /\ Call(t, "connect") /\ s.reg = 0
    /\ \E c \in Clients :
        /\ Free(c) /\ \A d \in 1..(c - 1) : ~Free(d)
        /\ s' = [Called EXCEPT !.reg = c, !.k[c] = Client(ch),
                               !.u[t] = [Idle EXCEPT !.pc = "conn", !.c = c]]

\* "left": connect() has raised, but its client is still there.
Left(z, c) == ~z.k[c].gone \/ z.reg = c

ConnectReturns(t) ==
    LET c == s.u[t].c IN
    /\ s.u[t].pc = "conn"
    /\ s.k[c].res = "ok" \/ (s.k[c].res # "none" /\ s.k[c].drv = "none")
    /\ \/ s.k[c].res = "ok" /\ s' = Return(s, t)
       \* Connectable.connect catches the TimeoutError and disconnects again.
       \/ s.k[c].res = "timeout" /\ s' = Return(Finish(Begin(s, c, FALSE), c), t)
       \/ s.k[c].res = "error" /\ s.k[c].gone /\ s' = Return(Say(s, Left(s, c), "left"), t)

\* disconnect(wait=True) once the websocket is closed.
Wait(z, t, c) ==
    IF Waits(z, c) THEN [z EXCEPT !.u[t].pc = "dwait"]
    ELSE Return(Finish(z, c), t)

Disconnects(z, t, c, exc) ==
    LET w == [Begin(z, c, FALSE) EXCEPT !.u[t] = [Idle EXCEPT !.pc = "dclose", !.c = c, !.exc = exc]] IN
    IF IsOpen(z, c) THEN K(w, c, [w.k[c] EXCEPT !.ws = "none"])
    ELSE Wait(w, t, c)

(* The connector is cancelled with the task that awaits it, unless it's done. It
   closes its websocket and leaves the rest as it is. The "cancel" fix calls
   disconnect() instead. *)
CancelConnect(t) ==
    LET c == s.u[t].c
        k == s.k[c]
        z == Hurt(s, "cancel")
        soft == IF k.res # "none" THEN z
                ELSE K(z, c, [k EXCEPT !.drv = "none", !.ws = "none",
                                       !.st = IF k.drv = "join" THEN @ ELSE "both"])
    IN
    /\ s.u[t].pc = "conn" /\ Can("cancel")
    /\ IF Fix("cancel") THEN s' = Disconnects(z, t, c, TRUE)
       ELSE IF k.drv \in {"fclose", "fwait"}
       THEN s' = Return(K(Finish(z, c), c, [Finish(z, c).k[c] EXCEPT !.drv = "none"]), t)
       ELSE s' = Return(Say(soft, Left(soft, c), "left"), t)

(* VoiceClient.disconnect, on any client the program may still have. *)
Disconnect(t, c, force) ==
    /\ Call(t, "disconnect")
    /\ s.k[c] # Unused
    /\ IF force \/ Fix("force") \/ s.k[c].st = "conn" THEN s' = Disconnects(Called, t, c, FALSE)
       ELSE s' = LET w == Called IN
                 [Say(Say(w, s.reg \notin {0, c} /\ ~Fix("evict"), "evict"),
                      s.reg = c /\ ~s.k[c].over, "halfway")
                  EXCEPT !.reg = IF Fix("evict") /\ @ # c THEN @ ELSE 0]

SocketCloses(t) ==
    /\ s.u[t].pc = "dclose"
    /\ s' = Wait(s, t, s.u[t].c)

(* "slow": Client.close() waits for something that can't come.
   On Python 3.8 to 3.10, asyncio.TimeoutError isn't TimeoutError. *)
WaitEnds(t) ==
    LET c == s.u[t].c IN
    /\ s.u[t].pc = "dwait"
    /\ \/ ~Waits(s, c) /\ s' = Return(Finish(s, c), t)
       \/ /\ Waits(s, c) /\ Quiet(s)
          /\ LET z == Say(s, s.closing, "slow") IN
             s' = IF Fix("oldpython") THEN Return(Finish(z, c), t)
                  ELSE Return(Say(z, Left(z, c), "left"), t)

\* Cancelled while it closes the websocket, disconnect() still waits at the end.
CancelDisconnect(t) ==
    LET c == s.u[t].c
        z == [Hurt(s, "cancel") EXCEPT !.u[t].exc = TRUE] IN
    /\ s.u[t].pc \in {"dclose", "dwait"} /\ Can("cancel") /\ ~s.closing
    /\ s' = IF s.u[t].pc = "dclose" THEN Wait(z, t, c)
            ELSE Return(Finish(Say(Say(z, ~s.u[t].exc /\ ~Fix("swallow"), "swallowed"), 
                                   Waits(z, c), "cut"), c), t)

(* "lie": move_to returned as if it had worked, and nobody but this program has
   moved the bot, but it isn't connected there. *)
Skips(t, c, ch) == /\ ch = s.k[c].chan
                   /\ ~Fix("pending") \/ s.k[c].req \in {0, ch}

MoveTo(t, c, ch, tmo) ==
    LET k == s.k[c]
        z == Say(Called, k.over, "zombie")
        r == [k EXCEPT !.st = IF Fix("movestate") THEN @ ELSE "guild", !.sent = TRUE, !.req = ch]
        w == [K(z, c, r) EXCEPT !.u[t] = [pc |-> "mwait", c |-> c, ch |-> ch, exc |-> FALSE,
                                          tmo |-> tmo, prev |-> k.st]] IN
    /\ Call(t, "move")
    /\ k # Unused
    /\ IF Fix("gone") /\ k.over THEN s' = Called
       ELSE IF Skips(t, c, ch)
       THEN s' = Say(Called, s.place \notin {0, ch} /\ s.last # 0, "lie")
       ELSE \/ s' \in In(w, c, ch, t)
            \/ Can("full") /\ s' = Hurt(w, "full")

Arrived(t) ==
    LET k == s.k[s.u[t].c] IN
    k.st = "conn" /\ (Fix("arrive") => k.chan = s.u[t].ch)

MoveReturns(t) ==
    LET k == s.k[s.u[t].c] IN
    /\ s.u[t].pc = "mwait" /\ Arrived(t)
    /\ s' = Return(Say(s, k.chan # s.u[t].ch, "lie"), t)

MoveFindsItGone(t) ==
    /\ s.u[t].pc = "mwait" /\ Fix("gone") /\ s.k[s.u[t].c].over
    /\ s' = Return(s, t)

GoesBack(z, t, always) ==
    LET k == z.k[z.u[t].c]
        r == [k EXCEPT !.st = IF always /\ @ = "guild" THEN z.u[t].prev ELSE @] IN
    IF Fix("movestate") THEN z ELSE K(z, z.u[t].c, r)

(* Every change of state restarts move_to's timer, unless "clock" is fixed. So the
   timeout can only pass while the client isn't trying anything. *)
Steady(c) == s.k[c].drv \in {"none", "poll", "wait", "newsrv", "fclose", "fwait"}

MoveTimesOut(t) ==
    LET c == s.u[t].c
        z == GoesBack(s, t, TRUE)
        k == z.k[c] IN
    /\ s.u[t].pc = "mwait" /\ s.u[t].tmo /\ ~Arrived(t)
    /\ Quiet(s) /\ (Fix("clock") \/ Steady(c))
    /\ s' = Return(Say(K(z, c, [k EXCEPT !.req = IF @ = s.u[t].ch THEN 0 ELSE @]),
                       ~Fix("silent"), "silent"), t)

CancelMove(t) ==
    /\ s.u[t].pc = "mwait" /\ Can("cancel")
    /\ s' = Return(Hurt(s, "cancel"), t)

(* Client.close, from a task or because of Ctrl+C. The second has cancelled the task
   that reads the gateway. *)
Close(t, reads) ==
    /\ Call(t, "close")
    /\ LET z == [Called EXCEPT !.closing = TRUE, !.reads = reads] IN
       s' = IF s.reg = 0 THEN z ELSE Disconnects(z, t, s.reg, FALSE)

Exits ==
    /\ s.closing /\ ~s.exited
    /\ \A t \in Tasks : s.u[t].pc \notin {"dclose", "dwait"}
    /\ s' = [s EXCEPT !.exited = TRUE, !.reads = FALSE]

-----------------------------------------------------------------------------
(* Faults that no other step includes *)

Kick == /\ Can("kick") /\ s.owner # 0
        /\ s' = Hurt(Out(s, Kicked(s.owner)), "kick")

ModeratorMoves == /\ Can("move") /\ s.owner # 0
                  /\ s' \in In(Hurt(s, "move"), s.owner, 3 - s.place, 0)

Drop(c) == /\ Can("drop") /\ s.k[c].ws = "open" /\ s.k[c].drv = "poll"
           /\ s' = Hurt(EndSocket(s, c, "c06"), "drop")

-----------------------------------------------------------------------------

ClientStep(c) ==
    \/ Join(c) \/ SendReturns(c) \/ GotBoth(c) \/ JoinTimesOut(c) \/ OpenSocket(c)
    \/ Connects(c) \/ Rejected(c) \/ TriesAgain(c) \/ Polls(c) \/ NewServer(c)
    \/ Reconnects(c) \/ LeaveReturns(c) \/ OwnCloses(c) \/ OwnWaitEnds(c)
    \/ HandlerGoesOn(c)

TaskGoesOn(t) ==
    \/ ConnectReturns(t) \/ SocketCloses(t) \/ WaitEnds(t)
    \/ MoveReturns(t) \/ MoveFindsItGone(t) \/ MoveTimesOut(t)

Calls(t) ==
    \/ \E ch \in Channels : Connect(t, ch)
    \/ \E c \in Clients, force \in BOOLEAN : Disconnect(t, c, force)
    \/ \E c \in Clients, ch \in Channels, tmo \in BOOLEAN : MoveTo(t, c, ch, tmo)
    \/ \E reads \in BOOLEAN : Close(t, reads)

Cancels(t) == CancelConnect(t) \/ CancelDisconnect(t) \/ CancelMove(t)

Next ==
    \/ Deliver \/ Exits \/ Kick \/ ModeratorMoves
    \/ \E c \in Clients : ClientStep(c) \/ Drop(c)
    \/ \E t \in Tasks : TaskGoesOn(t) \/ Calls(t) \/ Cancels(t)

(* Whatever can go on eventually does, also if it's only possible on and off.
   Nobody has to call anything, and nothing has to go wrong. A handshake that keeps
   being possible works in the end. *)
Fairness ==
    /\ WF_s(Deliver) /\ WF_s(Exits)
    /\ \A c \in Clients :
        /\ WF_s(ClientStep(c))
        /\ SF_s(Connects(c)) /\ SF_s(HandlerGoesOn(c)) /\ SF_s(JoinTimesOut(c))
    /\ \A t \in Tasks : WF_s(TaskGoesOn(t)) /\ SF_s(TaskGoesOn(t))

Spec == Init /\ [][Next]_s /\ Fairness

-----------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ s.owner \in 0..N /\ s.place \in 0..2 /\ s.fresh \in 0..N /\ s.reg \in 0..N
    /\ (s.owner = 0) = (s.place = 0)
    /\ \A c \in Clients :
        /\ s.k[c].st \in {"disc", "guild", "gotS", "gotV", "both", "ws", "conn"}
        /\ s.k[c].drv \in Drivers /\ s.k[c].ws \in {"none", "open", "c14", "c06"}
        /\ s.k[c].chan \in Channels /\ s.k[c].due \in 0..4
        /\ s.k[c].hs \subseteq {"restart", "setV", "clean"}
    /\ \A t \in Tasks : s.u[t].pc \in {"idle", "conn", "mwait", "dclose", "dwait"}

\* An ended client never unregisters its replacement or takes it out of voice.
NoEviction == "evict" \notin s.bad
\* A client never joins, or moves, after somebody disconnected it.
StaysEnded == "zombie" \notin s.bad
\* disconnect() disconnects, whatever the client is doing.
FullDisconnect == "halfway" \notin s.bad
(* A client only takes a leave for a kick if it is one. That isn't promised after
   somebody cancelled the wait for that leave. *)
NoStaleKick == "stale" \in s.bad => "cut" \in s.bad
\* When connect() or disconnect() has raised or returned, no client is left over.
NothingLeft == "left" \notin s.bad
\* connect() only raises CancelledError if its task was cancelled.
NoFalseCancel == "restart" \notin s.bad
\* A cancelled task gets its CancelledError.
CancelArrives == "swallowed" \notin s.bad
\* move_to returns only if the client is connected to that channel.
HonestMove == s.bad \cap {"lie", "silent"} = {}
\* The library never undoes a move it has been told of.
KeepsMoves == "wrong" \notin s.bad
\* Client.close() never waits out a timeout.
QuickExit == "slow" \notin s.bad

(* Liveness *)

\* Every call ends, except a move without a timeout while its client lives.
CallsEnd == \A t \in Tasks :
    (Busy(t) /\ (s.u[t].pc # "mwait" \/ s.u[t].tmo \/ s.k[s.u[t].c].over)) ~> ~Busy(t)

\* A registered client ends up connected where Discord has it, or it is removed.
Truthful == \/ s.reg = 0 \/ s.closing
            \/ /\ s.k[s.reg].st = "conn" /\ s.k[s.reg].ws = "open"
               /\ s.owner = s.reg /\ s.fresh = s.reg /\ s.k[s.reg].chan = s.place
Settles == <>[]Truthful

\* A client that isn't registered ends up out of voice, with no task or socket.
Leftover(c) == s.reg # c /\ (s.owner = c \/ s.k[c].drv # "none" \/ s.k[c].ws # "none")
Vanishes == \A c \in Clients : <>[]~Leftover(c)
=============================================================================
