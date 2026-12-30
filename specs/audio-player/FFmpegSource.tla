----------------------------- MODULE FFmpegSource -----------------------------
(* FFmpegAudio (discord/player.py): one source with its child process, its    *)
(* stdin writer thread, its stderr reader thread, and its owner. The owner is *)
(* the AudioPlayer thread, or a caller who drops the source without playing   *)
(* it to the end. Pipes hold one block. FFmpegPCMAudio and FFmpegOpusAudio    *)
(* read the child's output the same way.                                      *)
EXTENDS Naturals

CONSTANTS
    Fixed,   \* names of the bugs that are fixed
    Blocks   \* the length of the song, in blocks

VARIABLES
    piped,    \* pipe=True: a writer thread copies the user's stream to the child
    captured, \* stderr=<object without fileno>: a reader thread copies stderr to it
    wrapped,  \* the player's source is a PCMVolumeTransformer around this one
    child,    \* "running", "closing" (its pipes are closed, it cannot be reaped yet), "exited"
    code,     \* why it ends: "none", "ok", "failed" (by itself), "killed"
    stalled,  \* the child waits for a dead network stream
    left,     \* blocks the child or the user's stream still has
    stream,   \* the user's stream: "open", "ended" or "raised"
    in,       \* blocks in the stdin pipe
    inOpen,   \* our end of the stdin pipe is open
    out,      \* blocks in the stdout pipe
    text,     \* where ffmpeg's error message is: "none", "pipe", "sink" (the user's object), "error" (our exception)
    owner,    \* where the owner is
    stop,     \* AudioPlayer.stop() was called
    paused,   \* the pause was used up (one is enough: it can last forever)
    cleared,  \* cleanup() has set _process, _stdin, _stdout and _stderr to MISSING
    error,    \* _current_error is set
    writer, reader,
    bad       \* names of things that went wrong

vars == <<piped, captured, wrapped, child, code, stalled, left, stream, in, inOpen, out, text,
          owner, stop, paused, cleared, error, writer, reader, bad>>
config == <<piped, captured, wrapped>>
process == <<child, code, stalled, left, in, inOpen, out>>
threads == <<writer, reader>>

Fix(b) == b \in Fixed
Finished == {"none", "dead", "crashed"}

Init ==
    /\ piped \in BOOLEAN /\ captured \in BOOLEAN /\ wrapped \in BOOLEAN
    /\ child = "running" /\ code = "none" /\ stalled = FALSE
    /\ left = Blocks /\ stream = "open"
    /\ in = 0 /\ inOpen = piped /\ out = 0 /\ text = "none"
    /\ owner = "loop" /\ stop = FALSE /\ paused = FALSE /\ cleared = FALSE /\ error = FALSE
    /\ writer = IF piped THEN "loop" ELSE "none"
    /\ reader = IF captured THEN "loop" ELSE "none"
    /\ bad = {}

------------------------------------------------------------------------------
(* The child process *)

\* It turns one block of input into one block of output, when there is room for it.
ChildWorks ==
    /\ child = "running" /\ ~stalled /\ out = 0
    /\ IF piped THEN in = 1 /\ in' = 0 /\ UNCHANGED left ELSE left > 0 /\ left' = left - 1 /\ UNCHANGED in
    /\ out' = 1
    /\ UNCHANGED <<config, child, code, stalled, stream, inOpen, text, owner, stop, paused, cleared, error, threads, bad>>

\* It has seen the end of its input.
ChildFinishes ==
    /\ child = "running" /\ ~stalled
    /\ IF piped THEN in = 0 /\ ~inOpen ELSE left = 0
    /\ child' = "closing" /\ code' = "ok"
    /\ UNCHANGED <<config, stalled, left, stream, in, inOpen, out, text, owner, stop, paused, cleared, error, threads, bad>>

\* It ends early: normally (say, for `-t 10`), or with a message on stderr and a non-zero code.
ChildQuits ==
    /\ child = "running"
    /\ child' = "closing"
    /\ \/ code' = "ok" /\ UNCHANGED text
       \/ code' = "failed" /\ text' = "pipe"
    /\ UNCHANGED <<config, stalled, left, stream, in, inOpen, out, owner, stop, paused, cleared, error, threads, bad>>

