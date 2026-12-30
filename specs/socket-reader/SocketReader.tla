---------------------------- MODULE SocketReader ----------------------------
(***************************************************************************)
(* The thread that reads voice UDP packets (discord/voice_state.py,        *)
(* SocketReader) and everything that touches it: the event loop            *)
(* (VoiceConnectionState and DiscordVoiceWebSocket.discover_ip), other     *)
(* threads that add and remove listeners, and the network.                 *)
(*                                                                         *)
(* Three threads run here:                                                 *)
(*   "loop"    the event loop. It opens, closes and replaces the socket.   *)
(*   "ext"     a receive extension's own thread.                           *)
(*   "reader"  the SocketReader thread itself.                             *)
(*                                                                         *)
(* register, unregister, pause, resume and stop take several steps, and    *)
(* another thread can run between any two of them.                         *)
(*                                                                         *)
(* Fixed is the set of bugs treated as fixed. {} is the code as it is.     *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
    Fixed,      \* names of the fixed bugs, a subset of Bugs
    MaxSock,    \* how many sockets the event loop may create
    MaxGen,     \* how many voice servers it may connect to, one IP discovery each
    MaxSoft,    \* how many soft disconnects
    MaxOps,     \* how many times an extension registers or unregisters
    MaxAudio,   \* how many audio packets arrive
    ExtCbs      \* the extension's listeners

Bugs == {"StartupReset", "NoLock", "StopUndone", "SkippedListener",
         "SelectLimit", "StaleAnswer"}
ASSUME Fixed \subseteq Bugs

IsFixed(b) == b \in Fixed

Threads == {"loop", "ext", "reader"}
Gens    == 1..MaxGen     \* a voice server; also names its discovery's listener
\* A packet is g, the answer of server g to a discovery, or -g, audio from it.
Nothing == 0
Packets == (-MaxGen)..MaxGen
From(p) == IF p < 0 THEN -p ELSE p
NoOp    == [n |-> "none", pc |-> 0, cb |-> 0]
QMax    == 2             \* packets the kernel holds for the socket

VARIABLES
    \* fields of SocketReader
    end,        \* _end
    running,    \* _running
    idle,       \* _idle_paused
    cbs,        \* _callbacks
    lock,       \* the lock the fix adds: its holder, or "free"
    \* which reader method each thread is inside of, and how far
    op,
    \* the reader thread
    rpc,        \* its position in run/_do_run
    rsel,       \* the socket it passed to select
    pkt,        \* the packet it holds
    snap,       \* what is left of the fix's copy of _callbacks
    idx,        \* position in the for loop
    \* the socket
    sock,       \* number of the current socket, 0 = MISSING
    sopen,      \* it is open
    bigfd,      \* its descriptor is 1024 or more
    q,          \* packets waiting in the kernel
    \* the event loop
    lpc,        \* what it does next, without giving other tasks a turn
    gen,        \* number of the latest discovery
    disc,       \* "none", "wait" (discover_ip is waiting) or "done"
    got,        \* the discovery whose answer discover_ip used
    net,        \* discoveries with an answer on its way
    ready,      \* the answers in set_result calls queued by call_soon_threadsafe
    unregs,     \* discovery listeners about to be removed (done callbacks)
    \* bounds
    softs, ends, ops, audio,
    \* history, only for the properties
    owed,       \* listeners that must still get the packet being handed out
    missed,     \* a listener did not get a packet it should have
    errs        \* select errors in a row on an unchanged socket

fields  == <<end, running, idle, cbs, lock>>
rvars   == <<rsel, pkt, snap, idx>>
svars   == <<sock, sopen, bigfd, q>>
lvars   == <<lpc, gen, disc, got, net, ready, unregs, softs, ends>>
bounds  == <<ops, audio>>
history == <<owed, missed, errs>>
vars    == <<fields, op, rpc, rvars, svars, lvars, bounds, history>>

Range(s) == {s[i] : i \in 1..Len(s)}
Remove(s, x) ==     \* list.remove: drops the first match
    LET i == CHOOSE j \in 1..Len(s) : s[j] = x /\ \A k \in 1..(j-1) : s[k] # x
    IN SubSeq(s, 1, i-1) \o SubSeq(s, i+1, Len(s))

Init ==
    /\ end = FALSE /\ running = FALSE /\ cbs = <<>> /\ lock = "free"
    \* The fix gives __init__ the values that run() writes today.
    /\ idle = ~IsFixed("StartupReset")
    /\ rpc = IF IsFixed("StartupReset") THEN "top" ELSE "run_clear_end"
    /\ op = [t \in Threads |-> NoOp]
    /\ rsel = 0 /\ pkt = Nothing /\ snap = <<>> /\ idx = 1
    /\ sock = 0 /\ sopen = FALSE /\ bigfd = FALSE /\ q = <<>>
    /\ lpc = "idle" /\ gen = 0 /\ disc = "none" /\ got = 0
    /\ net = {} /\ ready = {} /\ unregs = {}
    /\ softs = 0 /\ ends = 0 /\ ops = 0 /\ audio = 0
    /\ owed = {} /\ missed = FALSE /\ errs = 0

---------------------------------------------------------------------------
(* The methods of SocketReader, one shared access per step.                *)

\* _running.set(): also wakes a reader that is already waiting, even if
\* someone clears the event again before it gets to run.
SetRunning ==
    /\ running' = TRUE
    /\ rpc' = IF rpc = "parked" THEN "top" ELSE rpc

Begin(t, name, cb) == op' = [op EXCEPT ![t] = [n |-> name, pc |-> 1, cb |-> cb]]

Goto(t, pc) ==
    /\ op' = [op EXCEPT ![t].pc = pc]
    /\ lock' = IF IsFixed("NoLock") THEN t ELSE lock
Return(t) ==
    /\ op' = [op EXCEPT ![t] = NoOp]
    /\ lock' = "free"

In(t, name, pc) ==
    /\ op[t].n = name /\ op[t].pc = pc
    /\ lock \in {"free", t}

Register(t) ==          \* SocketReader.register
    \/ /\ In(t, "register", 1)
       /\ cbs' = Append(cbs, op[t].cb)
       /\ Goto(t, 2)
       /\ UNCHANGED <<end, running, idle, rpc, owed>>
    \/ /\ In(t, "register", 2)
       /\ IF idle THEN Goto(t, 3) ELSE Return(t)
       /\ UNCHANGED <<end, running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "register", 3)
       /\ idle' = FALSE
       /\ Goto(t, 4)
       /\ UNCHANGED <<end, running, cbs, rpc, owed>>
    \/ /\ In(t, "register", 4)
       /\ SetRunning
       /\ Return(t)
       /\ UNCHANGED <<end, idle, cbs, owed>>

Unregister(t) ==        \* SocketReader.unregister
    \/ /\ In(t, "unregister", 1)
       /\ IF op[t].cb \in Range(cbs)
          THEN /\ cbs' = Remove(cbs, op[t].cb)
               /\ owed' = owed \ {op[t].cb}
               /\ Goto(t, 2)
          ELSE Return(t) /\ UNCHANGED <<cbs, owed>>
       /\ UNCHANGED <<end, running, idle, rpc>>
    \/ /\ In(t, "unregister", 2)        \* not self._callbacks
       /\ IF cbs = <<>> THEN Goto(t, 3) ELSE Return(t)
       /\ UNCHANGED <<end, running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "unregister", 3)        \* self._running.is_set()
       /\ IF running /\ ~(IsFixed("StopUndone") /\ end)
          THEN Goto(t, 4) ELSE Return(t)
       /\ UNCHANGED <<end, running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "unregister", 4)
       /\ idle' = TRUE
       /\ Goto(t, 5)
       /\ UNCHANGED <<end, running, cbs, rpc, owed>>
    \/ /\ In(t, "unregister", 5)
       /\ running' = FALSE
       /\ Return(t)
       /\ UNCHANGED <<end, idle, cbs, rpc, owed>>

