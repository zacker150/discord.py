------------------------- MODULE CommandTranslator -------------------------
(* The translator of a client: CommandTree.set_translator, CommandTree.sync
   and the unload in ConnectionState.close.

   Everything runs on one event-loop thread, so Python code between two awaits
   is one step here. load() and unload() are user code: they can take any time,
   raise, be cancelled, close the client, or call set_translator() and wait for
   it.

   Fixed: names of the bugs that are treated as fixed. See README.md.
   Break: deliberate mistakes that are NOT in the code. They show that a
          property can fail, or why the code is not written in that way. *)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS Fixed, Break, Translators, Calls, Syncs, MaxFaults, MaxCloses,
          MaxGroupChanges, Strings,
          Eager         \* the program uses asyncio.eager_task_factory

None == "none"
Ids == 1..Calls

VARIABLE s
(* installed  ConnectionState._translator
   decided    the call that installed or removed it (_translator_decided)
   n          calls so far (_translator_calls). A call's number is its index.
   live       for each translator: load() calls that succeeded minus unload()
              calls that began
   busy       for each translator: load() and unload() calls that run
   client     "open", "voice" (closing, disconnects from voice), "unload"
              (closing, in the translator's step), "rest" (closing, sockets),
              "closed"
   told       _closing_task is set, if the client closes. Only an eager close()
              can run before that: see Alone.
   call       the set_translator() calls, and the translator's step of close()
     pc       "none", "lock" (only with Break), "before" (unload() before
              load()), "load", "after" (unload() of what was replaced), "done"
     what     "set" or "close"
     target   the argument
     old      the translator whose unload() the call runs
     reload   the target was installed already, and was taken out for the reload
     out      "ok", "failed", "refused", "skipped" or "-" while undecided
     child    the call that its load() or unload() waits for, or 0
     forClose its load() or unload() waits for close()
     inClose  it runs in the task that closes the client
     born     client, when the call began
   sync       the syncs
     pc       "idle", "read" (awaits translations), "send", "done", "raised",
              "wait" (only with Break)
     tr       the translator it uses
     at       decided, when it began to translate
     left     strings left to translate
     stale    unload() of tr began since then
   syncs, order   how many syncs began, and the place of each
   server     the place of the sync whose commands reached Discord last
   crashed    a sync ended with an undocumented error
   asked      a sync asked a translator that was unloaded
   first      the translator that is installed in the initial state
   closes, faults, changes   budget used *)

vars == <<s>>
Fix(b) == b \in Fixed
CloseRuns == s.client \in {"voice", "unload", "rest"}
Closing == CloseRuns /\ s.told          \* Client._is_closing()

(* An eager task begins inside create_task(), and nothing else runs until it
   waits for something. Only then create_task() returns it. *)
Alone == CloseRuns /\ ~s.told

NoCall == [pc |-> "none", what |-> "set", target |-> None, old |-> None,
           reload |-> FALSE, out |-> "-", child |-> 0, forClose |-> FALSE,
           inClose |-> FALSE, born |-> "open"]
NoSync == [pc |-> "idle", tr |-> None, at |-> 0, left |-> 0, stale |-> FALSE]

Init ==
  \E first \in {None, CHOOSE t \in Translators : TRUE} :
    s = [installed |-> first, decided |-> 0, n |-> 0,
         live |-> [t \in Translators |-> IF t = first THEN 1 ELSE 0],
         busy |-> [t \in Translators |-> 0],
         client |-> "open", told |-> TRUE, closes |-> 0, faults |-> 0, changes |-> 0,
         call |-> [c \in Ids |-> NoCall], sync |-> [y \in Syncs |-> NoSync],
         syncs |-> 0, order |-> [y \in Syncs |-> 0], server |-> 0,
         crashed |-> FALSE, asked |-> FALSE, first |-> first]

-----------------------------------------------------------------------------
(* Pieces of code without an await. Each maps a state to a state. *)

(* await old.unload(), up to its first await. The call itself is what counts:
   an unload() that raises is not repeated. *)
Unload(x, c, t, pc) ==
  [x EXCEPT !.live[t] = @ - 1, !.busy[t] = @ + 1,
            !.call[c].pc = pc, !.call[c].old = t,
            !.sync = [y \in Syncs |-> IF @[y].pc = "read" /\ @[y].tr = t
                                      THEN [@[y] EXCEPT !.stale = TRUE] ELSE @[y]]]

Load(x, c) == [x EXCEPT !.busy[x.call[c].target] = @ + 1, !.call[c].pc = "load"]

Done(x, c, out) == [x EXCEPT !.call[c].pc = "done", !.call[c].out = out]

(* The code after load() has returned, or right away for None. Unless a newer
   call has decided, the target is installed. What is left over is unloaded. *)
Decide(x, c) ==
  LET t     == x.call[c].target
      late  == Fix("LateLoadWins") /\ c < x.decided
      gone  == IF late THEN t ELSE x.installed
      y     == [(IF late THEN x
                 ELSE [x EXCEPT !.installed = t, !.decided = c])
                EXCEPT !.call[c].out = "ok"]
  IN IF gone = None THEN Done(y, c, "ok")
     ELSE Unload(y, c, gone, "after")

(* As written: unload the old one, load the new one, then install it. *)
AsWrittenLoad(x, c) ==
  IF x.call[c].target = None
  THEN Done([x EXCEPT !.installed = None, !.decided = c], c, "ok")
  ELSE Load(x, c)
AsWrittenSet(x, c) ==
  IF x.installed = None THEN AsWrittenLoad(x, c)
  ELSE Unload(x, c, x.installed, "before")

(* Fixed: load the new one, install it, then unload the old one. The translator
   that is installed already has to be unloaded first. *)
Set(x, c) ==
  LET t == x.call[c].target IN
  IF ~Fix("UnloadedStays") THEN AsWrittenSet(x, c)
  ELSE IF t = None THEN Decide(x, c)
  ELSE IF t = x.installed
       THEN Unload([x EXCEPT !.installed = None, !.call[c].reload = TRUE], c, t, "before")
       ELSE Load(x, c)

(* ConnectionState.close, from the unload on. *)
CloseStep(x, c) ==
  IF Fix("CloseKeepsIt") THEN Decide(x, c)
  ELSE IF x.installed = None THEN Done(x, c, "ok")
  ELSE Unload(x, c, x.installed, "after")

-----------------------------------------------------------------------------
(* set_translator(t). `by` is the call whose load() or unload() calls it and
   waits for it, or 0. *)

InHook(c) == s.call[c].pc \in {"before", "load", "after"}
Free(c)   == InHook(c) /\ s.call[c].child = 0 /\ ~s.call[c].forClose

LockFree(x) == \A c \in Ids : x.call[c].pc \in {"none", "lock", "done"}

New(x, what, t, by, inClose) ==
  LET c == x.n + 1
      y == [x EXCEPT !.n = c,
              !.call[c] = [NoCall EXCEPT !.what = what, !.target = t,
                             !.inClose = inClose, !.born = x.client]]
  IN IF by = 0 THEN y ELSE [y EXCEPT !.call[by].child = c]

(* Every close() that can still come needs a call for its step. *)
Reserved == MaxCloses - s.closes + (IF s.client = "voice" THEN 1 ELSE 0)

Begin(t, by) ==
  /\ s.n + Reserved < Calls
  /\ by # 0 => Free(by)
  /\ Alone => by # 0 /\ s.call[by].inClose
  /\ LET c == s.n + 1
         x == New(s, "set", t, by, by # 0 /\ s.call[by].inClose)
     IN s' = IF t # None /\ Fix("SetWhileClosing") /\ Closing
             THEN Done(x, c, "skipped")
             ELSE IF t # None /\ Fix("SameTwice") /\ s.busy[t] > 0
             THEN Done(x, c, "refused")
             ELSE IF "Lock" \in Break /\ ~LockFree(s)
             THEN [x EXCEPT !.call[c].pc = "lock"]
             ELSE Set(x, c)

SetTranslator  == \E t \in Translators \cup {None} : Begin(t, 0)
SetInsideHook  == \E t \in Translators \cup {None}, by \in Ids : Begin(t, by)

GetLock ==          \* Break "Lock": one call at a time, the oldest first
  /\ ~Alone /\ LockFree(s)
  /\ \E c \in Ids :
       /\ s.call[c].pc = "lock"
       /\ \A d \in 1..(c - 1) : s.call[d].pc # "lock"
       /\ s' = IF s.call[c].what = "close" THEN CloseStep(s, c) ELSE Set(s, c)

(* load() or unload() ends. It waits for what it awaits. *)
CanEnd(c) ==
  /\ InHook(c)
  /\ Alone => s.call[c].inClose
  /\ s.call[c].child # 0 => s.call[s.call[c].child].pc = "done"
  /\ s.call[c].forClose => ~Closing

HookReturns(c) ==
  /\ CanEnd(c)
  /\ LET k == s.call[c]
         t == IF k.pc = "load" THEN k.target ELSE k.old
         x == [s EXCEPT !.busy[t] = @ - 1, !.call[c].child = 0,
                        !.call[c].forClose = FALSE]
     IN s' = CASE k.pc = "before" ->
                    IF Fix("UnloadedStays") THEN Load(x, c) ELSE AsWrittenLoad(x, c)
               [] k.pc = "load" ->
                    LET y == [x EXCEPT !.live[t] = @ + 1]
                    IN IF Fix("UnloadedStays") THEN Decide(y, c)
                       ELSE Done([y EXCEPT !.installed = t, !.decided = c], c, "ok")
               [] k.pc = "after" -> Done(x, c, "ok")

(* load() or unload() raises or is cancelled. A cancel reaches the innermost
   call first, so an outer one fails when that is done. *)
HookFails(c) ==
  /\ s.faults < MaxFaults
  /\ CanEnd(c)
  /\ LET k == s.call[c]
         t == IF k.pc = "load" THEN k.target ELSE k.old
         x == [s EXCEPT !.busy[t] = @ - 1, !.faults = @ + 1, !.call[c].child = 0,
                        !.call[c].forClose = FALSE]
     IN s' = Done(x, c, IF k.pc = "after" THEN k.out ELSE "failed")

-----------------------------------------------------------------------------
(* Client.close and Client.clear *)

CloseBegins ==
  /\ s.client = "open" /\ s.closes < MaxCloses
  /\ s' = [s EXCEPT !.client = "voice", !.closes = @ + 1,
                     !.told = ~Eager \/ Fix("EagerClose")]

CloserWaits == Alone /\ s' = [s EXCEPT !.told = TRUE]

ToUnload(x) ==
  LET c == x.n + 1
      y == [New(x, "close", None, 0, TRUE) EXCEPT !.client = "unload"]
  IN IF "Lock" \in Break /\ ~LockFree(x) THEN [y EXCEPT !.call[c].pc = "lock"]
     ELSE CloseStep(y, c)

VoiceEnds ==        \* errors are ignored
  /\ s.client = "voice"
  /\ s' = ToUnload(s)

(* The closing task is cancelled while it disconnects from voice, for example
   at the end of asyncio.run(). *)
VoiceCancelled ==
  /\ s.client = "voice" /\ ~Alone /\ s.faults < MaxFaults
  /\ LET x == [s EXCEPT !.faults = @ + 1]
     IN s' = IF Fix("CancelledClose") THEN ToUnload(x) ELSE [x EXCEPT !.client = "rest"]

CloseCall == CHOOSE c \in Ids : s.call[c].what = "close" /\ \A d \in Ids : d > c => s.call[d].what # "close"

UnloadStepEnds ==
  /\ s.client = "unload" /\ s.call[CloseCall].pc = "done"
  /\ s' = [s EXCEPT !.client = "rest"]

CloseEnds == s.client = "rest" /\ s' = [s EXCEPT !.client = "closed", !.told = TRUE]

Reopen == s.client = "closed" /\ s.closes < MaxCloses /\ s' = [s EXCEPT !.client = "open"]

(* load() or unload() awaits client.close(). In the task that closes the client
   that returns at once. *)
HookAwaitsClose ==
  \E c \in Ids :
    /\ Free(c) /\ Closing /\ ~s.call[c].inClose
    /\ s' = [s EXCEPT !.call[c].forClose = TRUE]

-----------------------------------------------------------------------------
(* CommandTree.sync *)

Translate(x, y) ==
  IF x.installed = None
  THEN [x EXCEPT !.sync[y] = [NoSync EXCEPT !.pc = "send"]]
  ELSE [x EXCEPT !.sync[y] = [pc |-> "read", tr |-> x.installed, at |-> x.decided,
                              left |-> Strings, stale |-> FALSE]]

(* The client is closing, and that has removed a translator. *)
ClosingRemovedIt ==
  /\ s.client \in {"unload", "rest"}
  /\ \E c \in Ids : /\ s.call[c].what = "close" /\ s.call[c].old # None
                    /\ \A d \in Ids : d > c => s.call[d].what # "close"

SyncBegins ==
  \E y \in Syncs :
    /\ ~Alone /\ s.sync[y].pc = "idle"
    /\ LET x == [s EXCEPT !.syncs = @ + 1, !.order[y] = s.syncs + 1]
       IN s' = IF Fix("SyncMixes") /\ s.installed = None /\ ClosingRemovedIt
               THEN [x EXCEPT !.sync[y].pc = "raised"] ELSE Translate(x, y)

(* The translations are complete, or one has failed. *)
SyncMoved(y) == s.installed # s.sync[y].tr \/ s.decided # s.sync[y].at
SyncChecks(x, y, pc) ==
  IF Fix("SyncMixes") /\ SyncMoved(y)
  THEN IF s.installed # None THEN Translate(x, y)
       ELSE [x EXCEPT !.sync[y].pc = IF "SyncWaits" \in Break THEN "wait" ELSE "raised"]
  ELSE [x EXCEPT !.sync[y].pc = pc]

SyncTranslates(y) ==    \* translate() returns
  /\ ~Alone /\ s.sync[y].pc = "read"
  /\ LET x == [s EXCEPT !.sync[y].left = @ - 1, !.asked = @ \/ (s.sync[y].stale /\ s.sync[y].left < Strings)]
     IN s' = IF s.sync[y].left > 1 THEN x ELSE SyncChecks(x, y, "send")

SyncWakes(y) ==         \* Break "SyncWaits": wait for a translator
  /\ ~Alone /\ s.sync[y].pc = "wait" /\ s.installed # None
  /\ s' = Translate(s, y)

SyncFails(y) ==         \* translate() raises
  /\ ~Alone /\ s.sync[y].pc = "read" /\ (s.sync[y].stale \/ s.faults < MaxFaults)
  /\ s' = SyncChecks([s EXCEPT !.faults = IF s.sync[y].stale THEN @ ELSE @ + 1], y, "raised")

SyncArrives(y) ==
  /\ ~Alone /\ s.sync[y].pc = "send"
  /\ s' = [s EXCEPT !.sync[y].pc = "done", !.server = s.order[y]]

GroupChanges ==         \* Group.add_command while a sync reads that group
  /\ ~Alone /\ s.changes < MaxGroupChanges
  /\ \E y \in Syncs :
       /\ s.sync[y].pc = "read"
       /\ s' = IF Fix("GroupChanges") THEN [s EXCEPT !.changes = @ + 1]
               ELSE [s EXCEPT !.changes = @ + 1, !.sync[y].pc = "raised", !.crashed = TRUE]

-----------------------------------------------------------------------------
Next ==
  \/ SetTranslator \/ SetInsideHook \/ GetLock
  \/ \E c \in Ids : HookReturns(c) \/ HookFails(c)
  \/ CloseBegins \/ CloserWaits \/ VoiceEnds \/ VoiceCancelled \/ UnloadStepEnds \/ CloseEnds
  \/ Reopen \/ HookAwaitsClose
  \/ SyncBegins \/ GroupChanges
  \/ \E y \in Syncs : SyncTranslates(y) \/ SyncWakes(y) \/ SyncFails(y) \/ SyncArrives(y)

(* Fairness: load(), unload() and translate() end once what they wait for has
   ended, and the closing goes on. Nobody has to call anything. *)
Spec ==
  /\ Init /\ [][Next]_vars
  /\ \A c \in Ids : WF_vars(HookReturns(c))
  /\ WF_vars(VoiceEnds) /\ WF_vars(UnloadStepEnds) /\ WF_vars(CloseEnds)
  /\ WF_vars(GetLock)
  /\ \A y \in Syncs : WF_vars(SyncTranslates(y)) /\ WF_vars(SyncWakes(y)) /\ WF_vars(SyncArrives(y))

-----------------------------------------------------------------------------
(* Safety *)

InstalledIsLoaded ==
  s.installed # None => s.live[s.installed] = 1 /\ s.busy[s.installed] = 0

UnloadedOnce == \A t \in Translators : s.live[t] >= 0
LoadedOnce   == \A t \in Translators : s.live[t] <= 1
NothingLost  == \A t \in Translators : s.live[t] > 0 => s.installed = t
OneHook      == \A t \in Translators : s.busy[t] <= 1

(* What is installed if the calls had run one after another, in the order in
   which they began. A call that failed changes nothing, except that a reload
   has taken its translator out. *)
RECURSIVE Expected(_)
Expected(c) ==
  IF c = 0 THEN s.first
  ELSE LET k == s.call[c]  before == Expected(c - 1)
       IN CASE k.out = "ok" -> k.target
            [] k.out = "failed" /\ k.reload /\ before = k.target -> None
            [] OTHER -> before

Quiet == \A c \in Ids : s.call[c].pc \in {"none", "after", "done"}
NewestDecides == Quiet => s.installed = Expected(s.n)

(* After close() only a call that began after it can have installed something. *)
CloseLeavesNothing ==
  s.client = "closed" =>
    s.installed = None \/ (s.decided # 0 /\ s.call[s.decided].born = "closed")

SyncIsWhole    == \A y \in Syncs : s.sync[y].pc = "send" => ~s.sync[y].stale
SyncNeverBreaks == ~s.crashed

(* A sync that begins while the client closes doesn't upload commands without
   translations that had some before. *)
SyncKeepsTranslations ==
  [][\A y \in Syncs : (s.sync[y].pc = "idle" /\ s'.sync[y].pc = "send" /\ s'.sync[y].tr = None)
                         => ~ClosingRemovedIt]_vars

(* Liveness *)
CloseReturns == Closing ~> ~Closing
CallsReturn  == \A c \in Ids : (s.call[c].pc # "none") ~> (s.call[c].pc = "done")
SyncReturns  == \A y \in Syncs : (s.sync[y].pc # "idle") ~> (s.sync[y].pc \in {"done", "raised"})

(* NOT promised. The Limit configs show that they fail. *)
LimitNewestSync == (\A y \in Syncs : s.sync[y].pc = "done") => s.server = Cardinality(Syncs)
LimitAskedAfterUnload == ~s.asked
LimitFailedReload == \A c \in Ids : ~(s.call[c].out = "failed" /\ s.call[c].reload /\ s.installed = None /\ c = s.n)
LimitSyncDuringReload == \A y \in Syncs : ~(s.sync[y].pc = "send" /\ s.sync[y].tr = None
                            /\ \E c \in Ids : s.call[c].reload /\ s.call[c].pc \in {"before", "load"})
=============================================================================