ChildStalls ==
    /\ child = "running" /\ ~piped /\ ~stalled
    /\ stalled' = TRUE
    /\ UNCHANGED <<config, child, code, left, stream, in, inOpen, out, text, owner, stop, paused, cleared, error, threads, bad>>

\* The kernel closes the pipes of an ending process before poll() can see that it ended.
ChildExits ==
    /\ child = "closing"
    /\ child' = "exited"
    /\ UNCHANGED <<config, code, stalled, left, stream, in, inOpen, out, text, owner, stop, paused, cleared, error, threads, bad>>

Kill == IF child = "running" THEN child' = "closing" /\ code' = "killed" ELSE UNCHANGED <<child, code>>

------------------------------------------------------------------------------
(* The owner *)

\* AudioPlayer.stop(), on another thread.
Stop ==
    /\ owner \in {"loop", "read", "paused", "eof"} /\ ~stop
    /\ stop' = TRUE
    /\ UNCHANGED <<config, process, stream, text, owner, paused, cleared, error, threads, bad>>

\* Fix StuckRead: after that, stop() also kills the child, so that read() sees the end of the output.
Interrupt ==
    /\ Fix("StuckRead") /\ stop /\ child = "running"
    /\ Kill
    /\ UNCHANGED <<config, stalled, left, stream, in, inOpen, out, text, owner, stop, paused, cleared, error, threads, bad>>

\* AudioPlayer._do_run: go on, end, or pause for as long as the user likes.
OwnerLoop ==
    /\ owner = "loop"
    /\ owner' = IF stop THEN "after" ELSE "read"
    /\ UNCHANGED <<config, process, stream, text, stop, paused, cleared, error, threads, bad>>

Pause ==
    /\ owner = "loop" /\ ~stop /\ ~paused
    /\ owner' = "paused" /\ paused' = TRUE
    /\ UNCHANGED <<config, process, stream, text, stop, cleared, error, threads, bad>>

Resume ==
    /\ owner = "paused"
    /\ owner' = "loop"
    /\ UNCHANGED <<config, process, stream, text, stop, paused, cleared, error, threads, bad>>

\* The last reference outside the source's own threads goes away: the source was replaced through
\* VoiceClient.source, or play() refused it, or it was never played.
Drop ==
    /\ owner = "loop" /\ ~stop
    /\ owner' = "dropped"
    /\ UNCHANGED <<config, process, stream, text, stop, paused, cleared, error, threads, bad>>

\* read(): a frame, or the end of the output. Otherwise it blocks.
Read ==
    /\ owner = "read"
    /\ IF out = 1 THEN out' = 0 /\ owner' = "loop"
       ELSE child # "running" /\ owner' = "eof" /\ UNCHANGED out
    /\ UNCHANGED <<config, child, code, stalled, left, stream, in, inOpen, text, stop, paused, cleared, error, threads, bad>>

\* read() at the end: _check_process_returncode. poll() says None until the child has exited.
\* Fix ExitRace: wait() for the exit instead. A child without output has nothing else to do, and stop() kills it.
\* The message is quoted if the reader thread has not taken it out of the pipe. That is a known limit (LostStderr).
CheckReturncode ==
    /\ owner = "eof"
    /\ Fix("ExitRace") => child = "exited"
    /\ LET failed == child = "exited" /\ code = "failed"
       IN /\ error' = (error \/ failed)
          /\ IF failed /\ captured
             THEN IF text = "pipe"
                  THEN text' = "error" /\ UNCHANGED bad
                  ELSE UNCHANGED text /\ bad' = bad \cup {"message lost"}
             ELSE UNCHANGED <<text, bad>>
    /\ owner' = "report"
    /\ UNCHANGED <<config, process, stream, stop, paused, cleared, threads>>

