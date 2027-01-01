------------------------------ MODULE PollCount ------------------------------
(* A poll with one answer that matters, and the library's copy of it in the cached
   message. Two users vote: one is in the library's user cache, one isn't.

   Discord sends an event for each vote. A while after the end it counts again and
   sends the final result twice: as an update of the message with the poll, and as
   a new message of type "poll result", which also names the winner, if there is one. An update of
   the message for another reason (a pin) has the poll too, with or without counts.

   Fixed   names of the bugs that are treated as fixed, see README.md
   Break   mistakes that are not in the code
   Overtake  events of different kinds may overtake each other. With "EventsOvertake" in
             Break, those of the same kind too *)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS Fixed, Break, Overtake, MaxVotes, MaxTouches

Users == {"cached", "unknown"}
None == -1

VARIABLES votes,  \* who has voted
          phase,  \* "open", "ended" (Discord counts), "final"
          net,    \* events on their way: kind, and for an update or result the count
          end,    \* the bot's call of Poll.end
          reply,  \* what its reply says
          c,      \* the cached poll: count, final, and winner: whether the library has read
                  \* the message that tells it. Without votes, it tells that there is none
          toggles, touches
vars == <<votes, phase, net, end, reply, c, toggles, touches>>

Count == Cardinality(votes)
Vote(u)      == [kind |-> "vote", by |-> IF u \in votes THEN -1 ELSE 1, user |-> u, final |-> FALSE]
Update(n, f) == [kind |-> "update", by |-> n, user |-> "cached", final |-> f]
Result       == [kind |-> "result", by |-> Count, user |-> "cached", final |-> TRUE]

Init == /\ votes = {} /\ phase = "open" /\ net = <<>> /\ end = "no"
        /\ reply = [by |-> 0, final |-> FALSE]
        /\ c = [count |-> 0, final |-> FALSE, winner |-> FALSE]
        /\ toggles = 0 /\ touches = 0

Toggle(u) ==
  /\ phase = "open" /\ toggles < MaxVotes
  /\ toggles' = toggles + 1
  /\ votes' = IF u \in votes THEN votes \ {u} ELSE votes \cup {u}
  /\ net' = Append(net, Vote(u))
  /\ UNCHANGED <<phase, end, reply, c, touches>>

(* A pin, for example. Discord may leave the counts out ("unknown"). *)
Touch ==
  /\ touches < MaxTouches
  /\ touches' = touches + 1
  /\ \E n \in {Count, None} : net' = Append(net, Update(n, phase = "final" /\ n # None))
  /\ UNCHANGED <<votes, phase, end, reply, c, toggles>>

Expire == /\ phase = "open" /\ phase' = "ended"
          /\ UNCHANGED <<votes, net, end, reply, c, toggles, touches>>

(* The exact result. The two events come in either order. *)
Finish(s) == \/ net' = s \o <<Update(Count, TRUE), Result>>
             \/ net' = s \o <<Result, Update(Count, TRUE)>>
Finalize == /\ phase = "ended" /\ phase' = "final" /\ Finish(net)
            /\ UNCHANGED <<votes, end, reply, c, toggles, touches>>

(* await poll.end() *)
StartEnd == /\ end = "no" /\ end' = "sent"
            /\ UNCHANGED <<votes, phase, net, reply, c, toggles, touches>>
HandleEnd ==
  /\ end = "sent"
  /\ IF phase = "open"
     THEN /\ end' = "handled"
          /\ \/ phase' = "ended" /\ net' = net
             \/ phase' = "final" /\ Finish(net)
          /\ reply' = [by |-> Count, final |-> phase' = "final"]
     ELSE end' = "over" /\ UNCHANGED <<phase, net, reply>>  \* an error: it has ended already
  /\ UNCHANGED <<votes, c, toggles, touches>>
(* Poll._update *)
ReplyEnd ==
  /\ end = "handled" /\ end' = "over"
  /\ c' = IF "LateEndReply" \notin Fixed THEN [count |-> reply.by, final |-> reply.final, winner |-> FALSE]
          ELSE IF c.final /\ ~reply.final THEN c
          ELSE [c EXCEPT !.count = reply.by, !.final = reply.final]
  /\ UNCHANGED <<votes, phase, net, reply, toggles, touches>>

-----------------------------------------------------------------------------
(* parse_message_poll_vote_add and _remove *)
OnVote(e) ==
  IF \/ e.user = "unknown" /\ "UncachedVoter" \notin Fixed
     \/ c.final /\ "FinalIgnored" \in Fixed /\ "VotesAfterTheEnd" \notin Break
  THEN c ELSE [c EXCEPT !.count = @ + e.by]
(* parse_message_update. An answer without votes isn't listed in the counts. *)
OnUpdate(e) ==
  IF "FinalIgnored" \notin Fixed THEN c
  ELSE IF e.by = None THEN (IF "MissingIsZero" \in Break THEN [c EXCEPT !.count = 0, !.final = FALSE] ELSE c)
  ELSE IF c.final /\ ~e.final /\ "OldUpdateAfterTheEnd" \notin Break THEN c
  ELSE [count  |-> IF e.by = 0 /\ "UnlistedKept" \in Break THEN c.count ELSE e.by,
        final  |-> e.final,
        winner |-> c.winner /\ "WinnerForgotten" \notin Break]
(* Message.__init__ of the result message, _update_poll_results *)
OnResult(e) == [c EXCEPT !.count = e.by, !.winner = TRUE]

Arrive ==
  \E i \in 1..Len(net) :
    /\ \/ i = 1 \/ "EventsOvertake" \in Break
       \/ (Overtake /\ \A j \in 1..(i - 1) : net[j].kind # net[i].kind)
    /\ net' = SubSeq(net, 1, i - 1) \o SubSeq(net, i + 1, Len(net))
    /\ c' = CASE net[i].kind = "vote" -> OnVote(net[i])
              [] net[i].kind = "update" -> OnUpdate(net[i])
              [] net[i].kind = "result" -> OnResult(net[i])
    /\ UNCHANGED <<votes, phase, end, reply, toggles, touches>>

Next == \/ \E u \in Users : Toggle(u)
        \/ Touch \/ Expire \/ Finalize \/ StartEnd \/ HandleEnd \/ ReplyEnd \/ Arrive
Spec == /\ Init /\ [][Next]_vars
        /\ WF_vars(Arrive) /\ WF_vars(HandleEnd) /\ WF_vars(ReplyEnd) /\ WF_vars(Finalize)

-----------------------------------------------------------------------------
Quiet == net = <<>> /\ end # "handled"
Right == c.final /\ c.count = Count /\ c.winner

(* When all has arrived, the cached poll has the exact final result. *)
FinalResult == Quiet /\ phase = "final" => Right
(* While it runs: the count is the number of votes, if events keep their order. *)
RunningCount == Quiet /\ phase = "open" => c.count = Count
(* Not true: between the end and the final result, a vote counts twice if the reply to the
   end has it already, and its event comes later. *)
EndedCount == Quiet /\ phase = "ended" /\ end = "over" => c.count = Count
(* A finished poll doesn't change any more. *)
StaysFinal == [][c.final => c'.final /\ c'.count = c.count /\ (c.winner => c'.winner)]_c
(* A poll that ends gets its final result. *)
GetsResult == phase = "ended" ~> Right
=============================================================================
