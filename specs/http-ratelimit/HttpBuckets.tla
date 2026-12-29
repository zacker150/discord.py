----------------------------- MODULE HttpBuckets -----------------------------
(***************************************************************************)
(* The table of rate limit buckets in discord/http.py: which Ratelimit     *)
(* object does a request use?  Models the start of `HTTPClient.request`,   *)
(* the part of it that learns bucket hashes, `get_ratelimit` and           *)
(* `_try_clear_expired_ratelimits`.                                        *)
(*                                                                         *)
(* All routes here share one Discord bucket hash, as Discord does for      *)
(* some routes of one resource.  "Major" is the channel or guild id: each  *)
(* major has its own bucket.                                               *)
(***************************************************************************)
EXTENDS Integers, FiniteSets, TLC

CONSTANTS
    Requests,   \* calls of HTTPClient.request
    Routes,     \* method + path
    Majors,     \* channel or guild ids
    Closings,   \* how many times the global gate may close
    Fixed

AllBugs == {"DiscoveryLost", "SharedBucketReplaced", "EvictsLive", "GlobalIgnored"}
ASSUME Fixed \subseteq AllBugs
None == "none"
Fx(bug) == bug \in Fixed

VARIABLES
    req,       \* request -> [pc, route, major, lim, knew]
    hashes,    \* _bucket_hashes: the routes whose hash is known
    table,     \* _buckets: key -> Ratelimit object, 0 = no entry
    obj,       \* Ratelimit object -> [by, idle, live], see below
    gate,      \* _global_over.is_set()
    closings

vars == <<req, hashes, table, obj, gate, closings>>

\* One request creates at most one object
Objects == 1..Cardinality(Requests)

\* Keys of _buckets: "hash:major" once the hash is known, else "route:major"
HashKey(m) == <<"hash", m>>
RouteKey(r, m) == <<"route", r, m>>
Keys == {HashKey(m) : m \in Majors} \cup {RouteKey(r, m) : r \in Routes, m \in Majors}

(* Request states (pc)
   new     not called yet
   gate    has its Ratelimit object, waits for the global gate, isn't counted
           by the object yet
   using   waits for a token or holds one: counted in `pending` or `outgoing`
   done    finished

   Object: by   = the route that created it, None = not created yet;
           idle = `acquire` was last called 300 s ago or longer;
           live = `expires` is in the future: the tokens used still count *)
Ended == [pc |-> "done", route |-> None, major |-> None, lim |-> 0, knew |-> FALSE]

Using(o) == {q \in Requests : req[q].lim = o /\ req[q].pc = "using"}

\* Ratelimit.is_inactive.  Fixed: a bucket whose window is still open isn't inactive.
Inactive(o) == obj[o].idle /\ Using(o) = {} /\ (Fx("EvictsLive") => ~obj[o].live)

\* _try_clear_expired_ratelimits.  It runs when the table has 256 entries, which
\* depends on all the other channels, so here it may or may not run.
Evict(tab) == [k \in Keys |-> IF tab[k] # 0 /\ Inactive(tab[k]) THEN 0 ELSE tab[k]]

NewObject == CHOOSE o \in Objects : obj[o].by = None /\ \A p \in Objects : p < o => obj[p].by # None

\* HTTPClient.request, up to its first await: pick the object, then wait for the gate.
\* With GlobalIgnored fixed, the gate is checked later, when the object already counts it.
Start(q) ==
    /\ req[q].pc = "new"
    /\ \E r \in Routes, m \in Majors :
        LET known == r \in hashes
            key == IF known THEN HashKey(m) ELSE RouteKey(r, m)
            \* the fix: a route that just learned its hash keeps the object it had
            old == IF Fx("DiscoveryLost") /\ known /\ table[key] = 0
                   THEN table[RouteKey(r, m)] ELSE table[key]
            waits == ~gate /\ ~Fx("GlobalIgnored")
            Use(o) == req' = [req EXCEPT ![q] = [pc |-> IF waits THEN "gate" ELSE "using",
                                                 route |-> r, major |-> m, lim |-> o, knew |-> known]]
            Touch(o) == [obj EXCEPT ![o] = [by |-> IF @.by = None THEN r ELSE @.by, live |-> @.live,
                                            idle |-> waits /\ @.idle]]
        IN IF old # 0
           THEN /\ Use(old)
                /\ table' = [table EXCEPT ![key] = old]
                /\ obj' = Touch(old)
           ELSE /\ Use(NewObject)
                /\ obj' = Touch(NewObject)
                /\ \E tab \in {table, Evict(table)} : table' = [tab EXCEPT ![key] = NewObject]
    /\ UNCHANGED <<hashes, gate, closings>>

