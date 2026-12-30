"""Run the server and fairness mutations through the shared TLC runner in a temporary directory."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main(runner):
    faults = [
        'IgnoreIdentify',
        'IgnoreResume',
        'NoDelivery',
        'NoRequest',
        'NoTimeout',
        'NoReconnect',
        'WrongValidity',
        'IgnoreLogout',
        'OptionalResume',
        'NoInvalid',
        'IgnoreOpen',
        'IgnoreBeat',
        'MissingSuffix',
        'Unfair',
    ]
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy(here / 'Gateway.tla', root)
        args = []
        for fault, name in enumerate(faults, 1):
            cfg = f'CONSTANTS Bound = 4 Fault = {fault}\nSPECIFICATION Spec\nPROPERTIES Exact Progress\n'
            (root / f'{name}.cfg').write_bytes(cfg.encode())
            args.append(f'{name}.cfg:Gateway.tla')
        subprocess.run(
            [sys.executable, str(runner), '--heap', '512m', '--all', 'logs', *args, '--', '-noGenerateSpecTE'], cwd=root
        )
        for name in faults:
            prop = 'Progress' if name == 'Unfair' else 'Exact'
            log = (root / 'logs' / f'{name}.log').read_text(errors='replace')
            if not any(prop in line and 'violated' in line for line in log.splitlines() if line.startswith('Error:')):
                raise AssertionError(log)
            print(name, *[l for l in log.splitlines() if 'distinct states found' in l or 'Finished in' in l])


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
