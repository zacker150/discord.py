"""Run every reproduction at the same time.  Exit code 0: each one behaved as its docstring says.

after_fixes.py is not among them, since it needs a library with fixes.patch.
"""

import pathlib
import subprocess
import sys

here = pathlib.Path(__file__).parent
scripts = [p for p in sorted(here.glob('*.py')) if p.name not in ('run_all.py', 'fakebot.py', 'after_fixes.py')]
running = [
    (p, subprocess.Popen([sys.executable, str(p)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
    for p in scripts
]
bad = 0
for path, process in running:
    out, _ = process.communicate(timeout=60)
    bad += process.returncode != 0
    print(f'== {path.name} (exit {process.returncode})\n{out}')
sys.exit(bad)
