"""Pass the path of the TLC runner, then a scratch directory outside the repository."""

from pathlib import Path
import subprocess
import sys


def check(runner, scratch):
    scratch = Path(scratch).resolve()
    scratch.mkdir(exist_ok=True, parents=True)
    args = [sys.executable, runner, '--heap', '512m']
    subprocess.run(
        args + ['-config', 'Clock.cfg', '-dump', 'dot,actionlabels', str(scratch / 'Clock.dot'), 'Clock.tla'], check=True
    )
    faults = dict(
        Drop='Timers',
        Forget='Failure',
        LostSecond='Preserve',
        back='Monotonic',
        early='Timers',
        cancel='Cancellation',
        wake='Wake',
        hang='Deadlock',
        starve='Progress',
        ignore='Failure',
        leak='Cleanup',
    )
    configs = []
    for fault, prop in faults.items():
        cfg = scratch / (fault + '.cfg')
        cfg.write_text('SPECIFICATION Spec\nCONSTANT Fault = "' + fault + '"\nPROPERTY ' + prop + '\n')
        configs.append(cfg.name + ':Clock.tla')
    (scratch / 'Clock.tla').write_bytes(Path('Clock.tla').read_bytes())
    subprocess.run(args + ['--all', str(scratch), *configs, '--', '-noGenerateSpecTE'], cwd=scratch)
    for fault, prop in faults.items():
        log = (scratch / (fault + '.log')).read_text()
        assert 'violated' in log and ('Temporal properties' in log or prop in log), log[-1000:]


if __name__ == '__main__':
    check(*sys.argv[1:])
