"""Run every config with TLC, one after another, and compare with the expected result.

usage: python run_all.py <command that runs TLC> [NAME,NAME]
e.g.   python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4"
The full output of each run is in NAME.out.  Liveness is checked once, on the complete graph (-lncheck final).
It works with TLC 1.7.4 and 1.8.0.
"""

import functools
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile

C, D, G = 'CommandConcurrency.tla', 'CommandCooldown.tla', 'GroupUse.tla'
# config: (module, property that must fail, or None if TLC must find no error)
EXPECT = {
    'CommandConcurrency': (C, None),
    'FourTasks': (C, None),
    'TwoInstances': (C, None),
    'CommandCooldown': (D, None),
    'CooldownRateTwo': (D, None),
    'CooldownDynamic': (D, None),
    'CooldownKeys': (D, None),
    'CooldownHelp': (D, None),
    'CooldownRebuilt': (D, None),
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
    'UpdateEnds': (C, None),
    'OwnRelease': (C, 'LimitRespected'),
    'AfterHookSkipped': (C, 'HandlerComesLast'),
    'KeyStack': (C, 'LimitRespected'),
    'PendingCancelReleases': (C, 'LimitRespected'),
    'SharedRecord': (C, 'SlotsAccounted'),
    'ClaimAfterChecks': (C, 'SlotsAccounted'),
    'CooldownAsWritten': (D, 'any'),
    'LastGoesBack': (D, 'CooldownRespected'),
    'FactoryRace': (D, 'CooldownRespected'),
    'StaleBucket': (D, 'CooldownRespected'),
    'ExpiryBoundary': (D, 'CooldownRespected'),
    'QueryClock': (D, 'CooldownRespected'),
    'KeptAlive': (D, 'CooldownRespected'),
    'ExpiryRefuses': (D, 'RefusedForAReason'),
    'UpdateDropsCooldown': (D, 'CooldownRespected'),
    'SharedCooldown': (D, 'RefusedForAReason'),
    'HelpSpends': (D, 'RefusedForAReason'),
    'HelpFails': (D, 'HelpListsIt'),
    'RebuiltForgets': (D, 'CooldownRespected'),
    'RebuiltShares': (D, 'RefusedForAReason'),
    'DelayedUse': (D, 'CooldownRespected'),
    'GroupUse': (G, None),
    'UseAsWritten': (G, 'any'),
    'UseQueued': (G, 'KeepsItsVersion'),
    'UseKnowsLater': (G, 'KeepsItsVersion'),
    'UseOnlyKnown': (G, 'FindsAddedOnes'),
    'UseGroupFirst': (G, 'KeepsItsVersion'),
    'UseWaitsForReload': (G, 'UseEnds'),
    'UseAfterCancel': (G, 'NothingAfterCancel'),
    'UseCompletes': (G, 'CompletionIsTrue'),
    'UseHidesCancel': (G, 'CallerHears'),
    'UseReportsCancel': (G, 'CancelIsNoError'),
}


@functools.lru_cache(maxsize=None)
def quiet(command):
    """The option that keeps TLC from writing a spec for each failure. TLC 1.7.4 rejects it, and does not write one."""
    usage = subprocess.run([*shlex.split(command), '-h'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return ['-noGenerateSpecTE'] if b'-noGenerateSpecTE' in usage.stdout else []


def temporal_properties(config):
    """The temporal properties in the text of a config. There, only keywords are all capitals."""
    found, section = [], None
    text = re.sub(r'\\\*.*', '', config)
    for word in text.split():
        if word.isupper():
            section = word
        elif section in ('PROPERTY', 'PROPERTIES'):
            found.append(word)
    return found


def violation(config, out):
    """The property that TLC found violated, or None if it did not report one or did not say which one."""
    named = re.search(r'Error: (?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', out)
    if named:
        return named.group(1)
    # TLC 1.7.4 never names a liveness property. Which one it means is clear only if the config has just one. It does name
    # WokenWaiterRuns, which is not one: it is about single steps.
    if 'Error: Temporal properties were violated.' in out:
        checked = [name for name in temporal_properties(config) if name != 'WokenWaiterRuns']
        return checked[0] if len(checked) == 1 else None
    return None


def run(command, name):
    module, expected = EXPECT[name]
    args = [*quiet(command), '-coverage', '1', '-lncheck', 'final', '-config', name + '.cfg', module]
    # Runs that begin in the same second would get the same folder from TLC
    with tempfile.TemporaryDirectory(prefix='states-') as states, open(name + '.out', 'w') as f:
        args = ['-metadir', states, *args]
        subprocess.run(shlex.split(command) + args, stdout=f, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    with open(name + '.out') as f:
        out = f.read()
    found = violation(pathlib.Path(name + '.cfg').read_text(), out)
    complete = 'No error has been found' in out
    got = found if found else 'no error' if complete else 'TLC FAILED'
    ok = complete if expected is None else bool(found) and expected in ('any', got)
    states = re.findall(r'([\d,]+) distinct states found', out)
    took = re.findall(r'^Finished in (.*) at', out, re.M)
    print(
        f'{"ok " if ok else "BAD"} {name:22} {got:20} distinct={states[-1] if states else "?":>9} {took[-1] if took else "?"}',
        flush=True,
    )
    return ok


if __name__ == '__main__':
    names = sys.argv[2].split(',') if len(sys.argv) > 2 else list(EXPECT)
    sys.exit(not all([run(sys.argv[1], name) for name in names]))
