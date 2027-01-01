--------------------------- MODULE GatewayClient ---------------------------
(***************************************************************************)
(* How one discord.Client (no sharding) connects to the gateway, resumes,  *)
(* reconnects and closes.                                                  *)
(*                                                                         *)
(* Client.login / connect / close / clear  discord/client.py               *)
(* BotBase.close                           discord/ext/commands/bot.py     *)
(* DiscordWebSocket, KeepAliveHandler      discord/gateway.py              *)
(* HTTPClient.ws_connect / close / clear   discord/http.py                 *)
(*                                                                         *)
(* All tasks share one event loop thread, so an action runs from one       *)
(* `await` that really suspends to the next. The heartbeat thread is a     *)
(* real OS thread: each of its steps is its own action.                    *)
(*                                                                         *)
(* `Fixed` is the set of bugs treated as fixed. {} is the library at       *)
(* commit 6a4a72e4, and all of them is the library with the fixes.         *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Fixed,      \* names of the bugs treated as fixed
    MaxFaults,  \* how many things may go wrong, in total
    W,          \* number of DiscordWebSocket objects that can exist at once
    Reopen,     \* TRUE: the user may call clear() and start() after close()
    Reconnect,  \* the argument `reconnect` of start() and connect()
    Parts       \* What to model in detail: "login", the requests of login(), and "bot", the cleanup
                \* before a commands.Bot closes. Without them, login() is one step and the client has no cogs.

Fix(b) == b \in Fixed

(* An "opening" is the life of the client from start() to close().         *)
(* clear() and start() begin the second one. Connect loop l is the call of *)
(* Client.connect made in opening l.                                       *)
Openings == {1, 2}
Sockets  == 1..W

VARIABLES
    ws,         \* the DiscordWebSocket objects (see Blank)
    cws,        \* Client.ws: a socket, or 0 for None
    pc,         \* pc[l]: the await that connect loop l is suspended at
    cur,        \* cur[l]: the socket loop l is opening or polling, or 0
    par,        \* par[l]: ws_params, the arguments of the next from_client
    exc,        \* exc[l]: what loop l raises once the close handshake is over
    failed,     \* failed[l]: the last attempt never logged in, and no pause since
    bad,        \* things that happened and shouldn't have (see Bad)
    closing,    \* closing[o]: close() was called in opening o (_closing_task is set)
    closer,     \* closer[o]: where the _close() task of opening o is
    opening,    \* the current opening
    ready,      \* Client._ready: the cache is filled
    loopAttr,   \* Client.loop: "ok", "missing" after close(), "unset" in a new client
    loopAlive,  \* the asyncio event loop still runs
    http,       \* the aiohttp session: "none", "open", "closed"
    host,       \* the resume URL's host: "ok", "5xx", "down", "drops"
    badSeq,     \* Discord refuses to RESUME this session at our sequence (4007)
    sessLive,   \* Discord still has the session
    faults,     \* how many things may still go wrong
    tok,        \* whose token HTTPClient.token is: that of login() number 1 or 2, or 0 for None
    unload      \* the opening in which a Bot.close() began that is still unloading cogs, or 0

vars == <<ws, cws, pc, cur, par, exc, failed, bad, closing, closer, opening, ready,
          loopAttr, loopAlive, http, host, badSeq, sessLive, faults, tok, unload>>

(* Only the steps of login() and of Bot.close() change these.              *)
PartsOnly == <<tok, unload>>

Blank == [
    sock   |-> "none",  \* none, open, closing (reader told to stop), closed, dead (connection lost)
    owner  |-> 0,       \* the connect loop that opened it
    born   |-> 0,       \* the opening in which it was dialled
    at     |-> "D",     \* where it is connected: D the default gateway, R the resume URL
    fmt    |-> "asked", \* "bare": the URL lacks the version, encoding and compression
    resume |-> FALSE,   \* log in with RESUME instead of IDENTIFY
    phase  |-> "new",   \* new, identified, resuming, up
    sess   |-> FALSE,   \* .session_id is set
    gw     |-> "D",     \* .gateway, where the session resumes
    code   |-> 0,       \* ._close_code
    want   |-> 0,       \* the first close code anyone asked for
    sent   |-> 0,       \* the close code Discord was sent
    lp     |-> TRUE,    \* .loop is a real event loop
    thr    |-> "none",  \* heartbeat thread: none, wait, woke, beat, close, dead
    stop   |-> FALSE ]  \* KeepAliveHandler._stop_ev

(* url is the resume URL that the session keeps, whatever gw dials.        *)
FirstPar == [gw |-> "D", url |-> "D", resume |-> FALSE, sess |-> FALSE]

(* ---------------------------------------------------------------- helpers *)

Referenced(c, k, w) == c = w \/ \E l \in Openings : k[l] = w

(* Python frees a socket object nobody refers to once its thread is gone.  *)
(* Of a closed Client.ws only the session and the thread still matter;     *)
(* the other fields are reset, to keep the number of states down.          *)
Collect(s, k, c) ==
    [w \in Sockets |->
        IF ~Referenced(c, k, w) /\ s[w].sock \in {"none", "closed", "dead"} /\ s[w].thr \in {"none", "dead"}
        THEN Blank
        ELSE IF ~Referenced(0, k, w) /\ s[w].sock = "closed"
        THEN [Blank EXCEPT !.sock = "closed", !.sess = s[w].sess, !.gw = s[w].gw, !.lp = s[w].lp,
                           !.thr = IF s[w].thr = "dead" THEN "none" ELSE s[w].thr,
                           !.stop = IF s[w].thr \in {"none", "dead"} THEN FALSE ELSE s[w].stop]
        ELSE s[w]]

Update(s, k, c) == /\ ws' = Collect(s, k, c)
                   /\ cur' = k
                   /\ cws' = c

Fault == faults > 0 /\ faults' = faults - 1

(* Client.is_closed(), as loop l sees it. As written, clear() resets it    *)
(* for a loop of the opening before, too. The fix is a token per opening   *)
(* that login() and connect() compare with the client's current one.       *)
IsClosed(l) == IF Fix("OldLoopSurvivesClear") THEN closing[l] ELSE closing[opening]

(* The _close() task of opening o is done.                                 *)
Closed(o) == closer[o] \in {"done", "failed", "cancelled"}

(* What a loop's reader is suspended in: aiohttp's receive().              *)
Reading(w) == \E l \in Openings : cur[l] = w /\ pc[l] \in {"recv", "hello"}

(* DiscordWebSocket.close(code): stop the thread, remember the code, close *)
(* the aiohttp socket. If a task is inside receive(), aiohttp only wakes   *)
(* that task, and the frame is sent by whoever closes next: see Notice.    *)
WsClose(s, w, c) ==
    [s EXCEPT ![w].stop = TRUE,
              ![w].code = c,
              ![w].want = IF s[w].sock = "open" THEN c ELSE @,
              ![w].sent = IF s[w].sock = "open" /\ ~Reading(w) THEN c ELSE @,
              ![w].sock = IF s[w].sock = "open"
                          THEN IF Reading(w) THEN "closing" ELSE "closed"
                          ELSE @]

(* Discord forgets a session when the client closes with 1000.             *)
Forget(s, w) == sessLive /\ s[w].sent # 1000

(* self.dispatch('disconnect') with an on_disconnect listener. As written  *)
(* it uses Client.loop, which close() has removed.                         *)
DispatchFails == loopAttr # "ok" /\ ~Fix("DispatchAfterClose")

(* ---------------------------------------- connect(): the except branches *)

(* ws_params for the next attempt. s is the state of the sockets, wantRes  *)
(* whether the branch asks to RESUME, setGw whether it updates 'gateway',  *)
(* ok whether the last attempt logged in.                                  *)
NextPar(l, s, wantRes, setGw, ok) ==
    IF cws = 0 THEN par[l]
    ELSE LET sess == s[cws].sess
             res  == IF Fix("ResumeWithoutSession") THEN wantRes /\ sess ELSE wantRes
             gw0  == IF setGw THEN s[cws].gw ELSE par[l].gw
             gw1  == IF Fix("IdentifyAtResumeUrl") /\ ~res THEN "D" ELSE gw0
             gw2  == IF Fix("DeadResumeUrl") /\ ~ok THEN "D" ELSE gw1
             url  == IF Fix("ResumeUrlForgotten") THEN s[cws].gw ELSE "D"
         IN [gw |-> gw2, url |-> url, resume |-> res, sess |-> sess]

(* What may go wrong without a trace in the state. Each has its invariant: *)
(* "hot"    a new attempt right after a failed one, with no pause          *)
(* "late"   a loop of the first opening dispatches or closes in the second *)
(* "redial" a new attempt after a loss, in spite of reconnect=False        *)
(* "twice"  connect() calls close() of a client that is being closed       *)
(* "open"   connect() raised for a fatal close code and closed nothing     *)
(* "early"  connect() returned while the client was still closing          *)
(* "misread" a fatal close code was taken for a lost connection            *)
(* "stale"  a login() of the first opening writes what it got, or runs     *)
(*          setup_hook, in the second                                      *)
(* "closes" a Bot.close() of the first opening closes the second           *)
Bad == {"hot", "late", "redial", "twice", "open", "early", "misread", "stale", "closes"}
Late(l) == IF opening # l THEN {"late"} ELSE {}

(* connect() is about to return because the client is being closed. With   *)
(* the fix it waits for the closing, unless clear() has reopened the       *)
(* client, which it can only do after that.                                *)
StillClosing(l) == opening = l /\ closing[l] /\ ~Closed(l)
Early(l) == IF StillClosing(l) /\ ~Fix("ReturnsWhileClosing") THEN {"early"} ELSE {}
Returned(l) == IF StillClosing(l) /\ Fix("ReturnsWhileClosing") THEN "closing" ELSE "done"

(* close() was called: _closing_task is set. With the fix this also ends   *)
(* a backoff. p is pc after the step.                                      *)
StartClosing(p) ==
    /\ closing' = [closing EXCEPT ![opening] = TRUE]
    /\ closer' = [closer EXCEPT ![opening] = "voice"]
    /\ pc' = [l \in Openings |->
                IF Fix("BackoffIgnoresClose") /\ l = opening /\ p[l] = "backoff" THEN "top" ELSE p[l]]

(* connect() does `await self.close()` before it raises.                   *)
SelfClose(l) ==
    /\ IF closing[opening]
       THEN pc' = [pc EXCEPT ![l] = "fatal"] /\ UNCHANGED <<closing, closer>>
       ELSE StartClosing([pc EXCEPT ![l] = "fatal"])
    /\ bad' = bad \union Late(l) \union (IF closing[opening] THEN {"twice"} ELSE {})
    /\ par' = [par EXCEPT ![l] = FirstPar]
    /\ failed' = [failed EXCEPT ![l] = FALSE]

(* connect() returns.                                                      *)
Return(l) ==
    /\ pc' = [pc EXCEPT ![l] = Returned(l)]
    /\ par' = [par EXCEPT ![l] = FirstPar]
    /\ failed' = [failed EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<closing, closer>>

Crash(l) == pc' = [pc EXCEPT ![l] = "crashed"] /\ UNCHANGED <<par, failed, closing, closer, bad>>

(* clear() has reopened the client, and the fix makes this loop go quietly *)
Superseded(l) == opening # l /\ Fix("OldLoopDisturbsNew")

(* `except ReconnectWebSocket`. s, k: sockets and cur after the attempt.   *)
(* lost: the connection was lost. Otherwise Discord asked for this.        *)
(* seen: what to add to `bad`.                                             *)
OnReconnectAfter(l, s, k, resume, lost, ok, seen) ==
    /\ Update(s, k, cws)
    /\ IF Superseded(l) THEN Return(l) /\ UNCHANGED bad
       ELSE IF DispatchFails \/ (cws = 0 /\ ~Fix("NoSocketYet")) THEN Crash(l)
       ELSE IF IsClosed(l) THEN Return(l) /\ bad' = bad \union Late(l) \union Early(l)
       ELSE IF lost /\ ~Reconnect /\ Fix("ReconnectFalseIgnored") THEN SelfClose(l)
       ELSE /\ par' = [par EXCEPT ![l] = NextPar(l, s, resume, resume, ok)]
            /\ failed' = [failed EXCEPT ![l] = ~ok]
            /\ pc' = [pc EXCEPT ![l] = IF Fix("NoBackoff") /\ ~ok THEN "backoff" ELSE "top"]
            /\ bad' = bad \union seen \union Late(l) \union (IF lost /\ ~Reconnect THEN {"redial"} ELSE {})
            /\ UNCHANGED <<closing, closer>>

OnReconnect(l, s, k, resume, lost, ok) == OnReconnectAfter(l, s, k, resume, lost, ok, {})

(* `except (OSError, ...)`: a lost network, a refused connection, a        *)
(* timeout, or ConnectionClosed with 1000. `reset` is errno 54/10054.      *)
OnError(l, s, k, ok, reset) ==
    /\ Update(s, k, cws)
    /\ IF Superseded(l) THEN Return(l) /\ UNCHANGED bad
       ELSE IF DispatchFails THEN Crash(l)
       \* As written, `if not reconnect` comes before `if self.is_closed()`
       ELSE IF ~Reconnect /\ (~IsClosed(l) \/ ~Fix("CloseCalledTwice")) THEN SelfClose(l)
       ELSE IF IsClosed(l) THEN Return(l) /\ bad' = bad \union Late(l) \union Early(l)
       ELSE /\ par' = [par EXCEPT ![l] = NextPar(l, s, TRUE, TRUE, ok)]
            /\ failed' = [failed EXCEPT ![l] = ~ok]
            /\ pc' = [pc EXCEPT ![l] = IF reset /\ cws # 0 /\ ~(Fix("NoBackoff") /\ ~ok) THEN "top" ELSE "backoff"]
            /\ bad' = bad \union Late(l)
            /\ UNCHANGED <<closing, closer>>

(* from_client raises something other than ReconnectWebSocket. As written  *)
(* the socket and the heartbeat thread are left as they are.               *)
Abandon(l) ==
    LET w == cur[l] IN
    IF ws[w].sock = "none" THEN [ws EXCEPT ![w] = Blank]
    ELSE IF Fix("OrphanConnection")
    THEN [ws EXCEPT ![w].sock = "closed", ![w].stop = TRUE, ![w].code = 4000]
    ELSE ws

AttemptFails(l) ==
    \E reset \in BOOLEAN : OnError(l, Abandon(l), [cur EXCEPT ![l] = 0], FALSE, reset)

LoggedIn(l) == ws[cur[l]].phase = "up"

(* ------------------------------------------------------ connect(): steps *)

Others == <<exc, closing, closer, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive>>

(* The same for steps that end in OnReconnect or OnError.                  *)
Rest == <<exc, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive>>

(* Client.login: HTTPClient.static_login opens a new aiohttp session. As   *)
(* written the second one gets the connector that close() has closed.      *)
Login(l) ==
    /\ pc[l] = "idle" /\ opening = l /\ loopAlive
    /\ IF l = 2 /\ ~Fix("ReopenClosedConnector")
       THEN /\ pc' = [pc EXCEPT ![l] = "loginFailed"]
            /\ UNCHANGED <<http, loopAttr>>
       ELSE /\ pc' = [pc EXCEPT ![l] = IF "login" \in Parts THEN "users" ELSE "setup"]
            /\ http' = "open"
            \* `if self.loop is _loop: await self._async_setup_hook()`. The fix does it once per opening
            /\ loopAttr' = IF loopAttr = "unset" \/ Fix("ReopenWithoutLoop") THEN "ok" ELSE loopAttr
    /\ tok' = IF "login" \in Parts THEN l ELSE tok
    /\ UNCHANGED <<ws, cws, cur, par, exc, failed, bad, closing, closer, opening, ready, loopAlive,
                   host, badSeq, sessLive, faults, unload>>

(* login() waits for two replies: "users" is static_login, which gives     *)
(* Client.user, and "info" is application_info, which gives                *)
(* Client.application and its flags. HTTPClient.request sleeps before it   *)
(* repeats a request, after an error 500 or a rate limit. In that time the *)
(* client can be closed and reopened. The request then goes on with the    *)
(* new HTTP session. Without such a pause, closing ends it: RequestFails.  *)
Requesting(l) == pc[l] \in {"users", "info"}

(* A reply. As written, login() goes on without a look at the client, and  *)
(* looks only after setup_hook (SetupEnds).                                *)
RequestEnds(l) ==
    /\ Requesting(l) /\ http = "open"
    /\ IF opening # l /\ Fix("OldLoginGoesOn")
       THEN pc' = [pc EXCEPT ![l] = "done"] /\ UNCHANGED bad
       ELSE /\ pc' = [pc EXCEPT ![l] = IF @ = "users" THEN "info" ELSE "setup"]
            /\ bad' = IF opening # l THEN bad \union {"stale"} ELSE bad
    /\ UNCHANGED <<ws, cws, cur, par, failed, faults>> /\ UNCHANGED Others /\ UNCHANGED PartsOnly

(* The request raises, and with it login(): the HTTP session is closed, or *)
(* Discord answers with an error. In the second case static_login puts the *)
(* token back that was there before.                                       *)
RequestFails(l) ==
    /\ Requesting(l)
    /\ \/ http # "open" /\ UNCHANGED <<faults, tok>>
       \/ /\ http = "open" /\ Fault
          /\ tok' = IF pc[l] = "users" /\ (opening = l \/ ~Fix("OldLoginTakesToken")) THEN 0 ELSE tok
    /\ pc' = [pc EXCEPT ![l] = "done"]
    /\ UNCHANGED <<ws, cws, cur, par, failed, bad, unload>> /\ UNCHANGED Others

(* The user's setup_hook returns, and start() goes on to connect(). With   *)
(* the fix, login() raises instead if clear() has reopened the client.     *)
SetupEnds(l) ==
    /\ pc[l] = "setup"
    /\ pc' = [pc EXCEPT ![l] = IF Fix("OldLoopSurvivesClear") /\ opening # l THEN "done" ELSE "top"]
    /\ UNCHANGED <<ws, cws, cur, par, failed, bad, faults>> /\ UNCHANGED Others

(* `while not self.is_closed()`, then from_client up to ws_connect.        *)
Dial(l) ==
    /\ pc[l] = "top"
    /\ IF IsClosed(l)
       THEN /\ pc' = [pc EXCEPT ![l] = Returned(l)]
            /\ Update(ws, [cur EXCEPT ![l] = 0], cws)
            /\ par' = [par EXCEPT ![l] = FirstPar]
            /\ bad' = bad \union Early(l)
       ELSE LET free == {w \in Sockets : ws[w] = Blank /\ ~Referenced(cws, [cur EXCEPT ![l] = 0], w)}
                w    == CHOOSE x \in free : \A y \in free : x <= y
            IN /\ free # {}
               /\ pc' = [pc EXCEPT ![l] = "dial"]
               /\ bad' = IF failed[l] THEN bad \union {"hot"} ELSE bad
               \* Only the library at commit 6a4a72e4 reads the old 'gateway' again, in NextPar
               /\ par' = IF Fix("IdentifyAtResumeUrl") THEN [par EXCEPT ![l] = FirstPar] ELSE par
               /\ Update([ws EXCEPT ![w] = [Blank EXCEPT !.owner = l, !.born = opening, !.at = par[l].gw,
                                                         !.gw = IF Fix("ResumeUrlForgotten") THEN par[l].url ELSE par[l].gw,
                                                         !.resume = par[l].resume, !.sess = par[l].sess]],
                         [cur EXCEPT ![l] = w], cws)
    /\ failed' = [failed EXCEPT ![l] = FALSE]
    /\ UNCHANGED faults /\ UNCHANGED Others

(* The aiohttp session that this attempt began with is still open.         *)
SessionOpen(l) == http = "open" /\ ws[cur[l]].born = opening

(* HTTPClient.ws_connect succeeds.                                         *)
Connected(l) ==
    LET w == cur[l] IN
    /\ pc[l] = "dial" /\ SessionOpen(l)
    /\ ws[w].at = "D" \/ host \in {"ok", "drops"}
    /\ Update([ws EXCEPT ![w].sock = "open", ![w].lp = (loopAttr = "ok")], cur, cws)
    /\ pc' = [pc EXCEPT ![l] = "hello"]
    /\ UNCHANGED <<par, failed, bad, faults>> /\ UNCHANGED Others

(* The resume host answers 5xx: from_client tries the default gateway in   *)
(* the same attempt. As written, without the query string, and the default *)
(* gateway takes the place of the resume URL.                              *)
FallBack(l) ==
    LET w == cur[l] IN
    /\ pc[l] = "dial" /\ SessionOpen(l) /\ ws[w].at = "R" /\ host = "5xx"
    /\ Update([ws EXCEPT ![w].at = "D", ![w].resume = FALSE,
                         ![w].gw = IF Fix("ResumeUrlForgotten") THEN @ ELSE "D",
                         ![w].fmt = IF Fix("BareFallbackUrl") THEN "asked" ELSE "bare"], cur, cws)
    /\ UNCHANGED <<pc, par, failed, bad, faults>> /\ UNCHANGED Others

(* ws_connect raises: the host is gone, or close() has closed the session. *)
DialFails(l) ==
    /\ pc[l] = "dial"
    /\ ~SessionOpen(l) \/ (ws[cur[l]].at = "R" /\ host = "down")
    /\ AttemptFails(l)
    /\ UNCHANGED faults /\ UNCHANGED Rest

DialFault(l) ==
    /\ pc[l] = "dial" /\ SessionOpen(l) /\ Fault
    /\ AttemptFails(l)
    /\ UNCHANGED Rest

(* poll_event reads HELLO: the thread starts. resume() doesn't suspend, so *)
(* from_client returns at once and connect() assigns self.ws.              *)
Hello(l) ==
    LET w == cur[l]
        s == [ws EXCEPT ![w].thr = "wait"] IN
    /\ pc[l] = "hello" /\ ws[w].sock = "open"
    /\ IF ws[w].resume
       THEN /\ Update([s EXCEPT ![w].phase = "resuming"], cur, w)
            /\ pc' = [pc EXCEPT ![l] = "recv"]
       ELSE /\ Update(s, cur, cws)
            /\ pc' = [pc EXCEPT ![l] = "hook"]
    /\ UNCHANGED <<par, failed, bad, faults>> /\ UNCHANGED Others

(* The connection is lost before HELLO: poll_event cleans up after itself  *)
(* and raises ReconnectWebSocket out of from_client, with self.ws unset.   *)
LostBeforeHello(l) ==
    /\ pc[l] = "hello"
    /\ \/ ws[cur[l]].sock = "dead" /\ UNCHANGED faults
       \/ ws[cur[l]].sock = "open" /\ Fault
    /\ OnReconnect(l, [ws EXCEPT ![cur[l]].sock = "closed"], [cur EXCEPT ![l] = 0], TRUE, TRUE, FALSE)
    /\ UNCHANGED Rest

(* before_identify_hook returns (5 s by default, or the user's own hook).  *)
HookEnds(l) ==
    LET w == cur[l] IN
    /\ pc[l] = "hook"
    /\ IF ws[w].sock = "open"
       THEN /\ Update([ws EXCEPT ![w].phase = "identified"], cur, w)
            /\ pc' = [pc EXCEPT ![l] = "recv"]
            /\ UNCHANGED <<par, failed, bad, closing, closer>>
       ELSE AttemptFails(l)  \* sending IDENTIFY raises ClientConnectionResetError
    /\ UNCHANGED faults /\ UNCHANGED Rest

(* asyncio.wait_for(from_client, 60) cancels the attempt.                  *)
AttemptTimesOut(l) ==
    /\ pc[l] \in {"dial", "hello", "hook"} /\ Fault
    /\ AttemptFails(l)
    /\ UNCHANGED Rest

(* ------------------------------------------------ polling: poll_event -- *)

Polling(l) == pc[l] = "recv" /\ ws[cur[l]].sock = "open"

(* Discord closes the connection with a code that allows a new attempt, or *)
(* the network drops. aiohttp's close() returns at once here.              *)
Dropped(l, resume, forget) ==
    LET w == cur[l]
        s == [ws EXCEPT ![w].sock = "closed", ![w].stop = TRUE,
                        ![w].sess = IF forget THEN FALSE ELSE @,
                        ![w].gw = IF forget THEN "D" ELSE @]
    IN OnReconnect(l, s, [cur EXCEPT ![l] = 0], resume, TRUE, LoggedIn(l))

(* The host at the resume URL takes connections and drops each one.        *)
HostDrops(l) == ws[cur[l]].at = "R" /\ host = "drops"

(* READY.                                                                  *)
Ready(l) ==
    /\ Polling(l) /\ ws[cur[l]].phase = "identified" /\ ~HostDrops(l)
    /\ Update([ws EXCEPT ![cur[l]].phase = "up", ![cur[l]].sess = TRUE, ![cur[l]].gw = "R"], cur, cws)
    /\ ready' = TRUE /\ sessLive' = TRUE /\ badSeq' = FALSE
    /\ failed' = [failed EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<pc, par, bad, exc, closing, closer, opening, loopAttr, loopAlive, http, host, faults>>

(* RESUMED.                                                                *)
Resumed(l) ==
    /\ Polling(l) /\ ws[cur[l]].phase = "resuming" /\ ~HostDrops(l)
    /\ ws[cur[l]].sess /\ sessLive /\ ~badSeq
    /\ Update([ws EXCEPT ![cur[l]].phase = "up"], cur, cws)
    /\ failed' = [failed EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<pc, par, bad, faults>> /\ UNCHANGED Others

(* Discord turns the login down by closing: 4002 for a RESUME without a    *)
(* session ID, 4007 for a bad sequence, 4009 for a session that timed out, *)
(* or the broken resume host. The real Discord answers the first of these  *)
(* with INVALID_SESSION and stays connected.                               *)
LoginRefused(l) ==
    LET w == cur[l]
        res  == ws[w].phase = "resuming"
        null == res /\ ~ws[w].sess
        seq  == res /\ ws[w].sess /\ sessLive /\ badSeq
        old  == res /\ ws[w].sess /\ ~sessLive IN
    /\ Polling(l) /\ ws[w].phase # "up" /\ (HostDrops(l) \/ null \/ seq \/ old)
    /\ IF (seq \/ old) /\ ~HostDrops(l) /\ Fix("RefusedSessionLoop")
       THEN Dropped(l, FALSE, TRUE)
       ELSE Dropped(l, TRUE, FALSE)
    /\ UNCHANGED faults /\ UNCHANGED Rest

(* INVALID_SESSION with d=false: forget the session, close with 1000.      *)
(* The close handshake can take 30 s, so this suspends.                    *)
InvalidSession(l) ==
    LET w == cur[l] IN
    /\ Polling(l) /\ ws[w].phase # "new"
    /\ \/ ws[w].phase = "resuming" /\ ws[w].sess /\ ~sessLive /\ ~HostDrops(l) /\ UNCHANGED faults
       \/ Fault
    /\ Update([ws EXCEPT ![w].sess = FALSE, ![w].gw = "D", ![w].stop = TRUE, ![w].code = 1000,
                         ![w].want = 1000, ![w].sent = 1000, ![w].sock = "closed"], cur, cws)
    /\ sessLive' = FALSE
    /\ exc' = [exc EXCEPT ![l] = "identify"]
    /\ pc' = [pc EXCEPT ![l] = "shut"]
    /\ UNCHANGED <<par, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive, http, host, badSeq>>

(* RECONNECT, INVALID_SESSION with d=true, or 60 s of silence ("lost"):    *)
(* close with 4000, then resume.                                           *)
AskedToReconnect(l) ==
    LET w == cur[l] IN
    /\ Polling(l) /\ Fault
    /\ Update([ws EXCEPT ![w].stop = TRUE, ![w].code = 4000, ![w].want = 4000, ![w].sent = 4000,
                         ![w].sock = "closed"], cur, cws)
    /\ \E why \in {"resume", "lost"} : exc' = [exc EXCEPT ![l] = why]
    /\ pc' = [pc EXCEPT ![l] = "shut"]
    /\ UNCHANGED <<par, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive>>

(* Discord closes with a retryable code, or the connection is lost.        *)
ConnectionLost(l) ==
    /\ Polling(l) /\ Fault
    /\ Dropped(l, TRUE, FALSE)
    /\ UNCHANGED Rest

(* Discord closes the connection because the session timed out (4009).      *)
SessionExpires(l) ==
    /\ Polling(l) /\ ws[cur[l]].phase = "up" /\ sessLive /\ Fault
    /\ IF Fix("RefusedSessionLoop") THEN Dropped(l, FALSE, TRUE) ELSE Dropped(l, TRUE, FALSE)
    /\ sessLive' = FALSE
    /\ UNCHANGED <<exc, opening, ready, loopAttr, loopAlive, http, host, badSeq>>

(* The resume host breaks for good. It could happen at any time, but only  *)
(* an attempt to connect there can tell.                                   *)
HostBreaks(l) ==
    /\ pc[l] = "dial" /\ ws[cur[l]].at = "R" /\ host = "ok" /\ Fault
    /\ host' \in {"5xx", "down", "drops"}
    /\ UNCHANGED <<ws, cws, pc, cur, par, exc, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive,
                   http, badSeq, sessLive>>

(* Discord has dropped the session, or takes our sequence for wrong. Only  *)
(* a RESUME can tell.                                                      *)
SessionBreaks(l) ==
    /\ Polling(l) /\ ws[cur[l]].phase = "resuming" /\ sessLive /\ ~badSeq /\ Fault
    /\ \/ sessLive' = FALSE /\ badSeq' = FALSE
       \/ sessLive' = TRUE /\ badSeq' = TRUE
    /\ UNCHANGED <<ws, cws, pc, cur, par, exc, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive,
                   http, host>>

(* Discord asks for a heartbeat while the user's own messages have used up *)
(* the send limit. As written the reader waits for the limit (up to 60 s   *)
(* per 110 queued messages) and reads nothing.                             *)
HeartbeatRequested(l) ==
    /\ Polling(l) /\ Fault
    /\ pc' = IF Fix("HeartbeatReplyQueued") THEN pc ELSE [pc EXCEPT ![l] = "limiter"]
    /\ UNCHANGED <<ws, cws, cur, par, failed, bad>> /\ UNCHANGED Others

(* A send inside poll_event raises OSError because the connection is lost. *)
(* poll_event doesn't handle it, so nobody stops the thread or closes.     *)
SendFails(l) ==
    LET s == IF Fix("OrphanConnection")
             THEN [ws EXCEPT ![cur[l]].sock = "closed", ![cur[l]].stop = TRUE]
             ELSE [ws EXCEPT ![cur[l]].sock = "dead"]
    IN OnError(l, s, [cur EXCEPT ![l] = 0], LoggedIn(l), FALSE)

ReplyFails(l) ==
    /\ Polling(l) /\ Fault
    /\ SendFails(l)
    /\ UNCHANGED Rest

LimiterOpens(l) ==
    /\ pc[l] = "limiter"
    /\ IF ws[cur[l]].sock = "open"
       THEN /\ pc' = [pc EXCEPT ![l] = "recv"]
            /\ UNCHANGED <<ws, cws, cur, par, failed, bad, closing, closer>>
       ELSE SendFails(l)
    /\ UNCHANGED faults /\ UNCHANGED Rest

(* Somebody else called ws.close() while this loop was in receive().       *)
(* poll_event wakes first and closes the socket itself. As written it      *)
(* always sends 4000, whatever code ws.close() was given.                  *)
Notice(l) ==
    LET w == cur[l]
        c == IF Fix("CloseCodeLost") THEN ws[w].want ELSE 4000
        s == [ws EXCEPT ![w].sock = "closed", ![w].sent = c] IN
    /\ pc[l] = "recv" /\ ws[w].sock = "closing"
    /\ Update(s, cur, cws)
    /\ sessLive' = Forget(s, w)
    /\ exc' = [exc EXCEPT ![l] = IF ws[w].code = 1000 THEN "closed" ELSE "lost"]
    /\ pc' = [pc EXCEPT ![l] = "shut"]
    /\ UNCHANGED <<par, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive, http, host, badSeq, faults>>

(* The transport was closed under the reader, by HTTPClient.close().       *)
SeesDead(l) ==
    /\ pc[l] = "recv" /\ ws[cur[l]].sock \in {"dead", "closed"}
    /\ LET s == [ws EXCEPT ![cur[l]].sock = "closed", ![cur[l]].stop = TRUE]
           k == [cur EXCEPT ![l] = 0]
       IN IF ws[cur[l]].code = 1000
          THEN OnError(l, s, k, LoggedIn(l), FALSE)
          ELSE OnReconnect(l, s, k, TRUE, TRUE, LoggedIn(l))
    /\ UNCHANGED faults /\ UNCHANGED Rest

(* The close handshake is over (or its 30 s are): raise.                   *)
ShutEnds(l) ==
    /\ pc[l] = "shut"
    /\ LET k == [cur EXCEPT ![l] = 0] IN
       IF exc[l] = "closed"
       THEN OnError(l, ws, k, LoggedIn(l), FALSE)
       ELSE OnReconnect(l, ws, k, exc[l] # "identify", exc[l] = "lost", LoggedIn(l))
    /\ exc' = [exc EXCEPT ![l] = "none"]
    /\ UNCHANGED <<faults, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive>>

(* backoff.delay(): up to 1024 s.                                          *)
BackoffEnds(l) ==
    /\ pc[l] = "backoff"
    /\ pc' = [pc EXCEPT ![l] = "top"]
    /\ failed' = [failed EXCEPT ![l] = FALSE]
    /\ UNCHANGED <<ws, cws, cur, par, bad, faults>> /\ UNCHANGED Others

(* The fix: connect() has waited for the closing task, and returns.        *)
ClosingSeen(l) ==
    /\ pc[l] = "closing" /\ Closed(l)
    /\ pc' = [pc EXCEPT ![l] = "done"]
    /\ UNCHANGED <<ws, cws, cur, par, failed, bad, faults>> /\ UNCHANGED Others

(* ---------------------------------------------------------------- close() *)

(* The user calls close(), at any moment after start().                    *)
UserCloses ==
    /\ loopAlive /\ pc[opening] \notin {"idle", "loginFailed"} /\ ~closing[opening]
    /\ StartClosing(pc)
    /\ UNCHANGED <<ws, cws, cur, par, exc, failed, bad, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive, faults>>

(* commands.Bot has a close() of its own. It unloads the extensions and    *)
(* cogs first, and each can take its time. Only then it calls              *)
(* Client.close(). A second call in the meantime finds nothing to unload,  *)
(* so it closes the client at once: that is UserCloses.                    *)
BotCloses ==
    /\ "bot" \in Parts /\ unload = 0
    /\ loopAlive /\ pc[opening] \notin {"idle", "loginFailed"} /\ ~closing[opening]
    /\ unload' = opening
    /\ UNCHANGED <<ws, cws, pc, cur, par, exc, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive, http,
                   host, badSeq, sessLive, faults, tok>>

(* The cleanup is over. As written, the client is closed whatever happened *)
(* to it since.                                                            *)
UnloadEnds ==
    LET late == opening # unload IN
    /\ unload # 0 /\ loopAlive
    /\ unload' = 0
    /\ IF closing[opening] \/ (late /\ Fix("OldCloseGoesOn"))
       THEN UNCHANGED <<pc, closing, closer, bad>>
       ELSE StartClosing(pc) /\ bad' = IF late THEN bad \union {"closes"} ELSE bad
    /\ UNCHANGED <<ws, cws, cur, par, exc, failed, opening, ready, loopAttr, loopAlive, http, host, badSeq, sessLive,
                   faults, tok>>

(* Discord closes with a code that a new attempt can't fix (4004, 4010-14).*)
(* connect() closes the client and raises. As written, not for 4014.       *)
FatalCode(l) ==
    LET s == [ws EXCEPT ![cur[l]].sock = "closed", ![cur[l]].stop = TRUE] IN
    /\ Update(s, [cur EXCEPT ![l] = 0], cws)
    /\ IF Superseded(l) THEN Return(l) /\ UNCHANGED bad
       ELSE IF DispatchFails THEN Crash(l)
       ELSE IF IsClosed(l) /\ (Reconnect \/ Fix("CloseCalledTwice"))
       THEN Return(l) /\ bad' = bad \union Late(l) \union Early(l)
       ELSE \/ SelfClose(l)
            \/ /\ Reconnect /\ ~Fix("PrivilegedLeavesOpen")
               /\ Return(l) /\ bad' = bad \union {"open"} \union Late(l)

(* As written, poll_event reads the code after its own close(). If the     *)
(* transport is closing by then, aiohttp has replaced the code with 1006.  *)
FatalClose(l) ==
    /\ Polling(l) /\ Fault
    /\ \/ FatalCode(l)
       \/ /\ ~Fix("CloseCodeOverwritten")
          /\ OnReconnectAfter(l, [ws EXCEPT ![cur[l]].sock = "closed", ![cur[l]].stop = TRUE],
                              [cur EXCEPT ![l] = 0], TRUE, TRUE, LoggedIn(l), {"misread"})
    /\ UNCHANGED Rest

(* `await self.close()` in connect() returns, or raises what the task did. *)
FatalEnds(l) ==
    /\ pc[l] = "fatal" /\ \E o \in Openings : o >= l /\ closer[o] \in {"done", "failed", "cancelled"}
    /\ pc' = [pc EXCEPT ![l] = "done"]
    /\ UNCHANGED <<ws, cws, cur, par, failed, bad, faults>> /\ UNCHANGED Others

CloserOnly == <<cws, pc, cur, par, exc, failed, bad, closing, opening, loopAlive, host, badSeq>>

(* HTTPClient.close(): closes the session, its connector, and with it the  *)
(* transport of every socket, including one that is still being opened.    *)
(* All of that happens before its first suspension.                        *)
CloseHttp(o) ==
    /\ http' = "closed"
    /\ ws' = [w \in Sockets |-> IF ws[w].sock = "open" THEN [ws[w] EXCEPT !.sock = "dead"] ELSE ws[w]]
    /\ closer' = [closer EXCEPT ![o] = "http"]
    /\ UNCHANGED sessLive

(* `if self.ws is not None and self.ws.open: await self.ws.close(1000)`,   *)
(* then http.close(). If there is nothing to close, nothing suspends.      *)
CloseSocket(o) ==
    IF cws # 0 /\ ws[cws].sock \in {"open", "dead"}
    THEN LET s == WsClose(ws, cws, 1000) IN
         /\ ws' = s /\ sessLive' = Forget(s, cws)
         /\ closer' = [closer EXCEPT ![o] = "socket"]
         /\ UNCHANGED http
    ELSE CloseHttp(o)

(* ConnectionState.close(): disconnect voice, unload the translator.       *)
CloseVoice(o) ==
    /\ closer[o] = "voice"
    /\ CloseSocket(o)
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ready, loopAttr, faults>>

(* Translator.unload() is user code and may raise.                         *)
CloseVoiceRaises(o) ==
    /\ closer[o] = "voice" /\ Fault
    /\ IF Fix("CloseStepRaises") THEN CloseSocket(o)
       ELSE closer' = [closer EXCEPT ![o] = "failed"] /\ UNCHANGED <<ws, sessLive, http>>
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ready, loopAttr>>

(* A cleanup that close() runs calls client.close() itself. As written the *)
(* task would await itself, which raises RuntimeError. Behind the shield   *)
(* of CancelledClose nothing notices, and it waits forever.                *)
CleanupCallsClose(o) ==
    /\ closer[o] = "voice" /\ Fault
    /\ IF Fix("CloseWaitsForItself") THEN CloseSocket(o)
       ELSE /\ closer' = [closer EXCEPT ![o] = IF Fix("CancelledClose") THEN "stuck" ELSE "failed"]
            /\ UNCHANGED <<ws, sessLive, http>>
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ready, loopAttr>>

CloseSocketEnds(o) ==
    /\ closer[o] = "socket" /\ (cws = 0 \/ ws[cws].sock # "closing")
    /\ CloseHttp(o)
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ready, loopAttr, faults>>

(* `self._ready.clear()`, `self.loop = MISSING`                            *)
CloseEnds(o) ==
    /\ closer[o] = "http"
    /\ ready' = FALSE /\ loopAttr' = "missing"
    /\ closer' = [closer EXCEPT ![o] = "done"]
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ws, sessLive, http, faults>>

(* Whoever awaits close() is cancelled, for example by wait_for. As        *)
(* written that cancels the closing task itself, for every caller.         *)
CloseCallerCancelled(o) ==
    /\ closer[o] \in {"voice", "socket", "http"} /\ Fault
    /\ closer' = IF Fix("CancelledClose") THEN closer ELSE [closer EXCEPT ![o] = "cancelled"]
    /\ UNCHANGED CloserOnly /\ UNCHANGED <<ws, sessLive, ready, loopAttr, http>>

(* The task running connect() is cancelled at an await.                    *)
ConnectCancelled(l) ==
    /\ pc[l] \in {"users", "info", "setup", "dial", "hello", "hook", "recv", "limiter", "shut", "backoff", "closing"} /\ Fault
    /\ pc' = [pc EXCEPT ![l] = "done"]
    /\ Update(IF pc[l] \in {"dial", "hello", "hook"} THEN Abandon(l)
              \* receive() was cancelled after it was told to stop: whoever closes sends the frame
              ELSE IF cur[l] # 0 /\ ws[cur[l]].sock = "closing"
              THEN [ws EXCEPT ![cur[l]].sock = "closed", ![cur[l]].sent = ws[cur[l]].want]
              ELSE ws, [cur EXCEPT ![l] = 0], cws)
    /\ UNCHANGED <<par, failed, bad>> /\ UNCHANGED Others

(* Client.clear(), at any moment after close() was called: its caller may  *)
(* have been cancelled (CloseCallerCancelled), or be another task. As      *)
(* written the closing then goes on in the reopened client. With the fix   *)
(* clear() raises while the closing runs, and changes nothing.             *)
Clear ==
    /\ Reopen /\ loopAlive /\ opening = 1 /\ closing[1]
    /\ Fix("ClearDuringClose") => Closed(1)
    /\ opening' = 2
    /\ ready' = FALSE
    /\ http' = IF http = "closed" THEN "none" ELSE http  \* HTTPClient.clear only forgets a closed session
    /\ Update(ws, cur, IF Fix("ReopenResumesOldSession") THEN 0 ELSE cws)
    /\ UNCHANGED <<pc, par, exc, failed, bad, closing, closer, loopAttr, loopAlive, host, badSeq, sessLive, faults>>

(* The program is over: asyncio.run() closes the event loop.               *)
Finished(l) == pc[l] \in {"done", "crashed", "loginFailed"}

LoopEnds ==
    /\ loopAlive /\ Finished(opening) /\ (opening = 2 => Finished(1))
    /\ Closed(opening) /\ (opening = 2 => Closed(1)) /\ unload = 0
    /\ loopAlive' = FALSE
    /\ UNCHANGED <<ws, cws, pc, cur, par, exc, failed, bad, closing, closer, opening, ready, loopAttr, http, host, badSeq, sessLive, faults>>

(* ------------------------------------ KeepAliveHandler: an OS thread per *)
(* socket. "beat" and "close" are the two places where it blocks on a      *)
(* future that only the event loop can finish.                             *)

ThreadOnly == <<pc, par, exc, failed, bad, closing, closer, opening, ready, loopAttr, loopAlive, http, host, badSeq>>

(* `while not self._stop_ev.wait(interval)`                                *)
ThreadWakes(w) ==
    /\ ws[w].thr = "wait" /\ ~ws[w].stop
    /\ Update([ws EXCEPT ![w].thr = "woke"], cur, cws)
    /\ UNCHANGED ThreadOnly /\ UNCHANGED <<sessLive, faults>>

ThreadStops(w) ==
    /\ ws[w].thr = "wait" /\ ws[w].stop
    /\ Update([ws EXCEPT ![w].thr = "dead"], cur, cws)
    /\ UNCHANGED ThreadOnly /\ UNCHANGED <<sessLive, faults>>

(* asyncio.run_coroutine_threadsafe: raises if the loop is closed or isn't *)
(* a loop at all, and the thread dies.                                     *)
ThreadSchedules(w) ==
    /\ ws[w].thr = "woke"
    /\ IF loopAlive /\ ws[w].lp
       THEN \/ Update([ws EXCEPT ![w].thr = "beat"], cur, cws) /\ UNCHANGED faults
            \/ Update([ws EXCEPT ![w].thr = "close"], cur, cws) /\ Fault  \* silence for too long
       ELSE Update([ws EXCEPT ![w].thr = "dead"], cur, cws) /\ UNCHANGED faults
    /\ UNCHANGED ThreadOnly /\ UNCHANGED sessLive

(* The event loop runs the scheduled send_heartbeat.                       *)
LoopSendsBeat(w) ==
    /\ ws[w].thr = "beat" /\ loopAlive
    /\ Update([ws EXCEPT ![w].thr = IF ws[w].sock \in {"open", "closing"} THEN "wait" ELSE "dead"], cur, cws)
    /\ UNCHANGED ThreadOnly /\ UNCHANGED <<sessLive, faults>>

(* The event loop runs the scheduled ws.close(4000).                       *)
LoopClosesSocket(w) ==
    /\ ws[w].thr = "close" /\ loopAlive
    /\ LET s == [WsClose(ws, w, 4000) EXCEPT ![w].thr = "dead"] IN Update(s, cur, cws)
    /\ UNCHANGED ThreadOnly /\ UNCHANGED <<sessLive, faults>>

(* The fix: stop waiting for a future of a loop that is closed.            *)
ThreadGivesUp(w) ==
    /\ Fix("ThreadOutlivesLoop") /\ ~loopAlive /\ ws[w].thr \in {"beat", "close"}
    /\ Update([ws EXCEPT ![w].thr = "dead"], cur, cws)
    /\ UNCHANGED ThreadOnly /\ UNCHANGED <<sessLive, faults>>

(* ------------------------------------------------------------------ spec *)

Init ==
    /\ ws = [w \in Sockets |-> Blank]
    /\ cws = 0
    /\ pc = [l \in Openings |-> "idle"]
    /\ cur = [l \in Openings |-> 0]
    /\ par = [l \in Openings |-> FirstPar]
    /\ exc = [l \in Openings |-> "none"]
    /\ failed = [l \in Openings |-> FALSE]
    /\ bad = {}
    /\ closing = [o \in Openings |-> FALSE]
    /\ closer = [o \in Openings |-> "none"]
    /\ opening = 1
    /\ ready = FALSE
    /\ loopAttr = "unset"
    /\ loopAlive = TRUE
    /\ http = "none"
    /\ host = "ok"
    /\ badSeq = FALSE
    /\ sessLive = FALSE
    /\ faults = MaxFaults
    /\ tok = 0
    /\ unload = 0

(* What happens by itself, given time: replies from a working Discord,     *)
(* timers that run out, tasks that are ready to run.                       *)
LoginSteps(l) == Login(l) \/ RequestEnds(l) \/ (RequestFails(l) /\ faults' = faults)

ConnectSteps(l) ==
    \/ SetupEnds(l) \/ Dial(l) \/ Connected(l) \/ FallBack(l) \/ DialFails(l) \/ Hello(l)
    \/ (LostBeforeHello(l) /\ faults' = faults) \/ HookEnds(l)
    \/ Ready(l) \/ Resumed(l) \/ LoginRefused(l) \/ (InvalidSession(l) /\ faults' = faults)
    \/ LimiterOpens(l) \/ Notice(l) \/ SeesDead(l) \/ ShutEnds(l) \/ BackoffEnds(l) \/ FatalEnds(l)
    \/ ClosingSeen(l)

Progress(l) == LoginSteps(l) \/ (ConnectSteps(l) /\ UNCHANGED PartsOnly)

CloserSteps(o) == (CloseVoice(o) \/ CloseSocketEnds(o) \/ CloseEnds(o)) /\ UNCHANGED PartsOnly

ThreadSteps(w) ==
    (ThreadStops(w) \/ ThreadGivesUp(w) \/ (ThreadSchedules(w) /\ faults' = faults)) /\ UNCHANGED PartsOnly

LoopCallbacks(w) == (LoopSendsBeat(w) \/ LoopClosesSocket(w)) /\ UNCHANGED PartsOnly

(* Things that go wrong. Each uses up one fault.                           *)
Trouble(l) ==
    \/ DialFault(l) \/ (LostBeforeHello(l) /\ faults' # faults) \/ AttemptTimesOut(l)
    \/ (InvalidSession(l) /\ faults' # faults) \/ AskedToReconnect(l) \/ ConnectionLost(l)
    \/ HeartbeatRequested(l) \/ ReplyFails(l) \/ FatalClose(l) \/ ConnectCancelled(l)
    \/ HostBreaks(l) \/ SessionBreaks(l) \/ SessionExpires(l)

(* The program has ended. ThreadsEnd says that no thread is stuck by then. *)
Done == ~loopAlive /\ UNCHANGED vars

Next ==
    \/ \E l \in Openings : Progress(l) \/ RequestFails(l) \/ CloserSteps(l)
    \/ BotCloses \/ UnloadEnds
    \/ /\ \/ \E l \in Openings : Trouble(l) \/ CloseVoiceRaises(l) \/ CloseCallerCancelled(l) \/ CleanupCallsClose(l)
          \/ \E w \in Sockets : ThreadWakes(w) \/ ThreadStops(w) \/ ThreadSchedules(w) \/ LoopSendsBeat(w)
                                \/ LoopClosesSocket(w) \/ ThreadGivesUp(w)
          \/ UserCloses \/ Clear \/ LoopEnds
       /\ UNCHANGED PartsOnly
    \/ Done

(* Fairness: every step that is only a matter of time happens. Nothing is  *)
(* assumed about faults, close(), clear(), or when the heartbeat is due.   *)
Fairness ==
    /\ \A l \in Openings : WF_vars(Progress(l)) /\ WF_vars(CloserSteps(l))
    /\ \A w \in Sockets : WF_vars(ThreadSteps(w)) /\ WF_vars(LoopCallbacks(w))
    /\ WF_vars(UnloadEnds)

Spec == Init /\ [][Next]_vars /\ Fairness

(* ------------------------------------------------------------ properties *)

TypeOK ==
    /\ cws \in 0..W /\ cur \in [Openings -> 0..W] /\ faults \in 0..MaxFaults
    /\ pc \in [Openings -> {"idle", "loginFailed", "top", "dial", "hello", "hook", "recv", "limiter", "shut",
                            "backoff", "fatal", "closing", "done", "crashed", "setup", "users", "info"}]
    /\ bad \subseteq Bad /\ tok \in 0..2 /\ unload \in 0..2
    /\ closer \in [Openings -> {"none", "voice", "socket", "http", "done", "failed", "cancelled", "stuck"}]
    /\ \A w \in Sockets : /\ ws[w].sock \in {"none", "open", "closing", "closed", "dead"}
                          /\ ws[w].thr \in {"none", "wait", "woke", "beat", "close", "dead"}

(* connect() never dies of an AttributeError.                              *)
NoCrash == \A l \in Openings : pc[l] # "crashed"

(* A RESUME always names a session.                                        *)
ResumeHasSession == \A w \in Sockets : (ws[w].sock = "open" /\ ws[w].phase = "resuming") => ws[w].sess

(* A new session starts at the default gateway.                            *)
NewSessionAtDefault == \A w \in Sockets : (ws[w].sock # "none" /\ ~ws[w].resume) => ws[w].at = "D"

(* The client knows the resume URL of its session, wherever it is          *)
(* connected. Only READY names one.                                        *)
ResumeUrlKept == (cws # 0 /\ ws[cws].sess) => ws[cws].gw = "R"

(* Every connection asks for the format that the client decodes.           *)
FormatRequested == \A w \in Sockets : ws[w].sock # "none" => ws[w].fmt = "asked"

(* After an attempt that didn't log in, there is a pause.                  *)
FailuresArePaced == "hot" \notin bad

(* Once close() has returned, no backoff is still running.                 *)
CloseEndsBackoff == \A l \in Openings : closer[l] = "done" => pc[l] # "backoff"

(* Discord receives the close code that was asked for first.               *)
CloseCodeKept == \A w \in Sockets : ws[w].sent # 0 => ws[w].sent = ws[w].want

(* A socket that nobody refers to is closed, and its thread told to stop.  *)
NoOrphans ==
    \A w \in Sockets : (ws[w].sock # "none" /\ ~Referenced(cws, cur, w))
                       => (ws[w].sock # "open" /\ (ws[w].thr \in {"none", "dead"} \/ ws[w].stop))

(* The reader never waits for the user's send limit.                       *)
ReaderNeverLimited == \A l \in Openings : pc[l] # "limiter"

(* After clear(), start() can log in again.                                *)
ReopenLogsIn == \A l \in Openings : pc[l] # "loginFailed"

(* Every heartbeat thread has an event loop to send with.                  *)
HeartbeatHasLoop == \A w \in Sockets : ws[w].thr # "none" => ws[w].lp

(* A client that is logged in has a cache, so on_ready isn't missed.       *)
LoggedInMeansReady ==
    \A l \in Openings : (l = opening /\ pc[l] = "recv" /\ ws[cur[l]].phase = "up" /\ ~closing[l]) => ready

(* A connect() from before clear() opens nothing afterwards.               *)
OldLoopStops == \A w \in Sockets : ws[w].owner # 0 => ws[w].born = ws[w].owner

(* Nor does it dispatch events or call close() there.                      *)
OldLoopIsQuiet == "late" \notin bad

(* A login() from before clear() changes nothing in the reopened client,   *)
(* and doesn't run its setup_hook.                                         *)
OldLoginIsQuiet == "stale" \notin bad

(* A client that is logged in, or logs in, has the token of that login().  *)
TokenKept ==
    ("login" \in Parts /\ pc[opening] \notin {"idle", "done", "crashed", "loginFailed"}) => tok = opening

(* A Bot.close() from before clear() doesn't close the reopened bot.       *)
OldCloseIsQuiet == "closes" \notin bad

(* A client that nobody closed keeps its HTTP session and event loop: the  *)
(* closing of the opening before doesn't reach it.                         *)
OpenClientWorks ==
    (~closing[opening] /\ pc[opening] \notin {"idle", "loginFailed"}) => (http = "open" /\ loopAttr = "ok")

(* With reconnect=False, a lost connection isn't dialled again.            *)
ReconnectFalseHolds == "redial" \notin bad

(* connect() doesn't call close() again on a client that is being closed.  *)
CloseCalledOnce == "twice" \notin bad

(* When connect() returns because the client was closed, closing is over,  *)
(* so that clear() can follow.                                             *)
ReturnMeansClosed == "early" \notin bad

(* A fatal close code ends connect(), whatever happens to the transport.   *)
FatalCodeEndsConnect == "misread" \notin bad

(* When connect() raises for a fatal close code, the client is closed.     *)
FatalClosesClient == "open" \notin bad

(* For Coverage.cfg: `bad` and `failed` only record what happened, and no  *)
(* step depends on them, so states that differ only there count as one.    *)
WithoutRecords == <<ws, cws, pc, cur, par, exc, closing, closer, opening, ready, loopAttr, loopAlive, http, host,
                    badSeq, sessLive, faults, tok, unload>>

(* The client gets logged in, unless it is closed or connect() ends.       *)
Connects ==
    \A l \in Openings : (pc[l] # "idle") ~> (closing[l] \/ Finished(l) \/ (pc[l] = "recv" /\ ws[cur[l]].phase = "up"))

(* close() finishes, connect() returns, and no socket is left open.        *)
CloseCompletes ==
    \A l \in Openings : closing[l] ~> (closer[l] = "done" /\ Finished(l) /\ \A w \in Sockets : ws[w].owner = l => ws[w].sock # "open")

(* The part of CloseCompletes that a user notices. CloseCompletes implies  *)
(* it.                                                                     *)
CloseStopsConnect ==
    \A l \in Openings : closing[l] ~> (Finished(l) /\ \A w \in Sockets : ws[w].owner = l => ws[w].sock # "open")

(* No heartbeat thread is stuck once the event loop is gone.               *)
ThreadsEnd == ~loopAlive ~> (\A w \in Sockets : ws[w].thr \in {"none", "dead"})
=============================================================================
