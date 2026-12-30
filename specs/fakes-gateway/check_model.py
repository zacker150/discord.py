"""Run the seven model mutations through the shared TLC runner in a temporary directory."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main(runner):
    properties = ['Greeting', 'Acknowledged', 'Ready', 'Ordered', 'Logout', 'Invalidated', 'Progress']
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy(here / 'Gateway.tla', root)
        args = []
        for fault, name in enumerate(properties, 1):
            kind = 'PROPERTY' if name in ('Ordered', 'Logout', 'Progress') else 'INVARIANT'
            cfg = f'CONSTANTS Bound = 4 Fault = {fault}\nSPECIFICATION Spec\n{kind} {name}\n'
            (root / f'{name}.cfg').write_bytes(cfg.encode())
            args.append(f'{name}.cfg:Gateway.tla')
        subprocess.run([sys.executable, str(runner), '--heap', '512m', '--all', 'logs', *args], cwd=root)
        for name in properties:
            log = (root / 'logs' / f'{name}.log').read_text(errors='replace')
            if not ('is violated' in log or 'Temporal properties were violated' in log):
                raise AssertionError(log)
            print(name, *[l for l in log.splitlines() if 'distinct states found' in l or 'Finished in' in l])


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
