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
(* Fixed is the set of bugs treated as fixed. {} is the library at commit   *)
(* 6a4a72e4, "as written" below.                                            *)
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
          Ops,          \* library calls that the command and the other task may make
          Limiter       \* "asis": the webhook limiter sleeps with its lock held
                        \* before it hands over a reply, and a cancel in that sleep
                        \* leaks the lock. "fixed": neither

Bugs == {"InFlight", "SendRoute", "TypingRoute", "LostAck", "RetryReported",
         "HandlerTwice", "OnErrorSkipped", "DeleteNoise", "FailedFlag"}
ASSUME Fixed \subseteq Bugs
ASSUME Mutations \subseteq {"NaiveClaim", "Trust40060", "GuessType", "PrivateCarriesOn",
                          "EatsPrivateDefer", "AlwaysOurs", "RefusalIsDoubt",
                          "MenuHearsChecks", "AlwaysResponded", "RespondedAfterDefer",
                          "DoneWhenLost"}
\* User code that answers through Interaction.response and follows up itself.
UserMessages == {"catch", "pcatch", "http", "phttp", "note"}
UserOps == UserMessages \cup {"udefer", "updefer"}
AllOps == {"send", "psend", "typing", "ptyping", "defer", "pdefer", "raw"} \cup UserOps
ASSUME Ops \subseteq AllOps /\ "send" \in Ops /\ Limiter \in {"asis", "fixed"}
ASSUME LateAnswer \in {"40060", "10062"}

Tasks == {"cmd", "bg"}
Objects == {1, 2}
No == "none"

VARIABLES
  \* ---- Discord ----
  acc,      \* accepted initial response: none, defer, pdefer (private), msg
  owner,    \* the object that sent it, 0 for none
  pend,     \* a defer was accepted and no follow-up has taken its place yet
  shown,    \* the user can see a message
  ghosts,   \* initial responses whose caller was cancelled, still on the wire
  age,      \* 0: under 3 s, 1: over 3 s, 2: over 15 minutes
  \* ---- InteractionResponse, one per object ----
  rtype,    \* _response_type
  unclear,  \* _unclear: a request ended without an answer from Discord
  ack,      \* _acknowledged: and a later one got 40060, so it was accepted;
            \* only Context asks for this
  hides,    \* _private_defer: the accepted one is or may be private
  \* ---- the webhook adapter's locks ----
  http,     \* holder for the callback route
  hook,     \* holder for the follow-up route, also used by deletions
  \* ---- one library call per task ----
  pc, op, tries, ans, out, left, twin,
  \* ---- CommandTree / Command.dispatch_error ----
  cmdKind,  \* app: tree.command, menu: context menu, hybrid: hybrid_command
  stage, err, failed,
  checked,  \* interaction_check raised, so the command was never invoked
  flag,     \* Interaction.command_failed
  del,      \* a delete_after task
  \* ---- history, read by properties only ----
  faults, told, mine, lost, dup, dupBad, hollow, wrongEx, denied, lateLost,
  hRuns, eRuns, excuse,
  carry,    \* this call goes on although its request was refused
  relies,   \* the task was told that its next message is private
  leak, exposed, thief, withheld, doubt, intruder

discord == <<acc, owner, pend, shown, ghosts, age>>
resp    == <<rtype, unclear, ack, hides>>
privacy == <<carry, relies, leak, exposed, thief, withheld, intruder>>
call    == <<pc, op, tries, ans, out, left>>
tree    == <<cmdKind, stage, err, failed, checked, flag>>
runs    == <<hRuns, eRuns>>
marks   == <<told, dup, dupBad, hollow, wrongEx, denied, lateLost>>
own     == <<mine, lost>>
vars    == <<discord, resp, http, hook, call, twin, tree, del, faults, marks, own,
             runs, excuse, privacy, doubt>>

Obj(t) == IF twin /\ t = "bg" THEN 2 ELSE 1
Done(o) == rtype[o] # No \/ ("DoneWhenLost" \in Mutations /\ ack[o])   \* is_done()

Kind(o) == CASE o \in {"typing", "defer", "udefer"} -> "defer"
             [] o \in {"ptyping", "pdefer", "updefer"} -> "pdefer"
             [] OTHER -> "msg"

