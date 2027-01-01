"""Runs every config with TLC, one after another, and compares the result with the expected one.

usage: python run_all.py <command that runs TLC> [config names...]

A config that should pass also reports the actions that TLC never took.
"""

import pathlib
import re
import shlex
import subprocess
import sys

HERE = pathlib.Path(__file__).parent

# config: (module, the property that TLC must report, or None if it must find no error)
EXPECTED = {
    'ViewStore': ('ViewStore', None),
    'TwoMessages': ('ViewStore', None),
    'Wide': ('ViewStore', None),
    'OldMessages': ('ViewStore', None),
    'Deep': ('ViewStore', None),
    'MoreViews': ('ViewStore', None),
    'ViewLife': ('ViewLife', None),
    'NewEventLoop': ('ViewLife', None),
    'ModalStore': ('ModalStore', None),
    'MoreModals': ('ModalStore', None),
    'ImportedModal': ('ModalStore', None),
    'ImportedModalWaits': ('ModalStore', None),
    'ImportedAndOwn': ('ModalStore', None),
    'FailedForms': ('ModalStore', None),
    'FailedFormsOfOneUser': ('ModalStore', None),
    'AsWritten': ('ViewStore', 'any'),
    'ViewLifeAsWritten': ('ViewLife', 'any'),
    'ModalStoreAsWritten': ('ModalStore', 'any'),
    'EndTakesOthers': ('ViewStore', 'ClickReachesView'),
    'EndTakesOthersUpdates': ('ViewStore', 'ViewFollowsMessage'),
    'EndTakesOthersPersistent': ('ViewStore', 'PersistentViewKept'),
    'EndTakesOthersModal': ('ModalStore', 'SubmissionReachesModal'),
    'EndTakesOthersModalLost': ('ModalStore', 'SubmissionHandled'),
    'OneMessageRemembered': ('ViewStore', 'NothingLeft'),
    'SharedDynamic': ('ViewStore', 'DynamicClickAnswered'),
    'UnguardedEdit': ('ViewStore', 'EditNotUndone'),
    'UnguardedEditOldView': ('ViewStore', 'UpdateHitsShownView'),
    'OverlappingEdits': ('ViewStore', 'EditNotUndone'),
    'CommandReplyUntracked': ('ViewStore', 'LookSettles'),
    'NoMessageId': ('ViewStore', 'ClickReachesView'),
    'NoMessageIdUpdates': ('ViewStore', 'ViewFollowsMessage'),
    'NoMessageIdPersistent': ('ViewStore', 'PersistentViewKept'),
    'LostFormReply': ('ModalStore', 'LostFormReachesModal'),
    'ClosedLoop': ('ViewLife', 'WaitTellsTruth'),
    'ClosedLoopStop': ('ViewLife', 'OverMeansGone'),
    'FailedSubmit': ('ModalStore', 'AnsweredFormEnds'),
    'CancelledWait': ('ViewLife', 'ClickHandled'),
    'CancelledWaitOthers': ('ViewLife', 'WaitTellsTruth'),
    'CancelledWaitTimeout': ('ViewLife', 'TimesOut'),
    'MadeOutsideLoop': ('ViewLife', 'ClickHandled'),
    'MadeOutsideLoopStop': ('ViewLife', 'OverMeansGone'),
    'MadeOutsideLoopWait': ('ViewLife', 'WaitReturns'),
    'MadeOutsideLoopModal': ('ModalStore', 'WaitForThisSend'),
    'MadeOutsideLoopModalWait': ('ModalStore', 'WaitReturns'),
    'TimeoutChange': ('ViewLife', 'OnTime'),
    'TimeoutChangeNever': ('ViewLife', 'TimesOut'),
    'ModalCrossUser': ('ModalStore', 'OnlyOwnUser'),
    'ModalCrossUserEveryone': ('ModalStore', 'OldFormReachesEveryone'),
    'LimitDynamicOnly': ('ViewStore', 'LimitDynamicEnds'),
    'LimitFailedEdit': ('ViewStore', 'LimitFollowsAfterRefusal'),
    'LimitReverseAnswers': ('ViewStore', 'LimitAnyOrder'),
    'LimitTwoForms': ('ModalStore', 'SubmissionReachesModal'),
    'LimitLinkOnly': ('ViewLife', 'LimitLinksTimeOut'),
    'MutantNoRecheck': ('ViewLife', 'NotEarly'),
    'MutantKeepClass': ('ViewStore', 'ClassGoesWithLastView'),
    'MutantThreadCancels': ('ViewLife', 'TimesOut'),
    'MutantNoReuse': ('ModalStore', 'SubmissionReachesModal'),
    'MutantForgetUsers': ('ModalStore', 'SubmissionReachesModal'),
    'MutantNoFinishedCheck': ('ModalStore', 'NothingLeft'),
    'MutantDropTooEarly': ('ModalStore', 'SubmissionReachesModal'),
    'MutantKeepReplaced': ('ModalStore', 'KeptWhileReachable'),
    'MutantOneEntry': ('ModalStore', 'SubmissionReachesModal'),
    'MutantEndUnanswered': ('ModalStore', 'UnansweredChangesNothing'),
}


def judge(name, code, text):
    """Prints what TLC said about a config, and returns whether that was expected."""
    want = EXPECTED[name][1]
    violated = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', text)
    # TLC's exit codes: 0 is no error, 12 a violated invariant, 13 a violated action property or temporal property
    found = violated.group(1) if violated and code in (12, 13) else None
    clean = code == 0 and 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or f'TLC FAILED ({code})')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:25} {result:24} {states[-1] if states else "?":>9} states'
    line += f'  {took[-1] if took else "?"}'
    if clean:
        # The last coverage report counts everything: <Action ...>: new states:all states
        counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)$', text, re.M))
        never = [action for action, count in counts.items() if count == '0']
        line += f'  never taken: {", ".join(never) or "-"}'
    print(line, flush=True)
    if not good:
        print(text[-3000:], flush=True)
    return good


def run(command, name):
    options = ['-noGenerateSpecTE', '-coverage', '1', '-config', f'{name}.cfg', f'{EXPECTED[name][0]}.tla']
    done = subprocess.run(
        shlex.split(command) + options,
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors='replace',
    )
    return done.returncode, done.stdout


if __name__ == '__main__':
    results = [judge(name, *run(sys.argv[1], name)) for name in sys.argv[2:] or EXPECTED]
    sys.exit(not all(results))
