------------------------------- MODULE Graph -------------------------------
(* CommandUpdate, but TLC prints every step that it takes. graph.py reads that. States that differ only in what the    *)
(* properties need are the same one here.                                                                             *)
EXTENDS CommandUpdate, TLC

LoggedInit == Init /\ PrintT(ToString(<<"init", library>>))
LoggedNext == "refused" \notin wrong /\ \E l \in Labels : Do(l) /\ PrintT(ToString(<<"step", l, library, library'>>))
LoggedSpec == LoggedInit /\ [][LoggedNext]_vars
View == <<library, "refused" \in wrong>>
=============================================================================