Pause(t) ==             \* SocketReader.pause
    \/ /\ In(t, "pause", 1)
       /\ IF IsFixed("StopUndone") /\ end
          THEN Return(t) /\ UNCHANGED idle
          ELSE Goto(t, 2) /\ idle' = FALSE
       /\ UNCHANGED <<end, running, cbs, rpc, owed>>
    \/ /\ In(t, "pause", 2)
       /\ running' = FALSE
       /\ Return(t)
       /\ UNCHANGED <<end, idle, cbs, rpc, owed>>

Resume(t) ==            \* SocketReader.resume
    \/ /\ In(t, "resume", 1)            \* self._running.is_set()
       /\ IF running THEN Return(t) ELSE Goto(t, 2)
       /\ UNCHANGED <<end, running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "resume", 2)            \* not self._callbacks
       /\ IF cbs = <<>> THEN Goto(t, 3) ELSE Goto(t, 4)
       /\ UNCHANGED <<end, running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "resume", 3)
       /\ idle' = TRUE
       /\ Return(t)
       /\ UNCHANGED <<end, running, cbs, rpc, owed>>
    \/ /\ In(t, "resume", 4)
       /\ idle' = FALSE
       /\ Goto(t, 5)
       /\ UNCHANGED <<end, running, cbs, rpc, owed>>
    \/ /\ In(t, "resume", 5)
       /\ SetRunning
       /\ Return(t)
       /\ UNCHANGED <<end, idle, cbs, owed>>

