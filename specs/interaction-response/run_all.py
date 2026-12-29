"""Runs every config, one after another, and compares the result with the expected one.

usage: python run_all.py <path to tlc.py> [config names...]
"""

import concurrent.futures
import pathlib
import re
import subprocess
import sys

HERE = pathlib.Path(__file__).parent
EXPECTED = {
    'InteractionResponse': None,
    'MissingInFlight': 'NoNeedlessRequest',
    'MissingSendRoute': 'SendNotLost',
    'MissingTypingRoute': 'TypingNotRefused',
    'MissingLostAck': 'KnownIsRecorded',
    'MissingLostAckLiveness': 'UserGetsAnswer',
    'MissingRetryReported': 'SuccessNotDenied',
    'MissingHandlerTwice': 'HandlersRunOnce',
    'MissingOnErrorSkipped': 'GlobalHandlerHears',
    'MissingDeleteNoise': 'DeleteIsQuiet',
    'AsWritten': 'any',
    'AsWrittenCoverage': None,
    'MutantNaiveClaim': 'DoneMeansAccepted',
    'MutantNaiveClaimFollowUp': 'FollowUpAfterAccept',
    'MutantTrustEvery40060': 'SuccessIsReal',
    'MutantWrongType': 'RecordedTypeIsRight',
    'MutantLeakLock': 'EveryCallReturns',
    'MutantLeakLockEnd': 'CommandEnds',
}


def run(tlc, name):
    cmd = [sys.executable, tlc, '-noGenerateSpecTE', '-config', f'{name}.cfg', 'InteractionResponse.tla']
    text = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True).stdout
    violated = re.search(r'Error: (?:Invariant|Temporal property|Action property) (\w+) (?:is|was) violated', text)
    found = violated.group(1) if violated else None
    clean = 'No error has been found' in text
    want = EXPECTED[name]
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'([\d,]+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at', text)
    result = 'no error' if clean else (found or 'TLC FAILED')
    return good, name, result, states[-1] if states else '?', took[-1] if took else '?', text


if __name__ == '__main__':
    names = sys.argv[2:] or list(EXPECTED)
    ok = True
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        for good, name, result, states, took, text in pool.map(lambda n: run(sys.argv[1], n), names):
            ok &= good
            print(
                f'{"as expected" if good else "UNEXPECTED "}  {name:26} {result:22} {states:>10} states {took:>9}',
                flush=True,
            )
            if not good:
                print(text[-3000:])
    sys.exit(not ok)
