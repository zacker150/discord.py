"""Runs TLC on every config, and again with one bug or mistake put back at a time. Compares with the expected results.

usage: python run_all.py <command that runs TLC> [NAME,NAME]
e.g.   python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2"
       python run_all.py --write DIRECTORY  only writes the configs, and prints CONFIG:MODULE for each
       python run_all.py --judge DIRECTORY  judges what TLC wrote to DIRECTORY/NAME.log
"""

from __future__ import annotations

import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Dict, NamedTuple, Optional

HERE = pathlib.Path(__file__).resolve().parent


class Run(NamedTuple):
    config: str
    fails: Optional[str] = None  # the property that must fail, or None if there must be no error
    without: str = ''  # the bug that is put back
    changes: Dict[str, str] = {}  # constants that differ from the config


NOTHING = {'Fixed': '{}'}
OTHER = {'NameOf': 'OtherName'}
RUNS = {
    'Kinds': Run('Kinds'),
    'Moves': Run('Moves'),
    'Limited': Run('Limited'),
    'Registration': Run('Registration'),
    'RegistrationOtherName': Run('Registration', changes=OTHER),
    # The library before the fixes
    'AsWritten': Run('Kinds', 'AnswersItsOwnUser', changes=NOTHING),
    'AsWrittenMoves': Run('Moves', 'CogCheckRuns', changes=NOTHING),
    'AsWrittenRegistration': Run('Registration', 'OwnCommandsStay', changes=NOTHING),
    # One bug at a time
    'SharedCopy': Run('Kinds', 'AnswersItsOwnUser', 'OwnCopy'),
    'SharedCopyReinvoke': Run('Kinds', 'NoCrash', 'OwnCopy'),
    'SharedHandler': Run('Kinds', 'ErrorsReachOwnHandler', 'OwnHandler'),
    'SharedHandlerCog': Run('Moves', 'NoCrash', 'OwnHandler'),
    'UnseenError': Run('Moves', 'ErrorsAreSeen', 'LoggedCog'),
    'SharedPages': Run('Kinds', 'OwnLines', 'OwnPages'),
    'HiddenCog': Run('Moves', 'StaysInCog', 'CogStays'),
    'HiddenCogSkipsCheck': Run('Moves', 'CogCheckRuns', 'CogStays'),
    'HiddenCogComesBack': Run('Moves', 'StaysInCogAtRest', 'CogStays'),
    'UnpairedHooks': Run('Moves', 'HooksPaired', 'CogHooks'),
    'DirectUseInCog': Run('Kinds', 'NoCrash', 'DirectUse'),
    'CheckSkipped': Run('Moves', 'OwnChecksRun', 'CheckOrder'),
    'CancelSwallowed': Run('Kinds', 'CancelReachesCaller', 'SendCancel'),
    'CancelHidden': Run('Moves', 'CancelReachesCaller', 'HidesCancel'),
    'ChecksDropped': Run('Registration', 'ChecksStay', 'KeepsChecks'),
    'OthersRemoved': Run('Registration', 'OwnCommandsStay', 'OnlyOwnCommand'),
    'RefusedHalfway': Run('Registration', 'RefusedChangesNothing', 'OnlyOwnCommand', OTHER),
    'RefusedRenamed': Run('Registration', 'RefusedChangesNothing', 'OldName', OTHER),
    'OthersListing': Run('Registration', 'CogListsItsHelp', 'OwnListing'),
    # Mistakes in a fix that the other properties would not notice
    'OwnLimiter': Run('Limited', 'LimitHolds', changes={'Wrong': '{"OwnLimiter"}'}),
    'LeaksSlot': Run('Limited', 'UsesEnd', changes={'Wrong': '{"LeaksSlot"}'}),
    'LeaksSlotAtRest': Run('Limited', 'SlotComesBack', changes={'Wrong': '{"LeaksSlot"}'}),
    'KeepsOld': Run('Registration', 'OneHelpCommand', changes={'Wrong': '{"KeepsOld"}', **OTHER}),
    'ForgetsToRegister': Run('Registration', 'AssignedIsRegistered', changes={'Wrong': '{"NotRegistered"}'}),
}


def module(run: Run) -> str:
    return 'HelpRegistration.tla' if run.config == 'Registration' else 'HelpUse.tla'


def config(run: Run) -> str:
    """The text of a config with the changes of the run, and with one property alone if it has to fail."""
    text = (HERE / f'{run.config}.cfg').read_text(encoding='utf8')
    for name, value in run.changes.items():
        text, found = re.subn(rf'^  {name} (=|<-) .*$', lambda m: f'  {name} {m[1]} {value}', text, flags=re.M)
        assert found == 1, name
    if run.without:
        text, found = re.subn(rf'^(  Fixed = .*)"{run.without}"(, )?', r'\1', text, flags=re.M)
        assert found == 1, run.without
        text = text.replace(', }', '}')
    if run.fails:
        kind = 'PROPERTIES' if run.fails == 'UsesEnd' else 'INVARIANTS'
        text = text[: text.index('INVARIANTS')] + f'{kind}\n  {run.fails}\n'
    return text


def judge(name: str, out: str) -> bool:
    """Prints what TLC said, and returns whether that was expected."""
    run = RUNS[name]
    clean = 'No error has been found' in out
    violated = re.search(r'Invariant (\w+) is violated', out)
    found = 'no error' if clean else 'TLC FAILED'
    if violated:
        found = violated[1]
    elif 'Temporal properties were violated' in out or 'Temporal property UsesEnd was violated' in out:
        found = 'UsesEnd'
    ok = found == (run.fails or 'no error')
    states = re.findall(r'([\d,]+) distinct states found', out)
    line = f'{"ok " if ok else "BAD"} {name:22} {found:22} {states[-1] if states else "?":>9} states'
    if clean:
        # The last coverage report counts everything: <Action ...>: new states:all states
        counts = dict(re.findall(r'^<(\w+) line .*>: \d+:(\d+)', out, re.M))
        line += f'  never taken: {", ".join(action for action, count in counts.items() if count == "0") or "-"}'
    print(line, flush=True)
    if not ok:
        print(out[max(out.find('Error:'), 0) :][:6000])
    return ok


def tlc(command: str, name: str) -> str:
    with tempfile.TemporaryDirectory(prefix='tlc-') as folder:
        path = pathlib.Path(folder, 'run.cfg')
        path.write_text(config(RUNS[name]), encoding='utf8')
        options = ['-noGenerateSpecTE', '-coverage', '1', '-metadir', folder, '-config', str(path), module(RUNS[name])]
        ran = subprocess.run(
            [*shlex.split(command), *options],
            cwd=HERE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        return ran.stdout.decode(errors='replace')


if __name__ == '__main__':
    if sys.argv[1] == '--write':
        for name, run in RUNS.items():
            path = pathlib.Path(sys.argv[2], f'{name}.cfg')
            path.parent.mkdir(exist_ok=True)
            path.write_text(config(run), encoding='utf8')
            print(f'{path.as_posix()}:{module(run)}')
        sys.exit()
    if sys.argv[1] == '--judge':
        logs = {name: pathlib.Path(sys.argv[2], f'{name}.log').read_text(errors='replace') for name in RUNS}
        sys.exit(not all([judge(name, log) for name, log in logs.items()]))
    names = sys.argv[2].split(',') if len(sys.argv) > 2 else list(RUNS)
    sys.exit(not all([judge(name, tlc(sys.argv[1], name)) for name in names]))
