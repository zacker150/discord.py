----------------------------- MODULE HttpBuckets -----------------------------
(***************************************************************************)
(* The table of rate limit buckets in discord/http.py: which Ratelimit     *)
(* object does a request use, and does that keep the client within the     *)
(* limit?  Models the start of `HTTPClient.request`, the part of it that   *)
(* learns bucket hashes, `get_ratelimit`, `_try_clear_expired_ratelimits`  *)
(* and, in the proposed design, `Ratelimit.merge_into`.                    *)
(*                                                                         *)
(* All routes here share one Discord bucket hash, as Discord does for      *)
(* some routes of one resource.  "Major" is the channel or guild id: each  *)
(* major has its own bucket.                                               *)
(*                                                                         *)
(* A window has no length here.  It ends at Discord and in the client in   *)
(* the same step, and a reply arrives in the window in which Discord sent  *)
(* it.  HttpRatelimit.tla has late replies and timers.                     *)
(***************************************************************************)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
    Requests,   \* calls of HTTPClient.request
    Routes,     \* method + path
    Majors,     \* channel or guild ids
    Limit,      \* requests Discord allows per window
    Closings,   \* how many times the global gate may close
    Careless,   \* mistakes a fix could make, see AllMistakes; {} is the proposed design
    Fixed

AllBugs == {"DiscoveryLost", "SharedBucketReplaced", "EvictsLive", "GlobalIgnored"}
AllMistakes == {"KeepDuplicate", "ForgetInFlight", "MoveToTheEnd"}
ASSUME Fixed \subseteq AllBugs /\ Careless \subseteq AllMistakes
None == "none"
None429 == -1    \* instead of the number of tokens left: the reply is a 429
Fx(bug) == bug \in Fixed
Min(a, b) == IF a < b THEN a ELSE b

VARIABLES
    req,       \* request -> its local state, see below
    hashes,    \* _bucket_hashes: the routes whose hash is known
    table,     \* _buckets: key -> Ratelimit object, 0 = no entry
    obj,       \* Ratelimit object -> its state, see below
    srv,       \* Discord, for each major: used = requests counted in this window,
               \* lost = one of them was given up, and the client can't know that it was counted
    line,      \* the requests that wait for a token, in the order in which they began to wait
    gate,      \* _global_over.is_set()
    closings,
    seen       \* names of bad events that happened

vars == <<req, hashes, table, obj, srv, line, gate, closings, seen>>

\* One request creates at most one object
Objects == 1..Cardinality(Requests)

\* Keys of _buckets: "hash:major" once the hash is known, else "route:major"
HashKey(m) == <<"hash", m>>
RouteKey(r, m) == <<"route", r, m>>
Keys == {HashKey(m) : m \in Majors} \cup {RouteKey(r, m) : r \in Routes, m \in Majors}

(* Request states (pc)
   new      not called yet
   gate     has its Ratelimit object, waits for the global gate, isn't counted
            by the object yet
   wait     in the object's queue
   sent     holds a token, Discord hasn't handled it yet
   answered Discord has sent its reply: left = the tokens left, or None429
   retry    got a 429, waits for the end of the window with its token in hand
   done     finished
   knew     the route's hash was known when the request started
   blind    it was on its way together with a request whose route didn't know the hash, see Sent

   Object: by    = the route that created it, None = not created yet;  major
           limit, rem, pend = as in the class;  outgoing is counted by Out
           idle  = `acquire` was last called 300 s ago or longer;
           live  = `expires` is in the future: the tokens used still count
           told  = it has seen a window before, so it notices the next one *)
Ended == [pc |-> "done", route |-> None, major |-> None, lim |-> 0, knew |-> FALSE, left |-> 0, blind |-> FALSE]