\* _do_run at the end of the source: `getattr(self.source, '_current_error', None)`.
\* Fix HiddenError: PCMVolumeTransformer passes its original's error on.
Report ==
    /\ owner = "report"
    /\ owner' = "after"
    /\ LET told == error /\ (~wrapped \/ Fix("HiddenError"))
       IN bad' = IF (code = "failed" \/ stream = "raised") /\ ~stop /\ ~told THEN bad \cup {"failure hidden"} ELSE bad
    /\ UNCHANGED <<config, process, stream, text, stop, paused, cleared, error, threads>>

\* AudioPlayer.run calls `after`, then FFmpegAudio.cleanup: _stopped = True and _kill_process, up to proc.kill().
\* __del__ calls the same cleanup once nothing refers to the source. A running helper thread refers to it: its target
\* is a bound method. Fix HelperOwnsSource: the helpers get the pipes and a weak reference.
CleanupKill ==
    /\ \/ owner = "after"
       \/ owner = "dropped" /\ (Fix("HelperOwnsSource") \/ (writer \in Finished /\ reader \in Finished))
    /\ owner' = "killed"
    /\ Kill
    /\ UNCHANGED <<config, stalled, left, stream, in, inOpen, out, text, stop, paused, cleared, error, threads, bad>>

\* _kill_process: poll(), or communicate() until the child has exited, which also closes stdin. Then cleanup clears
\* the attributes.
CleanupReap ==
    /\ owner = "killed"
    /\ child = "exited"
    /\ inOpen' = FALSE
    /\ cleared' = TRUE
    /\ owner' = "done"
    /\ UNCHANGED <<config, child, code, stalled, left, stream, in, out, text, stop, paused, error, threads, bad>>

------------------------------------------------------------------------------
(* _pipe_writer, on its own thread *)

Writer(pc) == writer' = pc /\ UNCHANGED <<config, child, code, stalled, out, text, owner, stop, paused, cleared, reader>>
\* An attribute that cleanup() has set to MISSING. The fixed helper doesn't go through the source.
Gone == cleared /\ ~Fix("HelperOwnsSource")

\* `while self._process:`
WriterLoop ==
    /\ writer = "loop"
    /\ Writer(IF Gone THEN "dead" ELSE "stream")
    /\ UNCHANGED <<left, stream, in, inOpen, error, bad>>

\* `data = source.read(...)`. An exception ends the thread as it is written, and leaves stdin open.
\* Fix StreamError: keep the exception as _current_error and close stdin.
WriterReads ==
    /\ writer = "stream"
    /\ \/ left > 0 /\ left' = left - 1 /\ Writer("write") /\ UNCHANGED <<stream, error>>
       \/ left = 0 /\ stream' = "ended" /\ Writer("close") /\ UNCHANGED <<left, error>>
       \/ /\ stream' = "raised" /\ UNCHANGED left
          /\ IF Fix("StreamError") THEN Writer("close") /\ error' = TRUE ELSE Writer("dead") /\ UNCHANGED error
    /\ UNCHANGED <<in, inOpen, bad>>

\* `self._stdin.write(data)`: blocks while the pipe is full, and fails once the child or the attribute is gone.
WriterWrites ==
    /\ writer = "write"
    /\ IF Gone \/ child # "running"
       THEN Writer("terminate") /\ UNCHANGED in
       ELSE in = 0 /\ in' = 1 /\ Writer("loop")
    /\ UNCHANGED <<left, stream, inOpen, error, bad>>

\* `except Exception: ... self._process.terminate()`: does nothing to a child that is gone.
\* Fix WriterCrash: nothing the writer does to the pipe or the child can raise out of the thread.
WriterTerminates ==
    /\ writer = "terminate"
    /\ IF Gone /\ ~Fix("WriterCrash") THEN Writer("crashed") /\ bad' = bad \cup {"writer crashed"}
                                      ELSE Writer("dead") /\ UNCHANGED bad
    /\ UNCHANGED <<left, stream, in, inOpen, error>>

