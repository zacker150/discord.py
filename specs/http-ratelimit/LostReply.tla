------------------------------ MODULE LostReply ------------------------------
(***************************************************************************)
(* HttpRatelimit.tla, for replies that are lost: the connection ends, and  *)
(* the client can't know whether Discord handled the request.  Its bucket, *)
(* tasks and clock are used as they are there.                             *)
(*                                                                         *)
(* There are three kinds of requests:                                      *)
(*   keyed   posts a channel message.  Discord recognises it by its nonce, *)
(*           and gives the message that is there already.                   *)
(*   safe    GET, PUT, PATCH, DELETE: twice is the same as once.           *)
(*   others  create something, for example a thread, and have no key.      *)
(*                                                                         *)
(* Left out: what aiohttp repeats by itself (GET, PUT and DELETE, once),   *)
(* and a message that somebody deletes before the next try.                *)
(***************************************************************************)
EXTENDS HttpRatelimit

CONSTANTS
    Keyed, Safe,    \* which tasks are of these kinds
    SameKey,        \* TRUE: all keyed tasks use one nonce, like a bot that repeats the call itself
    Memory,         \* for how many ticks Discord remembers a nonce
    Deadline,       \* for how many ticks after the first try the client sends it again, and waits for that (NONCE_SECONDS)
    Errnos,       \* whether the errno of a lost connection can be 54 or 10054: a subset of BOOLEAN
    Errors,         \* whether a 5xx can come too, maybe after Discord handled the request
    Slips           \* {} is the library as it is here

(* GiveUp       the code before the fix: only these two numbers are repeated
   RepeatAll    everything is repeated
   NewKey       each try has a nonce of its own
   NoDeadline   a message is sent again, however long ago the first try was
   SlowTry      the client looks at the time before a try, but a try can take as long as it needs
   KeepToken    the next try uses the token of the last one
   LoseToken    the token isn't given back before the next one is taken
   SendClosed   the wait before the next try doesn't end when the client is closed *)
ASSUME Slips \subseteq {"GiveUp", "RepeatAll", "NewKey", "NoDeadline", "SlowTry", "KeepToken", "LoseToken", "SendClosed"}
ASSUME Keyed \cap Safe = {} /\ Keyed \cup Safe \subseteq Tasks
ASSUME Deadline < Memory /\ Fixed = AllBugs /\ Wrongs = 0

VARIABLES
    made,       \* how many objects Discord has made for this task, see Slot.  Safe: how often it was applied
    key,        \* ticks until Discord forgets the nonce, 0 = it doesn't know it
    doubt,      \* an earlier try may have been handled
    age,        \* keyed tasks: ticks since the first such try was sent, or since this one
    late,       \* it is too late for this try: it isn't sent, and the call raises
    how,        \* how the call ended: "", "returned", "raised"
    closed,     \* the client is closed
    line,       \* the calls that go on, the oldest first.  The code numbers them (_RatelimitToken._place)
    odd         \* names of bad events that happened

ours  == <<made, key, doubt, age, late, how, closed, line, odd>>
lvars == <<vars, ours>>

Slot(t) == IF SameKey /\ t \in Keyed THEN CHOOSE u \in Keyed : TRUE ELSE t
Active(t) == task[t].pc \notin {"new", "done"}

-----------------------------------------------------------------------------
(* Discord *)

Knows(t) == t \in Keyed /\ key[Slot(t)] > 0 /\ ~("NewKey" \in Slips /\ doubt[t])
Apply(t, really) ==
    IF ~really \/ Knows(t) THEN UNCHANGED <<made, key>>
    ELSE /\ made' = [made EXCEPT ![Slot(t)] = Min(@ + 1, 2)]
         /\ key' = IF t \in Keyed THEN [key EXCEPT ![Slot(t)] = Memory + 1] ELSE key

-----------------------------------------------------------------------------
(* The client *)

\* u was called before t, or t is only being called now
IsOlder(u, t) == \E i \in 1..Len(line) : line[i] = u /\ \A j \in 1..i : line[j] # t

\* Replaces `Enqueue` in all configs.  Whoever was refused more often is first, and then whoever was called first, also if
\* a request comes back after a lost reply or after it was woken for nothing.
EnqueueInLine(x, t, refused, again) ==
    LET ahead == {i \in 1..Len(x.pend) : LET u == x.pend[i] IN
                     /\ x.fut[u] = "pending"
                     /\ task[u].refused > refused \/ (task[u].refused = refused /\ IsOlder(u, t))}
        n == IF ahead = {} THEN 0 ELSE CHOOSE i \in ahead : \A j \in ahead : j <= i
    IN [x EXCEPT !.pend = SubSeq(@, 1, n) \o <<t>> \o SubSeq(@, n + 1, Len(@)), !.fut[t] = "pending"]

\* A call joins the line when it is made, and leaves it when it ends
Lines(t) == line' = SelectSeq(IF task[t].pc = "new" THEN Append(line, t) ELSE line, LAMBDA u : task'[u].pc # "done")

\* A try begins when a task gets to "flight".  The client looks at the time just before that.
\* A call that is cancelled while it reads the body raises, although Discord's answer was "ok".
Track(t) ==
    LET tries == task'[t].pc = "flight" /\ task[t].pc # "flight"
        ends  == task'[t].pc = "done" /\ task[t].pc # "done"
    IN /\ age'  = IF tries /\ ~doubt[t] THEN [age EXCEPT ![t] = 0] ELSE age
       /\ late' = [late EXCEPT ![t] = tries /\ t \in Keyed /\ doubt[t] /\ age[t] > Deadline /\ "NoDeadline" \notin Slips]
       /\ how'  = IF ~ends THEN how
                  ELSE [how EXCEPT ![t] = IF task[t].pc = "body" /\ task[t].resp[1] = "ok" /\ ~task'[t].cancelled
                                            THEN "returned" ELSE "raised"]
       /\ odd'  = odd \cup (IF tries /\ closed THEN {"sent after the client was closed"} ELSE {})
       /\ Lines(t) /\ UNCHANGED closed

\* The timeout of a message that is sent again.  Discord can have handled it just before that.
Expired(t) ==
    /\ t \in Keyed /\ doubt[t] /\ task[t].pc \in {"flight", "body"} /\ age[t] > Deadline
    /\ Slips \cap {"NoDeadline", "SlowTry"} = {}

\* What closing the client ends at once: each wait, and the connections
Ends(t) == closed /\ Active(t) /\ ~("SendClosed" \in Slips /\ task[t].pc = "again")
CanRun(t) == ~Ends(t) /\ ~late[t]

StartNow(t) == ~closed /\ Start(t) /\ Track(t) /\ UNCHANGED <<made, key, doubt>>
RunNow(t)   == CanRun(t) /\ Run(t) /\ Track(t) /\ UNCHANGED <<made, key, doubt>>

\* A 5xx: the client keeps its token, and repeats every request, as it always did
ReplyNow(t) ==
    /\ CanRun(t) /\ (Headers(t) \/ Body(t)) /\ Track(t) /\ UNCHANGED <<made, key>>
    /\ doubt' = [doubt EXCEPT ![t] = @ \/ (t \in Keyed /\ task[t].pc = "body" /\ task[t].resp[1] = "5xx")]

\* The connection is lost before the headers or before the body arrive.  `number`: the errno is 54 or 10054.
\* Any body can be lost.  The client has used the headers by then, and the token is given back with what they said.
LostNow(t) ==
    /\ CanRun(t)
    /\ \/ task[t].pc = "flight" /\ task[t].resp[1] = "reset"
       \/ task[t].pc = "body" /\ budget.failures > 0
    /\ LET inBody == task[t].pc = "body"
           k    == [task[t] EXCEPT !.tries = @ + 1, !.reset = None]
           rest == [k EXCEPT !.resp = <<"none">>, !.late = FALSE, !.tm = 1]
           left == k.tries < MaxTries
           number == ~inBody /\ task[t].resp[2]
           fits == t \in Keyed \cup Safe
           again == left /\ (number \/ "RepeatAll" \in Slips \/ (fits /\ "GiveUp" \notin Slips))
           free == IF "LoseToken" \in Slips THEN b ELSE Exit(t, b, k, FALSE, {}).b
       IN /\ Put(t, IF ~again THEN Exit(t, b, k, FALSE, {})
                    ELSE IF "KeepToken" \in Slips THEN R(b, [rest EXCEPT !.pc = "backoff"], {})
                    ELSE R(free, [rest EXCEPT !.pc = "again"], {}))
          /\ doubt' = [doubt EXCEPT ![t] = @ \/ again]
          /\ odd' = odd \cup (IF left /\ fits /\ ~again THEN {"gave up although another try was safe"} ELSE {})
          /\ how' = IF again THEN how ELSE [how EXCEPT ![t] = "raised"]
          /\ budget' = IF inBody THEN [budget EXCEPT !.failures = @ - 1] ELSE budget
          /\ Lines(t)
    /\ UNCHANGED <<gate, known, until, srv, misled, excused, made, key, age, late, closed>>

\* The wait before the next try is over.  The request needs another token, and has kept its place in the line
AgainDone(t) ==
    /\ CanRun(t) /\ task[t].pc = "again" /\ task[t].tm = 0
    /\ Put(t, TryTake(t, b, [task[t] EXCEPT !.tm = None], TRUE))
    /\ Track(t)
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, excused, made, key, doubt>>

\* It is too late, or the client was closed
Stops(t) ==
    /\ Ends(t) \/ late[t] \/ Expired(t)
    /\ LET k == task[t]
       IN /\ Put(t, CASE k.pc \in Waiting -> Done(LeaveQueue(t, b), k, {})
                      [] k.pc = "retry" -> Done([b EXCEPT !.retry = FALSE], k, {})
                      [] k.pc = "again" -> Done(b, k, {})
                      [] OTHER -> Exit(t, b, k, FALSE, {}))
          /\ excused' = (excused \/ (Blind(srv) /\ k.pc = "flight" /\ k.resp[1] \in {"ok", "5xx", "reset"}))
    /\ how' = [how EXCEPT ![t] = "raised"] /\ late' = [late EXCEPT ![t] = FALSE] /\ Lines(t)
    /\ UNCHANGED <<gate, known, until, srv, budget, misled, made, key, doubt, age, closed, odd>>

CancelNow(t) ==
    /\ CanRun(t) /\ UNCHANGED doubt
    /\ \/ Cancel(t) /\ Track(t) /\ Apply(t, srv' # srv)
       \/ /\ task[t].pc = "again" /\ budget.cancels > 0
          /\ budget' = [budget EXCEPT !.cancels = @ - 1]
          /\ Put(t, Done(b, task[t], {})) /\ Track(t)
          /\ UNCHANGED <<gate, known, until, srv, misled, excused, made, key>>

-----------------------------------------------------------------------------
(* Discord and the network *)

Same == UNCHANGED <<doubt, age, late, how, closed, line, odd>>
Flies(t) == CanRun(t) /\ task[t].pc = "flight" /\ task[t].resp[1] = "none"

HandleNow(t) == CanRun(t) /\ Handle(t) /\ Apply(t, task'[t].resp[1] = "ok") /\ Same
GlobalNow(t) == CanRun(t) /\ GlobalHit(t) /\ UNCHANGED <<made, key>> /\ Same

\* Discord handles the request or not, and the reply is lost, or is a 5xx.
\* After a 5xx, the next try is a second request on one token, so a 429 is no surprise then.
Fault(t) ==
    /\ Flies(t) /\ budget.failures > 0 /\ srv.glob = 0
    /\ budget' = [budget EXCEPT !.failures = @ - 1]
    /\ \E r \in {<<"reset", n, FALSE>> : n \in Errnos} \cup (IF Errors THEN {<<"5xx", None, None, 0, 0>>} ELSE {}) :
        /\ Reply(t, r)
        /\ \/ UNCHANGED <<srv, excused, made, key>>
           \/ /\ HasRoom /\ srv' = Counted /\ Apply(t, TRUE)
              /\ excused' = (excused \/ Blind(srv') \/ r[1] = "5xx")
    /\ Settles /\ Same
    /\ UNCHANGED <<b, gate, known, until, seen>>

TimerNow == (WindowTimer \/ StepTimer \/ QuotaTimer) /\ UNCHANGED ours
TickNow ==
    /\ \A t \in Tasks : CanRun(t) /\ ~Expired(t)
    /\ Tick
    /\ key' = [t \in Tasks |-> Dec(key[t])]
    /\ age' = [t \in Tasks |-> IF t \in Keyed /\ Active(t) /\ (doubt[t] \/ task[t].pc = "flight" \/ task[t].pc = "body")
                               THEN Min(age[t] + 1, Memory) ELSE age[t]]
    /\ UNCHANGED <<made, doubt, late, how, closed, line, odd>>

CloseNow == ~closed /\ closed' = TRUE /\ UNCHANGED <<vars, made, key, doubt, age, late, how, line, odd>>

InitLost ==
    /\ Init
    /\ made = [t \in Tasks |-> 0] /\ key = [t \in Tasks |-> 0] /\ doubt = [t \in Tasks |-> FALSE]
    /\ age = [t \in Tasks |-> 0] /\ late = [t \in Tasks |-> FALSE] /\ how = [t \in Tasks |-> ""]
    /\ closed = FALSE /\ line = <<>> /\ odd = {}

NextLost ==
    \/ \E t \in Tasks : \/ StartNow(t) \/ RunNow(t) \/ AgainDone(t) \/ ReplyNow(t) \/ LostNow(t) \/ Stops(t)
                        \/ CancelNow(t) \/ HandleNow(t) \/ GlobalNow(t) \/ Fault(t)
    \/ TimerNow \/ TickNow \/ CloseNow

SpecLost ==
    /\ InitLost /\ [][NextLost]_lvars
    /\ \A t \in Tasks : /\ WF_lvars(RunNow(t) \/ AgainDone(t)) /\ WF_lvars(HandleNow(t)) /\ WF_lvars(Stops(t))
                        /\ WF_lvars(ReplyNow(t) \/ (task[t].pc = "flight" /\ LostNow(t)))
    /\ WF_lvars(TimerNow) /\ WF_lvars(TickNow)

-----------------------------------------------------------------------------
(* Properties, besides those of HttpRatelimit.tla *)

Creates(t) == t \notin Safe

TypeOKLost ==
    /\ \A t \in Tasks : /\ made[t] \in 0..2 /\ key[t] \in 0..Memory + 1 /\ age[t] \in 0..Memory
                        /\ late[t] => task[t].pc = "flight" /\ t \in Keyed
                        /\ how[t] # "" <=> task[t].pc = "done"
                        /\ task[t].pc = "again" => doubt[t]
                        /\ task[t].cancelled => how[t] # "returned"

\* Whoever was refused most often is next, and then whoever was called first
QueueIsInLine ==
    \A i, j \in 1..Len(b.pend) : LET u == b.pend[i]  t == b.pend[j] IN
        i < j /\ b.fut[u] = "pending" /\ b.fut[t] = "pending" =>
            task[u].refused > task[t].refused \/ (task[u].refused = task[t].refused /\ IsOlder(u, t))

\* A call that returned made exactly one object, or changed what it should change
ReturnedMadeOne == \A t \in Tasks : how[t] = "returned" =>
    IF Creates(t) THEN made[Slot(t)] = 1 ELSE made[t] >= 1

\* A message is never posted twice, however its call ends.  Nor is it if the bot makes the call again with the same nonce
KeyedNeverTwo == \A t \in Keyed : made[Slot(t)] <= 1

\* The same, only for messages.  A 5xx after which a request is repeated can make anything else twice
ReturnedMadeOneMessage == \A t \in Keyed : how[t] = "returned" => made[Slot(t)] = 1

\* What has no key is never made twice because of a lost reply
OthersNeverTwo == \A t \in Tasks \ (Keyed \cup Safe) : made[t] <= 1

\* A lost reply is no error for the bot while there are tries left
LostReplyIsRepaired == "gave up although another try was safe" \notin odd

ClosedSendsNothing == "sent after the client was closed" \notin odd

\* Must fail: these show that the cases in question are there
NeverRepaired  == ~\E t \in Keyed : how[t] = "returned" /\ doubt[t]
NeverTooLate   == \A t \in Tasks : ~late[t]
NeverAppliedTwice == \A t \in Safe : made[t] < 2 \/ how[t] # "returned"
=============================================================================
