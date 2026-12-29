------------------------- MODULE InteractionResponse -------------------------
(***************************************************************************)
(* One Discord interaction, answered by discord.py.                         *)
(*                                                                         *)
(* Discord accepts exactly one "initial response", within 3 seconds. After  *)
(* that, more messages ("follow-ups") work for 15 minutes. The library      *)
(* remembers in InteractionResponse whether the initial response is done.   *)
(*                                                                         *)
(* Two asyncio tasks answer the same interaction:                           *)
(*   "cmd"  the CommandTree-invoker task: command body, then error handlers *)
(*   "bg"   a helper task the command started, e.g. an automatic defer; or, *)
(*          if twin, the command run by a second delivery of the same event,*)
(*          which has an InteractionResponse object of its own              *)
(* Asyncio switches tasks only at an await that suspends, so everything     *)
(* between two such awaits is one action here.                              *)
(*                                                                         *)
(* Fixed is the set of bugs treated as fixed. {} is the code as written.    *)
(* Mutations adds deliberate mistakes, to show that properties can fail.    *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS Fixed, Mutations,
          MaxFaults,    \* lost requests, lost replies, errors, timeouts
          MaxTries,     \* attempts per request; 5 in the adapter
          BodyOps,      \* library calls the command body makes at most
          BgOps,        \* library calls the other task makes at most
          Twins,        \* {FALSE}, or {TRUE}: Discord delivers the event twice
          CmdKinds,     \* subset of {"app", "menu", "hybrid"}
          LateAnswer,   \* Discord's answer to a second response after 3 s
          LimiterLeaks  \* TRUE: the webhook limiter's bug LeakedLock exists

Bugs == {"InFlight", "SendRoute", "TypingRoute", "LostAck", "RetryReported",
         "HandlerTwice", "OnErrorSkipped", "DeleteNoise", "FailedFlag"}
ASSUME Fixed \subseteq Bugs
ASSUME Mutations \subseteq {"NaiveClaim", "Trust40060", "GuessType", "DeferAlwaysOk"}
ASSUME LateAnswer \in {"40060", "10062"}

Tasks == {"cmd", "bg"}
Objects == {1, 2}
No == "none"

VARIABLES
  \* ---- Discord ----
  acc,      \* accepted initial response: none, defer, pdefer (private), msg
  shown,    \* the user can see a message
  ghosts,   \* initial responses whose caller was cancelled, still on the wire
  age,      \* 0: under 3 s, 1: over 3 s, 2: over 15 minutes
  \* ---- InteractionResponse, one per object ----
  rtype,    \* _response_type
  ack,      \* proposed: Discord said 40060; answered, type unknown
  \* ---- the webhook adapter's locks ----
  http,     \* holder for the callback route
  hook,     \* holder for the follow-up route, also used by deletions
  \* ---- one library call per task ----
  pc, op, tries, ans, out, left, twin,
  \* ---- CommandTree / Command.dispatch_error ----
  cmdKind,  \* app: tree.command, menu: context menu, hybrid: hybrid_command
  stage, err, handled, failed,
  flag,     \* Interaction.command_failed
  del,      \* a delete_after task
  \* ---- history, read by properties only ----
  faults, told, mine, lost, dup, dupBad, hollow, wrongEx, denied, lateLost,
  hRuns, eRuns, excuse

discord == <<acc, shown, ghosts, age>>
resp    == <<rtype, ack>>
call    == <<pc, op, tries, ans, out, left>>
tree    == <<cmdKind, stage, err, handled, failed, flag>>
runs    == <<hRuns, eRuns>>
marks   == <<told, dup, dupBad, hollow, wrongEx, denied, lateLost>>
own     == <<mine, lost>>
vars    == <<discord, resp, http, hook, call, twin, tree, del, faults, marks, own,
             runs, excuse>>

Obj(t) == IF twin /\ t = "bg" THEN 2 ELSE 1
Done(o) == rtype[o] # No \/ ack[o]      \* is_done()

Kind(o) == CASE o \in {"typing", "defer"} -> "defer"
             [] o = "pdefer" -> "pdefer"
             [] OTHER -> "msg"

Init ==
  /\ acc = No /\ shown = FALSE /\ ghosts = {} /\ age = 0
  /\ rtype = [o \in Objects |-> No] /\ ack = [o \in Objects |-> FALSE]
  /\ http = No /\ hook = No
  /\ pc = [t \in Tasks |-> "idle"] /\ op = [t \in Tasks |-> No]
  /\ tries = [t \in Tasks |-> 0]   /\ ans = [t \in Tasks |-> No]
  /\ out = [t \in Tasks |-> No]
  /\ left = [t \in Tasks |-> IF t = "cmd" THEN BodyOps ELSE BgOps]
  /\ twin \in Twins /\ cmdKind \in CmdKinds
  /\ stage = "body" /\ err = No /\ handled = FALSE /\ failed = FALSE
  /\ flag = FALSE /\ del = No /\ faults = 0
  /\ told = [o \in Objects |-> FALSE]
  /\ mine = [t \in Tasks |-> FALSE] /\ lost = [t \in Tasks |-> FALSE]
  /\ dup = FALSE /\ dupBad = FALSE /\ hollow = FALSE /\ wrongEx = FALSE
  /\ denied = FALSE /\ lateLost = FALSE
  /\ hRuns = 0 /\ eRuns = 0 /\ excuse = FALSE

InHandler == stage \in {"h1run", "h2run"}
\* The handler's own answer was hit by a fault, so the user may see nothing.
Excuse(t) == excuse' = (excuse \/ (t = "cmd" /\ InHandler))

End(t, result) == /\ pc' = [pc EXCEPT ![t] = "idle"] /\ out' = [out EXCEPT ![t] = result]
                  /\ tries' = [tries EXCEPT ![t] = 0]
Goto(t, where) == /\ pc' = [pc EXCEPT ![t] = where] /\ out' = [out EXCEPT ![t] = No]
                  /\ UNCHANGED tries
Free(l, t) == IF l = t THEN No ELSE l
Forget(t) == mine' = [mine EXCEPT ![t] = FALSE] /\ lost' = [lost EXCEPT ![t] = FALSE]

------------------------------------------------------------------------------
(* Library calls. op is one of:                                             *)
(*   send     Context.send                                                  *)
(*   typing   DeferTyping.do_defer (async with ctx.typing())                *)
(*   defer    Context.defer                                                 *)
(*   pdefer   Context.defer(ephemeral=True): the answer must stay private   *)
(*   raw      InteractionResponse.send_message; defer, edit_message,        *)
(*            send_modal, autocomplete and launch_activity have its shape   *)
(*   careful  user code: follow up if is_done(), else response.send_message,*)
(*            and follow up on InteractionResponded                         *)
AllOps == {"send", "typing", "defer", "pdefer", "raw"}

\* AsyncWebhookAdapter.request, `async with AsyncDeferredLock(lock)`. Taking a
\* free asyncio.Lock does not suspend.
Request(t) == IF http = No THEN http' = t /\ Goto(t, "post")
                           ELSE UNCHANGED http /\ Goto(t, "queue")

\* The part of a call before its first suspending await.
StartCall(t, o) ==
  /\ pc[t] = "idle"
  /\ op' = [op EXCEPT ![t] = o]
  /\ left' = [left EXCEPT ![t] = IF @ > 0 THEN @ - 1 ELSE 0]
  /\ rtype' = IF "NaiveClaim" \in Mutations /\ ~Done(Obj(t))
              THEN [rtype EXCEPT ![Obj(t)] = Kind(o)] ELSE rtype
  /\ LET done == Done(Obj(t))
     IN CASE o = "send" /\ age = 2            -> Goto(t, "channel") /\ UNCHANGED http \* is_expired()
          [] o = "send" /\ age < 2 /\ done    -> Goto(t, "follow") /\ UNCHANGED http
          [] o = "careful" /\ done            -> Goto(t, "follow") /\ UNCHANGED http
          [] o = "typing" /\ done             -> End(t, "ok") /\ UNCHANGED http
          [] o \in {"defer", "pdefer", "raw"} /\ done
                                              -> End(t, "responded") /\ UNCHANGED http
          [] OTHER                            -> Request(t)
  /\ UNCHANGED <<discord, ack, hook, ans, twin, del, faults, marks, own, eRuns, excuse>>

\* A call that had to wait gets the adapter's lock.
AdapterLock(t) ==
  /\ pc[t] = "queue" /\ http = No /\ http' = t /\ Goto(t, "post")
  /\ UNCHANGED <<discord, resp, hook, op, ans, left, twin, tree, del, faults,
                 marks, own, runs, excuse>>

\* POST /interactions/{id}/{token}/callback reaches Discord.
Reach(t) ==
  /\ pc[t] = "post" /\ Goto(t, "reply")
  /\ IF acc # No
     THEN /\ ans' = [ans EXCEPT ![t] = IF age = 0 THEN "40060" ELSE LateAnswer]
          /\ UNCHANGED <<acc, shown, mine>>
     ELSE IF age > 0
     THEN ans' = [ans EXCEPT ![t] = "10062"] /\ UNCHANGED <<acc, shown, mine>>
     ELSE /\ ans' = [ans EXCEPT ![t] = "ok"] /\ acc' = Kind(op[t])
          /\ shown' = (shown \/ Kind(op[t]) = "msg")
          /\ mine' = [mine EXCEPT ![t] = TRUE]
  /\ UNCHANGED <<ghosts, age, resp, http, hook, op, left, twin, tree, del, faults,
                 marks, lost, runs, excuse>>

\* A fault on the way. 5xx is retried by the adapter, conn is raised at once,
\* bad is a refusal of this request, such as 50035 (invalid body).
Broken == {"5xx", "conn", "bad"}
Fault(t) ==
  /\ faults < MaxFaults
  /\ \/ pc[t] = "post" /\ ans' \in {[ans EXCEPT ![t] = a] : a \in Broken}
     \/ /\ pc[t] = "reply" /\ ans[t] \notin Broken
        /\ ans' \in {[ans EXCEPT ![t] = a] : a \in Broken \ {"bad"}}
  /\ lost' = [lost EXCEPT ![t] = @ \/ ans[t] = "ok"]
  /\ Goto(t, "reply") /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, http, hook, op, left, twin, tree, del, marks,
                 mine, runs>>

\* InteractionResponded was raised by the request; Context.send, Context.defer,
\* DeferTyping or the user's handler may catch it.
CarriesOn(t) ==
  \/ op[t] = "typing" /\ "TypingRoute" \in Fixed
  \/ op[t] = "defer" /\ "RetryReported" \in Fixed
  \/ op[t] = "pdefer" /\ "DeferAlwaysOk" \in Mutations
FollowsUp(t) == op[t] = "careful" \/ (op[t] = "send" /\ "SendRoute" \in Fixed)

Keep == UNCHANGED <<dup, dupBad>>

\* The reply arrives and the call runs on to its end or next suspension.
Reply(t) ==
  LET o == Obj(t)
      retry   == ans[t] = "5xx" /\ tries[t] + 1 < MaxTries
      \* the adapter raises an HTTPException, or a connection error
      refused == ans[t] \in {"40060", "10062", "bad", "5xx"} /\ ~retry
      learns  == ans[t] = "40060" /\ "LostAck" \in Fixed
      done    == Done(o) \/ learns
      trusts  == ans[t] = "40060" /\ "Trust40060" \in Mutations
  IN
  /\ pc[t] = "reply" /\ ans' = [ans EXCEPT ![t] = No]
  /\ told' = [told EXCEPT ![o] = @ \/ ans[t] \in {"ok", "40060"}]
  /\ \/ /\ ans[t] = "ok"
        /\ rtype' = [rtype EXCEPT ![o] = Kind(op[t])]
        /\ End(t, "ok") /\ http' = No /\ Forget(t)
        /\ UNCHANGED <<ack, hollow, wrongEx, denied, lateLost>>
     \/ /\ refused /\ http' = No
        /\ ack' = [ack EXCEPT ![o] = @ \/ learns]
        /\ rtype' = IF learns /\ rtype[o] = No /\ "GuessType" \in Mutations
                    THEN [rtype EXCEPT ![o] = Kind(op[t])] ELSE rtype
        /\ hollow' = (hollow \/ (trusts /\ ~mine[t]))
        /\ CASE trusts -> End(t, "ok") /\ Forget(t) /\ UNCHANGED <<wrongEx, denied, lateLost>>
             [] ~trusts /\ done /\ "InFlight" \in Fixed
                -> /\ UNCHANGED <<wrongEx, lateLost>>
                   /\ IF FollowsUp(t) THEN Goto(t, "follow") /\ UNCHANGED <<own, denied>>
                      ELSE /\ End(t, IF CarriesOn(t) THEN "ok" ELSE "responded") /\ Forget(t)
                           /\ denied' = (denied \/ (op[t] = "defer" /\ ~CarriesOn(t)))
             [] OTHER
                -> /\ End(t, IF ans[t] = "5xx" THEN "net" ELSE ans[t]) /\ Forget(t)
                   /\ wrongEx' = (wrongEx \/ done \/ ans[t] = "40060")
                   /\ denied' = (denied \/ (op[t] = "defer" /\ ans[t] = "40060"))
                   /\ lateLost' = (lateLost \/ (ans[t] = "10062" /\ acc # No))
     \/ /\ retry
        \* The adapter keeps its lock and sleeps before the next attempt. A
        \* timeout in that sleep is a Cancel in "post" whose ghost is lost.
        /\ pc' = [pc EXCEPT ![t] = "post"] /\ tries' = [tries EXCEPT ![t] = @ + 1]
        /\ UNCHANGED <<out, resp, http, own, hollow, wrongEx, denied, lateLost>>
     \/ /\ ans[t] = "conn"
        /\ End(t, "net") /\ http' = No /\ Forget(t)
        /\ UNCHANGED <<resp, hollow, wrongEx, denied, lateLost>>
  /\ Keep
  /\ UNCHANGED <<discord, hook, op, left, twin, tree, del, faults, runs, excuse>>

\* Interaction.followup.send: POST /webhooks/{app}/{token}. If the reply says
\* that the limit is used up, the adapter sleeps with its lock held.
Follow(t) ==
  /\ pc[t] = "follow" /\ hook = No
  /\ IF acc = No \/ age = 2
     THEN /\ End(t, IF acc = No THEN "unknownhook" ELSE "late") /\ Forget(t)
          /\ UNCHANGED <<shown, dup, dupBad, hook>>
     ELSE /\ shown' = TRUE /\ Forget(t)
          /\ dup' = (dup \/ (mine[t] /\ Kind(op[t]) = "msg"))
          /\ dupBad' = (dupBad \/ (mine[t] /\ Kind(op[t]) = "msg" /\ ~lost[t]))
          /\ \/ End(t, "ok") /\ UNCHANGED hook
             \/ Goto(t, "limited") /\ hook' = t
  /\ UNCHANGED <<acc, ghosts, age, resp, http, op, ans, left, twin, tree, del,
                 faults, told, hollow, wrongEx, denied, lateLost, runs, excuse>>

\* AsyncDeferredLock.__aexit__: the sleep is over.
LimitOver(t) ==
  /\ pc[t] = "limited" /\ End(t, "ok") /\ hook' = No
  /\ UNCHANGED <<discord, resp, http, op, ans, left, twin, tree, del, faults,
                 marks, own, runs, excuse>>

\* Context.send after 15 minutes: an ordinary channel message.
Channel(t) ==
  /\ pc[t] = "channel" /\ End(t, "ok") /\ shown' = TRUE
  /\ UNCHANGED <<acc, ghosts, age, resp, http, hook, op, ans, left, twin, tree,
                 del, faults, marks, own, runs, excuse>>

\* A follow-up or channel request fails.
OtherFault(t) ==
  /\ faults < MaxFaults
  /\ pc[t] = "channel" \/ (pc[t] = "follow" /\ hook = No)
  /\ End(t, "net") /\ Forget(t) /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, http, hook, op, ans, left, twin, tree, del, marks, runs>>

\* asyncio.timeout / wait_for around the call cancels it at any suspension.
\* A request that was being sent may still reach Discord. "reply" includes the
\* adapter's sleep after an accepted response, "limited" the one after a
\* follow-up; cancelled there, the limiter's bug LeakedLock keeps the lock.
Cancel(t) ==
  /\ faults < MaxFaults /\ pc[t] # "idle"
  /\ End(t, "timeout") /\ Forget(t) /\ faults' = faults + 1 /\ Excuse(t)
  /\ ans' = [ans EXCEPT ![t] = No]
  /\ ghosts' = IF pc[t] = "post" THEN ghosts \cup {Kind(op[t])} ELSE ghosts
  /\ \/ http' = Free(http, t)
     \/ LimiterLeaks /\ pc[t] = "reply" /\ ans[t] = "ok" /\ http' = "leaked"
  /\ hook' = IF pc[t] = "limited" /\ LimiterLeaks THEN "leaked" ELSE Free(hook, t)
  /\ UNCHANGED <<acc, shown, age, resp, op, left, twin, tree, del, marks, runs>>

\* The abandoned request arrives, or is lost.
Ghost(g) ==
  /\ g \in ghosts /\ ghosts' = ghosts \ {g}
  /\ \/ /\ acc = No /\ age = 0 /\ acc' = g /\ shown' = (shown \/ g = "msg")
     \/ UNCHANGED <<acc, shown>>
  /\ UNCHANGED <<age, resp, http, hook, call, twin, tree, del, faults, marks, own,
                 runs, excuse>>

Time ==
  /\ age < 2 /\ age' = age + 1
  /\ excuse' = (excuse \/ age = 1 \/ acc = No)
  /\ UNCHANGED <<acc, shown, ghosts, resp, http, hook, call, twin, tree, del,
                 faults, marks, own, runs>>

CallStep(t) == AdapterLock(t) \/ Reach(t) \/ Reply(t) \/ Follow(t)
               \/ LimitOver(t) \/ Channel(t)

------------------------------------------------------------------------------
(* The other task.                                                          *)
BgCall == /\ left["bg"] > 0
          /\ \E o \in AllOps : StartCall("bg", o)
          /\ UNCHANGED <<tree, hRuns>>

------------------------------------------------------------------------------
(* The command task: wrapper() in CommandTree._from_interaction, _call,     *)
(* _call_context_menu, HybridAppCommand._invoke_with_namespace,             *)
(* Command.dispatch_error.                                                  *)
(* stage: body, h1/h1run (error handler), e1 (tree.on_error, or the         *)
(* command_error event for hybrids), h2/h2run/e2 (the same through          *)
(* CommandTree._dispatch_error), end.                                       *)
Rest == <<discord, resp, http, hook, twin, del, faults, marks, own, excuse>>

BodyIdle == stage = "body" /\ pc["cmd"] = "idle"
BodyBad  == out["cmd"] \notin {No, "ok"}
BodyOver == /\ left' = [left EXCEPT !["cmd"] = 0]
            /\ UNCHANGED <<pc, op, tries, ans, out>>

\* The last call the body may make is a Context.send, so a body that ends well
\* has answered.
BodyCall ==
  /\ BodyIdle /\ left["cmd"] > 0 /\ ~BodyBad
  /\ \E o \in (IF left["cmd"] = 1 THEN {"send"} ELSE AllOps) : StartCall("cmd", o)
  /\ UNCHANGED <<tree, hRuns>>

BodyReturn ==
  /\ BodyIdle /\ op["cmd"] = "send" /\ out["cmd"] = "ok"
  /\ stage' = "end" /\ BodyOver
  /\ UNCHANGED <<Rest, cmdKind, err, handled, failed, flag, runs>>

\* A library call raised, or the body raises by itself. _call (app),
\* _call_context_menu (menu) or _invoke_with_namespace (hybrid) catches it.
BodyRaise ==
  /\ BodyIdle /\ failed' = TRUE /\ handled' = TRUE /\ stage' = "h1" /\ BodyOver
  /\ flag' = (cmdKind = "app" \/ (cmdKind = "menu" /\ "FailedFlag" \in Fixed))
  /\ UNCHANGED <<Rest, cmdKind, err, runs>>

\* _dispatch_error runs a command's own handler, but not a context menu's. The
\* proposed single dispatch point runs both.
Dispatch == IF cmdKind = "menu" /\ "HandlerTwice" \notin Fixed THEN "e2" ELSE "h2"

\* CommandTree.interaction_check raises before the command runs.
CheckRaise ==
  /\ BodyIdle /\ op["cmd"] = No /\ cmdKind # "hybrid"
  /\ failed' = TRUE /\ flag' = TRUE /\ stage' = Dispatch /\ BodyOver
  /\ UNCHANGED <<Rest, cmdKind, err, handled, runs>>

\* The command's own error handler starts and answers the user.
HandlerCall ==
  /\ stage \in {"h1", "h2"} /\ stage' = IF stage = "h1" THEN "h1run" ELSE "h2run"
  /\ hRuns' = hRuns + 1
  /\ StartCall("cmd", IF cmdKind = "hybrid" THEN "send" ELSE "careful")
  /\ UNCHANGED <<cmdKind, err, handled, failed, flag>>

\* Where an AppCommandError goes that leaves _call: as written, wrapper()
\* dispatches it even if the handlers already ran.
Leaves == IF "HandlerTwice" \in Fixed /\ handled THEN "end" ELSE Dispatch

\* The handler ends: it returns, re-raises the AppCommandError ("app"), or fails
\* because its own answer failed ("other"; wrap_callback makes every exception
\* of a hybrid's handler an "other").
HandlerEnds ==
  /\ InHandler /\ pc["cmd"] = "idle"
  /\ err' \in (IF out["cmd"] # "ok" THEN {"other"}
               ELSE IF cmdKind = "hybrid" THEN {No, "other"} ELSE {No, "app"})
  /\ stage' = IF stage = "h2run" THEN "e2"      \* `finally: await self.on_error`
              ELSE IF err' = No \/ "OnErrorSkipped" \in Fixed THEN "e1"
              ELSE IF err' = "app" THEN Leaves ELSE "end"
  /\ flag' = (flag \/ (stage' = Dispatch /\ stage = "h1run")
              \* _invoke_with_namespace's last line but one, reached only if
              \* dispatch_error returns
              \/ (cmdKind = "hybrid" /\ (err' = No \/ "FailedFlag" \in Fixed)))
  /\ UNCHANGED <<Rest, call, cmdKind, handled, failed, runs>>

\* CommandTree.on_error, which may re-raise; Bot.on_command_error runs in a task
\* of its own.
GlobalHandler ==
  /\ stage \in {"e1", "e2"} /\ eRuns' = eRuns + 1
  /\ \E again \in (IF cmdKind = "hybrid" THEN {FALSE} ELSE BOOLEAN) :
        stage' = IF stage = "e1" /\ (again \/ err = "app") THEN Leaves ELSE "end"
  /\ flag' = (flag \/ stage' # "end")
  /\ err' = No
  /\ UNCHANGED <<Rest, call, cmdKind, handled, failed, hRuns>>

------------------------------------------------------------------------------
(* A delete_after task: inner_call() in send_message, edit_message,         *)
(* InteractionMessage.delete and WebhookMessage.delete. It starts at the    *)
(* end of the command: earlier starts differ only in which task waits for   *)
(* the follow-up route's lock first.                                        *)
DelSame == UNCHANGED <<discord, resp, http, hook, call, twin, tree, marks, own,
                       runs, excuse>>
DelStart == del = No /\ shown /\ stage = "end" /\ del' = "waits" /\ UNCHANGED faults /\ DelSame
\* DELETE works, or Discord answers with an error, which is an HTTPException.
DelDone == del = "waits" /\ hook = No /\ del' = "done" /\ UNCHANGED faults /\ DelSame
\* The connection drops: not an HTTPException.
DelFault == /\ del = "waits" /\ hook = No /\ faults < MaxFaults /\ faults' = faults + 1
            /\ del' = IF "DeleteNoise" \in Fixed THEN "done" ELSE "crashed"
            /\ DelSame

CmdStep == CallStep("cmd") \/ BodyCall \/ BodyReturn \/ BodyRaise \/ CheckRaise
           \/ HandlerCall \/ HandlerEnds \/ GlobalHandler

Next ==
  \/ \E t \in Tasks : CallStep(t) \/ Fault(t) \/ OtherFault(t) \/ Cancel(t)
  \/ BgCall
  \/ BodyCall \/ BodyReturn \/ BodyRaise \/ CheckRaise
  \/ HandlerCall \/ HandlerEnds \/ GlobalHandler
  \/ DelStart \/ DelDone \/ DelFault
  \/ \E g \in {"defer", "pdefer", "msg"} : Ghost(g)
  \/ Time

\* A task that can run does run, and a request is eventually answered or fails.
\* Faults, timeouts, passing time and the other task's calls are never forced.
Fairness == /\ WF_vars(CmdStep) /\ WF_vars(CallStep("bg"))
            /\ WF_vars(DelDone \/ DelFault)

Spec == Init /\ [][Next]_vars /\ Fairness

------------------------------------------------------------------------------
(* Safety *)
TypeOK ==
  /\ acc \in {No, "defer", "pdefer", "msg"}
  /\ rtype \in [Objects -> {No, "defer", "pdefer", "msg"}]
  /\ pc \in [Tasks -> {"idle", "queue", "post", "reply", "follow", "limited", "channel"}]
  /\ out \in [Tasks -> {No, "ok", "responded", "40060", "10062", "late", "bad", "net",
                        "timeout", "unknownhook"}]
  /\ {http, hook} \subseteq Tasks \cup {No, "leaked"}

DoneMeansAccepted   == \A o \in Objects : Done(o) => acc # No
KnownIsRecorded     == \A o \in Objects : told[o] => Done(o)
RecordedTypeIsRight == \A o \in Objects : rtype[o] # No => rtype[o] = acc
RightException      == ~wrongEx
Refusals            == {"40060", "responded"}
SendNotLost         == \A t \in Tasks : op[t] = "send" => out[t] \notin Refusals
TypingNotRefused    == \A t \in Tasks : op[t] = "typing" => out[t] \notin Refusals
DeferCarriesOn      == ~denied
DeferIsTrue ==      \* a defer that returns: follow-ups work, and stay private
  \A t \in Tasks : out[t] = "ok" => /\ op[t] \in {"typing", "defer", "pdefer"} => acc # No
                                    /\ op[t] = "pdefer" => acc = "pdefer"
SuccessIsReal       == ~hollow
TwiceOnlyAfterLostReply == ~dupBad
FollowUpAfterAccept == \A t \in Tasks : out[t] # "unknownhook"
HandlersRunOnce     == hRuns <= 1 /\ eRuns <= 1
GlobalHandlerHears  == stage = "end" /\ failed => eRuns >= 1
FlagIsRight         == stage = "end" => flag = failed
DeleteIsQuiet       == del # "crashed"

(* Not guaranteed; Limit*.cfg shows how each fails with every bug fixed *)
NeverTwice          == ~dup

(* Liveness *)
EveryCallReturns == \A t \in Tasks : pc[t] # "idle" ~> pc[t] = "idle"
CommandEnds      == <>(stage = "end")
DeleteEnds       == del = "waits" ~> del # "waits"
Thinking         == acc \in {"defer", "pdefer"}
UserGetsAnswer   == Thinking ~> (shown \/ excuse)
\* The same, except for answers that Discord refused with 10062 although a
\* response had been accepted.
UserGetsAnswerOrLate == Thinking ~> (shown \/ excuse \/ lateLost)
=============================================================================
