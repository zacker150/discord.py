"""Check that properties can fail: break a model in one place and see which property notices.

usage: python mutations.py <command that runs TLC> [part of a name,...]      (see run_all.py)
"""

import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).parent
C, D = 'CommandConcurrency', 'CommandCooldown'
KEEP_SLOT = ('IF HandOff THEN SemRelease(L, s)', 'IF HandOff THEN L')
# name: (module, config to start from, [(old, new) in the config], [(old, new) in the module], property)
MUTATIONS = {
    'a cancelled woken waiter does not wake the next one': (
        C, 'CommandConcurrency.cfg', [('"WaiterStarves", ', ''), ('WokenWaiterRuns ', '')],
        [('THEN WakeUp(L, s) ELSE L', 'THEN L ELSE L')], 'NoLostWakeup'),
    'a cancelled woken waiter keeps its slot': (C, 'CommandConcurrency.cfg', [], [KEEP_SLOT], 'SlotsAccounted'),
    'the same, checking only liveness': (
        C, 'CommandConcurrency.cfg', [('INVARIANTS', '\\* INVARIANTS'), ('WokenWaiterRuns ', ''), ('k1, k2', 'k1')],
        [KEEP_SLOT], 'EveryInvocationEnds'),
    'a cancelled waiter leaves its future in the queue': (
        C, 'CommandConcurrency.cfg', [], [('THEN SelectSeq(q, NotT)', 'THEN q')], 'NoDeadFutures'),
    'rate 2 without the LastGoesBack fix': (
        D, 'CooldownRateTwo.cfg', [('"LastGoesBack", ', '')], [], 'CooldownRespected'),
    'after the factory, any entry is kept (plain setdefault)': (
        D, 'CooldownDynamic.cfg', [],
        [('/\\ Usable(m) THEN', '/\\ bucket[Slot(use[m])] # None THEN')], 'CooldownRespected'),
    'an expired window gives no new tokens': (
        D, 'CommandCooldown.cfg', [], [('old.per) THEN rate ELSE Max', 'old.per) THEN 0 ELSE Max')], 'RefusedForAReason'),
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
        # Full paths, because a relative path to the jar only works from the current folder
        args = ['-noGenerateSpecTE', '-lncheck', 'final', '-metadir', folder]
        args += ['-config', str(pathlib.Path(folder, 'M.cfg')), str(pathlib.Path(folder, module + '.tla'))]
        out = subprocess.run(CMD + args, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    ok = any(expected in line and 'violated' in line for line in out.splitlines())
    print('noticed by' if ok else 'NOT NOTICED BY', expected, '|', name, flush=True)
    return ok


CMD = shlex.split(sys.argv[1])
names = sys.argv[2].split(',') if len(sys.argv) > 2 else ['']
chosen = [item for item in MUTATIONS.items() if any(n in item[0] for n in names)]
if not chosen:
    sys.exit('No mutation has such a name')
sys.exit(not all([run(item) for item in chosen]))
