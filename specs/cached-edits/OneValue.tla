------------------------------ MODULE OneValue ------------------------------
(* One yes/no value of a resource at Discord, such as "this message is pinned",
   and the library's copy of it.

   The bot learns the value in two ways. Discord sends an event for each change,
   in the order of the changes (see Break for when that isn't so). And the reply to a request tells what the request
   did or read. Nothing says whether a reply is older or newer than an event.

   Kinds   what the bot's calls do:
             "set"   Message.pin and Message.unpin. The reply means "done".
             "read"  a fetch of a message. The reply has the state of the thread
                     that belongs to it, as it was when Discord read it.
   Fixed   names of the bugs that are treated as fixed, see README.md
   Break   mistakes that are not in the code. They show what a wrong fix does, or
           what an assumption is worth.
             "OverlapsSwap"    the events of two of the bot's calls that were under way at
                               the same time can change places. The real Discord does that.
             "EventsOvertake"  any two events can. Somebody else's change can overlap a
                               call too, so this is what can happen in the worst case.
   Calls   the bot's calls. OneAtATime: each starts after the one before.
   Listens the object is the one in the library's cache. Otherwise no event reaches it. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Kinds, Fixed, Break, Calls, OneAtATime, Listens, MaxFlips, MaxTouches

VARIABLES hist,    \* every value that Discord had, the newest last. The index is the version.
          net,     \* events on their way, oldest first: version and value
          cache,   \* what the library shows
          shown,   \* the version of that, which the library doesn't know
          call,    \* the bot's calls. seen: whether the library knew the value when the call
                   \* began, or an event has told it since. Only wrong fixes read the others:
                   \* came, whether an event came; changed, whether one changed `cache`
          flips, touches, lost,
          pairs,   \* the pairs of calls that were under way at the same time. Only for "OverlapsSwap"
          bad
vars == <<hist, net, cache, shown, call, flips, touches, lost, pairs, bad>>

Now   == hist[Len(hist)]
Swaps == "OverlapsSwap" \in Break
Event(h, c) == [ver |-> Len(h), val |-> h[Len(h)], by |-> IF Swaps THEN c ELSE 0]
Busy(c) == call[c].at \in {"sent", "handled"}

NoCall  == [at |-> "no", kind |-> "set", val |-> FALSE, ver |-> 0, did |-> FALSE,
            came |-> FALSE, changed |-> FALSE, seen |-> FALSE]
Done    == [NoCall EXCEPT !.at = "over"]

Init ==
  /\ \E v \in BOOLEAN : hist = <<v>> /\ cache = v
  /\ net = <<>> /\ shown = 1
  /\ call = [c \in Calls |-> NoCall]
  /\ flips = 0 /\ touches = 0 /\ lost = FALSE /\ pairs = {} /\ bad = {}

(* The bot calls pin(), unpin() or a fetch, and the request goes out. *)
Start(c) ==
  /\ call[c].at = "no"
  /\ \A d \in Calls : d < c => call[d].at # "no" /\ (OneAtATime => ~Busy(d))
  /\ \E k \in Kinds, v \in BOOLEAN :
       /\ k = "read" => ~v
       /\ call' = [call EXCEPT ![c] = [at |-> "sent", kind |-> k, val |-> v, ver |-> 0, did |-> FALSE,
                                       came |-> FALSE, changed |-> FALSE, seen |-> cache = v]]
  /\ pairs' = pairs \cup (IF Swaps THEN {{c, d} : d \in {e \in Calls : Busy(e)}} ELSE {})
  /\ UNCHANGED <<hist, net, cache, shown, flips, touches, lost, bad>>

(* Discord handles the request. If nothing changes, it may send an event or not. *)
Handle(c) ==
  /\ call[c].at = "sent"
  /\ IF call[c].kind = "set" /\ call[c].val # Now
     THEN hist' = Append(hist, call[c].val) /\ net' = Append(net, Event(hist', c))
     ELSE /\ hist' = hist
          /\ net' = net \/ (call[c].kind = "set" /\ net' = Append(net, Event(hist, c)))
  /\ call' = [call EXCEPT ![c].at = "handled", ![c].ver = Len(hist'), ![c].val = hist'[Len(hist')],
                          ![c].did = hist' # hist]
  /\ UNCHANGED <<cache, shown, flips, touches, lost, pairs, bad>>

