# temporary generator, removed before commit
BUGS="CancelLoad CancelUnload CancelReload SwallowedCancel RollbackRemnants RollbackNewCode SubmodulesKept Overlap AddCogRace StaleSnapshot NestedStrip GroupLeak GroupNotRemoved InjectNoUndo RemoveByName StickyGuild".split()
INITS='{{}, {"A"}, {"B"}, {"A", "N"}}'
INV="AllOrNothing CogAllOrNothing LastSuccessWins HooksPaired OthersUntouched RunsOwnCode CancelHonoured".split()
def cfg(name,fixed,ops='AllOps',tasks=2,faults=1,cancels=1,inits=INITS,foreign='{"no", "hyb", "app2"}',design='reject',hang=0,inv=INV,props=("EveryoneFinishes","Recoverable"),head=''):
    s=(f"\\* {head}\n" if head else '')+"SPECIFICATION FairSpec\nCHECK_DEADLOCK FALSE\nCONSTANTS\n"
    s+="  Tasks = {%s}\n"%', '.join(map(str,range(1,tasks+1)))
    s+=f"  Ops <- {ops}\n"
    s+=f"  InitLoaded = {inits}\n  InitForeign = {foreign}\n  MaxFaults = {faults}\n  MaxCancels = {cancels}\n"
    s+="  Fixed = {%s}\n"%', '.join('"%s"'%b for b in fixed)
    s+=f'  Design = "{design}"\n  Hang = {hang}\n  defaultInitValue = defaultInitValue\n'
    if inv: s+="INVARIANTS\n"+''.join(f"  {i}\n" for i in inv)
    if props: s+="PROPERTIES\n"+''.join(f"  {i}\n" for i in props)
    open(name+'.cfg','w',newline='\n').write(s)
if __name__=='__main__':
    cfg('ExtensionLifecycle',BUGS,head='Every bug fixed. Expect no error.')
    cfg('Small',BUGS,ops='OpsOnA',tasks=1,faults=2,cancels=2)
    cfg('AsWritten',[],head='The code as it is. Expect an error.')
    for b in BUGS:
        cfg('Without'+b,[x for x in BUGS if x!=b],head=f'Every bug fixed except {b}. Expect an error.')
