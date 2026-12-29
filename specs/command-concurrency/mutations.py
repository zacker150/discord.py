"""Check that properties can fail: break a model in one place and see which property notices.

usage: python mutations.py <command that runs TLC>      (see run_all.py)
"""

import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).parent
C, D = 'CommandConcurrency', 'CommandCooldown'
KEEP_SLOT = ('IF HandOff THEN SemRelease(L, s)', 'IF HandOff THEN L')
# name: (module, config to start from, [(old, new) in the config], [(old, new) in the module], property)
MUTATIONS = {
    'a cancelled woken waiter does not wake the next one': (
        C, 'Overtaking.cfg', [('PROPERTIES NoOvertaking', 'INVARIANTS NoLostWakeup')],
        [('THEN WakeUp(L, s) ELSE L', 'THEN L ELSE L')], 'NoLostWakeup'),
    'a cancelled woken waiter keeps its slot': (C, 'CommandConcurrency.cfg', [], [KEEP_SLOT], 'SlotsAccounted'),
    'the same, checking only liveness': (
        C, 'CommandConcurrency.cfg', [('INVARIANTS', '\\* INVARIANTS'), ('NoOvertaking ', ''), ('k1, k2', 'k1')],
        [KEEP_SLOT], 'EveryInvocationEnds'),
    'an expired cooldown window gives no new tokens': (
        D, 'CommandCooldown.cfg', [], [('+ Per THEN rate ELSE Max', '+ Per THEN 0 ELSE Max')], 'RefusedForAReason'),
    'rate 2 without the LastGoesBack fix': (
        D, 'CooldownFourMessages.cfg', [('"LastGoesBack", ', '')], [], 'CooldownRespected'),
}  # fmt: skip


def run(item):
    name, (module, config, config_edits, edits, expected) = item
    folder = tempfile.mkdtemp(prefix='mutation-')
    try:
        for source, target, changes in ((config, 'M.cfg', config_edits), (module + '.tla', module + '.tla', edits)):
            text = (HERE / source).read_text()
            for old, new in changes:
                assert old in text, (name, old)
                text = text.replace(old, new)
            (pathlib.Path(folder) / target).write_text(text)
        args = ['-noGenerateSpecTE', '-lncheck', 'final', '-config', 'M.cfg', module + '.tla']
        out = subprocess.run(CMD + args, cwd=folder, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    ok = any(expected in line and 'violated' in line for line in out.splitlines())
    print('noticed by' if ok else 'NOT NOTICED BY', expected, '|', name, flush=True)
    return ok


CMD = shlex.split(sys.argv[1])
with ThreadPoolExecutor(3) as pool:
    sys.exit(not all(list(pool.map(run, MUTATIONS.items()))))
