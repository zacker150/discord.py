------------------------------ MODULE ListEdit ------------------------------
(* Discord stores a list, such as the tags of a forum post. The only way to change
   it is to send the whole new list. The bot's calls each mention one entry
   ("add a", "add b", "remove c"). So the library needs the rest of the list from
   somewhere, and the rest can be out of date.

   Design, where the rest comes from:
     "cache"      the library's copy, which events update. This is the original code.
     "adopt"      the same, and the reply to each edit also updates the copy
     "queue"      "adopt", and the edits of one list wait for each other
     "read"       a request for the current list right before the edit
     "readqueue"  "read", and the edits of one list wait for each other. This is the fix.
   Break    "ReadsAreOld": a read may miss a change that Discord has already confirmed.
            "Abandon": the bot gives up a call, and Discord handles its request later.
            "TurnKept": a call that fails keeps its turn.
            "MayNotRead": Discord may refuse the read, and then the call takes the library's copy.
            "SetsDontWait": a call that replaces the whole list doesn't wait for the others.
            "EventsOvertake": events arrive in any order.
   Others   how often somebody else adds or removes an entry of their own *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Design, Break, Calls, OneAtATime, Others

Reads  == Design \in {"read", "readqueue"}
Queues == Design \in {"queue", "readqueue"}
Adopts == Design \in {"adopt", "queue"}

(* Call 1 adds entry 1, call 2 adds entry 2, call 3 removes entry 3. Call 4 replaces the
   whole list, as edit(applied_tags=...) does. Entry 9 is somebody else's. *)
Entries == {1, 2, 3, 4, 9}
Applied(c, list) == CASE c = 3 -> list \ {3}
                      [] c = 4 -> {4}
                      [] OTHER -> list \cup {c}
Mentions(c) == IF c = 4 THEN Entries ELSE {c}
Waits(c) == Queues /\ ~(c = 4 /\ "SetsDontWait" \in Break)

VARIABLES hist,   \* every list that Discord had, the newest last
          writer, \* for each entry, who last changed it, and the version of that
          net,    \* events on their way
          cache,
          call,   \* at, base: the list to start from, ver: the version when the call started
          turn,   \* the call whose turn it is, or 0
          others, bad
vars == <<hist, writer, net, cache, call, turn, others, bad>>

Now == hist[Len(hist)]
Over(c) == call[c].at = "over"

Init ==
  /\ hist = <<{3}>> /\ cache = {3} /\ net = <<>>
  /\ writer = [e \in Entries |-> [who |-> "nobody", ver |-> 0]]
  /\ call = [c \in Calls |-> [at |-> "no", base |-> {}, ver |-> 0, gone |-> FALSE]]
  /\ turn = 0 /\ others = 0 /\ bad = {}

(* The app calls add_tags or remove_tags. *)
Start(c) ==
  /\ call[c].at = "no"
  /\ OneAtATime => \A d \in Calls : call[d].at \in {"no", "over"}
  /\ call' = [call EXCEPT ![c].at = "waits", ![c].ver = Len(hist)]
  /\ UNCHANGED <<hist, writer, net, cache, turn, others, bad>>

(* It is this call's turn. It takes the cached list, or asks for the current one. *)
Begin(c) ==
  /\ call[c].at = "waits"
  /\ IF Waits(c) THEN turn = 0 /\ turn' = c ELSE turn' = turn
  /\ call' = [call EXCEPT ![c].at = IF Reads /\ c # 4 THEN "reads" ELSE "sent", ![c].base = cache]
  /\ UNCHANGED <<hist, writer, net, cache, others, bad>>

Read(c) ==
  /\ call[c].at = "reads"
  /\ \/ \E v \in 1..Len(hist) :
          /\ v = Len(hist) \/ "ReadsAreOld" \in Break
          /\ call' = [call EXCEPT ![c].at = "sent", ![c].base = hist[v]]
     \/ "MayNotRead" \in Break /\ call' = [call EXCEPT ![c].at = "sent"]
  /\ UNCHANGED <<hist, writer, net, cache, turn, others, bad>>

Release(c) == turn' = IF turn = c THEN 0 ELSE turn

(* An error at any point: the call raises and nothing has changed. *)
Refuse(c) ==
  /\ call[c].at \in {"reads", "sent"} /\ ~call[c].gone
  /\ call' = [call EXCEPT ![c].at = "over"]
  /\ IF "TurnKept" \in Break THEN turn' = turn ELSE Release(c)
  /\ UNCHANGED <<hist, writer, net, cache, others, bad>>

(* Somebody cancels the call while its edit is on the way to Discord. *)
Abandon(c) ==
  /\ "Abandon" \in Break /\ call[c].at = "sent" /\ ~call[c].gone
  /\ call' = [call EXCEPT ![c].gone = TRUE]
  /\ Release(c)
  /\ UNCHANGED <<hist, writer, net, cache, others, bad>>

Publish(list, entries, who) ==
  /\ hist' = IF list = Now THEN hist ELSE Append(hist, list)
  /\ net' = IF list = Now THEN net ELSE Append(net, list)
  /\ writer' = [e \in Entries |-> IF e \in entries THEN [who |-> who, ver |-> Len(hist')] ELSE writer[e]]