Init ==
  /\ acc = No /\ owner = 0 /\ pend = FALSE /\ shown = FALSE /\ ghosts = {} /\ age = 0
  /\ rtype = [o \in Objects |-> No] /\ ack = [o \in Objects |-> FALSE]
  /\ unclear = [o \in Objects |-> FALSE] /\ hides = [o \in Objects |-> FALSE]
  /\ doubt = [o \in Objects |-> FALSE]
  /\ carry = [t \in Tasks |-> FALSE] /\ relies = [t \in Tasks |-> No]
  /\ leak = FALSE /\ exposed = FALSE /\ thief = FALSE /\ withheld = FALSE
  /\ intruder = No
  /\ http = No /\ hook = No
  /\ pc = [t \in Tasks |-> "idle"] /\ op = [t \in Tasks |-> No]
  /\ tries = [t \in Tasks |-> 0]   /\ ans = [t \in Tasks |-> No]
  /\ out = [t \in Tasks |-> No]
  /\ left = [t \in Tasks |-> IF t = "cmd" THEN BodyOps ELSE BgOps]
  /\ twin \in Twins /\ cmdKind \in CmdKinds
  /\ stage = "body" /\ err = No /\ failed = FALSE /\ checked = FALSE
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
(*   send, psend       Context.send, with ephemeral=False or True           *)
(*   typing, ptyping   DeferTyping.do_defer (async with ctx.typing())       *)
(*   defer, pdefer     Context.defer                                        *)
(*   raw      InteractionResponse.send_message; defer, edit_message,        *)
(*            send_modal, autocomplete and launch_activity have its shape   *)
(* User code. Its first request is an initial response as well; then:        *)
(*   catch, pcatch     message; follow up `except InteractionResponded`. The *)
(*                     same as asking is_done() first and catching as well.  *)
(*   http, phttp       message; follow up `except HTTPException`             *)
(*   note              a public message; a private follow-up `except         *)
(*                     InteractionResponded`                                 *)
(*   udefer, updefer   defer; `except InteractionResponded: pass`            *)
Private(o) == o \in {"psend", "ptyping", "pdefer", "pcatch", "phttp", "updefer"}
Sends(o)   == o \in {"send", "psend"}
Defers(o)  == o \in {"typing", "ptyping", "defer", "pdefer", "udefer", "updefer"}
Answers(o) == Sends(o) \/ o \in UserMessages   \* the user gets a message
Catches(o) == o \in {"catch", "pcatch", "note", "udefer", "updefer"}

\* InteractionResponse._allows_public_followup, for a call of Context
Open(k) == rtype[k] # No \/ ack[k]
Allows(k, o) == /\ Open(k) /\ (~hides[k] \/ "EatsPrivateDefer" \in Mutations)
                /\ (~Private(o) \/ "PrivateCarriesOn" \in Mutations)
FixOf(o) == CASE Sends(o) -> "SendRoute"
              [] o \in {"typing", "ptyping"} -> "TypingRoute"
              [] o \in {"defer", "pdefer"} -> "RetryReported"
              [] OTHER -> "none"

\* AsyncWebhookAdapter.request, `async with AsyncDeferredLock(lock)`. Taking a
\* free asyncio.Lock does not suspend.
Request(t) == IF http = No THEN http' = t /\ Goto(t, "post")
                           ELSE UNCHANGED http /\ Goto(t, "queue")

\* An answer in the error handler that the rules for privacy hold back, or that
\* user code loses as it does today.
HeldBack(t, o, refused) ==
  withheld' = (withheld \/ (refused /\ t = "cmd" /\ stage # "body" /\ Answers(o)
                           /\ (Private(o) \/ hides[Obj(t)] \/ o \in UserOps)))
Told(o) == IF Private(o) THEN "yes" ELSE No   \* "the next message is private"