Stop(t) ==              \* SocketReader.stop
    \/ /\ In(t, "stop", 1)
       /\ end' = TRUE
       /\ Goto(t, 2)
       /\ UNCHANGED <<running, idle, cbs, rpc, owed>>
    \/ /\ In(t, "stop", 2)
       /\ SetRunning
       /\ Return(t)
       /\ UNCHANGED <<end, idle, cbs, owed>>

MethodStep(t) ==
    /\ \/ Register(t) \/ Unregister(t) \/ Pause(t) \/ Resume(t) \/ Stop(t)
    /\ UNCHANGED <<rvars, svars, lvars, bounds, missed, errs>>

---------------------------------------------------------------------------
(* The reader thread.                                                      *)

At(pc) == rpc = pc /\ op["reader"] = NoOp

RunClearEnd ==          \* run: self._end.clear()
    /\ At("run_clear_end")
    /\ end' = FALSE
    /\ rpc' = "run_set_running"
    /\ UNCHANGED <<running, idle, cbs, lock, op, rvars, svars, lvars, bounds, history>>

RunSetRunning ==        \* run: self._running.set()
    /\ At("run_set_running")
    /\ running' = TRUE
    /\ rpc' = "run_pause"
    /\ UNCHANGED <<end, idle, cbs, lock, op, rvars, svars, lvars, bounds, history>>

RunPause ==             \* run: self.pause()
    /\ At("run_pause")
    /\ Begin("reader", "pause", 0)
    /\ rpc' = "top"
    /\ UNCHANGED <<fields, rvars, svars, lvars, bounds, history>>

CheckEnd ==             \* _do_run: while not self._end.is_set(), and run's finally
    /\ At("top")
    /\ IF end THEN rpc' = "done" /\ cbs' = <<>>
              ELSE rpc' = "check_running" /\ UNCHANGED cbs
    /\ UNCHANGED <<end, running, idle, lock, op, rvars, svars, lvars, bounds, history>>

CheckRunning ==         \* _do_run: if not self._running.is_set()
    /\ At("check_running")
    /\ rpc' = IF running THEN "select" ELSE "wait"
    /\ UNCHANGED <<fields, op, rvars, svars, lvars, bounds, history>>

EnterWait ==            \* _do_run: self._running.wait()
    /\ At("wait")
    /\ rpc' = IF running THEN "top" ELSE "parked"
    /\ errs' = 0
    /\ UNCHANGED <<fields, op, rvars, svars, lvars, bounds, owed, missed>>

SelectError ==          \* the last pass after stop() is not counted
    /\ errs' = IF errs < 2 /\ ~end THEN errs + 1 ELSE errs
    /\ rpc' = "top"
SelectTimeout ==
    /\ errs' = 0
    /\ rpc' = "top"

