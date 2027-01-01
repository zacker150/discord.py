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
    'OneValue': ('OneValue', None),
    'OneValueAlone': ('OneValue', None),
    'OneValueEdit': ('OneValue', None),
    'OneValueLarge': ('OneValue', None),
    'OneValueNoEvents': ('OneValue', None),
    'ListEditAnyOrder': ('ListEdit', None),
    'ListEditReplaceAnyOrder': ('ListEdit', None),
    'PollCountAnyOrder': ('PollCount', None),
    'InterestedAnyOrder': ('Interested', None),
    'ListEdit': ('ListEdit', None),
    'ListEditLarge': ('ListEdit', None),
    'ListEditReplace': ('ListEdit', None),
    'PollCount': ('PollCount', None),
    'PollCountInOrder': ('PollCount', None),
    'Interested': ('Interested', None),
    'LatePinReply': ('OneValue', 'Settles'),
    'OneValueAsWritten': ('OneValue', 'any'),
    'ThreadRewound': ('OneValue', 'Settles'),
    'ListEditAsWritten': ('ListEdit', 'any'),
    'StaleList': ('ListEdit', 'OwnEditsKept'),
    'StaleListOthers': ('ListEdit', 'OthersKept'),
    'FinalIgnored': ('PollCount', 'FinalResult'),
    'FinalIgnoredForGood': ('PollCount', 'GetsResult'),
    'LateEndReply': ('PollCount', 'FinalResult'),
    'PollCountAsWritten': ('PollCount', 'any'),
    'UncachedVoter': ('PollCount', 'RunningCount'),
    'InterestedAsWritten': ('Interested', 'any'),
    'MissingIsZero': ('Interested', 'RightNumber'),
    'StepsIgnored': ('Interested', 'RightNumber'),
    'AssumptionEventOrder': ('OneValue', 'Settles'),
    'AssumptionNoLoss': ('OneValue', 'Settles'),
    'CarelessAnyEventCounts': ('OneValue', 'ShownAfterCall'),
    'CarelessKnownIsEnough': ('OneValue', 'Settles'),
    'CarelessChangesCount': ('OneValue', 'Settles'),
    'CarelessNeverWrites': ('OneValue', 'ShownAfterCall'),
    'CarelessNeverWritesNoEvents': ('OneValue', 'Converges'),
    'LimitOverlappingCalls': ('OneValue', 'Settles'),
    'LimitOverlappingEdit': ('OneValue', 'Settles'),
    'LimitShownAnyOrder': ('OneValue', 'ShownAfterCall'),
    'LimitListAnyOrder': ('ListEdit', 'CacheSettles'),
    'LimitInterestedAnyOrder': ('Interested', 'RightNumber'),
    'LimitNoEventsOverlap': ('OneValue', 'Settles'),
    'LimitOldEventShown': ('OneValue', 'NeverOlder'),
    'LimitShownAfterCall': ('OneValue', 'ShownAfterCall'),
    'LimitShownAfterTwoCalls': ('OneValue', 'ShownAfterCall'),
    'AssumptionFreshReads': ('ListEdit', 'OwnEditsKept'),
    'CarelessAdopt': ('ListEdit', 'OwnEditsKept'),
    'CarelessAdoptCache': ('ListEdit', 'CacheSettles'),
    'CarelessTurnKept': ('ListEdit', 'EveryCallEnds'),
    'CarelessAdoptInTurn': ('ListEdit', 'OwnEditsKept'),
    'CarelessNoTurns': ('ListEdit', 'OwnEditsKept'),
    'LimitAbandoned': ('ListEdit', 'OwnEditsKept'),
    'LimitMayNotRead': ('ListEdit', 'OwnEditsKept'),
    'LimitOthersDuringCall': ('ListEdit', 'OthersKeptDuringCall'),
    'LimitSetsDontWait': ('ListEdit', 'OwnEditsKept'),
    'CarelessMissingIsZero': ('PollCount', 'RunningCount'),
    'CarelessOldUpdateAfterTheEnd': ('PollCount', 'StaysFinal'),
    'CarelessUnlistedKept': ('PollCount', 'FinalResult'),
    'CarelessVotesAfterTheEnd': ('PollCount', 'FinalResult'),
    'CarelessWinnerForgotten': ('PollCount', 'FinalResult'),
    'LimitCountAfterEnd': ('PollCount', 'EndedCount'),
    'LimitRunningCount': ('PollCount', 'RunningCount'),
    'CarelessGuessUnknown': ('Interested', 'UnknownIsZero'),
    'CarelessOnlyCachedUsers': ('Interested', 'RightNumber'),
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
