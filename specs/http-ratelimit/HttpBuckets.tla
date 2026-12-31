----------------------------- MODULE HttpBuckets -----------------------------
(***************************************************************************)
(* The table of rate limit buckets in discord/http.py: which Ratelimit     *)
(* object does a request use, and does that keep the client within the     *)
(* limit?  Models the start of `HTTPClient.request`, the part of it that   *)
(* learns bucket hashes, `get_ratelimit`, `_try_clear_expired_ratelimits`  *)
(* and, in the proposed design, `Ratelimit.merge_into`.                    *)
(*                                                                         *)
(* All routes here share one Discord bucket, as Discord does for some      *)
(* routes of one resource.  "Major" is the channel or guild id: each major *)
(* has its own bucket.  Discord can give the bucket a new hash.  Then two  *)
(* objects can become one although each of them already stands for         *)
(* several.                                                                *)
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
    Renames,    \* how many times Discord may give the bucket a new hash
    Evicts,     \* whether unused objects are removed and requests given up.  FALSE saves states.
    Careless,   \* mistakes a fix could make, see AllMistakes; {} is the proposed design
    Fixed

AllBugs == {"DiscoveryLost", "SharedBucketReplaced", "EvictsLive", "GlobalIgnored"}
AllMistakes == {"KeepDuplicate", "ForgetInFlight", "MoveToTheEnd", "FollowOnce"}
ASSUME Fixed \subseteq AllBugs /\ Careless \subseteq AllMistakes
None == "none"
None429 == -1    \* instead of the number of tokens left: the reply is a 429
Fx(bug) == bug \in Fixed
Min(a, b) == IF a < b THEN a ELSE b

VARIABLES
    req,       \* request -> its local state, see below
    hashes,    \* _bucket_hashes: route -> its hash, 0 = not known
    name,      \* the hash that Discord's replies name now
    table,     \* _buckets: key -> Ratelimit object, 0 = no entry
    obj,       \* Ratelimit object -> its state, see below
    srv,       \* Discord, for each major: used = requests counted in this window,
               \* lost = one of them was given up, and the client can't know that it was counted
    line,      \* the requests that aren't finished, in the order in which they were called
    gate,      \* _global_over.is_set()
    closings,
    seen       \* names of bad events that happened

vars == <<req, hashes, name, table, obj, srv, line, gate, closings, seen>>

\* One request creates at most one object
Objects == 1..Cardinality(Requests)

\* Keys of _buckets: "hash:major" once the hash is known, else "route:major"
HashKey(h, m) == <<"hash", h, m>>
RouteKey(r, m) == <<"route", r, m>>
Hashes == 1..(Renames + 1)
Keys == {HashKey(h, m) : h \in Hashes, m \in Majors} \cup {RouteKey(r, m) : r \in Routes, m \in Majors}

(* Request states (pc)
   new      not called yet
   gate     has its Ratelimit object, waits for the global gate, isn't counted
            by the object yet
   wait     in the object's queue
   sent     holds a token, Discord hasn't handled it yet
   answered Discord has sent its reply: left = the tokens left, or None429
   done     finished
   lim      the object that it got at its start.  See `Now` for the one that it uses.
   refused  how many 429s it got.  It goes back into the queue then, before those that got fewer.
   hash     what the client took for the route's hash when the request started, or 0
   named    the hash that its reply names
   blind    it was on its way together with a request whose route didn't know the hash, see Sent

   Object: by    = the route that created it, None = not created yet;  major
           limit, rem, out, pend, unsure, quota = as in the class
           into  = `merged_into`, 0 = None
           idle  = `acquire` was last called 300 s ago or longer;
           live  = `expires` is in the future: the tokens used still count
           told  = it has seen a window before, so it notices the next one *)
Ended == [pc |-> "done", route |-> None, major |-> None, lim |-> 0, hash |-> 0, named |-> 0, left |-> 0,
          refused |-> 0, blind |-> FALSE]

Holds == {"sent", "answered"}

\* _RatelimitToken.ratelimit: follows `merged_into` to the end.  Mistake: only one step, so whoever
\* uses an object that became another one misses that this one became a third one.
RECURSIVE Now(_, _)
Now(ob, o) == IF ob[o].into = 0 THEN o
              ELSE IF "FollowOnce" \in Careless THEN ob[o].into ELSE Now(ob, ob[o].into)

