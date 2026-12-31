"""Walk the real library along the state graphs of the models. See the README for what is compared.

usage: python walk.py small [FOLDER]                   the graphs in graphs/, which tests/ uses too. No Java.
       python walk.py undo [part of a name,...]        the same without one of the fixes at a time. Each has to fail.
       python walk.py random [FOLDER]                  the random runs of tests/test_ext_commands_limits_fuzz.py
       python walk.py random-undo [part of a name,...] the same without one of the fixes at a time
       python walk.py full <command that runs TLC> [CONFIG,CONFIG]
                                                       the graphs of all configs that have every fix

Run it in an environment that has the test dependencies. Processes run in parallel, one for each CPU, or as many as the
environment variable JOBS says. FOLDER has the discord package to use instead of the one in this repository.
"""

from __future__ import annotations

import collections
import concurrent.futures
import os
import pathlib
import pickle
import re
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT), str(ROOT / 'tests')]
if __name__ == '__main__' and sys.argv[1] in ('small', 'random') and len(sys.argv) > 2:
    os.environ['LIMITS_WALK_LIBRARY'] = str(pathlib.Path(sys.argv[2]).resolve())
if 'LIMITS_WALK_LIBRARY' in os.environ:
    sys.path.insert(0, os.environ['LIMITS_WALK_LIBRARY'])

import limits_walk  # noqa: E402
import undo  # noqa: E402

graph = limits_walk.graph
CONFIGS = {
    'CommandConcurrency': graph.CONCURRENCY,
    'TwoInstances': graph.CONCURRENCY,
    'FourTasks': graph.CONCURRENCY,
    'CommandCooldown': graph.COOLDOWN,
    'CooldownRateTwo': graph.COOLDOWN,
    'CooldownDynamic': graph.COOLDOWN,
    'CooldownKeys': graph.COOLDOWN,
}


def make(walk, file=None):
    """Make one walk, in a process of its own. Returns what to print, the steps that were taken, and an error."""
    began = time.time()
    model = pickle.loads(pathlib.Path(file).read_bytes()) if file else None
    tour = walk.tour(model)
    states, steps = tour.all_steps()
    error = None
    try:
        tour.run()
    except limits_walk.Mismatch as mismatch:
        error = str(mismatch)
    taken = steps & tour.taken
    parts = f'{len(states):>7} states {len(steps):>8} steps {len(taken):>8} taken {tour.counts["steps"]:>9} moves'
    places = (
        f' {len(tour.known)} places {sum(map(len, tour.known.values()))} moves to make'
        if hasattr(tour, 'every_place')
        else ''
    )
    return f'{str(walk):60}{parts} {time.time() - began:6.0f} s{places}', steps - taken, error


def split(model, n):
    """The part of a graph that begins at its nth initial state."""
    order = [model.initial[n]]
    index = {order[0]: 0}
    for number in order:
        for targets in model.steps[number].values():
            for target in targets:
                if target not in index:
                    index[target] = len(order)
                    order.append(target)
    steps = [{key: [index[t] for t in targets] for key, targets in model.steps[number].items()} for number in order]
    return graph.Graph(model.facts, [model.states[number] for number in order], [0], steps)


def full(command, names):
    """Returns whether each walk agreed, and each step of each graph was taken."""
    good = True
    began = time.time()
    with tempfile.TemporaryDirectory(prefix='walk-') as folder, concurrent.futures.ProcessPoolExecutor(JOBS) as pool:
        waiting = {}
        for name in names:
            model = graph.build(command, CONFIGS[name], name)
            count = sum(len(targets) for steps in model.steps for targets in steps.values())
            print(name, model.facts['tlc_states'], 'states and', model.facts['tlc_steps'], 'steps of TLC, which are',
                  len(model.states), 'and', count, 'without the numbers of semaphores and without repetitions', flush=True)  # fmt: skip
            if CONFIGS[name] == graph.CONCURRENCY:
                # With four tasks, that would be millions of moves, and take hours
                choices = [{'every_place': name != 'FourTasks'}, *limits_walk.CONCURRENCY_OPTIONS[1:]]
            else:
                one_length = len({per for state in model.states for per in state.per if per is not None}) == 1
                choices = limits_walk.FIXED_OPTIONS if one_length else limits_walk.COOLDOWN_OPTIONS
            for part in range(len(model.initial)):
                file = pathlib.Path(folder, f'{name}-{part}')
                file.write_bytes(pickle.dumps(split(model, part)))
                for options in choices:
                    if options.get('above') and model.states[model.initial[part]][0] == 'app':
                        options = {key: value for key, value in options.items() if key != 'above'}
                        if options in choices:
                            continue  # the decorator of app_commands.checks is always below
                    walk = limits_walk.Walk(name, 0, options)
                    waiting[pool.submit(make, walk, file)] = (name, part)
            del model
        left = {}
        for done in concurrent.futures.as_completed(waiting):
            line, missing, error = done.result()
            print(waiting[done][1], line, flush=True)
            if error:
                good = False
                print(error, flush=True)
            left[waiting[done]] = left.get(waiting[done], missing) & missing
    for (name, part), missing in sorted(left.items()):
        if missing:
            good = False
            print(f'{name} {part}: {len(missing)} steps were never taken, for example {sorted(missing, key=repr)[0]}')
    print('every step of every graph was taken' if good else 'NOT COMPLETE', f'{time.time() - began:.0f} s')
    return good


