"""Runs every config with TLC, one after another, and compares the result with the expected one.

usage: python run_all.py <command that runs TLC> [config names...]
       python run_all.py --logs FOLDER [config names...]     the same for what TLC wrote with -coverage 1 to NAME.log

A config that should pass also reports the actions that TLC never took.
"""

import pathlib
import re
import shlex
import subprocess
import sys

HERE = pathlib.Path(__file__).parent

# config: the property that TLC must report, or None if it must find no error
EXPECTED = {
    'CommandTranslator': None,
    'Reopen': None,
    'Sync': None,
    'SyncReopen': None,
    'TwoSyncs': None,
    'MoreCalls': None,
    'MoreTranslators': None,
    'MoreFaults': None,
    'Eager': None,
    'Waiting': None,
    'WaitingMore': None,
    'WaitingReopen': None,
    'WaitingEager': None,
    'AsWritten': 'any',
    'UnloadedStays': 'InstalledIsLoaded',
    'UnloadedStaysTwice': 'UnloadedOnce',
    'LateLoadWins': 'NewestDecides',
    'LateLoadWinsClosed': 'CloseLeavesNothing',
    'OverlapLeaks': 'NothingLost',
    'SameTwice': 'InstalledIsLoaded',
    'SameTwiceHooks': 'OneHook',
    'LoadedTwice': 'LoadedOnce',
    'CloseKeepsIt': 'CloseLeavesNothing',
    'CloseKeepsItTwice': 'UnloadedOnce',
    'SetWhileClosing': 'CloseLeavesNothing',
    'CancelledClose': 'CloseLeavesNothing',
    'EagerClose': 'CloseLeavesNothing',
    'ClosingNeverRan': 'CloseLeavesNothing',
    'WaiterGivesUp': 'WaitEndsClosed',
    'SyncMixes': 'SyncIsWhole',
    'SyncAfterClose': 'SyncKeepsTranslations',
    'LateReady': 'SyncKeepsTranslations',
    'ClosesAgain': 'SyncKeepsTranslations',
    'SetTooLate': 'SyncKeepsTranslations',
    'SyncTears': 'SyncIsOneState',
    'GroupChanges': 'SyncNeverBreaks',
    'MutantLock': 'CallsReturn',
    'MutantLockClose': 'CloseReturns',
    'MutantSyncWaits': 'SyncReturns',
    'MutantFlagStays': 'SyncRefusedOnlyThen',
    'MutantCopiesAgain': 'SyncIsItsStart',
    'MutantCompareAfter': 'SyncIsOneState',
    'LimitNewestSync': 'LimitNewestSync',
    'LimitAskedAfterUnload': 'LimitAskedAfterUnload',
    'LimitFailedReload': 'LimitFailedReload',
    'LimitSyncDuringReload': 'LimitSyncDuringReload',
}


def judge(name, text):
    """Prints what TLC said about a config, and returns whether that was expected."""
    want = EXPECTED[name]
    violated = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', text)
    found = violated.group(1) if violated else None
    clean = 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or 'TLC FAILED')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:22} {result:22} {states[-1] if states else "?":>9} states'
    line += f'  {took[-1] if took else "?"}'
    if clean:
        # The last coverage report counts everything: <Action ...>: new states:all states
        counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)$', text, re.M))
        # TLC calls the steps of the syncs Next if there are none
        never = [action for action, count in counts.items() if count == '0' and action != 'Next']
        line += f'  never taken: {", ".join(never) or "-"}'
    print(line, flush=True)
    if not good:
        print(text[-3000:], flush=True)
    return good


def run(command, name):
    options = ['-noGenerateSpecTE', '-coverage', '1', '-config', f'{name}.cfg', 'CommandTranslator.tla']
    done = subprocess.run(
        shlex.split(command) + options,
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors='replace',
    )
    return done.stdout


if __name__ == '__main__':
    command, *names = sys.argv[1:]
    if command == '--logs':
        folder = pathlib.Path(names.pop(0))
        texts = ((name, (folder / f'{name}.log').read_text(errors='replace')) for name in names or EXPECTED)
    else:
        texts = ((name, run(command, name)) for name in names or EXPECTED)
    sys.exit(not all([judge(name, text) for name, text in texts]))