Holds == {"sent", "answered", "retry"}
Out(rq, o) == Cardinality({q \in Requests : rq[q].lim = o /\ rq[q].pc \in Holds})
Using(o) == {q \in Requests : req[q].lim = o /\ req[q].pc \in Holds \cup {"wait"}}
Busy(rq, o) == \E q \in Requests : rq[q].lim = o /\ rq[q].pc \in Holds \cup {"wait", "gate"}
Without(seq, q) == SelectSeq(seq, LAMBDA p : p # q)

\* Ratelimit.is_inactive.  Fixed: a bucket whose window is still open isn't inactive.
Inactive(o) == obj[o].idle /\ Using(o) = {} /\ (Fx("EvictsLive") => ~obj[o].live)

\* _try_clear_expired_ratelimits.  It runs when the table has 256 entries, which
\* depends on all the other channels, so here it may or may not run.
Evict(tab) == [k \in Keys |-> IF tab[k] # 0 /\ Inactive(tab[k]) THEN 0 ELSE tab[k]]

NewObject == CHOOSE o \in Objects : obj[o].by = None /\ \A p \in Objects : p < o => obj[p].by # None

\* Request q of major m is sent.  `blind`: its token and those of others can exceed the limit,
\* and nobody can know.  That is so for all requests that are on their way together with one
\* whose route doesn't know yet that it shares the bucket, because no Ratelimit object can
\* count them all.
Stranger(rq, m) == \E p \in Requests : rq[p].major = m /\ rq[p].pc \in Holds /\ rq[p].route \notin hashes
Sent(rq, q, m) ==
    LET new == rq[q].route \notin hashes
    IN [p \in Requests |->
            IF p = q THEN [rq[q] EXCEPT !.pc = "sent", !.blind = new \/ Stranger(rq, m)]
            ELSE IF new /\ rq[p].major = m /\ rq[p].pc = "sent" THEN [rq[p] EXCEPT !.blind = TRUE]
            ELSE rq[p]]

\* Ratelimit.acquire.  A request that finds a token sends at once.
Acquire(q, rq, ob, o, m) ==
    IF ob[o].rem > 0
    THEN /\ req' = Sent(rq, q, m)
         /\ obj' = [ob EXCEPT ![o].rem = @ - 1]
         /\ UNCHANGED line
    ELSE /\ req' = [rq EXCEPT ![q].pc = "wait"]
         /\ obj' = [ob EXCEPT ![o].pend = Append(@, q)]
         /\ line' = Append(line, q)

\* HTTPClient.request, up to its first await: pick the object, then wait for the gate.
\* With GlobalIgnored fixed, the gate is checked later, when the object already counts it.
Start(q) ==
    /\ req[q].pc = "new"
    /\ \E r \in Routes, m \in Majors :
        LET known == r \in hashes
            key == IF known THEN HashKey(m) ELSE RouteKey(r, m)
            old == table[key]
            o == IF old # 0 THEN old ELSE NewObject
            waits == ~gate /\ ~Fx("GlobalIgnored")
            rq == [req EXCEPT ![q] = [Ended EXCEPT !.pc = "gate", !.route = r, !.major = m, !.lim = o, !.knew = known]]
            ob == [obj EXCEPT ![o].by = IF @ = None THEN r ELSE @, ![o].major = m, ![o].idle = waits /\ @]
        IN /\ IF waits THEN req' = rq /\ obj' = ob /\ UNCHANGED line
              ELSE Acquire(q, rq, ob, o, m)
           /\ IF old # 0 THEN UNCHANGED table
              ELSE \E tab \in {table, Evict(table)} : table' = [tab EXCEPT ![key] = o]
    /\ UNCHANGED <<hashes, srv, gate, closings, seen>>

\* The global gate opened: `async with ratelimit`
PassGate(q) ==
    /\ req[q].pc = "gate" /\ gate
    /\ Acquire(q, req, [obj EXCEPT ![req[q].lim].idle = FALSE], req[q].lim, req[q].major)
    /\ UNCHANGED <<hashes, table, srv, gate, closings, seen>>

\* Ratelimit._wake: the first in the queue gets the token
Take(q) ==
    /\ req[q].pc = "wait"
    /\ LET o == req[q].lim IN
        /\ obj[o].rem > 0 /\ Head(obj[o].pend) = q
        /\ obj' = [obj EXCEPT ![o].rem = @ - 1, ![o].pend = Tail(@)]
    /\ req' = Sent(req, q, req[q].major)
    /\ line' = Without(line, q)
    /\ UNCHANGED <<hashes, table, srv, gate, closings, seen>>

\* Discord handles a request
Handle(q) ==
    /\ req[q].pc = "sent"
    /\ LET m == req[q].major IN
       IF srv[m].used < Limit
       THEN /\ srv' = [srv EXCEPT ![m].used = @ + 1]
            /\ req' = [req EXCEPT ![q].pc = "answered", ![q].left = Limit - srv[m].used - 1]
            /\ UNCHANGED seen
       ELSE /\ req' = [req EXCEPT ![q].pc = "answered", ![q].left = None429]
            /\ seen' = IF req[q].blind \/ srv[m].lost THEN seen ELSE seen \cup {"429 although the shared bucket was known"}
            /\ UNCHANGED srv
    /\ UNCHANGED <<hashes, table, obj, line, gate, closings>>

\* Ratelimit.merge_into(o, win): everything that uses o uses win from now on
Merged(st, o, win) ==
    IF o = 0 \/ win = 0 \/ o = win \/ "KeepDuplicate" \in Careless THEN st
    ELSE LET both == {q \in Requests : \E i \in 1..Len(st.obj[o].pend) : st.obj[o].pend[i] = q}
                     \cup {q \in Requests : \E i \in 1..Len(st.obj[win].pend) : st.obj[win].pend[i] = q}
             \* who has waited longest comes first
             pend == IF "MoveToTheEnd" \in Careless THEN st.obj[win].pend \o st.obj[o].pend
                     ELSE SelectSeq(line, LAMBDA q : q \in both)
             moved == IF "ForgetInFlight" \in Careless THEN 0 ELSE Out(st.req, o)
         IN [req |-> [q \in Requests |-> IF st.req[q].lim = o THEN [st.req[q] EXCEPT !.lim = win] ELSE st.req[q]],
             obj |-> [st.obj EXCEPT ![win].pend = pend, ![win].rem = @ - moved,
                                    ![win].idle = @ /\ st.obj[o].idle, ![o].pend = <<>>]]

\* Route r learns its hash.  Fixed: that holds for each major, and an object that another
\* route already uses for the same bucket stays.
RECURSIVE Learn(_, _, _, _)
Learn(st, tab, r, majors) ==
    IF majors = {} THEN [st |-> st, table |-> tab]
    ELSE LET m == CHOOSE x \in majors : TRUE
             first == tab[RouteKey(r, m)]
             win == IF Fx("SharedBucketReplaced") /\ tab[HashKey(m)] # 0 THEN tab[HashKey(m)] ELSE first
         IN Learn(Merged(st, first, win),
                  [tab EXCEPT ![HashKey(m)] = IF win = 0 THEN @ ELSE win,
                              ![RouteKey(r, m)] = IF Fx("DiscoveryLost") THEN 0 ELSE @],
                  r, majors \ {m})

\* Ratelimit.update
Update(rq, x, o, left) ==
    LET own == IF ~x.live /\ x.told THEN Limit - Out(rq, o) ELSE x.rem + Limit - x.limit
    IN [x EXCEPT !.limit = Limit, !.rem = Min(left, own), !.live = TRUE, !.told = TRUE]

\* Ratelimit.reset, and what is left of __aexit__
Reset(rq, x, o) == [x EXCEPT !.live = FALSE, !.rem = x.limit - Out(rq, o)]
Exit(rq, ob, o) == IF ob[o].rem <= 0 /\ ~ob[o].live THEN [ob EXCEPT ![o] = Reset(rq, @, o)] ELSE ob

\* HTTPClient.request: a reply with rate limit headers arrives.  It opens a
\* window and may teach the route its hash.
Answer(q) ==
    /\ req[q].pc = "answered"
    /\ LET r == req[q].route
           learns == ~req[q].knew /\ r \notin hashes
           new == IF learns THEN Learn([req |-> req, obj |-> obj], table, r,
                                       IF Fx("DiscoveryLost") THEN Majors ELSE {req[q].major})
                  ELSE [st |-> [req |-> req, obj |-> obj], table |-> table]
           o == new.st.req[q].lim
       IN /\ hashes' = hashes \cup {r}
          /\ table' = new.table
          /\ obj' = [new.st.obj EXCEPT ![o] = Update(new.st.req, @, o, IF req[q].left = None429 THEN 0 ELSE req[q].left)]
          /\ req' = [new.st.req EXCEPT ![q] = IF @.left = None429 THEN [@ EXCEPT !.pc = "retry", !.left = 0] ELSE Ended]
    /\ UNCHANGED <<srv, line, gate, closings, seen>>

\* HTTPClient.request ends without headers: cancelled or failed.  Discord may have
\* counted the request.  If the client doesn't know a window that covers it, it can't tell.
GiveUp(q) ==
    /\ req[q].pc \in {"gate", "wait", "sent", "answered"}
    /\ LET o == req[q].lim
           m == req[q].major
           covered == obj[o].live /\ req[q].route \in hashes
           lost == [srv EXCEPT ![m].lost = @ \/ ~covered]
           rq == [req EXCEPT ![q] = Ended]
       IN /\ req' = rq
          /\ IF req[q].pc = "wait"
             THEN obj' = [obj EXCEPT ![o].pend = Without(@, q)] /\ line' = Without(line, q)
             ELSE obj' = (IF req[q].pc = "gate" THEN obj ELSE Exit(rq, obj, o)) /\ UNCHANGED line
          /\ \/ req[q].pc # "answered" /\ UNCHANGED srv
             \/ req[q].pc = "answered" /\ srv' = (IF req[q].left = None429 THEN srv ELSE lost)
             \/ req[q].pc = "sent" /\ srv[m].used < Limit /\ srv' = [lost EXCEPT ![m].used = @ + 1]
    /\ UNCHANGED <<hashes, table, gate, closings, seen>>

\* The window of a major's bucket ends.  Requests that got a 429 are sent again.  The new window
\* counts all that are on their way, so what happened in the last one is no excuse any more.
WindowEnds(m) ==
    /\ srv[m].used > 0
    /\ \A q \in Requests : req[q].major = m => req[q].pc # "answered"
    /\ srv' = [srv EXCEPT ![m] = [used |-> 0, lost |-> FALSE]]
    /\ obj' = [o \in Objects |-> IF obj[o].major = m /\ obj[o].live THEN Reset(req, obj[o], o) ELSE obj[o]]
    /\ req' = [q \in Requests |-> IF req[q].major = m /\ req[q].pc \in {"retry", "sent"}
                                  THEN [req[q] EXCEPT !.pc = "sent", !.blind = Stranger(req, m)] ELSE req[q]]
    /\ UNCHANGED <<hashes, table, line, gate, closings, seen>>

\* 300 s pass since the last `acquire`.  A window can be longer than that:
\* renaming a channel is limited to 2 per 600 s.
GoIdle(o) ==
    /\ obj[o].by # None /\ ~obj[o].idle
    /\ obj' = [obj EXCEPT ![o].idle = TRUE]
    /\ UNCHANGED <<req, hashes, table, srv, line, gate, closings, seen>>

GateCloses == /\ gate /\ closings > 0 /\ gate' = FALSE /\ closings' = closings - 1
              /\ UNCHANGED <<req, hashes, table, obj, srv, line, seen>>
GateOpens  == /\ ~gate /\ gate' = TRUE /\ UNCHANGED <<req, hashes, table, obj, srv, line, closings, seen>>

Init ==
    /\ req = [q \in Requests |-> [Ended EXCEPT !.pc = "new"]]
    /\ hashes = {}
    /\ table = [k \in Keys |-> 0]
    /\ obj = [o \in Objects |-> [by |-> None, major |-> None, limit |-> 1, rem |-> 1, pend |-> <<>>,
                                 idle |-> FALSE, live |-> FALSE, told |-> FALSE]]
    /\ srv = [m \in Majors |-> [used |-> 0, lost |-> FALSE]]
    /\ line = <<>>
    /\ gate = TRUE /\ closings = Closings /\ seen = {}

Next == \/ \E q \in Requests : Start(q) \/ PassGate(q) \/ Take(q) \/ Handle(q) \/ Answer(q) \/ GiveUp(q)
        \/ \E o \in Objects : GoIdle(o)
        \/ \E m \in Majors : WindowEnds(m)
        \/ GateCloses \/ GateOpens

\* That every request ends is checked in HttpRatelimit.tla.  Here is only safety.
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ \A k \in Keys : table[k] = 0 \/ obj[table[k]].by # None
    /\ \A q \in Requests : req[q].pc \notin {"new", "done"} => req[q].lim \in Objects
    \* the queues and the number of tokens fit the requests
    /\ \A o \in Objects : /\ obj[o].rem + Out(req, o) <= obj[o].limit
                          /\ {obj[o].pend[i] : i \in 1..Len(obj[o].pend)} = {q \in Requests : req[q].lim = o /\ req[q].pc = "wait"}

Active(q) == req[q].pc \notin {"new", "done"}

\* Requests of one bucket use one Ratelimit object.  There can be another one only as long as
\* the route of one of them doesn't know its hash.
OneLimiter == \A p, q \in Requests :
    Active(p) /\ Active(q) /\ req[p].major = req[q].major /\ req[p].lim # req[q].lim
    => req[p].route # req[q].route /\ {req[p].route, req[q].route} \ hashes # {}

\* A 429 is only possible while somebody uses the bucket who doesn't know its hash
No429OnceShared == seen = {}

\* Nobody is overtaken in the queue, also when two queues become one
FairQueue == \A o \in Objects : obj[o].pend = SelectSeq(line, LAMBDA q : req[q].lim = o)

\* The object that a route and a major use changes only if nobody uses the old one, and if it
\* knows of no used tokens
Uses(tab, known, r, m) == tab[IF r \in known THEN HashKey(m) ELSE RouteKey(r, m)]
NothingForgotten == [][\A r \in Routes, m \in Majors :
    LET o == Uses(table, hashes, r, m)
    IN (o # 0 /\ Uses(table', hashes', r, m) # o) => ~Busy(req', o) /\ ~obj[o].live]_vars

Symmetry == Permutations(Requests) \cup Permutations(Routes) \cup Permutations(Majors)
=============================================================================
