"""Run every config with TLC, one after another, and compare with the expected result.

usage: python run_all.py <command that runs TLC> [NAME,NAME]
e.g.   python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4"
The full output of each run is in NAME.out.  Liveness is checked once, on the complete graph (-lncheck final).
"""

import re
import shlex
import subprocess
import sys

C, D = 'CommandConcurrency.tla', 'CommandCooldown.tla'
# config: (module, property that must fail, or None if TLC must find no error)
EXPECT = {
    'CommandConcurrency': (C, None),
    'FourTasks': (C, None),
    'TwoInstances': (C, None),
    'CommandCooldown': (D, None),
    'CooldownRateTwo': (D, None),
    'CooldownDynamic': (D, None),
    'AsWritten': (C, 'any'),
    'DeletedWhileWoken': (C, 'LimitRespected'),
    'WaiterStarves': (C, 'EveryInvocationEnds'),
    'CancelledWaiterLeaks': (C, 'NoIdleEntry'),
    'KeyRecomputed': (C, 'RefusedOnlyWhenFull'),
    'KeyRecomputedLimit': (C, 'LimitRespected'),
    'KeyRecomputedHangs': (C, 'EveryInvocationEnds'),
    'ExtraRelease': (C, 'LimitRespected'),
    'SharedLimiter': (C, 'RefusedOnlyWhenFull'),
    'CancelledFuturesStay': (C, 'NoDeadFutures'),
    'OverrideLeaks': (C, 'RefusedOnlyWhenFull'),
    'UpdateDropsLimiter': (C, 'LimitRespected'),
    'UpdateHangs': (C, 'EveryInvocationEnds'),
    'PendingCancelReleases': (C, 'LimitRespected'),
    'SharedRecord': (C, 'SlotsAccounted'),
    'ClaimAfterChecks': (C, 'SlotsAccounted'),
    'CooldownAsWritten': (D, 'any'),
    'LastGoesBack': (D, 'CooldownRespected'),
    'FactoryRace': (D, 'CooldownRespected'),
    'StaleBucket': (D, 'CooldownRespected'),
    'ExpiryBoundary': (D, 'CooldownRespected'),
    'QueryClock': (D, 'CooldownRespected'),
    'ExpiryRefuses': (D, 'RefusedForAReason'),
    'UpdateDropsCooldown': (D, 'CooldownRespected'),
    'SharedCooldown': (D, 'RefusedForAReason'),
}


def run(name):
    module, expected = EXPECT[name]
    args = ['-noGenerateSpecTE', '-coverage', '1', '-lncheck', 'final', '-config', name + '.cfg', module]
    with open(name + '.out', 'w') as f:
        subprocess.run(CMD + args, stdout=f, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    with open(name + '.out') as f:
        out = f.read()
    found = re.search(r'(?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', out)
    complete = 'No error has been found' in out
    got = found.group(1) if found else 'no error' if complete else 'TLC FAILED'
    ok = complete if expected is None else bool(found) and expected in ('any', got)
    states = re.findall(r'([\d,]+) distinct states found', out)
    took = re.findall(r'^Finished in (.*) at', out, re.M)
    print(
        f'{"ok " if ok else "BAD"} {name:22} {got:20} distinct={states[-1] if states else "?":>9} {took[-1] if took else "?"}',
        flush=True,
    )
    return ok


CMD = shlex.split(sys.argv[1])
names = sys.argv[2].split(',') if len(sys.argv) > 2 else list(EXPECT)
sys.exit(not all([run(name) for name in names]))