def small():
    good = True
    left = {}
    with concurrent.futures.ProcessPoolExecutor(JOBS) as pool:
        walks = limits_walk.small_walks()
        for walk, (line, missing, error) in zip(walks, pool.map(make, walks)):
            print('MISMATCH' if error else 'ok      ', line, flush=True)
            if error:
                good = False
                print('    ' + error.replace('\n', '\n    '), flush=True)
            part = walk.graph, walk.part
            left[part] = left.get(part, missing) & missing
    complete = not any(left.values())
    print('every step was taken' if complete else 'NOT EVERY STEP WAS TAKEN')
    return good and complete


RANDOM_RUNS = [('limit', seed) for seed in range(12)] + [('cooldown', seed) for seed in range(24)]


def random_run(what):
    import test_ext_commands_limits_fuzz as fuzz

    kind, seed = what
    try:
        (fuzz.test_limit_for_long if kind == 'limit' else fuzz.test_cooldown_for_long)(seed)
    except Exception as error:
        return f'{type(error).__name__}: {error}'.splitlines()[0]


def random_runs():
    good = True
    with concurrent.futures.ProcessPoolExecutor(JOBS) as pool:
        for (kind, seed), error in zip(RANDOM_RUNS, pool.map(random_run, RANDOM_RUNS)):
            good = good and not error
            print('MISMATCH' if error else 'ok      ', f'{kind} {seed}', error or '', flush=True)
    return good


def random_without_fixes(parts):
    chosen = [('random', name) for name in undo.UNDO if any(part in name for part in parts)]
    with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
        for (_, name), out in zip(chosen, pool.map(undone, chosen)):
            found = [line.split(maxsplit=3)[3] for line in out.splitlines() if line.startswith('MISMATCH')]
            errors = collections.Counter(error for error in found if 'the test is weak' not in error)
            print(f'{name}: {sum(errors.values())} of {len(RANDOM_RUNS)} runs {dict(errors)}', flush=True)
            if sum(line.startswith(('ok ', 'MISMATCH')) for line in out.splitlines()) != len(RANDOM_RUNS):
                print(out)


def undone(item):
    mode, name = item
    with undo.undone(name) as folder:
        command = [sys.executable, __file__, mode, str(folder)]
        environment = {**os.environ, 'JOBS': '1'}
        run = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment)
    return run.stdout.decode(errors='replace')


def without_fixes(parts):
    """Returns whether the walk noticed each missing fix."""
    chosen = [('small', name) for name in undo.UNDO if any(part in name for part in parts)]
    noticed_all = bool(chosen)
    with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
        for (_, name), out in zip(chosen, pool.map(undone, chosen)):
            blocks = out.split('\nMISMATCH')
            noticed = len(blocks) - 1 + out.startswith('MISMATCH')
            noticed_all = noticed_all and noticed > 0 and 'Traceback' not in out
            print(
                f'{"noticed    " if noticed else "NOT NOTICED"} {name}: by {noticed} of {len(limits_walk.small_walks())} walks'
            )
            if 'Traceback' in out:
                print(out)
            elif noticed:
                print(first_mismatch(out), flush=True)
    return noticed_all


def first_mismatch(out):
    """The one that was found after the fewest moves or runs."""
    found = []
    lines = out.splitlines()
    for n, line in enumerate(lines):
        if line.startswith('MISMATCH'):
            block = [line[9:].split('  ')[0]]
            for more in lines[n + 1 :]:
                if not more.startswith('    '):
                    break
                block.append(more)
            found.append('\n'.join(block))
    return min(found, key=lambda text: int(re.findall(r'\n    (?:step|run) (\d+)', text)[0]))


JOBS = int(os.environ.get('JOBS') or os.cpu_count() or 1)
if __name__ == '__main__':
    if sys.argv[1] == 'small':
        ok = small()
    elif sys.argv[1] == 'random':
        ok = random_runs()
    elif sys.argv[1] == 'random-undo':
        random_without_fixes(sys.argv[2].split(',') if len(sys.argv) > 2 else [''])
        ok = True
    elif sys.argv[1] == 'undo':
        ok = without_fixes(sys.argv[2].split(',') if len(sys.argv) > 2 else [''])
    else:
        ok = full(sys.argv[2], sys.argv[3].split(',') if len(sys.argv) > 3 else list(CONFIGS))
    sys.exit(not ok)
