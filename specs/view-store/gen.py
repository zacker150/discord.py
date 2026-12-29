import itertools
VS=['EndTakesOthers','OneMessageRemembered','SharedDynamic','DynamicOnlyNeverEnds','FailedEditUntracks','UnguardedEdit','CommandReplyUntracked','LinkOnlyNeverEnds']
def vs(name, fixed, sym=False, msgs='{m1, m2}', old='{}', views='{v1, v2}', steps=3, faults=1, contents='{{a}, {a, b}, {a, Dyn}, {Dyn}}', live=True, comment='', only=None):
    inv=['TypeOK','ClickReachesView','DynamicClickAnswered','PersistentViewKept','NothingLeft','ViewFollowsMessage']
    props=['EditNotUndone']+(['LookSettles'] if live else [])
    if only:
        inv=[i for i in inv if i in only or i=='TypeOK']; props=[p for p in props if p in only]
    f=f"""\\* {comment}
SPECIFICATION Spec
CONSTANTS
    v1 = v1  v2 = v2  v3 = v3  m1 = m1  m2 = m2  a = a  b = b
    None = None  Dyn = Dyn  NoMsg = NoMsg
    Views = {views}
    Msgs = {msgs}
    OldMsgs = {old}
    Ids = {{a, b}}
    Contents = {contents}
    MaxSteps = {steps}
    MaxFaults = {faults}
    Fixed = {{{', '.join(chr(34)+x+chr(34) for x in fixed)}}}
CHECK_DEADLOCK FALSE
INVARIANTS {' '.join(inv)}
"""
    if sym: f+="SYMMETRY Symmetry\n"
    if props: f+=f"PROPERTIES {' '.join(props)}\n"
    open(name,'w',newline='\n').write(f)


OK='Every bug fixed. TLC must find no error.'
C2='{{a, b}, {a, Dyn}}'; C3='{{a, b}, {a, Dyn}, {Dyn}}'
vs('ViewStore.cfg',VS,steps=3,msgs='{m1}',contents=C2,comment=OK+' One message, liveness included.')
vs('TwoMessages.cfg',VS,steps=2,contents=C3,comment=OK+' Two messages, liveness included.')
vs('Wide.cfg',VS,steps=3,contents=C3,live=False,sym=True,comment=OK+' Two messages, one more step, no liveness.')
vs('OldMessages.cfg',VS,steps=3,msgs='{m1}',old='{m1}',contents=C2,live=False,sym=True,comment=OK+' A message from before the bot started, for persistent views.')
vs('Deep.cfg',VS,steps=4,msgs='{m1}',contents=C2,live=False,sym=True,comment=OK+' One message, four steps.')
vs('MoreViews.cfg',VS,steps=4,msgs='{m1}',views='{v1, v2, v3}',contents=C2,live=False,sym=True,comment=OK+' Three views.')

AW='Nothing fixed: the code as it is. TLC must find an error.'
def without(*b): return [x for x in VS if x not in b]
def B(b): return f'Every bug fixed but {b}. TLC must find an error.'
vs('AsWritten.cfg',[],comment=AW)
vs('EndTakesOthers.cfg',without('EndTakesOthers'),contents=C3,comment=B('EndTakesOthers'),only=['ClickReachesView'],msgs='{m1}')
vs('EndTakesOthersUpdates.cfg',without('EndTakesOthers'),contents='{{a}, {b}}',comment=B('EndTakesOthers')+' The views share no custom_id.',only=['ViewFollowsMessage'],msgs='{m1}')
vs('EndTakesOthersPersistent.cfg',without('EndTakesOthers'),contents=C3,comment=B('EndTakesOthers')+' Persistent views.',only=['PersistentViewKept'],msgs='{m1}',old='{m1}')
vs('OneMessageRemembered.cfg',without('OneMessageRemembered'),contents=C3,comment=B('OneMessageRemembered'),only=['NothingLeft'])
vs('SharedDynamic.cfg',without('SharedDynamic'),contents=C3,comment=B('SharedDynamic'),only=['DynamicClickAnswered'])
vs('DynamicOnlyNeverEnds.cfg',without('DynamicOnlyNeverEnds'),contents=C3,comment=B('DynamicOnlyNeverEnds'),only=['NothingLeft'])
vs('FailedEditUntracks.cfg',without('FailedEditUntracks'),contents=C3,comment=B('FailedEditUntracks'),only=['ViewFollowsMessage'])
vs('UnguardedEdit.cfg',without('UnguardedEdit'),contents=C2,comment=B('UnguardedEdit'),only=['EditNotUndone'],msgs='{m1}')
vs('CommandReplyUntracked.cfg',without('CommandReplyUntracked'),contents='{{a, b}}',comment=B('CommandReplyUntracked'),only=['LookSettles'],msgs='{m1}')

