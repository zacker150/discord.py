"""Runs TLC on every config, and again with one bug or mistake put back at a time. Compares with the expected results.

usage: python run_all.py <command that runs TLC> [NAME,NAME]
e.g.   python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 2"
"""

from __future__ import annotations

import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Dict, List, NamedTuple, Optional

HERE = pathlib.Path(__file__).resolve().parent


class Run(NamedTuple):
    config: str
    fails: Optional[str] = None  # the property that must fail, or None if there must be no error
    without: str = ''  # is taken out of Fixed or Accepted
    changes: Dict[str, str] = {}  # constants that differ from the config


ALL_FIXED = {
    'Accepted': '{}',
    'Fixed': '{"checks", "limits", "hooks", "enabled", "Subcommands", "SlashGroup", "Parent", "Refused", "OldAliases", '
    '"SlashArguments", "Forgets", "HybridHalf", "Unbound", "GroupCogKeeps"}',
}
RUNS = {
    'Names': Run('Names'),
    'Aliases': Run('Aliases'),
    'SlashGroups': Run('SlashGroups'),
    'Settings': Run('Settings'),
    'Switch': Run('Switch'),
    'Cogs': Run('Cogs'),
    # Each fix is needed
    'DropsChecks': Run('Settings', 'NothingLost', 'checks', {'Settings': '{"checks"}'}),
    'DropsLimits': Run('Settings', 'NothingLost', 'limits', {'Settings': '{"limits"}'}),
    'DropsHooks': Run('Settings', 'NothingLost', 'hooks', {'Settings': '{"hooks"}'}),
    'AfterHookIsLost': Run('Settings', 'AfterHookRuns', 'hooks', {'Settings': '{"hooks"}'}),
    'DropsSubcommands': Run('Names', 'NothingLost', 'Subcommands'),
    'DropsSlashGroup': Run('Names', 'TextAndSlashAgree', 'SlashGroup', {'Kinds': '{"hybridgroup"}'}),
    'SlashGroupIsOld': Run('Names', 'DiscordGetsIt', 'SlashGroup', {'Kinds': '{"hybridgroup"}'}),
    'DropsParent': Run('Names', 'KnowsItsGroup', 'Parent'),
    'RefusedHalfway': Run('SlashGroups', 'RefusedChangesNothing', 'Refused'),
    'OldAliasStays': Run('Aliases', 'RemovesItsNames', 'OldAliases'),
    'SlashWithoutArguments': Run('Switch', 'SlashUseHasArguments', 'SlashArguments'),
    'Forgets': Run('Names', 'NothingLost', 'Forgets'),
    'DropsEnabled': Run('Settings', 'NothingLost', 'enabled', {'Settings': '{"enabled"}'}),
    'HybridHalf': Run('Names', 'DiscordGetsIt', 'HybridHalf'),
    'NoCog': Run('Cogs', 'SlashUseHasCog', 'Unbound'),
    'NoPutBack': Run('Aliases', 'OthersUntouched', 'OldAliases', {'Wrong': '{"NoPutBack"}'}),
    # Known limits, which are not fixed. The other configs overlook them
    'GroupCogKeeps': Run('Names', 'KnownAsAdded', 'GroupCogKeeps'),
    # and would be gone with these fixes
    'AllFixedNames': Run('Names', changes=ALL_FIXED),
    'AllFixedAliases': Run('Aliases', changes=ALL_FIXED),
    'AllFixedSlashGroups': Run('SlashGroups', changes=ALL_FIXED),
    'AllFixedSettings': Run('Settings', changes=ALL_FIXED),
}


def config(run: Run, only: Optional[str] = None) -> str:
    """The text of a config with the changes of the run, and with one property alone if it has to fail."""
    text = (HERE / f'{run.config}.cfg').read_text(encoding='utf8')
    for name, value in run.changes.items():
        text, found = re.subn(rf'^  {name} = .*$', f'  {name} = {value}', text, flags=re.M)
        assert found == 1, name
    if run.without:
        text, found = re.subn(rf'^(  (?:Fixed|Accepted) = .*)"{run.without}"(, )?', r'\1', text, flags=re.M)
        assert found == 1, run.without
        text = text.replace(', }', '}')
    if only:
        text = text[: text.index('INVARIANTS')] + f'INVARIANTS\n  {only}\n'
    return text


def tlc(command: str, module: str, text: str, *options: str) -> str:
    with tempfile.TemporaryDirectory(prefix='tlc-') as folder:
        path = pathlib.Path(folder, 'run.cfg')
        path.write_text(text, encoding='utf8')
        args: List[str] = [*shlex.split(command), '-metadir', folder, '-config', str(path), *options, module]
        ran = subprocess.run(args, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        return ran.stdout.decode(errors='replace')


def check(command: str, name: str) -> bool:
    run = RUNS[name]
    out = tlc(command, 'CommandUpdate.tla', config(run, run.fails), '-noGenerateSpecTE')
    violated = re.search(r'Invariant (\w+) is violated', out)
    found = violated.group(1) if violated else 'no error' if 'No error has been found' in out else 'TLC FAILED'
    ok = found == (run.fails or 'no error')
    states = re.findall(r'([\d,]+) distinct states found', out)
    print(f'{"ok " if ok else "BAD"} {name:22} {found:22} {states[-1] if states else "?":>9} states', flush=True)
    if not ok:
        print(out[max(out.find('Error:'), 0) :][:6000])
    return ok


if __name__ == '__main__':
    names = sys.argv[2].split(',') if len(sys.argv) > 2 else list(RUNS)
    sys.exit(not all([check(sys.argv[1], name) for name in names]))