\* The part of a call before its first suspending await.
StartCall(t, o) ==
  /\ pc[t] = "idle"
  /\ op' = [op EXCEPT ![t] = o]
  /\ left' = [left EXCEPT ![t] = IF @ > 0 THEN @ - 1 ELSE 0]
  /\ rtype' = IF "NaiveClaim" \in Mutations /\ ~Done(Obj(t))
              THEN [rtype EXCEPT ![Obj(t)] = Kind(o)] ELSE rtype
  /\ LET k     == Obj(t)
         \* Context goes on without a request if an earlier refusal allows it
         knows == rtype[k] = No /\ ack[k] /\ FixOf(o) \in Fixed /\ Allows(k, o)
     IN
     /\ carry' = [carry EXCEPT ![t] = rtype[k] = No /\ (knows \/ Done(k))]
     /\ CASE Sends(o) /\ age = 2             -> /\ Goto(t, "channel") \* is_expired()
                                                /\ UNCHANGED <<http, relies, withheld>>
          [] Answers(o) /\ ~(Sends(o) /\ age = 2) /\ o \notin {"http", "phttp"}
             /\ (Done(k) \/ knows)           -> /\ Goto(t, "follow")
                                                /\ UNCHANGED <<http, relies, withheld>>
          [] \/ o \in {"typing", "ptyping", "udefer", "updefer"} /\ (Done(k) \/ knows)
             \/ o = "defer" /\ knows          -> /\ End(t, "ok") /\ UNCHANGED <<http, withheld>>
                                                /\ relies' = [relies EXCEPT ![t] = Told(o)]
          [] o \in {"defer", "pdefer", "raw", "http", "phttp"} /\ Done(k)
             \* a plain InteractionResponded, as it is today
             -> End(t, "responded") /\ UNCHANGED <<http, relies>> /\ HeldBack(t, o, TRUE)
          [] OTHER -> Request(t) /\ UNCHANGED <<relies, withheld>>
  /\ UNCHANGED <<discord, unclear, ack, hides, hook, ans, twin, del, faults, marks, own,
                 eRuns, excuse, leak, exposed, thief, intruder, doubt>>

\* A call that had to wait gets the adapter's lock.
AdapterLock(t) ==
  /\ pc[t] = "queue" /\ http = No /\ http' = t /\ Goto(t, "post")
  /\ UNCHANGED <<discord, resp, hook, op, ans, left, twin, tree, del, faults,
                 marks, own, runs, excuse, privacy, doubt>>

