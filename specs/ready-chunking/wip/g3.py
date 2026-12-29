import sys,os; sys.path.insert(0,sys.argv[1]); exec(open(sys.argv[1]+'/g2.py').read().split('# one per bug')[0].split("cfg('ReadyChunking'")[0])
inst={'ReadyIsNotEarly':R3,'OneReadyTask':R3,'CacheMatchesDiscord':S1,'NoRequestFromOldSession':S1,'NoQueryLeft':Qy,'RestSessionReady':S2}
for p in INV[1:]: cfg('x_'+p,**dict(inst.get(p,A)),fixed=[],inv=[p])
one=dict(A,callers=1,E=1,C=0,close=False,R=1)
for p in PROP: cfg('x_'+p,**one,fixed=[],inv=[],prop=[p])
