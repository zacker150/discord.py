---- MODULE FFmpegSource_TTrace_1798548129 ----
EXTENDS Sequences, TLCExt, Toolbox, Naturals, TLC, FFmpegSource_TEConstants, FFmpegSource

_expression ==
    LET FFmpegSource_TEExpression == INSTANCE FFmpegSource_TEExpression
    IN FFmpegSource_TEExpression!expression
----

_trace ==
    LET FFmpegSource_TETrace == INSTANCE FFmpegSource_TETrace
    IN FFmpegSource_TETrace!trace
----

_prop ==
    ~(([]<>(
            owner = ("done")
            /\
            paused = (FALSE)
            /\
            code = ("failed")
            /\
            bad = ({})
            /\
            in = (0)
            /\
            reader = ("loop")
            /\
            error = (FALSE)
            /\
            piped = (FALSE)
            /\
            out = (0)
            /\
            inOpen = (FALSE)
            /\
            stop = (TRUE)
            /\
            left = (3)
            /\
            stream = ("open")
            /\
            stalled = (FALSE)
            /\
            captured = (TRUE)
            /\
            writer = ("none")
            /\
            text = ("sink")
            /\
            wrapped = (FALSE)
            /\
            cleared = (TRUE)
            /\
            child = ("exited")
    ))/\([]<>(
            owner = ("done")
            /\
            paused = (FALSE)
            /\
            code = ("failed")
            /\
            bad = ({})
            /\
            in = (0)
            /\
            reader = ("read")
            /\
            error = (FALSE)
            /\
            piped = (FALSE)
            /\
            out = (0)
            /\
            inOpen = (FALSE)
            /\
            stop = (TRUE)
            /\
            left = (3)
            /\
            stream = ("open")
            /\
            stalled = (FALSE)
            /\
            captured = (TRUE)
            /\
            writer = ("none")
            /\
            text = ("sink")
            /\
            wrapped = (FALSE)
            /\
            cleared = (TRUE)
            /\
            child = ("exited")
    )))
----

_init ==
    /\ bad = _TETrace[1].bad
    /\ error = _TETrace[1].error
    /\ stalled = _TETrace[1].stalled
    /\ paused = _TETrace[1].paused
    /\ writer = _TETrace[1].writer
    /\ piped = _TETrace[1].piped
    /\ out = _TETrace[1].out
    /\ text = _TETrace[1].text
    /\ inOpen = _TETrace[1].inOpen
    /\ captured = _TETrace[1].captured
    /\ cleared = _TETrace[1].cleared
    /\ stop = _TETrace[1].stop
    /\ code = _TETrace[1].code
    /\ reader = _TETrace[1].reader
    /\ left = _TETrace[1].left
    /\ in = _TETrace[1].in
    /\ wrapped = _TETrace[1].wrapped
    /\ child = _TETrace[1].child
    /\ stream = _TETrace[1].stream
    /\ owner = _TETrace[1].owner
----

_next ==
    /\ \E i,j \in DOMAIN _TETrace:
        /\ \/ /\ j = i + 1
              /\ i = TLCGet("level")
           \/ /\ i = _TTraceLassoEnd
              /\ j = _TTraceLassoStart
        /\ bad  = _TETrace[i].bad
        /\ bad' = _TETrace[j].bad
        /\ error  = _TETrace[i].error
        /\ error' = _TETrace[j].error
        /\ stalled  = _TETrace[i].stalled
        /\ stalled' = _TETrace[j].stalled
        /\ paused  = _TETrace[i].paused
        /\ paused' = _TETrace[j].paused
        /\ writer  = _TETrace[i].writer
        /\ writer' = _TETrace[j].writer
        /\ piped  = _TETrace[i].piped
        /\ piped' = _TETrace[j].piped
        /\ out  = _TETrace[i].out
        /\ out' = _TETrace[j].out
        /\ text  = _TETrace[i].text
        /\ text' = _TETrace[j].text
        /\ inOpen  = _TETrace[i].inOpen
        /\ inOpen' = _TETrace[j].inOpen
        /\ captured  = _TETrace[i].captured
        /\ captured' = _TETrace[j].captured
        /\ cleared  = _TETrace[i].cleared
        /\ cleared' = _TETrace[j].cleared
        /\ stop  = _TETrace[i].stop
        /\ stop' = _TETrace[j].stop
        /\ code  = _TETrace[i].code
        /\ code' = _TETrace[j].code
        /\ reader  = _TETrace[i].reader
        /\ reader' = _TETrace[j].reader
        /\ left  = _TETrace[i].left
        /\ left' = _TETrace[j].left
        /\ in  = _TETrace[i].in
        /\ in' = _TETrace[j].in
        /\ wrapped  = _TETrace[i].wrapped
        /\ wrapped' = _TETrace[j].wrapped
        /\ child  = _TETrace[i].child
        /\ child' = _TETrace[j].child
        /\ stream  = _TETrace[i].stream
        /\ stream' = _TETrace[j].stream
        /\ owner  = _TETrace[i].owner
        /\ owner' = _TETrace[j].owner