\* POST /interactions/{id}/{token}/callback reaches Discord.
Reach(t) ==
  /\ pc[t] = "post" /\ Goto(t, "reply")
  /\ IF acc # No
     THEN /\ ans' = [ans EXCEPT ![t] = IF age = 0 THEN "40060" ELSE LateAnswer]
          /\ UNCHANGED <<acc, owner, pend, shown, mine>>
     ELSE IF age > 0
     THEN /\ ans' = [ans EXCEPT ![t] = "10062"]
          /\ UNCHANGED <<acc, owner, pend, shown, mine>>
     ELSE /\ ans' = [ans EXCEPT ![t] = "ok"] /\ acc' = Kind(op[t])
          /\ owner' = Obj(t) /\ pend' = (Kind(op[t]) # "msg")
          /\ shown' = (shown \/ Kind(op[t]) = "msg")
          /\ mine' = [mine EXCEPT ![t] = TRUE]
  /\ UNCHANGED <<ghosts, age, resp, http, hook, op, left, twin, tree, del, faults,
                 marks, lost, runs, excuse, privacy, doubt>>

\* A fault on the way. 5xx is retried by the adapter, conn is raised at once,
\* bad is a refusal of this request, such as 50035 (invalid body).
Broken == {"5xx", "conn", "bad"}
Fault(t) ==
  /\ faults < MaxFaults
  /\ \/ pc[t] = "post" /\ ans' \in {[ans EXCEPT ![t] = a] : a \in Broken}
     \/ /\ pc[t] = "reply" /\ ans[t] \notin Broken
        /\ ans' \in {[ans EXCEPT ![t] = a] : a \in Broken \ {"bad"}}
  /\ lost' = [lost EXCEPT ![t] = @ \/ ans[t] = "ok"]
  /\ doubt' = [doubt EXCEPT ![Obj(t)] = @ \/ ans'[t] # "bad"]
  /\ Goto(t, "reply") /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, http, hook, op, left, twin, tree, del, marks,
                 mine, runs, privacy>>

\* The limiter as it is: the reply was read, the limit is used up, and the
\* adapter sleeps before it returns or raises.
Sleep(t) ==
  /\ Limiter = "asis" /\ pc[t] = "reply" /\ ans[t] \notin Broken
  /\ pc' = [pc EXCEPT ![t] = "held"]
  /\ told' = [told EXCEPT ![Obj(t)] = @ \/ owner = Obj(t)]
  /\ UNCHANGED <<discord, resp, http, hook, op, tries, ans, out, left, twin, tree, del,
                 faults, dup, dupBad, hollow, wrongEx, denied, lateLost, own, runs,
                 excuse, privacy, doubt>>

\* The reply arrives and the call runs on to its end or next suspension.
Reply(t) ==
  LET o == Obj(t)
      retry   == ans[t] = "5xx" /\ tries[t] + 1 < MaxTries
      \* the adapter raises an HTTPException, or a connection error
      refused == ans[t] \in {"40060", "10062", "bad", "5xx"} /\ ~retry
      trusts  == ans[t] = "40060" /\ "Trust40060" \in Mutations
      \* The adapter notes a 5xx on the exception that a later attempt raises.
      vague   == \/ "LostAck" \in Fixed /\ ans[t] \in {"5xx", "conn"}
                 \/ "RefusalIsDoubt" \in Mutations /\ ans[t] = "bad"
      learns  == ans[t] = "40060" /\ "LostAck" \in Fixed
                 /\ (unclear[o] \/ "AlwaysOurs" \in Mutations)
      \* Context: _allows_public_followup, after the refusal was recorded
      allowed == /\ FixOf(op[t]) \in Fixed
                 /\ rtype[o] # No \/ ack[o] \/ learns
                 /\ ~hides[o] \/ "EatsPrivateDefer" \in Mutations
                 /\ ~Private(op[t]) \/ "PrivateCarriesOn" \in Mutations
      \* _respond raises the InteractionResponded that is also an HTTPException
      dual    == /\ ans[t] = "40060" /\ "InFlight" \in Fixed
                 /\ \/ "AlwaysResponded" \in Mutations
                    \/ rtype[o] = "msg" /\ Kind(op[t]) # "pdefer"
                    \/ rtype[o] # No /\ "RespondedAfterDefer" \in Mutations
      caught  == \/ Catches(op[t]) /\ dual
                 \/ op[t] \in {"http", "phttp"} /\ ans[t] = "40060"
      goesOn  == allowed \/ caught
      name    == IF dual THEN "responded" ELSE IF ans[t] = "5xx" THEN "net" ELSE ans[t]
      ours    == owner = o /\ ~hides[o] /\ acc # "pdefer"
      keep    == UNCHANGED <<relies, withheld, intruder>>
  IN
  /\ pc[t] \in {"reply", "held"} /\ ans' = [ans EXCEPT ![t] = No]
  /\ told' = [told EXCEPT ![o] = @ \/ (ans[t] \in {"ok", "40060"} /\ owner = o)]
  /\ unclear' = [unclear EXCEPT ![o] = @ \/ vague]
  /\ hides' = [hides EXCEPT ![o] = IF ans[t] = "ok" THEN Kind(op[t]) = "pdefer"
                                   ELSE @ \/ (vague /\ Kind(op[t]) = "pdefer")]
  /\ \/ /\ ans[t] = "ok"
        /\ rtype' = [rtype EXCEPT ![o] = Kind(op[t])]
        /\ relies' = [relies EXCEPT ![t] = IF Defers(op[t]) THEN Told(op[t]) ELSE No]
        /\ End(t, "ok") /\ http' = No /\ Forget(t)
        /\ UNCHANGED <<ack, hollow, wrongEx, denied, lateLost, carry, withheld, intruder>>
     \/ /\ refused /\ http' = No
        /\ ack' = [ack EXCEPT ![o] = @ \/ learns]
        /\ rtype' = IF learns /\ rtype[o] = No /\ "GuessType" \in Mutations
                    THEN [rtype EXCEPT ![o] = Kind(op[t])] ELSE rtype
        /\ hollow' = (hollow \/ (trusts /\ ~mine[t]))
        /\ carry' = [carry EXCEPT ![t] = TRUE]
        \* RightException, both ways
        /\ wrongEx' = (wrongEx \/ (ans[t] = "40060" /\ ~trusts /\ FixOf(op[t]) = "none" /\
              dual # (rtype[o] = "msg" /\ Kind(op[t]) # "pdefer")))
        /\ CASE trusts -> End(t, "ok") /\ Forget(t) /\ keep /\ UNCHANGED <<denied, lateLost>>
             [] ~trusts /\ goesOn /\ Answers(op[t])
                -> Goto(t, "follow") /\ keep /\ UNCHANGED <<own, denied, lateLost>>
             [] ~trusts /\ goesOn /\ ~Answers(op[t])
                -> /\ End(t, "ok") /\ Forget(t) /\ UNCHANGED <<denied, withheld, lateLost>>
                   /\ relies' = [relies EXCEPT ![t] = IF Private(op[t]) THEN "carried" ELSE No]
                   /\ intruder' = IF owner = o \/ intruder = "clean" THEN intruder
                                  ELSE IF doubt[o] THEN "doubt" ELSE "clean"
             [] OTHER
                -> /\ End(t, name) /\ Forget(t) /\ UNCHANGED <<relies, intruder>>
                   /\ denied' = (denied \/ (op[t] = "defer" /\ ans[t] = "40060" /\ ours))
                   /\ lateLost' = (lateLost \/ (ans[t] = "10062" /\ acc # No))
                   /\ HeldBack(t, op[t], ans[t] = "40060" /\ owner = o)
     \/ /\ retry /\ keep
        \* The adapter keeps its lock and sleeps before the next attempt. A
        \* timeout in that sleep is a Cancel in "post" whose ghost is lost.
        /\ pc' = [pc EXCEPT ![t] = "post"] /\ tries' = [tries EXCEPT ![t] = @ + 1]
        /\ UNCHANGED <<out, rtype, ack, http, own, hollow, wrongEx, denied, lateLost, carry>>
     \/ /\ ans[t] = "conn" /\ keep
        /\ End(t, "net") /\ http' = No /\ Forget(t)
        /\ UNCHANGED <<rtype, ack, hollow, wrongEx, denied, lateLost, carry>>
  /\ UNCHANGED <<discord, hook, op, left, twin, tree, del, faults, runs, excuse, dup,
                 dupBad, leak, exposed, thief, doubt>>

