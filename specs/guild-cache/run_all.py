"""Runs every config with TLC, one after another, and compares the result with what the first line of the config says.

usage: python run_all.py <command that runs TLC> [config names...]
       python run_all.py --logs DIRECTORY [config names...]    (judges the output of earlier runs, NAME.log)

A config that should pass also reports the actions that TLC never took.
"""

import pathlib
import re
import shlex
import subprocess
import sys

HERE = pathlib.Path(__file__).parent


def about(name):
    """The module of a config, and the property that TLC must report: None for no error, 'any' for some error."""
    text = (HERE / f'{name}.cfg').read_text()
    module = 'GuildCache' if 'Sharded' in text else 'MemberCache'
    note = text.splitlines()[0]
    if 'must find no error' in note:
        return module, None
    return module, 'any' if 'must find an error' in note else re.search(r'must report (\w+)', note)[1]


def judge(name, text):
    want = about(name)[1]
    violated = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', text)
    found = violated and violated[1]
    clean = 'No error has been found' in text
    good = clean if want is None else bool(found) and want in ('any', found)
    states = re.findall(r'(\d+) distinct states found', text)
    line = f'{"as expected" if good else "UNEXPECTED "}  {name:24} {"no error" if clean else found or "TLC FAILED":22}'
    line += f' {states[-1] if states else "?":>9} states'
    if clean:
        # The last coverage report counts everything: <Action ...>: new states:all states
        counts = dict(re.findall(r'^<(\w+)(?:\([^)]*\))? line .*>: \d+:(\d+)$', text, re.M))
        never = [action for action, count in counts.items() if count == '0']
        line += f'  never taken: {", ".join(never) or "-"}'
    print(line, flush=True)
    if not good:
        print(text[-3000:], flush=True)
    return good


def run(command, name):
    options = ['-noGenerateSpecTE', '-coverage', '1', '-config', f'{name}.cfg', f'{about(name)[0]}.tla']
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
    logs = pathlib.Path(sys.argv[2]) if sys.argv[1] == '--logs' else None
    names = sys.argv[3 if logs else 2 :] or sorted(path.stem for path in HERE.glob('*.cfg'))
    results = [
        judge(name, (logs / f'{name}.log').read_text(errors='replace') if logs else run(sys.argv[1], name)) for name in names
    ]
    print(f'{sum(results)} of {len(results)} as expected')
    sys.exit(not all(results))
