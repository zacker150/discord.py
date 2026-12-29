"""Runs every config, one after another, and compares the result with the expected one.

usage: python run_all.py <path to tlc.py> [config names...]

A config that should pass also reports the actions that TLC never took.
"""

import pathlib
import re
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
    'ModalStore': ('ModalStore', None),
    'MoreModals': ('ModalStore', None),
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
    'CommandReplyUntracked': ('ViewStore', 'LookSettles'),
    'CancelledWait': ('ViewLife', 'ClickHandled'),
    'CancelledWaitOthers': ('ViewLife', 'WaitTellsTruth'),
    'CancelledWaitTimeout': ('ViewLife', 'TimesOut'),
    'MadeOutsideLoop': ('ViewLife', 'ClickHandled'),
    'MadeOutsideLoopStop': ('ViewLife', 'OverMeansGone'),
    'MadeOutsideLoopWait': ('ViewLife', 'WaitReturns'),
    'TimeoutChange': ('ViewLife', 'OnTime'),
    'TimeoutChangeNever': ('ViewLife', 'TimesOut'),
    'ModalCrossUser': ('ModalStore', 'OnlyOwnUser'),
    'ModalCrossUserEveryone': ('ModalStore', 'OldFormReachesEveryone'),
    'LimitDynamicOnly': ('ViewStore', 'LimitDynamicEnds'),
    'LimitFailedEdit': ('ViewStore', 'LimitFollowsAfterRefusal'),
    'LimitLinkOnly': ('ViewLife', 'LimitLinksTimeOut'),
    'MutantNoRecheck': ('ViewLife', 'NotEarly'),
    'MutantKeepClass': ('ViewStore', 'ClassGoesWithLastView'),
    'MutantOneEntry': ('ModalStore', 'NothingLeft'),
}


def run(tlc, name):
    module, want = EXPECTED[name]
    options = ['-coverage', '1'] if want is None else []
    cmd = [sys.executable, tlc, '-noGenerateSpecTE', *options, '-config', f'{name}.cfg', f'{module}.tla']
    text = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True).stdout
    violated = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', text)
    found = violated.group(1) if violated else None
    clean = 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or 'TLC FAILED')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:25} {result:24} {states[-1] if states else "?":>9} states'
    line += f'  {took[-1] if took else "?"}'
    if clean:
        # The last coverage report counts everything: <Action ...>: new states:all states
        counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)$', text, re.M))
        never = [action for action, count in counts.items() if count == '0']
        line += f'  never taken: {", ".join(never) or "-"}'
    return good, line, text


if __name__ == '__main__':
    ok = True
    for name in sys.argv[2:] or EXPECTED:
        good, line, text = run(sys.argv[1], name)
        ok &= good
        print(line, flush=True)
        if not good:
            print(text[-3000:])
    sys.exit(not ok)