(* Discord refuses it, or the request never arrives. The call raises. *)
Refuse(c) ==
  /\ call[c].at = "sent"
  /\ call' = [call EXCEPT ![c] = Done]
  /\ UNCHANGED <<hist, net, cache, shown, flips, touches, lost, pairs, bad>>

(* The library knew the value already when the call began, or an event has told it since.
   Then the cache is as new as the reply, or an event with the value is still to come. *)
Newer(c) ==
  IF "AnyEventCounts" \in Break THEN call[c].came
  ELSE IF "ChangesCount" \in Break THEN call[c].changed
  ELSE call[c].seen

(* The reply arrives, and the call returns. *)
Writes(c) ==
  IF call[c].kind = "read" THEN "ThreadRewound" \notin Fixed
  ELSE "NeverWrites" \notin Break /\ ("LatePinReply" \in Fixed => ~Newer(c))

Reply(c) ==
  /\ call[c].at = "handled"
  /\ call' = [call EXCEPT ![c] = Done]
  /\ IF Writes(c) THEN cache' = call[c].val /\ shown' = call[c].ver
                  ELSE UNCHANGED <<cache, shown>>
  /\ bad' = bad \cup (IF call[c].did /\ cache' # call[c].val THEN {"ignored"} ELSE {})
  /\ UNCHANGED <<hist, net, flips, touches, lost, pairs>>

(* Somebody else changes the value. *)
Flip ==
  /\ flips < MaxFlips
  /\ flips' = flips + 1
  /\ hist' = Append(hist, ~Now)
  /\ net' = Append(net, Event(hist', 0))
  /\ UNCHANGED <<cache, shown, call, touches, lost, pairs, bad>>

(* Something else about the resource changes. The event has the whole resource. *)
Touch ==
  /\ touches < MaxTouches
  /\ touches' = touches + 1
  /\ net' = Append(net, Event(hist, 0))
  /\ UNCHANGED <<hist, cache, shown, call, flips, lost, pairs, bad>>

Without(s, i) == SubSeq(s, 1, i - 1) \o SubSeq(s, i + 1, Len(s))

(* An event arrives: parse_message_update, parse_thread_update. *)
Arrive ==
  \E i \in 1..Len(net) :
    /\ \/ i = 1 \/ "EventsOvertake" \in Break
       \/ Swaps /\ \A j \in 1..(i - 1) : {net[j].by, net[i].by} \in pairs
    /\ net' = Without(net, i)
    /\ IF Listens
       THEN /\ cache' = net[i].val /\ shown' = net[i].ver
            /\ call' = [c \in Calls |-> IF ~Busy(c) THEN call[c]
                        ELSE [call[c] EXCEPT !.came = TRUE, !.changed = @ \/ net[i].val # cache,
                                             !.seen = @ \/ net[i].val = call[c].val]]
       ELSE UNCHANGED <<cache, shown, call>>
    /\ UNCHANGED <<hist, flips, touches, lost, pairs, bad>>

Lose ==
  /\ "EventsGetLost" \in Break /\ net # <<>>
  /\ net' = Tail(net) /\ lost' = TRUE
  /\ UNCHANGED <<hist, cache, shown, call, flips, touches, pairs, bad>>

Next == \/ \E c \in Calls : Start(c) \/ Handle(c) \/ Refuse(c) \/ Reply(c)
        \/ Flip \/ Touch \/ Arrive \/ Lose
Spec == Init /\ [][Next]_vars /\ WF_vars(Arrive)
             /\ \A c \in Calls : WF_vars(Handle(c) \/ Refuse(c)) /\ WF_vars(Reply(c))

-----------------------------------------------------------------------------
Quiet == net = <<>> /\ \A c \in Calls : ~Busy(c)

(* When nothing is on its way any more, the cache is right. *)
Settles == Quiet => cache = Now
(* After `await pin()`, if it has pinned the message, the cache says "pinned". Only where
   nobody else changes it, and no event of an earlier change is still on its way. *)
ShownAfterCall == "ignored" \notin bad
(* The cache becomes right and stays right. *)
Converges == <>[](cache = Now)
(* Not true: an old event can hide what a reply has already told. *)
NeverOlder == [][shown' >= shown]_shown
=============================================================================
