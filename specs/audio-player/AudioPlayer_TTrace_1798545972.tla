---- MODULE AudioPlayer_TTrace_1798545972 ----
EXTENDS Sequences, TLCExt, Toolbox, AudioPlayer, Naturals, TLC

_expression ==
    LET AudioPlayer_TEExpression == INSTANCE AudioPlayer_TEExpression
    IN AudioPlayer_TEExpression!expression
----

_trace ==
    LET AudioPlayer_TETrace == INSTANCE AudioPlayer_TETrace
    IN AudioPlayer_TETrace!trace
----

_inv ==
    ~(
        TLCGet("level") = Len(_TETrace)
        /\
        slotLock = (0)
        /\
        conn = ("closed")
        /\
        drops = (1)
        /\
        speaking = (TRUE)
        /\
        bad = ({})
        /\
        calls = (1)
        /\
        cl = ((Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]))
        /\
        srcs = (<<"cleaned", "owned", "unused">>)
        /\
        slot = (1)
        /\
        pl = (<<[pc |-> "dead", end |-> FALSE, res |-> TRUE, src |-> 2, rd |-> 1, lock |-> 0, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>)
        /\
        encoder = (TRUE)
    )
----

_init ==
    /\ bad = _TETrace[1].bad
    /\ encoder = _TETrace[1].encoder
    /\ conn = _TETrace[1].conn
    /\ slotLock = _TETrace[1].slotLock
    /\ cl = _TETrace[1].cl
    /\ pl = _TETrace[1].pl
    /\ slot = _TETrace[1].slot
    /\ drops = _TETrace[1].drops
    /\ srcs = _TETrace[1].srcs
    /\ speaking = _TETrace[1].speaking
    /\ calls = _TETrace[1].calls
----

_next ==
    /\ \E i,j \in DOMAIN _TETrace:
        /\ \/ /\ j = i + 1
              /\ i = TLCGet("level")
        /\ bad  = _TETrace[i].bad
        /\ bad' = _TETrace[j].bad
        /\ encoder  = _TETrace[i].encoder
        /\ encoder' = _TETrace[j].encoder
        /\ conn  = _TETrace[i].conn
        /\ conn' = _TETrace[j].conn
        /\ slotLock  = _TETrace[i].slotLock
        /\ slotLock' = _TETrace[j].slotLock
        /\ cl  = _TETrace[i].cl
        /\ cl' = _TETrace[j].cl
        /\ pl  = _TETrace[i].pl
        /\ pl' = _TETrace[j].pl
        /\ slot  = _TETrace[i].slot
        /\ slot' = _TETrace[j].slot
        /\ drops  = _TETrace[i].drops
        /\ drops' = _TETrace[j].drops
        /\ srcs  = _TETrace[i].srcs
        /\ srcs' = _TETrace[j].srcs
        /\ speaking  = _TETrace[i].speaking
        /\ speaking' = _TETrace[j].speaking
        /\ calls  = _TETrace[i].calls
        /\ calls' = _TETrace[j].calls

\* Uncomment the ASSUME below to write the states of the error trace
\* to the given file in Json format. Note that you can pass any tuple
\* to `JsonSerialize`. For example, a sub-sequence of _TETrace.
    \* ASSUME
    \*     LET J == INSTANCE Json
    \*         IN J!JsonSerialize("AudioPlayer_TTrace_1798545972.json", _TETrace)

=============================================================================

 Note that you can extract this module `AudioPlayer_TEExpression`
  to a dedicated file to reuse `expression` (the module in the 
  dedicated `AudioPlayer_TEExpression.tla` file takes precedence 
  over the module `AudioPlayer_TEExpression` below).

---- MODULE AudioPlayer_TEExpression ----
EXTENDS Sequences, TLCExt, Toolbox, AudioPlayer, Naturals, TLC

expression == 
    [
        \* To hide variables of the `AudioPlayer` spec from the error trace,
        \* remove the variables below.  The trace will be written in the order
        \* of the fields of this record.
        bad |-> bad
        ,encoder |-> encoder
        ,conn |-> conn
        ,slotLock |-> slotLock
        ,cl |-> cl
        ,pl |-> pl
        ,slot |-> slot
        ,drops |-> drops
        ,srcs |-> srcs
        ,speaking |-> speaking
        ,calls |-> calls
        
        \* Put additional constant-, state-, and action-level expressions here:
        \* ,_stateNumber |-> _TEPosition
        \* ,_badUnchanged |-> bad = bad'
        
        \* Format the `bad` variable as Json value.
        \* ,_badJson |->
        \*     LET J == INSTANCE Json
        \*     IN J!ToJson(bad)
        
        \* Lastly, you may build expressions over arbitrary sets of states by
        \* leveraging the _TETrace operator.  For example, this is how to
        \* count the number of times a spec variable changed up to the current
        \* state in the trace.
        \* ,_badModCount |->
        \*     LET F[s \in DOMAIN _TETrace] ==
        \*         IF s = 1 THEN 0
        \*         ELSE IF _TETrace[s].bad # _TETrace[s-1].bad
        \*             THEN 1 + F[s-1] ELSE F[s-1]
        \*     IN F[_TEPosition - 1]
    ]