\* Interaction.followup.send: POST /webhooks/{app}/{token}. The first one after
\* a defer is private exactly if the defer was; others have their own flag. A
\* message is meant to be private if it says so, or if it is the first one after
\* a private defer of the same task. If the limit is used up, the limiter as it
\* is sleeps here with its lock held.
Follow(t) ==
  LET asks   == Private(op[t]) \/ op[t] = "note"      \* ephemeral=True
      hidden == IF pend THEN acc = "pdefer" ELSE asks
      secret == asks \/ relies[t] # No
      \* `except HTTPException` follows up after a 40060 as written, too
      fallback == carry[t] /\ op[t] \notin {"http", "phttp"}
  IN
  /\ pc[t] = "follow" /\ hook = No
  /\ relies' = [relies EXCEPT ![t] = No]
  /\ IF acc = No \/ age = 2
     THEN /\ End(t, IF acc = No THEN "unknownhook" ELSE "late") /\ Forget(t)
          /\ UNCHANGED <<shown, pend, dup, dupBad, hook, leak, exposed, thief, intruder>>
     ELSE /\ shown' = TRUE /\ pend' = FALSE /\ Forget(t)
          /\ dup' = (dup \/ (mine[t] /\ Kind(op[t]) = "msg"))
          /\ dupBad' = (dupBad \/ (mine[t] /\ Kind(op[t]) = "msg" /\ ~lost[t]))
          /\ exposed' = (exposed \/ (secret /\ ~hidden))
          /\ leak' = (leak \/ (secret /\ ~hidden /\ (fallback \/ thief \/ relies[t] = "carried")))
          /\ thief' = (thief \/ (fallback /\ pend /\ acc = "pdefer"
                                  /\ \E u \in Tasks \ {t} : relies[u] = "yes"))
          /\ intruder' = IF owner = Obj(t) \/ ~fallback \/ intruder = "clean" THEN intruder
                         ELSE IF doubt[Obj(t)] THEN "doubt" ELSE "clean"
          /\ \/ End(t, "ok") /\ UNCHANGED hook
             \/ Limiter = "asis" /\ Goto(t, "limited") /\ hook' = t
  /\ UNCHANGED <<acc, owner, ghosts, age, resp, http, op, ans, left, twin, tree, del,
                 faults, told, hollow, wrongEx, denied, lateLost, runs, excuse, carry,
                 withheld, doubt>>