\* Uncomment the ASSUME below to write the states of the error trace
\* to the given file in Json format. Note that you can pass any tuple
\* to `JsonSerialize`. For example, a sub-sequence of _TETrace.
    \* ASSUME
    \*     LET J == INSTANCE Json
    \*         IN J!JsonSerialize("FFmpegSource_TTrace_1798548129.json", _TETrace)


_view ==
    <<bad, error, stalled, paused, writer, piped, out, text, inOpen, captured, cleared, stop, code, reader, left, in, wrapped, child, stream, owner, IF TLCGet("level") = _TTraceLassoEnd + 1 THEN _TTraceLassoStart ELSE TLCGet("level")>>
=============================================================================

 Note that you can extract this module `FFmpegSource_TEExpression`
  to a dedicated file to reuse `expression` (the module in the 
  dedicated `FFmpegSource_TEExpression.tla` file takes precedence 
  over the module `FFmpegSource_TEExpression` below).

---- MODULE FFmpegSource_TEExpression ----
EXTENDS Sequences, TLCExt, Toolbox, Naturals, TLC, FFmpegSource_TEConstants, FFmpegSource

expression == 
    [
        \* To hide variables of the `FFmpegSource` spec from the error trace,
        \* remove the variables below.  The trace will be written in the order
        \* of the fields of this record.
        bad |-> bad
        ,error |-> error
        ,stalled |-> stalled
        ,paused |-> paused
        ,writer |-> writer
        ,piped |-> piped
        ,out |-> out
        ,text |-> text
        ,inOpen |-> inOpen
        ,captured |-> captured
        ,cleared |-> cleared
        ,stop |-> stop
        ,code |-> code
        ,reader |-> reader
        ,left |-> left
        ,in |-> in
        ,wrapped |-> wrapped
        ,child |-> child
        ,stream |-> stream
        ,owner |-> owner
        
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
\*---- MODULE FFmpegSource_TETrace ----
\*EXTENDS IOUtils, TLC, FFmpegSource_TEConstants, FFmpegSource
\*
\*trace == IODeserialize("FFmpegSource_TTrace_1798548129.bin", TRUE)
\*
\*=============================================================================
\*

---- MODULE FFmpegSource_TETrace ----
EXTENDS TLC, FFmpegSource_TEConstants, FFmpegSource

trace == 
    <<
    ([owner |-> "loop",paused |-> FALSE,code |-> "none",bad |-> {},in |-> 0,reader |-> "loop",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> FALSE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "none",wrapped |-> FALSE,cleared |-> FALSE,child |-> "running"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "none",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> FALSE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "none",wrapped |-> FALSE,cleared |-> FALSE,child |-> "running"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> FALSE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "pipe",wrapped |-> FALSE,cleared |-> FALSE,child |-> "closing"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> FALSE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "pipe",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "pipe",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "loop",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "loop",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "after",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "killed",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> FALSE,child |-> "exited"]),
    ([owner |-> "done",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "read",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> TRUE,child |-> "exited"]),
    ([owner |-> "done",paused |-> FALSE,code |-> "failed",bad |-> {},in |-> 0,reader |-> "loop",error |-> FALSE,piped |-> FALSE,out |-> 0,inOpen |-> FALSE,stop |-> TRUE,left |-> 3,stream |-> "open",stalled |-> FALSE,captured |-> TRUE,writer |-> "none",text |-> "sink",wrapped |-> FALSE,cleared |-> TRUE,child |-> "exited"])
    >>
----


=============================================================================

---- MODULE FFmpegSource_TEConstants ----
EXTENDS FFmpegSource

CONSTANTS _TTraceLassoStart, _TTraceLassoEnd

=============================================================================

---- CONFIG FFmpegSource_TTrace_1798548129 ----
CONSTANTS
    Fixed = { "StuckRead" , "StreamError" , "HelperOwnsSource" , "WriterCrash" , "ExitRace" , "HiddenError" , "LostStderr" }
    Blocks = 3
_TTraceLassoStart = 10
_TTraceLassoEnd = 11

PROPERTY
    _prop

CHECK_DEADLOCK
    \* CHECK_DEADLOCK off because of PROPERTY or INVARIANT above.
    FALSE

INIT
    _init

NEXT
    _next

VIEW
    _view

CONSTANT
    _TETrace <- _trace

ALIAS
    _expression
=============================================================================
\* Generated on Tue Dec 29 04:42:15 PST 2026