EnterSelect ==          \* _do_run: select.select([self.state.socket], ...) starts
    /\ At("select")
    /\ IF sock = 0 \/ ~sopen \/ (bigfd /\ ~IsFixed("SelectLimit"))
       THEN SelectError /\ UNCHANGED rsel
       ELSE rsel' = sock /\ rpc' = "selecting" /\ UNCHANGED errs
    /\ UNCHANGED <<fields, op, pkt, snap, idx, svars, lvars, bounds, owed, missed>>

LeaveSelect ==          \* _do_run: select returns
    /\ At("selecting")
    /\ IF rsel = sock /\ sopen
       THEN IF q # <<>> THEN rpc' = "recv" /\ errs' = 0 ELSE SelectTimeout
       ELSE \* The socket was closed or replaced meanwhile. Windows reports an
            \* error, Linux waits for the timeout; a packet may just have come.
            \/ SelectError
            \/ SelectTimeout
            \/ rpc' = "recv" /\ errs' = 0
    /\ rsel' = 0
    /\ UNCHANGED <<fields, op, pkt, snap, idx, svars, lvars, bounds, owed, missed>>

Recv ==                 \* _do_run: self.state.socket.recv(2048)
    /\ At("recv")
    /\ IF sopen /\ q # <<>>
       THEN /\ pkt' = Head(q) /\ q' = Tail(q)
            /\ owed' = Range(cbs)
            /\ rpc' = "deliver"
       ELSE rpc' = "top" /\ UNCHANGED <<pkt, q, owed>>
    /\ UNCHANGED <<fields, op, rsel, snap, idx, sock, sopen, bigfd, lvars, bounds, missed, errs>>

StartDelivery ==        \* _do_run: for cb in self._callbacks (the fix copies the list)
    /\ At("deliver")
    /\ snap' = IF IsFixed("SkippedListener") THEN cbs ELSE <<>>
    /\ rpc' = IF IsFixed("StaleAnswer") THEN "check_peer" ELSE "next_cb"
    /\ UNCHANGED <<fields, op, rsel, pkt, idx, svars, lvars, bounds, history>>

\* The server that the current socket is connected to, as getpeername() says.
\* A closed or new socket has none.
Peer == IF disc = "none" THEN 0 ELSE gen

\* The StaleAnswer fix, after the list is copied: a packet from another server
\* than the socket's was waiting since before the move. It is dropped.
CheckPeer ==
    /\ At("check_peer")
    /\ IF Peer # 0 /\ From(pkt) # Peer
       THEN /\ rpc' = "top" /\ pkt' = Nothing /\ snap' = <<>> /\ owed' = {}
       ELSE rpc' = "next_cb" /\ UNCHANGED <<pkt, snap, owed>>
    /\ UNCHANGED <<fields, op, rsel, idx, svars, lvars, bounds, missed, errs>>

\* The SkippedListener fix, before each call: if cb not in self._callbacks. A
\* listener that was removed since the list was copied is left out. Another
\* thread can still remove it between this check and the call.
CheckRegistered ==
    /\ At("next_cb") /\ IsFixed("SkippedListener") /\ snap # <<>>
    /\ IF Head(snap) \in Range(cbs)
       THEN rpc' = "call" /\ UNCHANGED snap
       ELSE snap' = Tail(snap) /\ UNCHANGED rpc
    /\ UNCHANGED <<fields, op, rsel, pkt, idx, svars, lvars, bounds, history>>

\* The rest of the for loop: over the copy, or by position in the live list.
Rest == IF IsFixed("SkippedListener") THEN snap ELSE SubSeq(cbs, idx, Len(cbs))
Calling == At(IF IsFixed("SkippedListener") THEN "call" ELSE "next_cb") /\ Rest # <<>>
Advance ==
    /\ rpc' = "next_cb"
    /\ IF IsFixed("SkippedListener")
       THEN snap' = Tail(snap) /\ UNCHANGED idx
       ELSE idx' = idx + 1 /\ UNCHANGED snap

