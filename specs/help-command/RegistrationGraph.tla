------------------------- MODULE RegistrationGraph --------------------------
(* HelpRegistration, but TLC prints every state and every step. graph.py reads that. *)
EXTENDS HelpRegistration, TLC

\* `last` and `op` are only for the properties
Place == <<names, called, help, incog, wrapped, check, added, refused, calls>>
\* What a test can see of the library
Seen == <<names["help"], names["play"], called, help, incog, wrapped, check, refused>>

LoggedInit == Init /\ PrintT(ToString(<<"init", Place, FALSE, Seen>>))
LoggedNext == Next /\ PrintT(ToString(<<"step", Place, <<op'[2], op'[1]>>, Place', Seen'>>))
LoggedSpec == LoggedInit /\ [][LoggedNext]_vars
=============================================================================
