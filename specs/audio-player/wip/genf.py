FB=["StuckRead","StreamError","HelperOwnsSource","WriterCrash","ReaderSpins","ExitRace","HiddenError","LostStderr"]
FI="TypeOK FailureReported MessageQuoted NoCrash".split(); FL="StopEnds SongEnds NothingLeft HelpersEnd".split()
def fcfg(name,left,props=None,blocks=3):
    left=set(FB) if left=="all" else set(left); assert left<=set(FB)
    inv=[i for i in FI if props is None or i in props]; live=[l for l in FL if props is None or l in props]
    s="SPECIFICATION Spec\nCONSTANTS\n    Fixed = {%s}\n    Blocks = %d\n"%(", ".join('"%s"'%b for b in FB if b not in left),blocks)
    if inv: s+="INVARIANTS "+" ".join(inv)+"\n"
    if live: s+="PROPERTIES "+" ".join(live)+"\n"
    open(name+".cfg","w",newline="\n").write(s+"CHECK_DEADLOCK FALSE\n")
fcfg("FFmpegSource",[])
fcfg("FFmpegAsWritten","all")
for n,l,p in [("StuckRead",[],"StopEnds"),("StreamError",[],"SongEnds"),("HelperOwnsSource",[],"NothingLeft"),("WriterCrash",[],"NoCrash"),("ReaderSpins",[],"HelpersEnd"),("ExitRace",[],"FailureReported"),("HiddenError",[],"FailureReported"),("LostStderr",[],"MessageQuoted")]:
    fcfg("FFmpeg-"+n,[n]+l,[p])