\* AsyncDeferredLock.__aexit__: the sleep is over.
LimitOver(t) ==
  /\ pc[t] = "limited" /\ End(t, "ok") /\ hook' = No
  /\ UNCHANGED <<discord, resp, http, op, ans, left, twin, tree, del, faults,
                 marks, own, runs, excuse, privacy, doubt>>

\* Context.send after 15 minutes: an ordinary channel message, always public.
Channel(t) ==
  /\ pc[t] = "channel" /\ End(t, "ok") /\ shown' = TRUE
  /\ relies' = [relies EXCEPT ![t] = No]
  /\ exposed' = (exposed \/ op[t] = "psend" \/ relies[t] # No)
  /\ UNCHANGED <<acc, owner, pend, ghosts, age, resp, http, hook, op, ans, left, twin,
                 tree, del, faults, marks, own, runs, excuse, carry, leak, thief,
                 withheld, intruder, doubt>>

\* A follow-up or channel request fails.
OtherFault(t) ==
  /\ faults < MaxFaults
  /\ pc[t] = "channel" \/ (pc[t] = "follow" /\ hook = No)
  /\ End(t, "net") /\ Forget(t) /\ faults' = faults + 1 /\ Excuse(t)
  /\ UNCHANGED <<discord, resp, http, hook, op, ans, left, twin, tree, del, marks,
                 runs, privacy, doubt>>

\* asyncio.timeout / wait_for around the call cancels it at any suspension.
\* A request that was being sent may still reach Discord. A cancel in the
\* limiter's sleep ("held", "limited") keeps the lock forever.
Cancel(t) ==
  /\ faults < MaxFaults /\ pc[t] # "idle"
  /\ End(t, "timeout") /\ Forget(t) /\ faults' = faults + 1 /\ Excuse(t)
  /\ ans' = [ans EXCEPT ![t] = No]
  /\ LET asking == pc[t] \in {"queue", "post", "reply", "held"}
     IN /\ doubt' = [doubt EXCEPT ![Obj(t)] = @ \/ asking]
        /\ unclear' = [unclear EXCEPT ![Obj(t)] = @ \/ (asking /\ "LostAck" \in Fixed)]
        /\ hides' = [hides EXCEPT ![Obj(t)] = @ \/ (asking /\ "LostAck" \in Fixed
                                                    /\ Kind(op[t]) = "pdefer")]
  /\ ghosts' = IF pc[t] = "post" THEN ghosts \cup {<<Kind(op[t]), Obj(t)>>} ELSE ghosts
  /\ http' = IF pc[t] = "held" THEN "leaked" ELSE Free(http, t)
  /\ hook' = IF pc[t] = "limited" THEN "leaked" ELSE Free(hook, t)
  /\ UNCHANGED <<acc, owner, pend, shown, age, rtype, ack, op, left, twin, tree, del,
                 marks, runs, privacy>>