\* `self._stdin.close()`: flushes what is buffered, which fails once the child or the attribute is gone.
WriterCloses ==
    /\ writer = "close"
    /\ inOpen' = FALSE
    /\ IF (Gone \/ child # "running") /\ ~Fix("WriterCrash")
       THEN Writer("crashed") /\ bad' = bad \cup {"writer crashed"}
       ELSE Writer("dead") /\ UNCHANGED bad
    /\ UNCHANGED <<left, stream, in, error>>

------------------------------------------------------------------------------
(* _pipe_reader, on its own thread *)

Reader(pc) == reader' = pc /\ UNCHANGED <<config, process, stream, owner, stop, paused, cleared, error, writer, bad>>

\* `while self._process:`
ReaderLoop ==
    /\ reader = "loop"
    /\ Reader(IF Gone THEN "dead" ELSE "read")
    /\ UNCHANGED text

\* `data = self._stderr.read(...)`: blocks until there is a full block or stderr ends. At the end it returns b'', and
\* `if data is None` does not notice. Fix ReaderSpins: `if not data: return`.
ReaderReads ==
    /\ reader = "read"
    /\ IF Gone THEN Reader("dead") /\ UNCHANGED text
       ELSE /\ child # "running"
            /\ IF text = "pipe" THEN text' = "sink" /\ Reader("loop")
               ELSE Reader(IF Fix("ReaderSpins") THEN "dead" ELSE "loop") /\ UNCHANGED text

------------------------------------------------------------------------------

Child == ChildWorks \/ ChildFinishes
Owner == OwnerLoop \/ Read \/ CheckReturncode \/ Report \/ CleanupKill \/ CleanupReap
WriterThread == WriterLoop \/ WriterReads \/ WriterWrites \/ WriterTerminates \/ WriterCloses
ReaderThread == ReaderLoop \/ ReaderReads

Next == \/ Child \/ ChildQuits \/ ChildStalls \/ ChildExits
        \/ Owner \/ Stop \/ Interrupt \/ Pause \/ Resume \/ Drop
        \/ WriterThread \/ ReaderThread

\* Every thread keeps running, a child that has work and room does it, an ending child exits, a stopped player wakes
\* from a pause, and the user's stream answers. Not assumed: that a stall or a pause ends.
Fairness == /\ WF_vars(Child) /\ WF_vars(ChildExits)
            /\ WF_vars(Owner) /\ WF_vars(Interrupt) /\ WF_vars(stop /\ Resume)
            /\ WF_vars(WriterThread) /\ WF_vars(ReaderThread)

Spec == Init /\ [][Next]_vars /\ Fairness

------------------------------------------------------------------------------
(* Safety *)

TypeOK ==
    /\ child \in {"running", "closing", "exited"} /\ code \in {"none", "ok", "failed", "killed"}
    /\ left \in 0..Blocks /\ in \in 0..1 /\ out \in 0..1
    /\ owner \in {"loop", "read", "paused", "eof", "report", "after", "killed", "done", "dropped"}
    /\ writer \in {"none", "loop", "stream", "write", "terminate", "close", "dead", "crashed"}
    /\ reader \in {"none", "loop", "read", "dead"}
\* If the child or the input stream fails and nobody stopped the player, `after` gets the error.
FailureReported == "failure hidden" \notin bad
\* That error quotes what ffmpeg wrote to a captured stderr. This does not hold, and is a known limit.
MessageQuoted == "message lost" \notin bad
\* No helper thread dies of an unhandled exception from the pipe or a cleared attribute.
NoCrash == "writer crashed" \notin bad

(* Liveness *)

\* After stop(), the player's thread cleans up and ends.
StopEnds == stop ~> (owner = "done")
\* A song whose input has ended, or failed, ends, unless it is paused or dropped.
SongEnds == (stream # "open") ~> (owner \in {"paused", "done", "dropped"})
\* Once the owner is done with a source, or has dropped it, no child process and no helper thread is left.
NothingLeft == (owner \in {"done", "dropped"}) ~> (child = "exited" /\ writer \in Finished /\ reader \in Finished)
\* The helper threads end once the child has, also while the player is paused.
HelpersEnd == (child = "exited") ~> (writer \in Finished /\ reader \in Finished)
=============================================================================
