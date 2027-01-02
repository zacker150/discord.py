------------------------------- MODULE Graph --------------------------------
(* HelpUse, but TLC prints every state and every step. graph.py reads that.  *)
EXTENDS HelpUse, TLC

\* What a test can see of the library
Seen ==
    <<sh.cog, [i \in Uses |-> LET u == use[i] IN
        <<u.pc, IF u.entered THEN u.by ELSE 0, u.pages, u.cogcheck, u.checks, u.before, u.after, u.handled, u.logged,
          IF u.pc = "handler" THEN 0 ELSE u.errcog,
          IF u.kind = "send" /\ u.out = "raised" THEN "ok" ELSE u.out>>]>>

\* The whole state. Not as records, since TLC does not always print their fields in the same order
Place ==
    <<sh.cog, sh.want, sh.copy, sh.handler.shape, sh.handler.by, sh.overridden, sh.hear, sh.flipped, sh.holders, sh.pages, sh.gone,
      [i \in Uses |-> LET u == use[i] IN
        <<u.kind, u.pc, u.cog, u.pinned, u.saved, u.cogcheck, u.checks, u.entered, u.by, u.pages, u.before, u.after, u.ended,
          u.failed, u.handled, u.logged, u.errcog, u.cancelled, u.out>>],
      moves, faults>>

\* Without errors it does not matter who handles them
LoggedInit == Init /\ (MaxFaults = 0 => ~sh.overridden) /\ PrintT(ToString(<<"init", Place, <<sh.overridden, sh.hear>>, Seen>>))
LoggedNext == \E l \in Labels : Do(l) /\ PrintT(ToString(<<"step", Place, l, Place', Seen'>>))
LoggedSpec == LoggedInit /\ [][LoggedNext]_vars
=============================================================================
