import sys
BUGS=["PlayWhilePaused","UnlockedSlot","UnlockedPlayer","OverlappingSends","SwapUnpauses","LostSwap","MixedFormats","NoEncoder","ReconnectWait","AbortedStillPlaying","MissedReconnect","StuckRead","PaceRace"]
INV="TypeOK OneSender NoStaleFrame NoOrphan NoCrash StaysPaused NoLostSwap RightFormat HasEncoder SurvivesReconnect FinishedIsNotPlaying Cleaned SpeakingOff SpeakingOn".split()
LIVE="StopEnds CloseEnds CallsReturn".split()
def cfg(name,left,props=None,calls=3,players=2,sources=3,drops=1):
    inv=[i for i in INV if props is None or i in props]; live=[l for l in LIVE if props is None or l in props]
    left=set(BUGS) if left=="all" else set(left)
    assert left<=set(BUGS)
    s="SPECIFICATION Spec\nCONSTANTS\n    Fixed = {%s}\n"%", ".join('"%s"'%b for b in BUGS if b not in left)
    s+=f"    Players = {{{', '.join(map(str,range(1,players+1)))}}}\n    Sources = {{{', '.join(map(str,range(1,sources+1)))}}}\n    Opus = {{1, 4}}\n    Calls = {calls}\n    Drops = {drops}\n    Loop = Loop\n    Worker = Worker\n"
    if inv: s+="INVARIANTS "+" ".join(inv)+"\n"
    if live: s+="PROPERTIES "+" ".join(live)+"\n"
    s+="CHECK_DEADLOCK FALSE\n"
    open(name+".cfg","w",newline="\n").write(s)
