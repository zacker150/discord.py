ALL="TaskRef GatherCancel LateGuild SendKillsReady SendKillsEvent WrongEvent Phantom ShardClear OwnedSend LostWakeup NoAnswer Evicted QueryLeak Closing".split()
INV="TypeOK GuildEventsAreTrue ReadyIsNotEarly OneReadyTask NotReadyWhenClosed CacheMatchesDiscord NoRequestFromOldSession NoRequestForRemovedGuild NoRequestWithoutSend NoQueryLeft NoOrphan RestClientReady RestSessionReady RestAnnounced RestCallsEnd".split()
PROP="ClientBecomesReady SessionBecomesReady GuildsAreAnnounced CallsEnd".split()
Q=lambda x:'{'+', '.join('"%s"'%i for i in x)+'}'
def cfg(name,shards,guilds,callers,quer,R,E,C,close,sharded=None,fixed=ALL,inv=INV,prop=()):
    sharded = shards==2 if sharded is None else sharded
    s=f'''SPECIFICATION Spec
CHECK_DEADLOCK FALSE
CONSTANTS
    Sharded = {str(sharded).upper()}
    Shards = {Q(['s1','s2'][:shards])}
    Guilds = {Q(['g1','g2'][:guilds])}
    ShardOf <- {'TwoShards' if shards==2 else 'OneShard'}
'''+''.join(f'    c{i} = c{i}\n' for i in range(1,callers+1))+f'''    Callers = {{{', '.join(f'c{i}' for i in range(1,callers+1))}}}
    Queriers = {Q([f'q{i}' for i in range(1,quer+1)])}
    MaxReady = {R}
    MaxEvents = {E}
    MaxChanges = {C}
    CanClose = {str(close).upper()}
    Fixed = {Q(fixed)}
'''
    if inv: s+='INVARIANTS\n'+''.join(f'    {i}\n' for i in inv)
    if prop: s+='PROPERTIES\n'+''.join(f'    {i}\n' for i in prop)
    if callers>1 and not prop: s+='SYMMETRY Interchangeable\n'
    open(name+'.cfg','w',newline='\n').write(s)
