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

# config: the property that TLC must report, or None if it must find no error
EXPECTED = {
    'GatewayClient': None,
    'NoReconnect': None,
    'AsWritten': 'ReturnMeansClosed',
    'DeadResumeUrl': 'Connects',
    'ResumeUrlForgotten': 'ResumeUrlKept',
    'BareFallbackUrl': 'FormatRequested',
    'BackoffIgnoresClose': 'CloseEndsBackoff',
    'CancelledClose': 'CloseStopsConnect',
    'NoSocketYet': 'NoCrash',
    'RefusedSessionLoop': 'Connects',
    'NoBackoff': 'FailuresArePaced',
    'ResumeWithoutSession': 'ResumeHasSession',
    'DispatchAfterClose': 'NoCrash',
    'CloseCodeLost': 'CloseCodeKept',
    'CloseCodeOverwritten': 'FatalCodeEndsConnect',
    'HeartbeatReplyQueued': 'ReaderNeverLimited',
    'ReconnectFalseIgnored': 'ReconnectFalseHolds',
    'OrphanConnection': 'NoOrphans',
    'CloseStepRaises': 'CloseStopsConnect',
    'IdentifyAtResumeUrl': 'NewSessionAtDefault',
    'ThreadOutlivesLoop': 'ThreadsEnd',
    'CloseCalledTwice': 'CloseCalledOnce',
    'PrivilegedLeavesOpen': 'FatalClosesClient',
    'CloseWaitsForItself': 'CloseCompletes',
    'ReturnsWhileClosing': 'ReturnMeansClosed',
    'ReopenClosedConnector': 'ReopenLogsIn',
    'ReopenWithoutLoop': 'HeartbeatHasLoop',
    'ReopenResumesOldSession': 'LoggedInMeansReady',
    'OldLoopSurvivesClear': 'OldLoopStops',
    'OldLoopDisturbsNew': 'OldLoopIsQuiet',
    'ClearDuringClose': 'OpenClientWorks',
    'OldLoginGoesOn': 'OldLoginIsQuiet',
    'OldLoginTakesToken': 'TokenKept',
    'OldCloseGoesOn': 'OldCloseIsQuiet',
    # These take the longest
    'LoginsSafety': None,
    'Logins': None,
    'MoreFaults': None,
    'ReopenNoReconnect': None,
    'Reopen': None,
    'Coverage': None,
}


def judge(name, code, text):
    """Prints what TLC said about a config, and returns whether that was expected."""
    want = EXPECTED[name]
    violated = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', text)
    # TLC's exit codes: 0 is no error, 12 a violated invariant, 13 a violated action property or temporal property
    found = violated.group(1) if violated and code in (12, 13) else None
    clean = code == 0 and 'No error has been found' in text
    good = clean if want is None else found == want
    states = re.findall(r'(\d+) distinct states found', text)
    took = re.findall(r'Finished in (.+?) at \(', text)
    result = 'no error' if clean else (found or f'TLC FAILED ({code})')
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:25} {result:20} {states[-1] if states else "?":>9} states'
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
    options = ['-noGenerateSpecTE', '-coverage', '1', '-lncheck', 'final', '-config', f'{name}.cfg', 'GatewayClient.tla']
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
