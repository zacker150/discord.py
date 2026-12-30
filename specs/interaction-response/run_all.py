"""Runs every config with TLC, one after another, and compares the result with the expected one.

usage: python run_all.py <command that runs TLC> [config names...]
       python run_all.py --logs <folder>         only compares: the folder has TLC's output for each config, as NAME.log;
                                                 a missing log is a failure

A config that should pass also reports the actions that TLC never took.
"""

import pathlib
import re
import shlex
import subprocess
import sys

HERE = pathlib.Path(__file__).parent
EXPECTED = {
    'InteractionResponse': None,
    'Privacy': None,
    'ContextMenu': None,
    'DuplicateEvent': None,
    'LateUnknown': None,
    'UserCode': None,
    'DuplicateEveryCall': None,
    'DuplicateUserCode': None,
    'LimiterToday': None,
    'AsWrittenCoverage': None,
    'AsWrittenKeeps': None,
    'AsWrittenUserCode': None,
    'AsWritten': 'any',
    'MissingLostAck': 'KnownIsRecorded',
    'MissingLostAckAnswer': 'UserGetsAnswer',
    'MissingRetryReported': 'DeferCarriesOn',
    'MissingSendRoute': 'SendNotLost',
    'MissingTypingRoute': 'TypingNotRefused',
    'MissingInFlight': 'RightException',
    'MissingHandlerTwice': 'HandlersRunOnce',
    'MissingOnErrorSkipped': 'GlobalHandlerHears',
    'MissingFailedFlag': 'FlagIsRight',
    'MissingFailedFlagMenu': 'FlagIsRight',
    'MissingDeleteNoise': 'DeleteIsQuiet',
    'LimitUserCodeAnswerLost': 'UserGetsAnswerAnyway',
    'LimitShownTwice': 'NeverTwice',
    'LimitLateUnknown': 'UserGetsAnswer',
    'LimitNeverPublic': 'NeverPublic',
    'LimitDuplicateAfterFault': 'OneAnswerPerEvent',
    'LimitDuplicateTakesPrivate': 'FallbackNeverPublic',
    'LimitPrivateAnswerHeldBack': 'UserGetsAnswerAnyway',
    'LimiterDelete': 'DeleteEnds',
    'LimiterCall': 'EveryCallReturns',
    'LimiterCommand': 'CommandEnds',
    'LimiterForgets': 'KnownIsRecorded',
    'MutantTrust40060': 'SuccessIsReal',
    'MutantAlwaysOurs': 'DuplicateStaysSilent',
    'MutantRefusalIsDoubt': 'DuplicateStaysSilent',
    'MutantPrivateCarriesOn': 'FallbackKeepsPrivate',
    'MutantEatsPrivateDefer': 'FallbackKeepsPrivate',
    'MutantAlwaysResponded': 'DuplicateStaysSilent',
    'MutantAlwaysRespondedPrivate': 'FallbackKeepsPrivate',
    'MutantRespondedAfterDefer': 'FallbackKeepsPrivate',
    'MutantDoneWhenLost': 'FallbackKeepsPrivate',
    'MutantDeferIsTrue': 'DeferIsTrue',
    'MutantMenuHearsChecks': 'MenuHandlerHearsMenu',
    'MutantGuessType': 'RecordedTypeIsRight',
    'MutantNaiveClaim': 'DoneMeansAccepted',
    'MutantNaiveClaimFollowUp': 'FollowUpAfterAccept',
}


def judge(name, text):
    """Print what TLC said about a config, and return whether that was expected."""
    want = EXPECTED[name]
    violated = re.search(r'Error: (?:Invariant|Temporal property) (\w+) (?:is|was) violated', text)
    found = violated.group(1) if violated else None
    clean = 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or 'TLC FAILED')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:28} {result:20} {states[-1] if states else "?":>9} states  {took[-1] if took else "?"}'
    # the last coverage report counts everything: <Action ...>: new states:all states
    counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)$', text, re.M))
    never = [action for action, count in counts.items() if count == '0']
    if clean:
        line += f'  never taken: {", ".join(never) or "-"}'
    print(line, flush=True)
    if not good:
        print(text[-3000:])
    return good


def run(command, name):
    options = ['-noGenerateSpecTE', '-coverage', '1', '-config', f'{name}.cfg', 'InteractionResponse.tla']
    return subprocess.run(shlex.split(command) + options, cwd=HERE, capture_output=True, text=True).stdout


if __name__ == '__main__':
    if sys.argv[1] == '--logs':
        logs = {
            path.stem: path.read_text(encoding='utf-8', errors='replace') for path in pathlib.Path(sys.argv[2]).glob('*.log')
        }
        missing = [name for name in EXPECTED if name not in logs]
        results = [judge(name, logs[name]) for name in EXPECTED if name in logs]
        if missing:
            print(f'{len(missing)} of {len(EXPECTED)} configs have no log: {", ".join(missing)}')
            results.append(False)
    else:
        results = [judge(name, run(sys.argv[1], name)) for name in sys.argv[2:] or EXPECTED]
    sys.exit(not all(results))
