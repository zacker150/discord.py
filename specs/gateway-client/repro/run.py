"""python run.py [case ...]: show each bug against the installed library. Exit 0 if every case ended as expected."""

import asyncio
import concurrent.futures
import subprocess
import sys
import time
import warnings

if __name__ == '__main__':
    warnings.simplefilter('ignore')
    if sys.argv[1:2] == ['--one']:
        from cases import CASES

        reproduced, evidence = asyncio.run(CASES[sys.argv[2]]())
        print(evidence)
        sys.exit(0 if reproduced else 3)

    from cases import CASES, NOT_BUGS

    def one(name):
        start = time.perf_counter()
        result = attempt(name)
        return result, time.perf_counter() - start

    def attempt(name):
        try:
            return subprocess.run(
                [sys.executable, '-W', 'ignore', __file__, '--one', name], capture_output=True, text=True, timeout=60
            )
        except subprocess.TimeoutExpired as exc:
            return subprocess.CompletedProcess(exc.cmd, 1, '', 'timed out after 60 s')

    # The slowest case first, so that it doesn't run alone at the end
    names = sys.argv[1:] or sorted(CASES, key=lambda name: name != 'heartbeat_thread_outlives_loop')
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for name, (result, seconds) in zip(names, pool.map(one, names)):
            verdict = {0: 'BUG', 3: 'ok '}.get(result.returncode, 'ERR')
            failed += result.returncode != (3 if name in NOT_BUGS else 0)
            print(
                f'{verdict} {seconds:4.1f}s {name}: {result.stdout.strip() if verdict != "ERR" else result.stderr[-1500:]}',
                flush=True,
            )
    sys.exit(bool(failed))