(* Discord replaces the list. *)
Handle(c) ==
  LET new    == Applied(c, call[c].base)
      undone == {e \in Entries \ Mentions(c) : (e \in new) # (e \in Now)}
  IN /\ call[c].at = "sent"
     /\ Publish(new, Mentions(c), "bot")
     /\ bad' = bad \cup {IF writer[e].who = "bot" THEN "own"
                         ELSE IF writer[e].ver <= call[c].ver THEN "other, before the call"
                         ELSE "other, during the call" : e \in undone}
     /\ call' = [call EXCEPT ![c].at = IF call[c].gone THEN "over" ELSE "handled"]
     /\ UNCHANGED <<cache, turn, others>>

(* The reply has the new list. *)
Reply(c) ==
  /\ call[c].at = "handled"
  /\ call' = [call EXCEPT ![c].at = "over"]
  /\ cache' = IF Adopts THEN Applied(c, call[c].base) ELSE cache
  /\ Release(c)
  /\ UNCHANGED <<hist, writer, net, others, bad>>

Other ==
  /\ others < Others
  /\ others' = others + 1
  /\ Publish(IF 9 \in Now THEN Now \ {9} ELSE Now \cup {9}, {9}, "other")
  /\ UNCHANGED <<cache, call, turn, bad>>

Arrive ==
  \E i \in 1..Len(net) :
    /\ i = 1 \/ "EventsOvertake" \in Break
    /\ cache' = net[i] /\ net' = SubSeq(net, 1, i - 1) \o SubSeq(net, i + 1, Len(net))
    /\ UNCHANGED <<hist, writer, call, turn, others, bad>>

Next == \/ \E c \in Calls : \/ Start(c) \/ Begin(c) \/ Read(c) \/ Refuse(c)
                            \/ Abandon(c) \/ Handle(c) \/ Reply(c)
        \/ Other \/ Arrive
Spec == Init /\ [][Next]_vars /\ WF_vars(Arrive)
             /\ \A c \in Calls : /\ SF_vars(Begin(c)) /\ WF_vars(Read(c) \/ Refuse(c))
                                 /\ WF_vars(Handle(c)) /\ WF_vars(Reply(c))

-----------------------------------------------------------------------------
(* An edit changes nothing that the bot did before and that it doesn't mention. *)
OwnEditsKept == "own" \notin bad
(* The same for what others had done when the call started. *)
OthersKept == "other, before the call" \notin bad
(* Not true: what others do while the call is under way can be undone. *)
OthersKeptDuringCall == "other, during the call" \notin bad
CacheSettles == net = <<>> /\ (\A c \in Calls : call[c].at # "handled") => cache = Now
EveryCallEnds == \A c \in Calls : call[c].at = "waits" ~> Over(c)
=============================================================================
