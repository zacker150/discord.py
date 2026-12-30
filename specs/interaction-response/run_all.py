"""Runs every config and compares the result with the expected one.

usage: python run_all.py [-j <runs at the same time, 1 if not given>] <path to tlc.py> [config names...]

A config that should pass also reports the actions that TLC never took.
"""

import argparse
import concurrent.futures
import pathlib
import re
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


def run(tlc, name):
    want = EXPECTED[name]
    options = ['-coverage', '1'] if want is None else []
    cmd = [sys.executable, tlc, '-noGenerateSpecTE', *options, '-config', f'{name}.cfg', 'InteractionResponse.tla']
    text = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True).stdout
    violated = re.search(r'Error: (?:Invariant|Temporal property) (\w+) (?:is|was) violated', text)
    found = violated.group(1) if violated else None
    clean = 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or 'TLC FAILED')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:25} {result:20} {states[-1] if states else "?":>9} states  {took[-1] if took else "?"}'
    # the last coverage report counts everything: <Action ...>: new states:all states
    counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)$', text, re.M))
    never = [action for action, count in counts.items() if count == '0']
    if clean:
        line += f'  never taken: {", ".join(never) or "-"}'
    return good, line, text


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('-j', type=int, default=1)
    parser.add_argument('tlc')
    parser.add_argument('names', nargs='*')
    args = parser.parse_args()
    ok = True
    with concurrent.futures.ThreadPoolExecutor(args.j) as pool:
        for good, line, text in pool.map(lambda name: run(args.tlc, name), args.names or EXPECTED):
            ok &= good
            print(line, flush=True)
            if not good:
                print(text[-3000:])
    sys.exit(not ok)