\* The abandoned request arrives, or is lost.
Ghost(g) ==
  /\ g \in ghosts /\ ghosts' = ghosts \ {g}
  /\ \/ /\ acc = No /\ age = 0 /\ acc' = g[1] /\ owner' = g[2]
        /\ shown' = (shown \/ g[1] = "msg") /\ pend' = (g[1] # "msg")
     \/ UNCHANGED <<acc, owner, pend, shown>>
  /\ UNCHANGED <<age, resp, http, hook, call, twin, tree, del, faults, marks, own,
                 runs, excuse, privacy, doubt>>

Time ==
  /\ age < 2 /\ age' = age + 1
  /\ excuse' = (excuse \/ age = 1 \/ acc = No)
  /\ UNCHANGED <<acc, owner, pend, shown, ghosts, resp, http, hook, call, twin, tree,
                 del, faults, marks, own, runs, privacy, doubt>>

CallStep(t) == AdapterLock(t) \/ Reach(t) \/ Sleep(t) \/ Reply(t) \/ Follow(t)
               \/ LimitOver(t) \/ Channel(t)

------------------------------------------------------------------------------
(* The other task.                                                          *)
BgCall == /\ left["bg"] > 0
          /\ \E o \in Ops : StartCall("bg", o)
          /\ UNCHANGED <<tree, hRuns>>

------------------------------------------------------------------------------
(* The command task: wrapper() in CommandTree._from_interaction, _call,     *)
(* _call_context_menu, HybridAppCommand._invoke_with_namespace,             *)
(* Command.dispatch_error.                                                  *)
(* stage: body, h1/h1run (error handler), e1 (tree.on_error, or the         *)
(* command_error event for hybrids), h2/h2run/e2 (the same through          *)
(* CommandTree._dispatch_error), end.                                       *)
Rest == <<discord, resp, http, hook, twin, del, faults, marks, own, excuse, privacy, doubt>>

BodyIdle == stage = "body" /\ pc["cmd"] = "idle"
BodyBad  == out["cmd"] \notin {No, "ok"}
BodyOver == /\ left' = [left EXCEPT !["cmd"] = 0]
            /\ UNCHANGED <<pc, op, tries, ans, out>>

\* The last call the body may make is a Context.send, so a body that ends well
\* has answered.
BodyCall ==
  /\ BodyIdle /\ left["cmd"] > 0 /\ ~BodyBad
  /\ \E o \in (IF left["cmd"] = 1 THEN {p \in Ops : Answers(p)} ELSE Ops) : StartCall("cmd", o)
  /\ UNCHANGED <<tree, hRuns>>

BodyReturn ==
  /\ BodyIdle /\ Answers(op["cmd"]) /\ out["cmd"] = "ok"
  /\ stage' = "end" /\ BodyOver
  /\ UNCHANGED <<Rest, cmdKind, err, failed, checked, flag, runs>>

\* A library call raised, or the body raises by itself. _call (app),
\* _call_context_menu (menu) or _invoke_with_namespace (hybrid) catches it. Each
\* sets the flag before the handlers run; for a hybrid, dispatch_error does.
BodyRaise ==
  /\ BodyIdle /\ failed' = TRUE /\ stage' = "h1" /\ BodyOver
  /\ flag' = (cmdKind = "app" \/ "FailedFlag" \in Fixed)
  /\ UNCHANGED <<Rest, cmdKind, err, checked, runs>>

\* _dispatch_error runs a command's own handler, but not a context menu's.
Dispatch == IF cmdKind = "menu" /\ "MenuHearsChecks" \notin Mutations THEN "e2" ELSE "h2"

\* CommandTree.interaction_check raises before the command runs.
CheckRaise ==
  /\ BodyIdle /\ op["cmd"] = No /\ cmdKind # "hybrid"
  /\ failed' = TRUE /\ flag' = TRUE /\ checked' = TRUE /\ stage' = Dispatch /\ BodyOver
  /\ UNCHANGED <<Rest, cmdKind, err, runs>>

\* The command's own error handler starts and answers the user.
HandlerCall ==
  /\ stage \in {"h1", "h2"} /\ stage' = IF stage = "h1" THEN "h1run" ELSE "h2run"
  /\ hRuns' = hRuns + 1
  /\ \E o \in (IF cmdKind = "hybrid" THEN Ops \cap {"send", "psend"}
                ELSE {"catch"} \cup (Ops \cap UserMessages)) :
        StartCall("cmd", o)
  /\ UNCHANGED <<cmdKind, err, failed, checked, flag>>

\* Where an AppCommandError goes that leaves _call: as written, wrapper()
\* dispatches it even if the handlers already ran. The fix asks command_failed.
Leaves == IF "HandlerTwice" \in Fixed /\ flag THEN "end" ELSE Dispatch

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
              \* as written: _invoke_with_namespace's last line but one, reached
              \* only if dispatch_error returns
              \/ (cmdKind = "hybrid" /\ err' = No))
  /\ UNCHANGED <<Rest, call, cmdKind, failed, checked, runs>>

\* CommandTree.on_error, which may re-raise; Bot.on_command_error runs in a task
\* of its own. An error that a slash command's handler raised goes on after it. The
\* one of a context menu's handler was given to CommandTree.on_error, and ends there.
GlobalHandler ==
  /\ stage \in {"e1", "e2"} /\ eRuns' = eRuns + 1
  /\ \E again \in (IF cmdKind = "hybrid" THEN {FALSE} ELSE BOOLEAN) :
        stage' = IF stage = "e1" /\ (again \/ (err = "app" /\ cmdKind # "menu"))
                 THEN Leaves ELSE "end"
  /\ flag' = (flag \/ stage' # "end")
  /\ err' = No
  /\ UNCHANGED <<Rest, call, cmdKind, failed, checked, hRuns>>

------------------------------------------------------------------------------
(* A delete_after task: inner_call() in send_message, edit_message,         *)
(* InteractionMessage.delete and WebhookMessage.delete. It starts at the    *)
(* end of the command: earlier starts differ only in which task waits for   *)
(* the follow-up route's lock first.                                        *)
DelSame == UNCHANGED <<discord, resp, http, hook, call, twin, tree, marks, own,
                       runs, excuse, privacy, doubt>>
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
  \/ \E g \in {"defer", "pdefer", "msg"} \X Objects : Ghost(g)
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
  /\ pc \in [Tasks -> {"idle", "queue", "post", "reply", "held", "follow", "limited",
                       "channel"}]
  /\ out \in [Tasks -> {No, "ok", "responded", "40060", "10062", "late", "bad", "net",
                        "timeout", "unknownhook"}]
  /\ {http, hook} \subseteq Tasks \cup {No, "leaked"}
  /\ owner \in {0} \cup Objects /\ (acc = No <=> owner = 0)

DoneMeansAccepted   == \A o \in Objects : Open(o) => acc # No
Holding(o)          == \E t \in Tasks : pc[t] = "held" /\ Obj(t) = o
KnownIsRecorded     == \A o \in Objects : told[o] => Open(o) \/ Holding(o)
RecordedTypeIsRight == \A o \in Objects : rtype[o] # No => rtype[o] = acc
RightException      == ~wrongEx
Refusals            == {"40060", "responded"}
\* Refused although the accepted response came from the same object, and it is not
\* a private defer and cannot be one.
Lost(t)             == out[t] \in Refusals /\ owner = Obj(t) /\ acc # "pdefer" /\ ~hides[Obj(t)]
SendNotLost         == \A t \in Tasks : op[t] = "send" => ~Lost(t)
TypingNotRefused    == \A t \in Tasks : op[t] = "typing" => ~Lost(t)
DeferCarriesOn      == ~denied
DeferIsTrue ==      \* a defer that returns: follow-ups work, and stay private
  \A t \in Tasks : out[t] = "ok" => /\ Defers(op[t]) => acc # No
                                    /\ op[t] = "pdefer" => acc = "pdefer"
\* What goes on after a refusal, but would not as written, neither publishes
\* something private (leak) nor uses up the private follow-up that another task
\* was promised (thief).
\* The exception is OneAnswerPerEvent's: a second delivery that takes the first
\* one's private defer for its own.
FallbackKeepsPrivate == leak \/ thief => twin /\ intruder = "doubt"
\* An object whose requests all got clear answers never goes on after another
\* object's response.
DuplicateStaysSilent == intruder # "clean"
SuccessIsReal       == ~hollow
TwiceOnlyAfterLostReply == ~dupBad
FollowUpAfterAccept == \A t \in Tasks : out[t] # "unknownhook"
HandlersRunOnce     == hRuns <= 1 /\ eRuns <= 1
MenuHandlerHearsMenu == cmdKind = "menu" /\ checked => hRuns = 0
GlobalHandlerHears  == stage = "end" /\ failed => eRuns >= 1
FlagIsRight         == stage = "end" => flag = failed
\* Every error handler can read it, from its first line on.
HandlersSeeFlag     == stage \notin {"body", "end"} => flag
DeleteIsQuiet       == del # "crashed"

(* Not guaranteed; Limit*.cfg shows how each fails with every bug fixed *)
NeverTwice          == ~dup
NeverPublic         == ~exposed
FallbackNeverPublic == ~leak
OneAnswerPerEvent   == intruder = No

(* Liveness *)
EveryCallReturns == \A t \in Tasks : pc[t] # "idle" ~> pc[t] = "idle"
CommandEnds      == <>(stage = "end")
DeleteEnds       == del = "waits" ~> del # "waits"
Thinking         == acc \in {"defer", "pdefer"} /\ owner = 1
\* A refused context menu is answered by CommandTree.on_error only, whose answer
\* is not modeled.
Excused          == excuse \/ (cmdKind = "menu" /\ checked)
UserGetsAnswer   == Thinking ~> (shown \/ Excused \/ withheld)
\* The same, except for answers that Discord refused with 10062 although a
\* response had been accepted.
UserGetsAnswerOrLate == Thinking ~> (shown \/ Excused \/ withheld \/ lateLost)
\* Not guaranteed: without the exception for private answers.
UserGetsAnswerAnyway == Thinking ~> (shown \/ Excused)
=============================================================================
