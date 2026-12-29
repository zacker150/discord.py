------------------------- MODULE InteractionResponse -------------------------
(***************************************************************************)
(* One Discord interaction, answered by discord.py.                         *)
(*                                                                         *)
(* Discord accepts exactly one "initial response", within 3 seconds. After  *)
(* that, more messages ("follow-ups") work for 15 minutes. The library      *)
(* remembers in InteractionResponse._response_type whether the initial      *)
(* response was accepted.                                                   *)
(*                                                                         *)
(* Two asyncio tasks use the same interaction:                              *)
(*   "cmd"  the CommandTree-invoker task: command body, then error handlers *)
(*   "bg"   a helper task the command started, e.g. an automatic defer      *)
(* Asyncio switches tasks only at an await that suspends, so everything     *)
(* between two such awaits is one action here.                              *)
(*                                                                         *)
(* Fixed is the set of bugs treated as fixed. {} is the code as written.    *)
(* Mutations adds deliberate mistakes, to show that properties can fail.    *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS Fixed, Mutations,
          MaxFaults,    \* lost requests, lost replies, errors, timeouts
          MaxTries,     \* attempts per request; 5 in the adapter
          BodyOps,      \* library calls the command body makes at most
          BgOps         \* library calls the helper task makes at most

Bugs == {"InFlight", "SendRoute", "TypingRoute", "LostAck", "RetryReported",
         "HandlerTwice", "OnErrorSkipped", "DeleteNoise"}
ASSUME Fixed \subseteq Bugs
ASSUME Mutations \subseteq {"NaiveClaim", "LeakLock", "TrustEvery40060", "WrongType"}

Tasks == {"cmd", "bg"}
No == "none"

VARIABLES
  \* ---- Discord ----
  acc,      \* type of the accepted initial response: none, defer, msg
  shown,    \* the user can see a message
  ghosts,   \* initial responses whose caller was cancelled, still on the wire
  age,      \* 0: under 3 s, 1: over 3 s, 2: over 15 minutes
  \* ---- InteractionResponse ----
  rtype,    \* _response_type; is_done() is rtype # none
  unconf,   \* proposed: type of the first call that raised without a known outcome
  lock,     \* proposed: asyncio.Lock around check + request (InFlight)
  http,     \* holder of the webhook adapter's lock for the callback route
  \* ---- one library call per task ----
  pc, op, kind, tries, ans, out, left,
  \* ---- CommandTree / Command.dispatch_error ----
  cmdKind,  \* app: tree.command, hybrid: hybrid_command
  stage, err, handled, failed,
  del,      \* the delete_after task
  \* ---- history, read by properties only ----
  faults, told, mine, murky, misreported, dup, hollow, hRuns, eRuns, excuse

discord == <<acc, shown, ghosts, age>>
resp    == <<rtype, unconf, lock, http>>
call    == <<pc, op, kind, tries, ans, out, left>>
tree    == <<cmdKind, stage, err, handled, failed>>
runs    == <<hRuns, eRuns>>
hist    == <<told, mine, murky, misreported, dup, hollow>>
vars    == <<discord, resp, call, tree, del, faults, hist, runs, excuse>>

Init ==
  /\ acc = No /\ shown = FALSE /\ ghosts = {} /\ age = 0
  /\ rtype = No /\ unconf = No /\ lock = No /\ http = No
  /\ pc = [t \in Tasks |-> "idle"] /\ op = [t \in Tasks |-> No]
  /\ kind = [t \in Tasks |-> No]   /\ tries = [t \in Tasks |-> 0]
  /\ ans = [t \in Tasks |-> No]    /\ out = [t \in Tasks |-> No]
  /\ left = [t \in Tasks |-> IF t = "cmd" THEN BodyOps ELSE BgOps]
  /\ cmdKind \in {"app", "hybrid"}
  /\ stage = "body" /\ err = No /\ handled = FALSE /\ failed = FALSE
  /\ del = No /\ faults = 0
  /\ told = FALSE /\ mine = [t \in Tasks |-> FALSE] /\ murky = FALSE
  /\ misreported = FALSE /\ dup = FALSE /\ hollow = FALSE
  /\ hRuns = 0 /\ eRuns = 0 /\ excuse = FALSE

InHandler == stage \in {"h1run", "h2run"}
\* The handler's own answer was hit by a fault, so the user may see nothing.
Excuse(t) == excuse' = (excuse \/ (t = "cmd" /\ InHandler))

End(t, result) == pc' = [pc EXCEPT ![t] = "idle"] /\ out' = [out EXCEPT ![t] = result]
Goto(t, where) == pc' = [pc EXCEPT ![t] = where] /\ UNCHANGED out
Free(l, t) == IF l = t THEN No ELSE l

\* InteractionResponded was raised; Context.send, DeferTyping or the user's
\* handler may catch it.
Refused(t) ==
  CASE op[t] = "careful" \/ (op[t] = "send" /\ "SendRoute" \in Fixed) -> Goto(t, "follow")
    [] op[t] = "typing" /\ "TypingRoute" \in Fixed -> End(t, "ok")
    [] OTHER -> End(t, "responded")

------------------------------------------------------------------------------
(* Library calls. op is one of:                                             *)
(*   send     Context.send                                                  *)
(*   typing   DeferTyping.do_defer (async with ctx.typing())                *)
(*   defer    Context.defer / InteractionResponse.defer                     *)
(*   raw      InteractionResponse.send_message and its siblings             *)
(*   careful  user code: follow up if is_done(), else response.send_message,*)
(*            and follow up on InteractionResponded                         *)

Kind(o) == IF o \in {"typing", "defer"} THEN "defer" ELSE "msg"

\* The request itself: AsyncWebhookAdapter.request, `async with
\* AsyncDeferredLock(lock)`. Taking a free asyncio.Lock does not suspend.
Request(t) ==
  /\ out' = [out EXCEPT ![t] = No]
  /\ IF http = No THEN http' = t /\ pc' = [pc EXCEPT ![t] = "post"]
                  ELSE UNCHANGED http /\ pc' = [pc EXCEPT ![t] = "queue"]

\* The part of a call before its first suspending await.
StartCall(t, o) ==
  /\ pc[t] = "idle"
  /\ op' = [op EXCEPT ![t] = o] /\ kind' = [kind EXCEPT ![t] = Kind(o)]
  /\ mine' = [mine EXCEPT ![t] = FALSE]
  /\ left' = [left EXCEPT ![t] = IF @ > 0 THEN @ - 1 ELSE 0]
  /\ rtype' = IF "NaiveClaim" \in Mutations /\ rtype = No THEN Kind(o) ELSE rtype
  /\ LET go(where) == /\ pc' = [pc EXCEPT ![t] = where] /\ out' = [out EXCEPT ![t] = No]
                      /\ UNCHANGED <<lock, http>>
         stop(result) == End(t, result) /\ UNCHANGED <<lock, http>>
     IN CASE o = "send" /\ age = 2                 -> go("channel")  \* is_expired()
          [] o = "send" /\ age < 2 /\ rtype # No   -> go("follow")   \* is_done()
          [] o = "careful" /\ rtype # No           -> go("follow")
          [] o = "typing" /\ rtype # No            -> stop("ok")
          [] OTHER -> IF "InFlight" \in Fixed /\ lock # No THEN go("lockwait")
                      ELSE IF rtype # No THEN stop("responded")
                      ELSE /\ Request(t)
                           /\ lock' = IF "InFlight" \in Fixed THEN t ELSE lock
  /\ UNCHANGED <<discord, unconf, tries, ans, del, faults, told, murky,
                 misreported, dup, hollow, eRuns, excuse>>

\* Proposed: `async with self._lock:` then the `if self._response_type` check.
\* Only a call that had to wait gets here.
GetLock(t) ==
  /\ pc[t] = "lockwait" /\ lock = No
  /\ IF rtype # No
     THEN Refused(t) /\ UNCHANGED <<lock, http>>
     ELSE Request(t) /\ lock' = t
  /\ UNCHANGED <<discord, rtype, unconf, op, kind, tries, ans, left, tree,
                 del, faults, hist, runs, excuse>>

\* A call that had to wait gets the adapter's lock.
AdapterLock(t) ==
  /\ pc[t] = "queue" /\ http = No
  /\ http' = t /\ Goto(t, "post")
  /\ UNCHANGED <<discord, rtype, unconf, lock, op, kind, tries, ans, left, tree,
                 del, faults, hist, runs, excuse>>

\* POST /interactions/{id}/{token}/callback reaches Discord.
Reach(t) ==
  /\ pc[t] = "post" /\ Goto(t, "reply")
  /\ IF acc # No THEN ans' = [ans EXCEPT ![t] = "acked"] /\ UNCHANGED <<acc, shown, mine>>
     ELSE IF age > 0 THEN ans' = [ans EXCEPT ![t] = "late"] /\ UNCHANGED <<acc, shown, mine>>
     ELSE /\ ans' = [ans EXCEPT ![t] = "ok"] /\ acc' = kind[t]
          /\ shown' = (shown \/ kind[t] = "msg")
          /\ mine' = [mine EXCEPT ![t] = TRUE]
  /\ UNCHANGED <<ghosts, age, resp, op, kind, tries, left, tree, del, faults,
                 told, murky, misreported, dup, hollow, runs, excuse>>

\* A fault on the way. 5xx is retried by the adapter, conn is raised at once,
\* bad is a 4xx that says Discord refused this body (not accepted).
Fault(t) ==
  /\ faults < MaxFaults /\ pc[t] \in {"post", "reply"}
  /\ \E a \in (IF pc[t] = "post" THEN {"5xx", "conn", "bad"} ELSE {"5xx", "conn"}) :
        ans' = [ans EXCEPT ![t] = a]
  /\ ans[t] \notin {"5xx", "conn", "bad"} \/ pc[t] = "post"
  /\ Goto(t, "reply") /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, op, kind, tries, left, tree, del, hist, runs>>

\* The call ended without a known outcome. Even a plain refusal is no proof that
\* nothing was accepted: it may answer a retry of a request that was.
Unanswered(t) ==
  /\ murky' = (murky \/ unconf \notin {No, kind[t]})
  /\ unconf' = IF unconf = No THEN kind[t] ELSE unconf
NoTries(t) == tries' = [tries EXCEPT ![t] = 0]
Release(t) == http' = Free(http, t) /\ lock' = Free(lock, t)

\* The reply arrives and the call runs on to its end or next suspension.
Reply(t) ==
  /\ pc[t] = "reply"
  /\ \/ /\ ans[t] = "ok"
        /\ rtype' = kind[t] /\ told' = TRUE
        /\ End(t, "ok") /\ Release(t) /\ NoTries(t)
        /\ UNCHANGED <<unconf, murky, misreported, hollow, dup>>
     \/ /\ ans[t] = "acked" /\ told' = TRUE /\ Release(t) /\ NoTries(t) \* 400, code 40060
        /\ LET ours == "RetryReported" \in Fixed
                       /\ (unconf = No \/ "TrustEvery40060" \in Mutations)
           IN /\ rtype' = IF "LostAck" \in Fixed \/ ours
                          THEN IF unconf = No \/ "WrongType" \in Mutations
                               THEN kind[t] ELSE unconf
                          ELSE rtype
              /\ murky' = (murky \/ (mine[t] /\ unconf # No))
              /\ misreported' = (misreported \/ (mine[t] /\ ~ours /\ unconf = No))
              /\ hollow' = (hollow \/ (ours /\ ~mine[t]))
              /\ IF ours
                 THEN IF op[t] = "send" THEN Goto(t, "fetch") ELSE End(t, "ok")
                 ELSE IF "LostAck" \in Fixed THEN Refused(t) ELSE End(t, "http40060")
        /\ UNCHANGED <<unconf, dup>>
     \/ /\ ans[t] \in {"late", "bad"}
        /\ End(t, ans[t]) /\ Release(t) /\ Unanswered(t) /\ NoTries(t)
        /\ UNCHANGED <<rtype, told, misreported, hollow, dup>>
     \/ /\ ans[t] = "5xx" /\ tries[t] + 1 < MaxTries \* the adapter keeps its lock
        \* and sleeps first; a timeout then is a Cancel in "post" whose ghost is lost
        /\ tries' = [tries EXCEPT ![t] = @ + 1] /\ Goto(t, "post")
        /\ UNCHANGED <<rtype, unconf, lock, http, told, murky, misreported, hollow, dup>>
     \/ /\ ans[t] = "conn" \/ (ans[t] = "5xx" /\ tries[t] + 1 >= MaxTries)
        /\ End(t, "net") /\ Release(t) /\ Unanswered(t) /\ NoTries(t)
        /\ UNCHANGED <<rtype, told, misreported, hollow, dup>>
  /\ ans' = [ans EXCEPT ![t] = No]
  /\ UNCHANGED <<discord, op, kind, left, tree, del, faults, mine, runs, excuse>>

\* Interaction.original_response: Context.send reads its own message back when
\* the reply did not contain it.
Fetch(t) ==
  /\ pc[t] = "fetch"
  /\ End(t, IF age = 2 THEN "late" ELSE "ok")
  /\ UNCHANGED <<discord, resp, op, kind, tries, ans, left, tree, del, faults,
                 hist, runs, excuse>>

\* Interaction.followup.send: POST /webhooks/{app}/{token}.
Follow(t) ==
  /\ pc[t] = "follow"
  /\ IF acc = No THEN End(t, "unknownhook") /\ UNCHANGED <<shown, dup>>
     ELSE IF age = 2 THEN End(t, "late") /\ UNCHANGED <<shown, dup>>
     ELSE /\ End(t, "ok") /\ shown' = TRUE
          /\ dup' = (dup \/ (mine[t] /\ kind[t] = "msg" /\ ~murky))
  /\ UNCHANGED <<acc, ghosts, age, resp, op, kind, tries, ans, left, tree, del,
                 faults, told, mine, murky, misreported, hollow, runs, excuse>>

\* Context.send after 15 minutes: an ordinary channel message.
Channel(t) ==
  /\ pc[t] = "channel" /\ End(t, "ok") /\ shown' = TRUE
  /\ UNCHANGED <<acc, ghosts, age, resp, op, kind, tries, ans, left, tree, del,
                 faults, hist, runs, excuse>>

\* A follow-up, fetch or channel request fails.
OtherFault(t) ==
  /\ faults < MaxFaults /\ pc[t] \in {"fetch", "follow", "channel"}
  /\ End(t, "net") /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, op, kind, tries, ans, left, tree, del, hist, runs>>

\* asyncio.timeout / wait_for around the call cancels it at any suspension.
\* A request that was being sent may still reach Discord.
Cancel(t) ==
  /\ faults < MaxFaults /\ pc[t] # "idle"
  /\ End(t, "timeout") /\ faults' = faults + 1 /\ Excuse(t)
  /\ ghosts' = IF pc[t] = "post" THEN ghosts \cup {kind[t]} ELSE ghosts
  /\ IF pc[t] \in {"queue", "post", "reply"}
     THEN Unanswered(t) ELSE UNCHANGED <<unconf, murky>>
  /\ http' = Free(http, t)
  /\ lock' = IF "LeakLock" \in Mutations THEN lock ELSE Free(lock, t)
  /\ NoTries(t) /\ ans' = [ans EXCEPT ![t] = No]
  /\ UNCHANGED <<acc, shown, age, rtype, op, kind, left, tree, del, told, mine,
                 misreported, dup, hollow, runs>>

\* The abandoned request arrives, or is lost.
Ghost(g) ==
  /\ g \in ghosts /\ ghosts' = ghosts \ {g}
  /\ \/ /\ acc = No /\ age = 0 /\ acc' = g /\ shown' = (shown \/ g = "msg")
     \/ UNCHANGED <<acc, shown>>
  /\ UNCHANGED <<age, resp, call, tree, del, faults, hist, runs, excuse>>

Time ==
  /\ age < 2 /\ age' = age + 1
  /\ excuse' = (excuse \/ age = 1 \/ acc = No)
  /\ UNCHANGED <<acc, shown, ghosts, resp, call, tree, del, faults, hist, runs>>

CallStep(t) == GetLock(t) \/ AdapterLock(t) \/ Reach(t) \/ Reply(t)
               \/ Fetch(t) \/ Follow(t) \/ Channel(t)

------------------------------------------------------------------------------
(* The helper task.                                                         *)
BgCall ==
  /\ left["bg"] > 0
  /\ \E o \in {"send", "typing", "defer", "raw"} : StartCall("bg", o)
  /\ UNCHANGED <<tree, hRuns>>

------------------------------------------------------------------------------
(* The command task: wrapper() in CommandTree._from_interaction, _call,     *)
(* HybridAppCommand._invoke_with_namespace, Command.dispatch_error.         *)
(* stage: body, h1/h1run (error handler), e1 (tree.on_error, or the         *)
(* command_error event for hybrids), h2/h2run/e2 (the same, started by      *)
(* wrapper() through _dispatch_error), end.                                 *)

BodyIdle == stage = "body" /\ pc["cmd"] = "idle"
BodyBad  == out["cmd"] \notin {No, "ok"}

BodyOver == left' = [left EXCEPT !["cmd"] = 0]

\* The last call the body may make is a Context.send, so a body that ends well
\* has answered.
BodyCall ==
  /\ BodyIdle /\ left["cmd"] > 0 /\ ~BodyBad
  /\ \E o \in (IF left["cmd"] = 1 THEN {"send"} ELSE {"send", "typing", "defer", "raw"}) :
        StartCall("cmd", o)
  /\ UNCHANGED <<tree, hRuns>>

BodyReturn ==
  /\ BodyIdle /\ op["cmd"] = "send" /\ out["cmd"] = "ok" /\ stage' = "end"
  /\ BodyOver
  /\ UNCHANGED <<discord, resp, pc, op, kind, tries, ans, out, cmdKind, err,
                 handled, failed, del, faults, hist, runs, excuse>>

\* A library call raised, or the body raises by itself. _call (app) or
\* _invoke_with_namespace (hybrid) catches it.
BodyRaise ==
  /\ BodyIdle /\ failed' = TRUE /\ handled' = TRUE /\ stage' = "h1" /\ BodyOver
  /\ UNCHANGED <<discord, resp, pc, op, kind, tries, ans, out, cmdKind, err, del, faults, hist, runs, excuse>>

\* CommandTree.interaction_check raises before the command runs. Only wrapper()
\* catches that, and it calls _dispatch_error.
CheckRaise ==
  /\ BodyIdle /\ op["cmd"] = No /\ cmdKind = "app"
  /\ failed' = TRUE /\ stage' = "h2" /\ BodyOver
  /\ UNCHANGED <<discord, resp, pc, op, kind, tries, ans, out, cmdKind, err, handled, del, faults, hist,
                 runs, excuse>>

\* Command._invoke_error_handlers / Command.dispatch_error: the command's own
\* error handler starts and answers the user.
HandlerCall ==
  /\ stage \in {"h1", "h2"} /\ stage' = IF stage = "h1" THEN "h1run" ELSE "h2run"
  /\ hRuns' = hRuns + 1
  /\ StartCall("cmd", IF cmdKind = "app" THEN "careful" ELSE "send")
  /\ UNCHANGED <<cmdKind, err, handled, failed>>

\* Where an AppCommandError goes that leaves _call: wrapper() dispatches it, even
\* if the handlers already ran.
ToWrapper == IF "HandlerTwice" \in Fixed /\ handled THEN "end" ELSE "h2"

\* The handler ends: it returns, re-raises the AppCommandError ("app"), or fails
\* because its own answer failed ("other"; wrap_callback makes every exception
\* of a hybrid's handler an "other").
HandlerEnds ==
  /\ InHandler /\ pc["cmd"] = "idle"
  /\ err' \in (IF out["cmd"] # "ok" THEN {"other"}
               ELSE IF cmdKind = "app" THEN {No, "app"} ELSE {No, "other"})
  /\ stage' = IF stage = "h2run" THEN "e2"      \* `finally: await self.on_error`
              ELSE IF err' = No \/ "OnErrorSkipped" \in Fixed THEN "e1"
              ELSE IF err' = "app" THEN ToWrapper ELSE "end"
  /\ UNCHANGED <<discord, resp, call, cmdKind, handled, failed, del, faults, hist,
                 runs, excuse>>

\* CommandTree.on_error, which may re-raise; Bot.on_command_error runs in a task
\* of its own.
GlobalHandler ==
  /\ stage \in {"e1", "e2"} /\ eRuns' = eRuns + 1
  /\ \E again \in (IF cmdKind = "app" THEN BOOLEAN ELSE {FALSE}) :
        stage' = IF stage = "e1" /\ (again \/ err = "app") THEN ToWrapper ELSE "end"
  /\ err' = No
  /\ UNCHANGED <<discord, resp, call, cmdKind, handled, failed, del, faults, hist,
                 hRuns, excuse>>

------------------------------------------------------------------------------
(* The delete_after task: inner_call() in send_message / edit_message and   *)
(* InteractionMessage.delete.                                               *)
\* It shares nothing with the other tasks, so letting it wait for the end of the
\* command loses no behavior.
DelStart ==
  /\ del = No /\ shown /\ stage = "end" /\ del' = "sleep"
  /\ UNCHANGED <<discord, resp, call, tree, faults, hist, runs, excuse>>
\* DELETE works, or Discord answers with an error, which is an HTTPException.
DelDone ==
  /\ del = "sleep" /\ del' = "done"
  /\ UNCHANGED <<discord, resp, call, tree, faults, hist, runs, excuse>>
\* The connection drops: not an HTTPException.
DelFault ==
  /\ del = "sleep" /\ faults < MaxFaults /\ faults' = faults + 1
  /\ del' = IF "DeleteNoise" \in Fixed THEN "done" ELSE "crashed"
  /\ UNCHANGED <<discord, resp, call, tree, hist, runs, excuse>>

Body == BodyCall \/ BodyReturn \/ BodyRaise \/ CheckRaise
CmdStep == CallStep("cmd") \/ Body \/ HandlerCall \/ HandlerEnds \/ GlobalHandler

Next ==
  \/ \E t \in Tasks : CallStep(t) \/ Fault(t) \/ OtherFault(t) \/ Cancel(t)
  \/ BgCall
  \/ BodyCall \/ BodyReturn \/ BodyRaise \/ CheckRaise
  \/ HandlerCall \/ HandlerEnds \/ GlobalHandler
  \/ DelStart \/ DelDone \/ DelFault
  \/ \E g \in {"defer", "msg"} : Ghost(g)
  \/ Time

\* A task that can run does run, and a request is eventually answered or fails.
\* Faults, timeouts, passing time and the helper's calls are never forced.
Fairness == /\ WF_vars(CmdStep) /\ WF_vars(CallStep("bg"))
            /\ WF_vars(DelDone \/ DelFault)

Spec == Init /\ [][Next]_vars /\ Fairness

------------------------------------------------------------------------------
(* Safety *)
TypeOK ==
  /\ acc \in {No, "defer", "msg"} /\ rtype \in {No, "defer", "msg"}
  /\ pc \in [Tasks -> {"idle", "lockwait", "queue", "post", "reply", "fetch",
                       "follow", "channel"}]
  /\ out \in [Tasks -> {No, "ok", "responded", "http40060", "late", "bad", "net",
                        "timeout", "unknownhook"}]

DoneMeansAccepted == rtype # No => acc # No
KnownIsRecorded   == told => rtype # No
RecordedTypeIsRight == rtype # No => (rtype = acc \/ murky)
NoNeedlessRequest == \A t \in Tasks : pc[t] = "post" => rtype = No
RightException    == \A t \in Tasks : out[t] # "http40060"
SendNotLost       == \A t \in Tasks : op[t] = "send" => out[t] \notin {"http40060", "responded"}
TypingNotRefused  == \A t \in Tasks : op[t] = "typing" => out[t] \notin {"http40060", "responded"}
SuccessNotDenied  == ~misreported /\ ~dup
SuccessIsReal     == ~hollow
FollowUpAfterAccept == \A t \in Tasks : out[t] # "unknownhook"
HandlersRunOnce   == hRuns <= 1 /\ eRuns <= 1
GlobalHandlerHears == stage = "end" /\ failed => eRuns >= 1
DeleteIsQuiet     == del # "crashed"

(* Liveness *)
EveryCallReturns == \A t \in Tasks : pc[t] # "idle" ~> pc[t] = "idle"
CommandEnds      == <>(stage = "end")
DeleteEnds       == del = "sleep" ~> del \in {"done", "crashed"}
UserGetsAnswer   == acc = "defer" ~> (shown \/ excuse)
=============================================================================
