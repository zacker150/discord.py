---------------------------- MODULE DaveSession ----------------------------
(***************************************************************************)
(* How a discord.py voice client follows DAVE, the end-to-end encryption   *)
(* of a Discord call.  README.md explains the words used here.             *)
(*                                                                         *)
(* Three threads of the client take part:                                  *)
(*   - the event loop, which handles one frame from the server at a time   *)
(*     (`pc` is where it is in the handler);                               *)
(*   - the audio player, which checks that the bot is connected and then   *)
(*     encrypts and sends one frame (`player`);                            *)
(*   - a receive extension, which holds `dave_lock` for a while (`lock`).  *)
(* The server is an environment that obeys the DAVE protocol text.         *)
(*                                                                         *)
(* One action is one stretch of Python without a suspending `await` and    *)
(* without releasing `dave_lock`.  Every such stretch that touches DAVE    *)
(* state holds the lock, so other threads see it as one step.              *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
  Fixed,         \* Names of the bugs treated as fixed.
  Events,        \* Which optional things may happen.
  MaxEvents,     \* How many of them may happen in one run, in any mix.
  MaxAdds,       \* How often the server adds the client; CapNotHit checks it.
  OldDavey,      \* TRUE: davey before 0.2.0, FALSE: 0.2.0 and later.
  Crossing,      \* TRUE: the server uses a key package that was sent before its opcode 24 arrived.
  ReadyFlag,     \* TRUE: can_encrypt asks session.ready, FALSE: session.can_encrypt.
  ResetFirst     \* TRUE: disconnect() can reset the DAVE state while the bot still counts as connected.

Bugs == {"NoDaveyTransitions", "LostSender", "StaleChannel", "PlaintextAfterReset",
         "LateDowngrade", "StuckPassthrough", "IgnoredCommitAcked", "PhantomExecuted", "KeyPackageChase"}
AllEvents == {"drop", "moveStateFirst", "moveServerFirst", "sendFails", "bad",
              "churn", "downgrade", "upgrade", "sole", "leave"}
ASSUME Fixed \subseteq Bugs /\ Events \subseteq AllEvents
Fix(b) == b \in Fixed

VARIABLES
  \* The client: VoiceConnectionState
  conn,      \* connected, broken (nobody noticed yet), lost, fresh (after the reset), open (handshake);
             \* disconnect(): leaving, or closing and emptied (still marked as connected), and in the end gone
  chan,      \* voice_client.channel: ok, late (the event is on its way), stale
  ver,       \* dave_protocol_version
  pend,      \* dave_pending_transitions, as a set of <<id, version>>
  downg,     \* dave_downgraded
  saved,     \* The fix keeps the external sender for a later session.
  sess,      \* dave_session, a davey.DaveSession
  \* The client's threads
  pc, cur,   \* Where the event loop is in a handler, and the transition it handles.
  player,    \* idle, or go: past the is_connected() check
  lock,      \* dave_lock: free, or held by the receive extension
  \* The network, one queue in each direction
  toC, toS,
  \* The server
  ann, exe,  \* The protocol version it last announced, and last executed.
  out,       \* Transitions announced and not executed, in order: <<id, version>>
  grp, est,  \* The number of the current group state, and whether the group is established.
  mem, kp,   \* Whether it counts the client as a member; the key package it holds.
  sent,      \* Whether it sent its external sender on this connection.
  asked,     \* Whether it sent the client the proposals for a first group.
  nextT, adds, events,
  \* What the properties look at
  told,      \* The version the server's frames have told the client is in force.
  failed,    \* A refused commit or welcome has not been made good yet.
  bad        \* Names of the safety rules broken so far.

lib == <<ver, pend, downg, saved, sess>>
net == <<toC, toS>>
server == <<ann, exe, out, grp, est, mem, kp, sent, asked, nextT, adds>>
vars == <<conn, chan, lib, pc, cur, player, lock, net, server, events, told, failed, bad>>

NoSession == [has |-> FALSE, sender |-> FALSE, group |-> 0, props |-> FALSE, key |-> 0,
              ready |-> FALSE, gid |-> TRUE, pending |-> {}, pass |-> FALSE]
NONE == 0      \* sess.group: no group,
OWN == 1     \* the client's own group that nobody joined (davey: PENDING, epoch 0),
               \* and 2 or more: the server's group with that number.

-----------------------------------------------------------------------------
(* Helpers *)

IsConnected == conn \in {"connected", "broken", "closing", "emptied"}   \* VoiceClient.is_connected
Idle == pc = "idle"
May(e) == e \in Events /\ events < MaxEvents
Used == events' = events + 1
Room(n) == Len(toC) + n <= 3
Break(S) == bad' = bad \cup S

\* After a new key package, everything that uses the previous one is worthless.
Outdate(q) == [i \in DOMAIN q |-> IF "kp" \in DOMAIN q[i] THEN [q[i] EXCEPT !.kp = "old"] ELSE q[i]]

VerOf(t) == (CHOOSE p \in pend : p[1] = t)[2]
Known(t) == \E p \in pend : p[1] = t
Without(t) == {p \in pend : p[1] # t}

\* A frame to the server.  x: the server has replaced the group meanwhile, and the client hasn't heard yet.
ToServer(r) == Append(toS, [x |-> \E i \in DOMAIN toC : toC[i].t = "epoch"] @@ r)
Cross(q) == [i \in DOMAIN q |-> [q[i] EXCEPT !.x = TRUE]]

\* davey: DaveSession.apply_transition
Apply(s, v) == IF v = 0 THEN [s EXCEPT !.group = NONE, !.props = FALSE, !.key = 0, !.pending = {}]
               ELSE [s EXCEPT !.key = IF s.group > OWN THEN s.group ELSE 0]
\* davey: DaveSession.prepare_transition, since 0.2.0.  Without the fix, nobody calls it.
Prepare(s, t, v) ==
  IF OldDavey \/ ~Fix("NoDaveyTransitions") \/ ~s.has THEN s
  ELSE LET r == [s EXCEPT !.ready = @ \/ (v = 1 /\ s.group > OWN)]
       IN IF t = 0 THEN Apply(r, v) ELSE [r EXCEPT !.pending = @ \cup {<<t, v>>}]
\* davey: DaveSession.execute_transition, since 0.2.0
Execute(s, t) ==   \* Without prepare_transition, s.pending is empty.
  LET mine == {p \in s.pending : p[1] = t}
  IN IF mine = {} THEN s
     ELSE Apply([s EXCEPT !.pending = @ \ mine], (CHOOSE p \in mine : TRUE)[2])

-----------------------------------------------------------------------------
(* The event loop: one frame from the server.  The first part of a handler  *)
(* runs together with taking the frame.                                     *)

\* After a failed send, frames that had already arrived are still read before the closure.
Take(kind) == /\ conn \in {"open", "connected", "broken"} /\ Idle /\ toC # <<>> /\ Head(toC).t = kind
              /\ conn = "open" => kind \in {"desc", "sender"}
              /\ lock = "free"
              /\ toC' = Tail(toC)
msg == Head(toC)

\* received_message: SESSION_DESCRIPTION
HandleDescription ==
  /\ Take("desc")
  /\ ver' = msg.v /\ told' = msg.v
  /\ pc' = IF msg.v = 1 THEN "reinitFirst" ELSE "described"
  /\ UNCHANGED <<conn, chan, pend, downg, saved, sess, cur, player, lock, toS, server, events, failed, bad>>

\* received_binary_message drops the frame without a session; _handle_dave_binary: MLS_EXTERNAL_SENDER
HandleSender ==
  /\ Take("sender")
  /\ saved' = Fix("LostSender")
  /\ sess' = IF sess.has /\ sess.group <= OWN
             THEN [sess EXCEPT !.sender = TRUE, !.group = OWN, !.props = FALSE] ELSE sess
  /\ UNCHANGED <<conn, chan, ver, pend, downg, pc, cur, player, lock, toS, server, events, told, failed, bad>>

\* _handle_dave_json: DAVE_PREPARE_TRANSITION
HandlePrepare ==
  /\ Take("prepare")
  /\ pend' = Without(msg.id) \cup {<<msg.id, msg.v>>}
  /\ sess' = LET s == IF msg.v = 0 /\ sess.has THEN [sess EXCEPT !.pass = TRUE] ELSE sess
             IN Prepare(s, msg.id, msg.v)
  /\ cur' = msg.id
  /\ pc' = IF msg.id = 0 THEN "executeNow" ELSE "sendReady"
  /\ UNCHANGED <<conn, chan, ver, downg, saved, player, lock, toS, server, events, told, failed, bad>>

\* VoiceConnectionState._execute_transition for a transition we know
DoExecute(t) ==
  LET new == VerOf(t)
      open == new = 1 /\ (Fix("StuckPassthrough") \/ downg)
      s == Execute(sess, t)
  IN /\ ver' = new /\ pend' = Without(t)
     /\ downg' = IF new = 0 THEN downg \/ ver # 0 ELSE FALSE
     /\ sess' = IF open THEN [s EXCEPT !.pass = FALSE] ELSE s

\* The rest of DAVE_PREPARE_TRANSITION with transition id 0
ExecuteNow ==
  /\ pc = "executeNow" /\ lock = "free"
  /\ told' = VerOf(cur)
  /\ DoExecute(cur)
  /\ pc' = "idle"
  /\ UNCHANGED <<conn, chan, saved, cur, player, lock, net, server, events, failed, bad>>

\* _handle_dave_json: DAVE_EXECUTE_TRANSITION
HandleExecute ==
  /\ Take("execute")
  /\ told' = msg.v
  /\ failed' = (failed /\ msg.v = 1)
  /\ IF Known(msg.id)
     THEN DoExecute(msg.id) /\ UNCHANGED bad
     ELSE /\ UNCHANGED <<ver, pend, downg, sess>>
          /\ Break(IF Fix("PhantomExecuted") THEN {} ELSE {"ExecutedCallback"})
  /\ UNCHANGED <<conn, chan, saved, pc, cur, player, lock, toS, server, events>>

\* _handle_dave_json: DAVE_PREPARE_EPOCH with epoch 1
HandleEpoch ==
  /\ Take("epoch")
  /\ ver' = 1
  /\ pend' = IF Fix("LateDowngrade") THEN {} ELSE pend
  /\ pc' = "reinit"
  /\ UNCHANGED <<conn, chan, downg, saved, sess, cur, player, lock, toS, server, events, told, failed, bad>>

\* _handle_dave_binary: MLS_PROPOSALS.  davey raises ValueError for proposals for another state of the group, and for
\* a user the client doesn't know to be in the call (good is FALSE).
HandleProposals ==
  /\ Take("proposals")
  /\ IF ~sess.has THEN UNCHANGED <<sess, pc>>
     ELSE IF msg.good /\ sess.group = msg.g /\ (sess.gid \/ sess.group > OWN)
          THEN sess' = [sess EXCEPT !.props = TRUE] /\ pc' = "sendCommit"
          ELSE /\ pc' = IF Fix("KeyPackageChase") /\ sess.group <= OWN THEN "idle" ELSE "reinit"
               /\ UNCHANGED sess
  /\ UNCHANGED <<conn, chan, ver, pend, downg, saved, cur, player, lock, toS, server, events, told, failed, bad>>

\* What follows a commit or welcome that davey applied (s is the session after it).
Joined(s) ==
  /\ cur' = msg.id
  /\ failed' = FALSE
  /\ IF msg.id = 0
     THEN /\ told' = 1
          /\ LET p == Prepare(s, 0, 1)
             IN IF Fix("StuckPassthrough")
                THEN sess' = [p EXCEPT !.pass = FALSE] /\ downg' = FALSE
                ELSE sess' = p /\ UNCHANGED downg
          /\ pc' = "idle" /\ UNCHANGED pend
     ELSE /\ pend' = Without(msg.id) \cup {<<msg.id, ver>>}
          /\ sess' = Prepare(s, msg.id, ver)
          /\ pc' = "sendReady" /\ UNCHANGED <<told, downg>>

\* davey: process_welcome and process_commit.  Before 0.2.0 they installed the new keys at once.
Processed == [sess EXCEPT !.group = msg.g, !.props = FALSE,
                          !.key = IF OldDavey THEN msg.g ELSE @, !.ready = OldDavey \/ @]

Refused == cur' = msg.id /\ failed' = TRUE /\ pc' = "sendInvalid" /\ UNCHANGED <<pend, downg, sess, told>>

\* _handle_dave_binary: MLS_WELCOME, with davey's process_welcome
HandleWelcome ==
  /\ Take("welcome")
  /\ IF ~sess.has THEN UNCHANGED <<pend, downg, sess, pc, cur, told, failed>>
     ELSE IF msg.good /\ msg.kp = "new" /\ sess.sender /\ (sess.gid \/ OldDavey) /\ sess.group <= OWN
          THEN Joined(Processed)
          ELSE Refused
  /\ UNCHANGED <<conn, chan, ver, saved, player, lock, toS, server, events, bad>>

\* _handle_dave_binary: MLS_ANNOUNCE_COMMIT_TRANSITION, with davey's process_commit.
\* When there is nothing the commit could apply to, davey returns False; before 0.2.0 it raised an exception.
CommitIgnored == sess.group = NONE \/ (sess.group = OWN /\ ~sess.props)
HandleCommit ==
  /\ Take("commit")
  /\ IF ~sess.has THEN UNCHANGED <<pend, downg, sess, pc, cur, told, failed, bad>>
     ELSE IF CommitIgnored
          THEN /\ IF Fix("IgnoredCommitAcked")
                  THEN UNCHANGED <<pend, downg, sess, pc, cur, told, failed, bad>>
                  ELSE IF OldDavey THEN Refused /\ UNCHANGED bad
                  ELSE /\ cur' = msg.id
                       /\ pend' = Without(msg.id) \cup {<<msg.id, ver>>}
                       /\ pc' = "sendReady"
                       /\ Break({"ReadyWithoutGroup"})
                       /\ UNCHANGED <<downg, sess, told, failed>>
          ELSE /\ IF /\ msg.good /\ sess.props
                     /\ IF msg.own THEN sess.group = OWN /\ msg.kp = "new" ELSE sess.group = msg.g - 1
                  THEN Joined(Processed)
                  ELSE Refused
               /\ UNCHANGED bad
  /\ UNCHANGED <<conn, chan, ver, saved, player, lock, toS, server, events>>

\* VoiceConnectionState.reinit_dave_session, up to its await
Reinit ==
  /\ pc \in {"reinit", "reinitFirst"} /\ lock = "free"
  /\ LET gid == chan = "ok"
         same == sess.has /\ sess.gid = gid /\ ~OldDavey   \* davey 0.2.0 and later keep the keys for the same channel.
         sender == IF sess.has THEN sess.sender ELSE saved
         clean == [sess EXCEPT !.props = FALSE, !.pending = {}]
     IN IF ver = 1
        THEN /\ sess' = [has |-> TRUE, sender |-> sender, group |-> IF sender THEN OWN ELSE NONE,
                         props |-> FALSE, key |-> IF same THEN sess.key ELSE 0,
                         ready |-> same /\ sess.ready, gid |-> gid, pending |-> {},
                         pass |-> same /\ sess.pass]
             /\ toC' = Outdate(toC) /\ toS' = Outdate(toS)
             /\ kp' = IF kp = "new" THEN "old" ELSE kp
             /\ pc' = IF pc = "reinit" THEN "sendKey" ELSE "sendFirstKey"
        ELSE /\ sess' = IF sess.has THEN [clean EXCEPT !.group = NONE, !.pass = TRUE] ELSE sess
             /\ pc' = "idle"
             /\ UNCHANGED <<net, kp>>
  /\ UNCHANGED <<conn, chan, ver, pend, downg, saved, cur, player, lock, ann, exe, out, grp, est, mem, sent,
                 asked, nextT, adds, events, told, failed, bad>>

(* The awaits.  Another task can run here, and the connection can be lost.  *)
Awaits == {"sendReady", "sendInvalid", "sendKey", "sendFirstKey", "sendCommit"}
Send ==
  /\ pc \in Awaits /\ conn \in {"open", "connected"}
  /\ toS' = CASE pc = "sendInvalid" -> ToServer([t |-> "invalid"])
              [] pc \in {"sendKey", "sendFirstKey"} -> ToServer([t |-> "key", kp |-> "new"])
              [] pc = "sendCommit" /\ sess.group = OWN -> ToServer([t |-> "commit", kp |-> "new"])
              [] OTHER -> toS      \* Ready frames don't change what this server does: it also has a timeout.
  /\ pc' = CASE pc = "sendInvalid" -> "reinit" [] pc = "sendFirstKey" -> "described" [] OTHER -> "idle"
  /\ UNCHANGED <<conn, chan, lib, cur, player, lock, toC, server, events, told, failed, bad>>

\* aiohttp raises only when the transport is closing.  The handler logs it, and the next poll sees the closure.
SendFails ==
  /\ May("sendFails") /\ Used
  /\ pc \in Awaits /\ conn = "connected"
  /\ conn' = "broken" /\ pc' = "idle"
  /\ UNCHANGED <<chan, lib, cur, player, lock, net, server, told, failed, bad>>

SendFailsAgain ==
  /\ pc \in Awaits /\ conn = "broken" /\ pc' = "idle"
  /\ UNCHANGED <<conn, chan, lib, cur, player, lock, net, server, events, told, failed, bad>>

-----------------------------------------------------------------------------
(* The connection, only as far as it matters here *)

\* _handshake_websocket ends after the session description.
Connected ==
  /\ pc = "described" /\ conn = "open"
  /\ conn' = "connected" /\ pc' = "idle"
  /\ UNCHANGED <<chan, lib, cur, player, lock, net, server, events, told, failed, bad>>

\* The websocket closes, or the bot is moved.  A handler that is waiting is cancelled (soft_disconnect, connect,
\* disconnect); the event loop can't get here in the middle of anything else.
Lose(why) ==
  /\ May(why) /\ Used
  /\ conn \in {"open", "connected"} /\ pc \in Awaits \cup {"idle"}
  /\ conn' = "lost" /\ pc' = "idle"
  /\ chan' = CASE why = "moveStateFirst" -> "ok" [] why = "moveServerFirst" -> "late" [] OTHER -> chan
  /\ UNCHANGED <<lib, cur, player, lock, net, server, told, failed, bad>>
Notice ==
  /\ conn = "broken" /\ Idle /\ conn' = "lost"
  /\ UNCHANGED <<chan, lib, pc, cur, player, lock, net, server, events, told, failed, bad>>

\* VoiceClient.disconnect, for good.  Without ResetFirst the connection state changes before anything else.
Leave ==
  /\ May("leave") /\ Used
  /\ conn \in {"open", "connected", "broken", "lost", "fresh"} /\ pc \in Awaits \cup {"idle"}
  /\ conn' = (IF ResetFirst /\ IsConnected THEN "closing" ELSE "leaving") /\ pc' = "idle"
  /\ UNCHANGED <<chan, lib, cur, player, lock, net, server, told, failed, bad>>
Gone ==
  /\ conn = "emptied" /\ conn' = "gone"
  /\ UNCHANGED <<chan, lib, pc, cur, player, lock, net, server, events, told, failed, bad>>

NewServer ==      \* Nothing is left that could refer to the old one.
  /\ toC' = <<>> /\ toS' = <<>> /\ ann' = 0 /\ exe' = 0 /\ out' = <<>> /\ grp' = OWN /\ est' = FALSE
  /\ mem' = FALSE /\ kp' = "none" /\ sent' = FALSE /\ asked' = FALSE /\ nextT' = 1 /\ adds' = 0

\* VoiceConnectionState._reset_dave_state
Reset ==
  /\ conn \in {"lost", "leaving", "closing"} /\ lock = "free"
  /\ conn' = CASE conn = "lost" -> "fresh" [] conn = "leaving" -> "gone" [] conn = "closing" -> "emptied"
  /\ ver' = 0 /\ pend' = {} /\ downg' = FALSE /\ saved' = FALSE /\ sess' = NoSession
  /\ failed' = FALSE
  /\ IF conn = "lost" THEN UNCHANGED <<chan, net, server>> ELSE chan' = "ok" /\ NewServer
  /\ UNCHANGED <<pc, cur, player, lock, events, told, bad>>

\* _connect_websocket.  The server sends its external sender before or after the session description.
Greetings(v) ==
  LET d == [t |-> "desc", v |-> v]
      s == [t |-> "sender"]
  IN {<<s, d>>} \cup (IF v = 1 THEN {<<d, s>>} ELSE {<<d>>})
Welcomed(v, q) ==
  /\ toC' = q /\ toS' = <<>> /\ ann' = v /\ exe' = v /\ out' = <<>> /\ mem' = FALSE /\ kp' = "none"
  /\ sent' = (Len(q) = 2) /\ asked' = FALSE
  /\ grp' = OWN /\ nextT' = 1 /\ adds' = 0      \* Nothing of the old connection is left that could refer to them.
Open ==
  /\ conn = "fresh" /\ conn' = "open"
  /\ \E v \in 0..1 : \E q \in Greetings(v) : Welcomed(v, q)
  /\ \E e \in BOOLEAN : est' = e
  /\ UNCHANGED <<chan, lib, pc, cur, player, lock, events, told, failed, bad>>

\* voice_state_update, when a move's server event came first
ChannelEvent ==
  /\ chan = "late" /\ pc \in Awaits \cup {"idle", "described"}
  /\ IF conn \in {"lost", "fresh"}
     THEN chan' = (IF Fix("StaleChannel") THEN "ok" ELSE "stale") /\ UNCHANGED <<conn, pc>>
     ELSE IF conn = "open"
     THEN chan' = "ok" /\ conn' = "lost" /\ pc' = "idle"     \* "Handling channel move while connecting..."
     ELSE chan' = "ok" /\ UNCHANGED <<conn, pc>>
  /\ UNCHANGED <<lib, cur, player, lock, net, server, events, told, failed, bad>>

-----------------------------------------------------------------------------
(* The other threads *)

\* AudioPlayer._do_run: is_connected(), and later VoiceClient._get_voice_packet
PlayerCheck ==
  /\ player = "idle" /\ IsConnected
  /\ player' = "go"
  /\ UNCHANGED <<conn, chan, lib, pc, cur, lock, net, server, events, told, failed, bad>>
PlayerSend ==
  /\ player = "go" /\ lock = "free"
  /\ player' = "idle"
  /\ LET drops == Fix("PlaintextAfterReset") /\ ~IsConnected
         canEncrypt == sess.has /\ (IF ReadyFlag THEN sess.ready ELSE sess.key # 0)
     IN Break(IF drops THEN {}
              ELSE IF ver = 0 THEN (IF told = 1 THEN {"Plaintext"} ELSE {})
              ELSE IF canEncrypt /\ sess.key = 0 THEN {"PlayerStopped"} ELSE {})
  /\ UNCHANGED <<conn, chan, lib, pc, cur, lock, net, server, events, told, failed>>

\* A receive extension decrypts under dave_lock.
Lock == /\ lock = "free" /\ sess.has /\ lock' = "receiver"
        /\ UNCHANGED <<conn, chan, lib, pc, cur, player, net, server, events, told, failed, bad>>
Unlock == /\ lock = "receiver" /\ lock' = "free"
          /\ UNCHANGED <<conn, chan, lib, pc, cur, player, net, server, events, told, failed, bad>>

-----------------------------------------------------------------------------
(* The server *)

client == <<conn, chan, lib, pc, cur, player, lock, told, failed, bad>>
Up == conn \in {"open", "connected"}
Push(q) == toC' = toC \o q

ServerReceive ==
  /\ Up /\ toS # <<>>
  /\ toS' = Tail(toS)
  /\ LET m == Head(toS)
         Ignore == UNCHANGED <<toC, out, grp, est, mem, kp, nextT, adds>>
     IN CASE m.x /\ (m.t # "key" \/ ~Crossing) -> Ignore
          [] m.t = "invalid" -> mem' = FALSE /\ kp' = "none" /\ UNCHANGED <<toC, out, grp, est, nextT, adds>>
          [] m.t = "key" -> mem' = FALSE /\ kp' = m.kp /\ UNCHANGED <<toC, out, grp, est, nextT, adds>>
          [] OTHER ->
             \/ Ignore
             \* The client's own first commit wins, and creates the group.
             \/ /\ ~est /\ ~mem /\ ann = 1 /\ Room(1) /\ adds < MaxAdds
                /\ Push(<<[t |-> "commit", id |-> nextT, g |-> grp + 1, good |-> TRUE, own |-> TRUE, kp |-> m.kp]>>)
                /\ grp' = grp + 1 /\ est' = TRUE /\ mem' = TRUE /\ kp' = "none"
                /\ out' = Append(out, <<nextT, 1>>) /\ nextT' = nextT + 1 /\ adds' = adds + 1
  /\ UNCHANGED <<client, ann, exe, sent, asked, events>>

\* The first people in a call each get proposals to add the others.
ServerFirstProposals ==
  /\ Up /\ ~est /\ ~mem /\ kp # "none" /\ ann = 1 /\ sent /\ ~asked /\ Room(1)
  /\ Push(<<[t |-> "proposals", g |-> OWN, good |-> TRUE]>>)
  /\ asked' = TRUE
  /\ UNCHANGED <<client, toS, ann, exe, out, grp, est, mem, kp, sent, nextT, adds, events>>

\* The others commit the client's key package: the newest one the server has, though the client may have replaced it.
\* The proposals, their commit and the welcome are one step: only the welcome reaches the client.  Transition 0 is for a first group, and takes effect at once.
Add(good, id) ==
  /\ Up /\ ~mem /\ kp # "none" /\ ann = 1 /\ sent /\ Room(1) /\ adds < MaxAdds
  /\ id = 0 => (~est /\ out = <<>>)
  /\ chan = "late" => adds < 2     \* The move's event comes before the server has tried many times.
  /\ Push(<<[t |-> "welcome", id |-> id, g |-> grp + 1, good |-> good, kp |-> kp]>>)
  /\ grp' = grp + 1 /\ est' = TRUE /\ mem' = TRUE /\ kp' = "none" /\ adds' = adds + 1
  /\ IF id = 0 THEN exe' = 1 /\ UNCHANGED <<out, nextT>>
     ELSE out' = Append(out, <<id, 1>>) /\ nextT' = nextT + 1 /\ UNCHANGED exe
  /\ UNCHANGED <<client, toS, ann, sent, asked>>
ServerAdd == (\E id \in {0, nextT} : Add(TRUE, id)) /\ UNCHANGED events
\* Another member made a welcome that the client can't use.  The server can't check it.
ServerAddBadly == May("bad") /\ Used /\ \E id \in {0, nextT} : Add(FALSE, id)

\* Someone else joins or leaves: proposals and the commit that wins.
ServerChurn ==
  /\ May("churn") /\ Up /\ mem /\ ann = 1 /\ Room(2)
  /\ \E p, c \in {TRUE} \cup (IF "bad" \in Events THEN {FALSE} ELSE {}) :
       Push(<<[t |-> "proposals", g |-> grp, good |-> p],
              [t |-> "commit", id |-> nextT, g |-> grp + 1, good |-> c, own |-> FALSE]>>)
  /\ Used
  /\ grp' = grp + 1 /\ out' = Append(out, <<nextT, 1>>) /\ nextT' = nextT + 1
  /\ UNCHANGED <<client, toS, ann, exe, est, mem, kp, sent, asked, adds>>

\* Everybody is ready, or the server's timeout passed.
ServerExecute ==
  /\ Up /\ out # <<>> /\ Room(1)
  /\ Push(<<[t |-> "execute", id |-> Head(out)[1], v |-> Head(out)[2]]>>)
  /\ out' = Tail(out) /\ exe' = Head(out)[2]
  /\ UNCHANGED <<client, toS, ann, grp, est, mem, kp, sent, asked, nextT, adds, events>>

\* A client without DAVE joins.
ServerDowngrade ==
  /\ May("downgrade") /\ Used /\ conn \in {"open", "connected"} /\ ann = 1 /\ Room(1)
  /\ Push(<<[t |-> "prepare", id |-> nextT, v |-> 0]>>)
  /\ ann' = 0 /\ out' = Append(out, <<nextT, 0>>) /\ nextT' = nextT + 1
  /\ UNCHANGED <<client, toS, exe, grp, est, mem, kp, sent, asked, adds>>

\* The last client without DAVE leaves.  An unfinished downgrade is dropped, or still executed.
ServerUpgrade ==
  /\ May("upgrade") /\ Used /\ conn \in {"open", "connected"} /\ ann = 0 /\ Room(2)
  /\ LET e == [t |-> "epoch"]
         s == [t |-> "sender"]
     IN IF sent THEN Push(<<e>>) ELSE Push(<<e, s>>) \/ Push(<<s, e>>)
  /\ toS' = Cross(toS) /\ asked' = FALSE
  /\ sent' = TRUE /\ ann' = 1 /\ est' = FALSE /\ mem' = FALSE /\ kp' = "none"
  /\ out' = out \/ out' = SelectSeq(out, LAMBDA p : FALSE)
  /\ UNCHANGED <<client, exe, grp, nextT, adds>>

\* Everybody else leaves: a new group, executed at once.  Later someone joins again.
ServerSoleMember ==
  /\ May("sole") /\ Used /\ Up /\ mem /\ ann = 1 /\ Room(2)
  /\ Push(<<[t |-> "epoch"], [t |-> "prepare", id |-> 0, v |-> 1]>>)
  /\ toS' = Cross(toS) /\ asked' = FALSE
  /\ est' = FALSE /\ mem' = FALSE /\ kp' = "none" /\ out' = <<>> /\ exe' = 1
  /\ UNCHANGED <<client, ann, grp, sent, nextT, adds>>

-----------------------------------------------------------------------------
Init ==
  /\ conn = "fresh" /\ chan = "ok"
  /\ ver = 0 /\ pend = {} /\ downg = FALSE /\ saved = FALSE /\ sess = NoSession
  /\ pc = "idle" /\ cur = 0 /\ player = "idle" /\ lock = "free"
  /\ toC = <<>> /\ toS = <<>>
  /\ ann = 0 /\ exe = 0 /\ out = <<>> /\ grp = OWN /\ est = FALSE /\ mem = FALSE /\ kp = "none"
  /\ sent = FALSE /\ asked = FALSE /\ nextT = 1 /\ adds = 0 /\ events = 0
  /\ told = 0 /\ failed = FALSE /\ bad = {}

Loop == \/ HandleDescription \/ HandleSender \/ HandlePrepare \/ ExecuteNow \/ HandleExecute \/ HandleEpoch
        \/ HandleProposals \/ HandleWelcome \/ HandleCommit \/ Reinit \/ Send \/ SendFailsAgain \/ Connected
Connection == Notice \/ Reset \/ Open \/ Gone
ServerMust == ServerReceive \/ ServerExecute
Next == \/ Loop \/ Connection \/ ServerMust \/ ServerAdd \/ ChannelEvent \/ SendFails
        \/ \E why \in {"drop", "moveStateFirst", "moveServerFirst"} : Lose(why)
        \/ Leave \/ PlayerCheck \/ PlayerSend \/ Lock \/ Unlock
        \/ ServerFirstProposals \/ ServerAddBadly \/ ServerChurn
        \/ ServerDowngrade \/ ServerUpgrade \/ ServerSoleMember

\* What has to happen eventually.  Nothing is assumed about the optional events.
Fairness == /\ SF_vars(Loop) /\ SF_vars(Connection) /\ SF_vars(ChannelEvent)
            /\ WF_vars(ServerReceive) /\ WF_vars(ServerExecute) /\ WF_vars(ServerAdd)
            /\ SF_vars(PlayerSend) /\ WF_vars(Unlock)
Spec == Init /\ [][Next]_vars /\ Fairness
\* The same, but a receive extension may keep `dave_lock` forever.  Only the AssumptionUnlock configs use it.
SpecWithoutUnlock == Init /\ [][Next]_vars /\ SF_vars(Loop) /\ SF_vars(Connection) /\ SF_vars(PlayerSend)

-----------------------------------------------------------------------------
(* Safety *)

Versions == 0..1
LastId == MaxAdds + MaxEvents      \* Each add and each optional event uses up at most one number.
Ids == 0..LastId
Groups == OWN..(OWN + LastId)
KeyPackages == {"new", "old"}
Session == [has : BOOLEAN, sender : BOOLEAN, group : {NONE} \cup Groups, props : BOOLEAN, key : {0} \cup (Groups \ {OWN}),
            ready : BOOLEAN, gid : BOOLEAN, pending : SUBSET (Ids \X Versions), pass : BOOLEAN]
ToClient ==
  UNION {[t : {"desc"}, v : Versions], [t : {"sender", "epoch"}], [t : {"prepare", "execute"}, id : Ids, v : Versions],
         [t : {"proposals"}, g : Groups, good : BOOLEAN],
         [t : {"welcome"}, id : Ids, g : Groups, good : BOOLEAN, kp : KeyPackages],
         [t : {"commit"}, id : Ids, g : Groups, good : {TRUE}, own : {TRUE}, kp : KeyPackages],
         [t : {"commit"}, id : Ids, g : Groups, good : BOOLEAN, own : {FALSE}]}
FromClient == [t : {"invalid"}, x : BOOLEAN] \cup [t : {"key", "commit"}, x : BOOLEAN, kp : KeyPackages]
OneEach(transitions) == Cardinality({p[1] : p \in transitions}) = Cardinality(transitions)

TypeOK ==
  /\ conn \in {"connected", "broken", "lost", "fresh", "open", "leaving", "closing", "emptied", "gone"}
  /\ chan \in {"ok", "late", "stale"}
  /\ ver \in Versions /\ pend \in SUBSET (Ids \X Versions) /\ OneEach(pend) /\ downg \in BOOLEAN /\ saved \in BOOLEAN
  /\ sess \in Session /\ OneEach(sess.pending) /\ (~sess.has => sess = NoSession)
  /\ pc \in Awaits \cup {"idle", "executeNow", "reinit", "reinitFirst", "described"} /\ cur \in Ids
  /\ player \in {"idle", "go"} /\ lock \in {"free", "receiver"}
  /\ toC \in Seq(ToClient) /\ Len(toC) <= 3 /\ toS \in Seq(FromClient)
  /\ ann \in Versions /\ exe \in Versions /\ grp \in Groups /\ est \in BOOLEAN /\ mem \in BOOLEAN
  /\ kp \in {"none"} \cup KeyPackages /\ sent \in BOOLEAN /\ asked \in BOOLEAN
  /\ nextT \in 1..(LastId + 1) /\ out \in Seq((1..(nextT - 1)) \X Versions)
  /\ adds \in 0..MaxAdds /\ events \in 0..MaxEvents
  /\ told \in Versions /\ failed \in BOOLEAN
  /\ bad \subseteq {"Plaintext", "ReadyWithoutGroup", "ExecutedCallback", "PlayerStopped"}
\* No audio leaves unencrypted while the version the server told us is 1.
NoPlaintext == "Plaintext" \notin bad
\* We report ready only for a transition we prepared.
ReadyIsTrue == "ReadyWithoutGroup" \notin bad
\* on_dave_transition_executed reports only transitions that were executed.
ExecutedCallbackIsTrue == "ExecutedCallback" \notin bad
\* The player never asks davey to encrypt without a key, which would end the playback.
PlayerKeepsPlaying == "PlayerStopped" \notin bad
\* A bound of the model, not of the code: the server never runs out of attempts to add the client.
CapNotHit == adds < MaxAdds

(* Liveness *)

\* When the server stops changing the call, the client ends up in the state of the call and can be heard,
\* unless it left for good.
InStep == /\ conn = "connected" /\ ver = exe /\ ann = exe
          /\ exe = 1 => (sess.has /\ sess.group = grp /\ sess.key = grp /\ mem)
Converges == <>[](InStep \/ conn = "gone")
\* A refused commit or welcome is made good: the client joins again, or the call stops using DAVE.
Recovers == failed ~> ~failed
\* An encrypted call stops accepting unencrypted audio.
PassthroughCloses == <>[](told = 1 => ~sess.pass)
\* Nobody waits forever.
HandlerFinishes == (pc # "idle") ~> (pc = "idle")
PlayerFinishes == (player = "go") ~> (player = "idle")
=============================================================================
