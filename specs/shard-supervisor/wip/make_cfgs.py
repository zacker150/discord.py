D='specs/shard-supervisor/'
BUGS=dict(LaunchIgnoresClose='P CloseEndsConnect',LaunchRecursion='I NoSelfInflictedStop',ConcurrentConnects='I OneSocketPerShard',StaleEvent='I DisconnectSticks',
BackoffInSupervisor='I NobodyWaitsForAnothersBackoff',SwallowedCancel='P CancelEndsConnect',CancelledCallLosesShard='P ShardsComeBack',ReconnectErrorKillsBot='I NoSelfInflictedStop',
CancelledCloseStopsHalfway='P CloseEndsConnect',CloseStopsOnError='P CloseEndsConnect',SocketOpenedDuringClose='I NothingLeftOpen',QueueStarvation='P ShardsComeBack',ErrorAfterClose='I NoSelfInflictedStop')
INV='TypeOK BoundsAreEnough OneSocketPerShard OneWorkerPerShard NoSelfInflictedStop DisconnectSticks NobodyWaitsForAnothersBackoff NothingLeftOpen'.split()
PROP='LaunchFinishes ShardsComeBack FatalErrorsEndConnect CancelEndsConnect CloseEndsConnect CloseFinishes UserCallsEnd'.split()
def cfg(name,fixed,inv,prop,comment,users=('u1','u2'),socks=5,work=4,healthy='{1}',shards='{1, 2}',sym=False):
    t=f"\\* {comment}\nSPECIFICATION Spec\nCONSTANTS\n    Shards = {shards}\n    Healthy = {healthy}\n    Users = {{{', '.join(users)}}}\n"
    t+=''.join(f"    {u} = {u}\n" for u in users)
    t+=f"    MaxSock = {socks}\n    MaxWork = {work}\n    MaxDepth = 2\n    Fixed = {{"+','.join(f'\n        "{b}"' for b in fixed)+"}\nCHECK_DEADLOCK FALSE\n"
    if sym: t+="SYMMETRY Symmetry\n"
    if inv: t+="INVARIANTS\n"+''.join(f"    {i}\n" for i in inv)
    if prop: t+="PROPERTIES\n"+''.join(f"    {i}\n" for i in prop)
    open(D+name+'.cfg','w',newline='\n').write(t)
if __name__=='__main__':
    ALL=list(BUGS)
    ONE=dict(shards='{1}')
    S=dict(LaunchIgnoresClose=dict(users=(),**ONE),LaunchRecursion=dict(users=(),**ONE),ConcurrentConnects=dict(users=('u1',),**ONE),
      StaleEvent=ONE,BackoffInSupervisor=dict(users=()),SwallowedCancel=dict(users=(),**ONE),CancelledCallLosesShard=dict(users=('u1',),**ONE),
      ReconnectErrorKillsBot=dict(users=(),**ONE),CancelledCloseStopsHalfway=dict(users=(),**ONE),CloseStopsOnError=dict(users=(),**ONE),
      SocketOpenedDuringClose=dict(users=(),**ONE),QueueStarvation=dict(users=()),ErrorAfterClose=dict(users=('u1',),**ONE))
    cfg('ShardSupervisor',ALL,INV,PROP,'The proposed design: every bug fixed. No error expected.',users=('u1',),socks=3,work=2)
    cfg('OneUserComeBack',ALL,[],['ShardsComeBack','FatalErrorsEndConnect'],'tmp',users=('u1',),socks=3,work=2)
    cfg('TwoUsers',ALL,INV,PROP,'The proposed design, one shard, two user calls. No error expected.',shards='{1}',socks=4,work=2)
    cfg('TwoUsersSafety',ALL,INV,[],'The proposed design, two shards, two user calls, safety only. No error expected.',socks=4,work=2,sym=True)
    cfg('AsWritten',[],INV,PROP,'The code as it is. Must fail.',users=('u1',))
    cfg('Coverage',[],['BoundsAreEnough'],[],'The code as it is, without the properties it violates: shows that every action happens.',users=('u1',),shards='{1}')
    for b,x in BUGS.items():
        k,n=x.split()
        cfg(b,[y for y in ALL if y!=b],[n] if k=='I' else [],[n] if k=='P' else [],f'Every bug fixed except {b}. Must violate {n}.',**S[b])