EndDelivery ==          \* _do_run: the for loop ends
    /\ At("next_cb") /\ Rest = <<>>
    /\ missed' = (missed \/ owed # {})
    /\ owed' = {} /\ pkt' = Nothing /\ snap' = <<>> /\ idx' = 1
    /\ rpc' = "top"
    /\ UNCHANGED <<fields, op, rsel, svars, lvars, bounds, errs>>

\* _do_run: cb(data), where cb is discover_ip's get_ip_packet. An answer handed to
\* a discovery that already ended does nothing (set_result sees fut.done()), so
\* the model doesn't keep it.
CallDiscovery ==
    /\ Calling /\ Head(Rest) \in Gens
    /\ LET cb == Head(Rest) IN
       /\ owed' = owed \ {cb}
       /\ ready' = IF pkt > 0 /\ disc = "wait" /\ cb = gen
                   THEN ready \cup {pkt} ELSE ready
    /\ Advance
    /\ UNCHANGED <<fields, op, rsel, pkt, svars, lpc, gen, disc, got, net,
                   unregs, softs, ends, bounds, missed, errs>>

\* _do_run: cb(data), where cb is an extension's listener. It may remove itself
\* or add another listener before it returns.
CallExtension ==
    /\ Calling /\ Head(Rest) \in ExtCbs
    /\ LET cb == Head(Rest) IN
       /\ owed' = owed \ {cb}
       /\ \/ UNCHANGED <<op, ops>>
          \/ /\ ops < MaxOps /\ ops' = ops + 1
             /\ \/ Begin("reader", "unregister", cb)
                \/ \E c \in ExtCbs \ Range(cbs) : Begin("reader", "register", c)
    /\ Advance
    /\ UNCHANGED <<fields, rsel, pkt, svars, lvars, audio, missed, errs>>

ReaderStep ==
    \/ MethodStep("reader")
    \/ RunClearEnd \/ RunSetRunning \/ RunPause
    \/ CheckEnd \/ CheckRunning \/ EnterWait
    \/ EnterSelect \/ LeaveSelect \/ Recv
    \/ StartDelivery \/ CheckPeer \/ CheckRegistered \/ EndDelivery
    \/ CallDiscovery \/ CallExtension

---------------------------------------------------------------------------
(* The event loop. lpc = "idle" means other tasks can run.                 *)

LoopFree == lpc = "idle" /\ op["loop"] = NoOp

\* VoiceConnectionState._create_socket, from voice_server_update
CreateSocket ==
    /\ LoopFree /\ ends = 0 /\ ~sopen /\ sock < MaxSock
    /\ sock' = sock + 1 /\ sopen' = TRUE /\ q' = <<>> /\ errs' = 0
    /\ bigfd' \in (IF IsFixed("SelectLimit") THEN {FALSE} ELSE BOOLEAN)
    /\ Begin("loop", "resume", 0)
    /\ UNCHANGED <<fields, rpc, rvars, lvars, bounds, owed, missed>>

\* The same while a socket is open: voice_server_update after move_to() has set
\* the state to set_guild_voice_state. There is no pause, and the old socket is
\* only closed when nothing refers to it anymore. A discovery that still waits
\* sends on the new socket, which raises because that isn't connected yet.
ReplaceSocket ==
    /\ LoopFree /\ ends = 0 /\ sopen /\ sock < MaxSock
    /\ sock' = sock + 1 /\ q' = <<>> /\ errs' = 0
    /\ bigfd' \in (IF IsFixed("SelectLimit") THEN {FALSE} ELSE BOOLEAN)
    /\ unregs' = IF disc = "wait" THEN unregs \cup {gen} ELSE unregs
    /\ disc' = "none" /\ got' = 0
    /\ net' = {} /\ ready' = {}
    /\ Begin("loop", "resume", 0)
    /\ UNCHANGED <<fields, rpc, rvars, sopen, lpc, gen, softs, ends, bounds, owed, missed>>