Using(o) == {q \in Requests : req[q].pc \in Holds \cup {"wait"} /\ Now(obj, req[q].lim) = o}
Busy(rq, ob, o) == \E q \in Requests : rq[q].pc \in Holds \cup {"wait", "gate"} /\ Now(ob, rq[q].lim) = o
Without(seq, q) == SelectSeq(seq, LAMBDA p : p # q)

\* The order of the queue: whoever was refused most often, and then whoever was called first
Most == 2
RECURSIVE Class(_, _, _)
Class(rq, seq, n) == IF n < 0 THEN <<>> ELSE SelectSeq(seq, LAMBDA q : rq[q].refused = n) \o Class(rq, seq, n - 1)
Ordered(rq, ln, set) == Class(rq, SelectSeq(ln, LAMBDA q : q \in set), Most)
Set(seq) == {seq[i] : i \in 1..Len(seq)}
Available(x) == IF x.quota = None429 THEN x.rem ELSE Min(x.rem, x.quota)

\* Ratelimit.is_inactive.  Fixed: a bucket whose window is still open isn't inactive.
Inactive(o) == Evicts /\ obj[o].idle /\ Using(o) = {} /\ obj[o].pend = <<>> /\ (Fx("EvictsLive") => ~obj[o].live)

\* _try_clear_expired_ratelimits.  It runs when the table has 256 entries, which
\* depends on all the other channels, so here it may or may not run.
Evict(tab) == [k \in Keys |-> IF tab[k] # 0 /\ Inactive(tab[k]) THEN 0 ELSE tab[k]]

NewObject == CHOOSE o \in Objects : obj[o].by = None /\ \A p \in Objects : p < o => obj[p].by # None

\* Request q of major m is sent.  `blind`: its token and those of others can exceed the limit,
\* and nobody can know.  That is so for all requests that are on their way together with one
\* whose route doesn't know yet that it shares the bucket, because no Ratelimit object can
\* count them all.
Stranger(rq, m) == \E p \in Requests : rq[p].major = m /\ rq[p].pc \in Holds /\ hashes[rq[p].route] = 0
Sent(rq, q, m) ==
    LET new == hashes[rq[q].route] = 0
    IN [p \in Requests |->
            IF p = q THEN [rq[q] EXCEPT !.pc = "sent", !.blind = new \/ Stranger(rq, m)]
            ELSE IF new /\ rq[p].major = m /\ rq[p].pc = "sent" THEN [rq[p] EXCEPT !.blind = TRUE]
            ELSE rq[p]]

\* `acquire`.  A request that finds a token sends at once.  o: the object that it uses.  ln: `line`.
Acquire(q, rq, ob, o, m, ln) ==
    IF Available(ob[o]) > 0
    THEN /\ req' = Sent(rq, q, m)
         /\ obj' = [ob EXCEPT ![o].rem = @ - 1, ![o].out = @ + 1, ![o].quota = IF @ = None429 THEN @ ELSE @ - 1]
    ELSE /\ req' = [rq EXCEPT ![q].pc = "wait"]
         /\ obj' = [ob EXCEPT ![o].pend = Ordered(rq, ln, Set(@) \cup {q})]

\* HTTPClient.request, up to its first await: pick the object, then wait for the gate.
\* With GlobalIgnored fixed, the gate is checked later, when the object already counts it.
Start(q) ==
    /\ req[q].pc = "new"
    /\ \E r \in Routes, m \in Majors :
        LET key == IF hashes[r] # 0 THEN HashKey(hashes[r], m) ELSE RouteKey(r, m)
            old == table[key]
            o == IF old # 0 THEN old ELSE NewObject
            waits == ~gate /\ ~Fx("GlobalIgnored")
            rq == [req EXCEPT ![q] = [Ended EXCEPT !.pc = "gate", !.route = r, !.major = m, !.lim = o, !.hash = hashes[r]]]
            ob == [obj EXCEPT ![o].by = IF @ = None THEN r ELSE @, ![o].major = m, ![o].idle = waits /\ @]
        IN /\ line' = Append(line, q)
           /\ IF waits THEN req' = rq /\ obj' = ob ELSE Acquire(q, rq, ob, o, m, line')
           /\ IF old # 0 THEN UNCHANGED table
              ELSE \E tab \in {table, Evict(table)} : table' = [tab EXCEPT ![key] = o]
    /\ UNCHANGED <<hashes, name, srv, gate, closings, seen>>

\* The global gate opened: `async with ratelimit`
PassGate(q) ==
    /\ req[q].pc = "gate" /\ gate
    /\ LET o == Now(obj, req[q].lim)
       IN Acquire(q, req, [obj EXCEPT ![o].idle = FALSE], o, req[q].major, line)
    /\ UNCHANGED <<hashes, name, table, srv, line, gate, closings, seen>>

\* Ratelimit._wake: the first in the queue of o is woken, and then looks for a token in the object
\* that it uses.  That is always o, except with the mistake "FollowOnce".
Take(q) ==
    /\ \E o \in Objects :
        /\ obj[o].into = 0 /\ Available(obj[o]) > 0 /\ obj[o].pend # <<>> /\ Head(obj[o].pend) = q
        /\ Acquire(q, req, [obj EXCEPT ![o].pend = Tail(@)], Now(obj, req[q].lim), req[q].major, line)
    /\ UNCHANGED <<hashes, name, table, srv, line, gate, closings, seen>>

\* Ratelimit._end_quota: the request that asks takes too long
QuotaOver(o) ==
    /\ obj[o].quota # None429 /\ obj[o].into = 0
    /\ obj' = [obj EXCEPT ![o].quota = None429]
    /\ UNCHANGED <<req, hashes, name, table, srv, line, gate, closings, seen>>

\* Discord handles a request
Handle(q) ==
    /\ req[q].pc = "sent"
    /\ LET m == req[q].major IN
       IF srv[m].used < Limit
       THEN /\ srv' = [srv EXCEPT ![m].used = @ + 1]
            /\ req' = [req EXCEPT ![q].pc = "answered", ![q].left = Limit - srv[m].used - 1, ![q].named = name]
            /\ UNCHANGED seen
       ELSE /\ req' = [req EXCEPT ![q].pc = "answered", ![q].left = None429, ![q].named = name]
            /\ seen' = IF req[q].blind \/ srv[m].lost THEN seen ELSE seen \cup {"429 although the shared bucket was known"}
            /\ UNCHANGED srv
    /\ UNCHANGED <<hashes, name, table, obj, line, gate, closings>>

\* Ratelimit.merge_into(o, win) for two objects that weren't merged yet
Merged(rq, ob, o, win) ==
    IF o = 0 \/ win = 0 \/ o = win \/ "KeepDuplicate" \in Careless THEN ob
    ELSE LET \* Mistake: one queue behind the other
             pend == IF "MoveToTheEnd" \in Careless THEN ob[win].pend \o ob[o].pend
                     ELSE Ordered(rq, line, Set(ob[win].pend) \cup Set(ob[o].pend))
             moved == IF "ForgetInFlight" \in Careless THEN 0 ELSE ob[o].out
         IN [ob EXCEPT ![win].pend = pend, ![win].rem = @ - moved, ![win].out = @ + moved,
                       ![win].idle = @ /\ ob[o].idle,
                       ![o] = [@ EXCEPT !.pend = <<>>, !.into = win, !.live = FALSE, !.quota = None429]]

\* HTTPClient._share_ratelimit: `key` leads to object o, or to the one that is already there
Share(st, key, o) ==
    LET win == IF Fx("SharedBucketReplaced") /\ st.table[key] # 0 THEN st.table[key] ELSE o
        ob == Merged(req, st.obj, o, win)
        there == [st.table EXCEPT ![key] = IF win = 0 THEN @ ELSE win]
    IN [obj |-> ob, table |-> [k \in Keys |-> IF there[k] = o /\ o # 0 /\ ob[o].into # 0 THEN win ELSE there[k]]]

\* Route r learns its hash.  Fixed: that holds for each major, and an object that another
\* route already uses for the same bucket stays.
RECURSIVE Learn(_, _, _, _)
Learn(st, r, h, majors) ==
    IF majors = {} THEN st
    ELSE LET m == CHOOSE x \in majors : TRUE
             first == st.table[RouteKey(r, m)]
             popped == [st EXCEPT !.table = [@ EXCEPT ![RouteKey(r, m)] = IF Fx("DiscoveryLost") THEN 0 ELSE @]]
         IN Learn(Share(popped, HashKey(h, m), first), r, h, majors \ {m})

\* The route's hash has changed.  The key that the request started with leads nowhere from then on,
\* unless another object is there by now.
Change(st, q) ==
    LET o == Now(st.obj, req[q].lim)
        old == HashKey(req[q].hash, req[q].major)
        left == [st EXCEPT !.table = [@ EXCEPT ![old] = IF @ = o THEN 0 ELSE @]]
    IN Share(left, HashKey(req[q].named, req[q].major), o)

\* Ratelimit.update
Update(x, left) ==
    LET own == IF ~x.live /\ x.told THEN Limit - x.out ELSE x.rem + Limit - x.limit
    IN [x EXCEPT !.limit = Limit, !.rem = Min(IF left = None429 THEN 0 ELSE left, own), !.live = TRUE, !.told = TRUE,
                 !.quota = None429, !.unsure = @ \/ left = None429]

\* Ratelimit.reset, and Ratelimit.release.  `unused`: Discord refused the request, so the client's
\* count gets its token back.
Reset(x) == [x EXCEPT !.live = FALSE, !.rem = x.limit - x.out, !.unsure = FALSE,
                      !.quota = IF x.unsure THEN 1 ELSE None429]
Release(x, unused) ==
    LET y == [x EXCEPT !.out = @ - 1, !.rem = IF unused /\ @ < 0 THEN @ + 1 ELSE @]
    IN IF y.rem <= 0 /\ ~y.live THEN Reset(y) ELSE y

\* HTTPClient.request: a reply with rate limit headers arrives.  It opens a window and may teach
\* the route its hash, or a new one.  After a 429 the request goes back into the queue.
Answer(q) ==
    /\ req[q].pc = "answered"
    /\ LET r == req[q].route
           learns == req[q].hash = 0 /\ hashes[r] = 0
           changes == req[q].hash # 0 /\ req[q].hash # req[q].named
           old == [obj |-> obj, table |-> table]
           new == IF learns THEN Learn(old, r, req[q].named, IF Fx("DiscoveryLost") THEN Majors ELSE {req[q].major})
                  ELSE IF changes THEN Change(old, q) ELSE old
           o == Now(new.obj, req[q].lim)
           refused == req[q].left = None429
           ob == [new.obj EXCEPT ![o] = Release(Update(@, req[q].left), refused)]
       IN /\ hashes' = IF learns \/ changes THEN [hashes EXCEPT ![r] = req[q].named] ELSE hashes
          /\ table' = new.table
          /\ IF refused
             THEN /\ Acquire(q, [req EXCEPT ![q].left = 0, ![q].named = 0, ![q].refused = Min(@ + 1, Most)], ob, o, req[q].major, line)
                  /\ UNCHANGED line
             ELSE /\ obj' = ob /\ req' = [req EXCEPT ![q] = Ended]
                  /\ line' = Without(line, q)
    /\ UNCHANGED <<name, srv, gate, closings, seen>>

\* HTTPClient.request ends without headers: cancelled or failed.  Discord may have
\* counted the request.  If the client doesn't know a window that covers it, it can't tell.
GiveUp(q) ==
    /\ Evicts
    /\ req[q].pc \in {"gate", "wait", "sent", "answered"}
    /\ LET o == Now(obj, req[q].lim)
           m == req[q].major
           covered == obj[o].live /\ hashes[req[q].route] # 0
           lost == [srv EXCEPT ![m].lost = @ \/ ~covered]
       IN /\ req' = [req EXCEPT ![q] = Ended]
          /\ line' = Without(line, q)
          /\ obj' = CASE req[q].pc = "wait" -> [p \in Objects |-> [obj[p] EXCEPT !.pend = Without(@, q)]]
                      [] req[q].pc = "gate" -> obj
                      [] OTHER -> [obj EXCEPT ![o] = Release(@, FALSE)]
          /\ \/ req[q].pc # "answered" /\ UNCHANGED srv
             \/ req[q].pc = "answered" /\ srv' = (IF req[q].left = None429 THEN srv ELSE lost)
             \/ req[q].pc = "sent" /\ srv[m].used < Limit /\ srv' = [lost EXCEPT ![m].used = @ + 1]
    /\ UNCHANGED <<hashes, name, table, gate, closings, seen>>

\* The window of a major's bucket ends.  The new window counts all that are on their way, so what
\* happened in the last one is no excuse any more.
WindowEnds(m) ==
    /\ srv[m].used > 0
    /\ \A q \in Requests : req[q].major = m => req[q].pc # "answered"
    /\ srv' = [srv EXCEPT ![m] = [used |-> 0, lost |-> FALSE]]
    /\ obj' = [o \in Objects |-> IF obj[o].major = m /\ obj[o].live THEN Reset(obj[o]) ELSE obj[o]]
    /\ req' = [q \in Requests |-> IF req[q].major = m /\ req[q].pc = "sent"
                                  THEN [req[q] EXCEPT !.blind = Stranger(req, m)] ELSE req[q]]
    /\ UNCHANGED <<hashes, name, table, line, gate, closings, seen>>

\* 300 s pass since the last `acquire`.  A window can be longer than that:
\* renaming a channel is limited to 2 per 600 s.
GoIdle(o) ==
    /\ Evicts /\ obj[o].by # None /\ ~obj[o].idle
    /\ obj' = [obj EXCEPT ![o].idle = TRUE]
    /\ UNCHANGED <<req, hashes, name, table, srv, line, gate, closings, seen>>

\* Discord gives the bucket a new hash.  Its tokens stay as they are.
Rename == /\ name <= Renames /\ name' = name + 1
          /\ UNCHANGED <<req, hashes, table, obj, srv, line, gate, closings, seen>>

GateCloses == /\ gate /\ closings > 0 /\ gate' = FALSE /\ closings' = closings - 1
              /\ UNCHANGED <<req, hashes, name, table, obj, srv, line, seen>>
GateOpens  == /\ ~gate /\ gate' = TRUE /\ UNCHANGED <<req, hashes, name, table, obj, srv, line, closings, seen>>

Init ==
    /\ req = [q \in Requests |-> [Ended EXCEPT !.pc = "new"]]
    /\ hashes = [r \in Routes |-> 0] /\ name = 1
    /\ table = [k \in Keys |-> 0]
    /\ obj = [o \in Objects |-> [by |-> None, major |-> None, limit |-> 1, rem |-> 1, out |-> 0, pend |-> <<>>,
                                 into |-> 0, unsure |-> FALSE, quota |-> None429, idle |-> FALSE, live |-> FALSE, told |-> FALSE]]
    /\ srv = [m \in Majors |-> [used |-> 0, lost |-> FALSE]]
    /\ line = <<>>
    /\ gate = TRUE /\ closings = Closings /\ seen = {}

Next == \/ \E q \in Requests : Start(q) \/ PassGate(q) \/ Take(q) \/ Handle(q) \/ Answer(q) \/ GiveUp(q)
        \/ \E o \in Objects : GoIdle(o) \/ QuotaOver(o)
        \/ \E m \in Majors : WindowEnds(m)
        \/ Rename \/ GateCloses \/ GateOpens

\* No behavior goes on forever: the requests are finite, and each window serves one of them.  So
\* `NobodyIsStranded` is enough to show that every request ends.
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Properties *)

TypeOK ==
    /\ \A k \in Keys : table[k] = 0 \/ obj[table[k]].by # None
    /\ \A q \in Requests : req[q].pc \notin {"new", "done"} => req[q].lim \in Objects
    /\ \A o \in Objects : obj[o].rem + obj[o].out <= obj[o].limit
    \* only objects in use are in the table, and each waiting request is in one queue
    /\ \A k \in Keys : table[k] # 0 => obj[table[k]].into = 0
    /\ \A q \in Requests : Cardinality({o \in Objects : q \in Set(obj[o].pend)}) = IF req[q].pc = "wait" THEN 1 ELSE 0

\* `outgoing` is exactly the number of requests that use the object and hold a token: none leaks
TokensAreReturned == \A o \in Objects : obj[o].into = 0 =>
    obj[o].out = Cardinality({q \in Requests : req[q].pc \in Holds /\ Now(obj, req[q].lim) = o})

\* If nothing is on its way and no window is open, then nobody waits, or somebody can go
NobodyIsStranded ==
    \/ \E q \in Requests : req[q].pc \in Holds \cup {"gate"}
    \/ \E m \in Majors : srv[m].used > 0
    \/ \E o \in Objects : obj[o].into = 0 /\ obj[o].pend # <<>> /\ (obj[o].rem > 0 \/ obj[o].quota # None429)
    \/ \A q \in Requests : req[q].pc # "wait"

Active(q) == req[q].pc \notin {"new", "done"}

\* Requests of one bucket use one Ratelimit object.  There can be another one only as long as
\* the route of one of them doesn't know its hash.
OneLimiter == \A p, q \in Requests :
    Active(p) /\ Active(q) /\ req[p].major = req[q].major /\ Now(obj, req[p].lim) # Now(obj, req[q].lim)
    => req[p].route # req[q].route /\ (hashes[req[p].route] = 0 \/ hashes[req[q].route] = 0)

\* A 429 is only possible while somebody uses the bucket who doesn't know its hash
No429OnceShared == seen = {}

\* Whoever was refused most often is next, and then whoever was called first, also when two queues
\* become one
FairQueue == \A o \in Objects : obj[o].pend = Ordered(req, line, Set(obj[o].pend))

\* The object that a route and a major use changes only if nobody uses the old one, and if it
\* knows of no used tokens
Uses(tab, known, r, m) == tab[IF known[r] # 0 THEN HashKey(known[r], m) ELSE RouteKey(r, m)]
NothingForgotten == [][\A r \in Routes, m \in Majors :
    LET o == Uses(table, hashes, r, m)
    IN (o # 0 /\ Uses(table', hashes', r, m) # o) => ~Busy(req', obj', o) /\ (~obj[o].live \/ obj'[o].into # 0)]_vars

Symmetry == Permutations(Requests) \cup Permutations(Routes) \cup Permutations(Majors)
=============================================================================