=============================================================================



Parsing and semantic processing can take forever if the trace below is long.
 In this case, it is advised to uncomment the module below to deserialize the
 trace from a generated binary file.

\*
\*---- MODULE AudioPlayer_TETrace ----
\*EXTENDS IOUtils, AudioPlayer, TLC
\*
\*trace == IODeserialize("AudioPlayer_TTrace_1798545972.bin", TRUE)
\*
\*=============================================================================
\*

---- MODULE AudioPlayer_TETrace ----
EXTENDS AudioPlayer, TLC

trace == 
    <<
    ([slotLock |-> 0,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 3,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"unused", "unused", "unused">>,slot |-> 0,pl |-> <<[pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Loop,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "play", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"unused", "unused", "unused">>,slot |-> 0,pl |-> <<[pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Loop,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "play_slot", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"unused", "unused", "unused">>,slot |-> 0,pl |-> <<[pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Loop,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "play_make", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"unused", "unused", "unused">>,slot |-> 0,pl |-> <<[pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Loop,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "play_set", obj |-> 1] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 0,pl |-> <<[pc |-> "new", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Loop,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "play_start", obj |-> 1] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "new", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> 0,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 2,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "start", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "start", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap_load", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "start", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> FALSE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap_lock", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "start", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap_lock", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "top", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "top", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "up",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "idle", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "paused?", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "paused?", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "read", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 0, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "reading", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "frame", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> TRUE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "connwaiting", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "connwait", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "timedout", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "fin", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "after", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"owned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "clean", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> Worker,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "swap_source", obj |-> 1] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"cleaned", "unused", "unused">>,slot |-> 1,pl |-> <<[pc |-> "dead", end |-> FALSE, res |-> TRUE, src |-> 1, rd |-> 1, lock |-> Worker, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> FALSE]),
    ([slotLock |-> 0,conn |-> "closed",drops |-> 1,speaking |-> TRUE,bad |-> {},calls |-> 1,cl |-> (Loop :> [pc |-> "close", obj |-> 0] @@ Worker :> [pc |-> "idle", obj |-> 0] @@ 1 :> [pc |-> "idle", obj |-> 0] @@ 2 :> [pc |-> "idle", obj |-> 0]),srcs |-> <<"cleaned", "owned", "unused">>,slot |-> 1,pl |-> <<[pc |-> "dead", end |-> FALSE, res |-> TRUE, src |-> 2, rd |-> 1, lock |-> 0, lost |-> FALSE, fresh |-> TRUE, seen |-> FALSE, want |-> FALSE], [pc |-> "unused", end |-> FALSE, res |-> TRUE, src |-> 0, rd |-> 0, lock |-> 0, lost |-> FALSE, fresh |-> FALSE, seen |-> FALSE, want |-> FALSE]>>,encoder |-> TRUE])
    >>
----


=============================================================================

---- CONFIG AudioPlayer_TTrace_1798545972 ----
CONSTANTS
    Fixed = { "PlayWhilePaused" , "UnlockedSlot" , "UnlockedPlayer" , "OverlappingSends" , "SwapUnpauses" , "LostSwap" , "MixedFormats" , "NoEncoder" , "ReconnectWait" , "MissedReconnect" , "StuckRead" , "PaceRace" }
    Players = { 1 , 2 }
    Sources = { 1 , 2 , 3 }
    Opus = { 1 , 4 }
    Calls = 3
    Drops = 1
    Loop = Loop
    Worker = Worker
    Loop = Loop
    Worker = Worker

INVARIANT
    _inv

CHECK_DEADLOCK
    \* CHECK_DEADLOCK off because of PROPERTY or INVARIANT above.
    FALSE

INIT
    _init

NEXT
    _next

CONSTANT
    _TETrace <- _trace

ALIAS
    _expression
=============================================================================
\* Generated on Tue Dec 29 04:06:26 PST 2026