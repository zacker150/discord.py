import sys; sys.path.insert(0,sys.argv[1]); from gen import *
def but(*names): return [f for f in ALL if f not in names]
# base instances
A=dict(shards=1,guilds=1,callers=2,quer=0,R=2,E=1,C=1,close=True)
Qy=dict(shards=1,guilds=1,callers=1,quer=1,R=2,E=0,C=1,close=True)
R3=dict(shards=1,guilds=1,callers=0,quer=0,R=3,E=1,C=2,close=True)
G2=dict(shards=1,guilds=2,callers=0,quer=0,R=2,E=1,C=1,close=False)
S2=dict(shards=2,guilds=2,callers=0,quer=0,R=3,E=0,C=0,close=False)
S1=dict(shards=1,guilds=1,callers=1,quer=0,R=3,E=1,C=0,close=True,sharded=True)
cfg('ReadyChunking',**A); cfg('Queries',**Qy); cfg('Restarts',**R3); cfg('TwoGuilds',**G2); cfg('TwoShards',**S2); cfg('OneShard',**S1)
L=dict(A,callers=1,E=1,C=0,close=False)
cfg('Liveness',**L,inv=['TypeOK'],prop=PROP)
cfg('LivenessShards',**dict(S2,R=2,guilds=2),inv=['TypeOK'],prop=PROP[:3])
# one per bug
one=dict(callers=0,E=0,C=0,close=False)
B={
 'TaskRef':(dict(R3,E=0,C=0,close=False),'ReadyIsNotEarly'),
 'GatherCancel':(S2,'RestSessionReady'),
 'LateGuild':(dict(R3,R=1,E=0,C=0,close=False),'RestAnnounced'),
 'SendKillsReady':(dict(R3,R=1,E=0,C=0,close=False),'RestClientReady'),
 'SendKillsEvent':(dict(R3,R=1,C=1,close=False),'RestAnnounced'),
 'WrongEvent':(dict(R3,R=1,E=0,C=1,close=False),'GuildEventsAreTrue'),
 'Phantom':(dict(S1,callers=0,E=0,close=False),'CacheMatchesDiscord'),
 'ShardClear':(dict(S1,E=0,close=False),'NoRequestFromOldSession'),
 'OwnedSend':(dict(A,R=1,E=0,C=0,close=False),'RestCallsEnd'),
 'LostWakeup':(dict(A,callers=1,E=0,C=0,close=False),'RestCallsEnd'),
 'NoAnswer':(dict(A,callers=1,R=1,E=0,C=0,close=False),'RestCallsEnd'),
 'Evicted':(dict(A,callers=1,R=1,E=0,close=False),'NoRequestForRemovedGuild'),
 'QueryLeak':(dict(Qy,callers=0,R=1,C=0,close=False),'NoQueryLeft'),
 'Closing':(dict(R3,R=1,E=0,C=0),'NotReadyWhenClosed'),
}
assert set(B)==set(ALL)
for b,(inst,p) in B.items(): cfg('Bug'+b,**inst,fixed=but(b),inv=['TypeOK',p])
cfg('AsWritten',**A,fixed=[]); cfg('AsWrittenShards',**dict(S2,callers=1),fixed=[])