\* The global gate opened: `async with ratelimit`
PassGate(q) ==
    /\ req[q].pc = "gate" /\ gate
    /\ req' = [req EXCEPT ![q].pc = "using"]
    /\ obj' = [obj EXCEPT ![req[q].lim].idle = FALSE]
    /\ UNCHANGED <<hashes, table, gate, closings>>

\* HTTPClient.request: a reply with rate limit headers arrives.  It opens a
\* window and may teach the route its hash.
Answer(q) ==
    /\ req[q].pc = "using"
    /\ LET r == req[q].route
           key == HashKey(req[q].major)
           learns == ~req[q].knew /\ r \notin hashes
       IN /\ hashes' = hashes \cup {r}
          /\ table' = IF learns /\ (Fx("SharedBucketReplaced") => table[key] = 0)
                      THEN [table EXCEPT ![key] = req[q].lim] ELSE table
          /\ obj' = [obj EXCEPT ![req[q].lim].live = TRUE]
    /\ req' = [req EXCEPT ![q] = Ended]
    /\ UNCHANGED <<gate, closings>>

\* HTTPClient.request ends without headers: cancelled or failed
GiveUp(q) ==
    /\ req[q].pc \in {"gate", "using"}
    /\ req' = [req EXCEPT ![q] = Ended]
    /\ UNCHANGED <<hashes, table, obj, gate, closings>>

\* The window of an object ends
WindowEnds(o) ==
    /\ obj[o].live
    /\ obj' = [obj EXCEPT ![o].live = FALSE]
    /\ UNCHANGED <<req, hashes, table, gate, closings>>

\* 300 s pass since the last `acquire`.  A window can be longer than that:
\* renaming a channel is limited to 2 per 600 s.
GoIdle(o) ==
    /\ obj[o].by # None /\ ~obj[o].idle
    /\ obj' = [obj EXCEPT ![o].idle = TRUE]
    /\ UNCHANGED <<req, hashes, table, gate, closings>>

GateCloses == /\ gate /\ closings > 0 /\ gate' = FALSE /\ closings' = closings - 1
              /\ UNCHANGED <<req, hashes, table, obj>>
GateOpens  == /\ ~gate /\ gate' = TRUE /\ UNCHANGED <<req, hashes, table, obj, closings>>

Init ==
    /\ req = [q \in Requests |-> [Ended EXCEPT !.pc = "new"]]
    /\ hashes = {}
    /\ table = [k \in Keys |-> 0]
    /\ obj = [o \in Objects |-> [by |-> None, idle |-> FALSE, live |-> FALSE]]
    /\ gate = TRUE /\ closings = Closings

Next == \/ \E q \in Requests : Start(q) \/ PassGate(q) \/ Answer(q) \/ GiveUp(q)
        \/ \E o \in Objects : WindowEnds(o) \/ GoIdle(o)
        \/ GateCloses \/ GateOpens

\* The gate opens again (that is what HttpRatelimit checks) and replies arrive.
Fairness == WF_vars(GateOpens) /\ \A q \in Requests : WF_vars(PassGate(q)) /\ WF_vars(Answer(q))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

TypeOK == /\ \A k \in Keys : table[k] = 0 \/ obj[table[k]].by # None
          /\ \A q \in Requests : req[q].pc \in {"gate", "using"} => req[q].lim \in Objects

Busy(o) == \E q \in Requests : req[q].lim = o /\ req[q].pc \in {"gate", "using"}

\* A route may have made its own object before it learned that it shares a bucket
\* with another route.  Then the other route's object wins, and requests that
\* already use the first one finish there.
Leftover(o) == \E r \in Routes, m \in Majors :
    LET winner == table[HashKey(m)]
    IN table[RouteKey(r, m)] = o /\ winner \notin {0, o} /\ obj[winner].by # r

\* Requests of one route and one channel use one Ratelimit object
OneLimiter == \A p, q \in Requests :
    ( /\ req[p].pc \in {"gate", "using"} /\ req[q].pc \in {"gate", "using"}
      /\ req[p].route = req[q].route /\ req[p].major = req[q].major
      /\ req[p].lim # req[q].lim )
    => Leftover(req[p].lim) \/ Leftover(req[q].lim)

\* An object that is in use, or that knows about used tokens, stays in the table
NothingForgotten == [][\A k \in Keys :
    LET o == table[k] IN (o # 0 /\ table'[k] # o) => ~Busy(o) /\ ~obj[o].live]_vars

EveryRequestEnds == \A q \in Requests : (req[q].pc # "new") ~> (req[q].pc = "done")

Symmetry == Permutations(Requests) \cup Permutations(Routes) \cup Permutations(Majors)
=============================================================================