VL=['CancelledWait','MadeOutsideLoop','TimeoutChange','LinkOnlyNeverEnds']
def vl(name, fixed, comment, only=None):
    inv=['ClickHandled','OverMeansGone','WaitTellsTruth','OnTime']; props=['NotEarly','TimesOut','WaitReturns']
    if only: inv=[i for i in inv if i in only]; props=[p for p in props if p in only]
    f=f"""\\* {comment}
SPECIFICATION Spec
CONSTANTS
    None = None  w1 = w1  w2 = w2
    Waiters = {{w1, w2}}
    Timeouts = {{1, 3}}
    MaxSends = 2
    MaxClicks = 2
    MaxSets = 2
    Fixed = {{{', '.join(chr(34)+x+chr(34) for x in fixed)}}}
CHECK_DEADLOCK FALSE
INVARIANTS {' '.join(['TypeOK']+inv)}
"""
    if props: f+=f"PROPERTIES {' '.join(props)}\n"
    open(name,'w',newline='\n').write(f)
MS=['EndTakesOthers','ModalCrossUser']
def ms(name, fixed, comment, only=None):
    inv=['SubmissionReachesModal','OnlyOwnUser','NothingLeft']; props=['SubmissionHandled']
    if only: inv=[i for i in inv if i in only]; props=[p for p in props if p in only]
    f=f"""\\* {comment}
SPECIFICATION Spec
CONSTANTS
    None = None  f1 = f1  f2 = f2  f3 = f3  u1 = u1  u2 = u2
    Modals = {{f1, f2, f3}}
    Users = {{u1, u2}}
    Fixed = {{{', '.join(chr(34)+x+chr(34) for x in fixed)}}}
CHECK_DEADLOCK FALSE
INVARIANTS {' '.join(['TypeOK']+inv)}
"""
    if props: f+=f"PROPERTIES {' '.join(props)}\n"
    open(name,'w',newline='\n').write(f)
vl('ViewLife.cfg',VL,'Every bug fixed. TLC must find no error.')
ms('ModalStore.cfg',MS,'Every bug fixed. TLC must find no error.')

vl('ViewLifeAsWritten.cfg',[],AW)
ms('ModalStoreAsWritten.cfg',[],AW)
def w(l,b): return [x for x in l if x!=b]
vl('CancelledWait.cfg',w(VL,'CancelledWait'),B('CancelledWait'),['ClickHandled'])
vl('CancelledWaitOthers.cfg',w(VL,'CancelledWait'),B('CancelledWait')+' Another task also waits.',['WaitTellsTruth'])
vl('CancelledWaitTimeout.cfg',w(VL,'CancelledWait'),B('CancelledWait')+' The view never times out.',['TimesOut'])
vl('MadeOutsideLoop.cfg',w(VL,'MadeOutsideLoop'),B('MadeOutsideLoop'),['ClickHandled'])
vl('MadeOutsideLoopWait.cfg',w(VL,'MadeOutsideLoop'),B('MadeOutsideLoop')+' wait() after stop() never returns.',['WaitReturns'])
vl('MadeOutsideLoopStop.cfg',w(VL,'MadeOutsideLoop'),B('MadeOutsideLoop')+' stop() before the answer to a send is forgotten.',['OverMeansGone'])
vl('TimeoutChange.cfg',w(VL,'TimeoutChange'),B('TimeoutChange'),['OnTime'])
vl('TimeoutChangeNever.cfg',w(VL,'TimeoutChange'),B('TimeoutChange')+' The view never times out.',['TimesOut'])
vl('LinkOnlyNeverEnds.cfg',w(VL,'LinkOnlyNeverEnds'),B('LinkOnlyNeverEnds'),['TimesOut'])
ms('EndTakesOthersModal.cfg',w(MS,'EndTakesOthers'),B('EndTakesOthers'),['SubmissionReachesModal'])
ms('EndTakesOthersModalLost.cfg',w(MS,'EndTakesOthers'),B('EndTakesOthers')+' A submission is never handled.',['SubmissionHandled'])
ms('ModalCrossUser.cfg',w(MS,'ModalCrossUser'),B('ModalCrossUser'),['OnlyOwnUser'])