\* initial_connection (sock_connect doesn't suspend for UDP) and the start of
\* discover_ip. After "done" this is a move to another voice server, which goes
\* on using the same socket.
StartDiscovery ==
    /\ LoopFree /\ sopen /\ disc # "wait" /\ gen < MaxGen
    /\ gen' = gen + 1 /\ disc' = "wait" /\ got' = 0
    /\ Begin("loop", "register", gen + 1)
    /\ lpc' = "send"
    /\ UNCHANGED <<fields, rpc, rvars, svars, net, ready, unregs, softs, ends, bounds, history>>

\* discover_ip: sock_sendall, first right after registering, then once a second
Send ==
    /\ op["loop"] = NoOp
    /\ lpc = "send" \/ (lpc = "idle" /\ disc = "wait" /\ gen \notin net)
    /\ net' = net \cup {gen}
    /\ lpc' = "idle"
    /\ UNCHANGED <<fields, op, rpc, rvars, svars, gen, disc, got, ready, unregs, softs, ends,
                   bounds, history>>

\* discover_ip: set_result, queued by call_soon_threadsafe
SetResult ==
    /\ LoopFree
    /\ \E a \in ready : got' = a
    /\ ready' = {}
    /\ disc' = "done"
    /\ unregs' = unregs \cup {gen}
    /\ UNCHANGED <<fields, op, rpc, rvars, svars, lpc, gen, net, softs, ends, bounds, history>>

\* discover_ip: the future's done callback calls remove_socket_listener
RemoveDiscoveryListener ==
    /\ LoopFree
    /\ \E g \in unregs :
        /\ unregs' = unregs \ {g}
        /\ Begin("loop", "unregister", g)
    /\ UNCHANGED <<fields, rpc, rvars, svars, lpc, gen, disc, got, net, ready, softs, ends,
                   bounds, history>>

\* soft_disconnect, and disconnect(cleanup=False): pause, then close the socket.
\* A cancelled connect() can still do this after disconnect() stopped the reader.
SoftDisconnect ==
    /\ LoopFree /\ softs < MaxSoft
    /\ softs' = softs + 1
    /\ Begin("loop", "pause", 0)
    /\ lpc' = "close"
    /\ UNCHANGED <<fields, rpc, rvars, svars, gen, disc, got, net, ready, unregs, ends, bounds, history>>

\* disconnect(): pause, stop, then close the socket. It is called again when a
\* failed connect() cleans up after itself.
Disconnect ==
    /\ LoopFree /\ ends < 2
    /\ ends' = ends + 1
    /\ Begin("loop", "pause", 0)
    /\ lpc' = "stop"
    /\ UNCHANGED <<fields, rpc, rvars, svars, gen, disc, got, net, ready, unregs, softs, bounds, history>>

DisconnectStop ==
    /\ lpc = "stop" /\ op["loop"] = NoOp
    /\ Begin("loop", "stop", 0)
    /\ lpc' = "close"
    /\ UNCHANGED <<fields, rpc, rvars, svars, gen, disc, got, net, ready, unregs, softs, ends, bounds, history>>

\* self.socket.close(). The task inside discover_ip is cancelled, or its next
\* send raises; either way its listener is removed a little later.
CloseSocket ==
    /\ lpc = "close" /\ op["loop"] = NoOp
    /\ sopen' = FALSE /\ q' = <<>> /\ bigfd' = FALSE /\ errs' = 0
    /\ unregs' = IF disc = "wait" THEN unregs \cup {gen} ELSE unregs
    /\ disc' = "none" /\ got' = 0
    /\ net' = {} /\ ready' = {}
    /\ lpc' = "idle"
    /\ UNCHANGED <<fields, op, rpc, rvars, sock, gen, softs, ends, bounds, owed, missed>>

---------------------------------------------------------------------------
(* The extension's own thread, and the network.                            *)

ExtensionCall ==        \* add_socket_listener, remove_socket_listener
    /\ op["ext"] = NoOp /\ ops < MaxOps
    /\ ops' = ops + 1
    /\ \E c \in ExtCbs :
        IF c \in Range(cbs) THEN Begin("ext", "unregister", c)
                            ELSE Begin("ext", "register", c)
    /\ UNCHANGED <<fields, rpc, rvars, svars, lvars, audio, history>>

\* The voice server's answer to a discovery packet. The socket is connected, so
\* the kernel drops what any other server sends. An old answer can only be used
\* if it was in the socket before the move.
AnswerArrives ==
    /\ sopen /\ Len(q) < QMax
    /\ \E g \in net :
        /\ g = Peer
        /\ net' = net \ {g}
        /\ q' = Append(q, g)
    /\ UNCHANGED <<fields, op, rpc, rvars, sock, sopen, bigfd, lpc, gen, disc, got, ready,
                   unregs, softs, ends, bounds, history>>

AnswerLost ==
    /\ \E g \in net : net' = net \ {g}
    /\ UNCHANGED <<fields, op, rpc, rvars, svars, lpc, gen, disc, got, ready, unregs, softs,
                   ends, bounds, history>>

AudioArrives ==
    /\ Peer # 0 /\ Len(q) < QMax /\ audio < MaxAudio
    /\ audio' = audio + 1
    /\ q' = Append(q, -Peer)
    /\ UNCHANGED <<fields, op, rpc, rvars, sock, sopen, bigfd, lvars, ops, history>>

---------------------------------------------------------------------------
Next ==
    \/ ReaderStep
    \/ MethodStep("loop") \/ MethodStep("ext")
    \/ CreateSocket \/ ReplaceSocket \/ StartDiscovery \/ Send \/ SetResult
    \/ RemoveDiscoveryListener \/ SoftDisconnect \/ Disconnect
    \/ DisconnectStop \/ CloseSocket
    \/ ExtensionCall \/ AnswerArrives \/ AnswerLost \/ AudioArrives

\* What the event loop has started, or has been told to do. Each kind of work
\* here runs out by itself, so together they need only one fairness condition.
LoopWork ==
    \/ MethodStep("loop") \/ DisconnectStop \/ CloseSocket
    \/ SetResult \/ RemoveDiscoveryListener

\* Threads that can take a step eventually do, listeners return, and an answer
\* that is asked for again and again eventually gets through. Nothing forces a
\* connect, a disconnect, a listener or a packet to happen.
Fairness ==
    /\ WF_vars(ReaderStep)
    /\ WF_vars(LoopWork)
    /\ WF_vars(MethodStep("ext"))
    /\ WF_vars(Send)
    /\ SF_vars(AnswerArrives)

Spec == Init /\ [][Next]_vars /\ Fairness

---------------------------------------------------------------------------
(* Properties.                                                             *)

TypeOK ==
    /\ end \in BOOLEAN /\ running \in BOOLEAN /\ idle \in BOOLEAN
    /\ Range(cbs) \subseteq Gens \cup ExtCbs
    /\ lock \in Threads \cup {"free"}
    /\ sock \in 0..MaxSock /\ gen \in 0..MaxGen
    /\ Range(q) \subseteq Packets \ {Nothing} /\ Len(q) <= QMax
    /\ pkt \in Packets /\ errs \in 0..2
    /\ disc \in {"none", "wait", "done"}
    /\ net \subseteq Gens /\ ready \subseteq Gens /\ unregs \subseteq Gens
    /\ ready # {} => disc = "wait"

Symmetry == Permutations(ExtCbs)

\* The reader never calls select again and again on a socket it can't read.
NoSpin == errs <= 1

\* A packet reaches every listener that stays registered while it is handed out.
\* (The StaleAnswer fix drops packets of a server we have left on purpose.)
EveryListenerGetsIt == ~missed

\* discover_ip uses the answer to its own question.
OwnAnswer == disc = "done" => got = gen

\* disconnect() ends the thread.
ReaderEnds == (ends > 0) ~> (rpc = "done")

\* discover_ip gets an answer, or is cancelled.
DiscoveryFinishes == (disc = "wait") ~> (disc # "wait")

\* Packets don't wait forever while someone listens on an open socket.
ListenersServed ==
    []<>~(sopen /\ ends = 0 /\ cbs # <<>> /\ q # <<>>)

\* Without listeners the reader sleeps.
SleepsWhenUnused == []<>(cbs # <<>> \/ rpc \in {"parked", "done"})

=============================================================================
