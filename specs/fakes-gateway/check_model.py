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
        source = (here / 'Gateway.tla').read_text()
        config = (here / 'Gateway.cfg').read_text()
        shutil.copy(here / 'Gateway.tla', root)
        args = []
        for fault, name in enumerate(faults, 1):
            (root / f'{name}.cfg').write_bytes(config.replace('Fault = 0', f'Fault = {fault}').encode())
            args.append(f'{name}.cfg:Gateway.tla')

        # Also change the environment and representation, outside Serve.
        attempt = r"turn' = <<i,~turn[2]>>"
        event = 'i=6 -> Put'
        edits = {
            'Frozen': (attempt, "turn' = <<i,turn[2]>>"),
            'Invented': ('x = <<0,<<>>,FALSE,<<>>>>', 'x = <<0,<<>>,FALSE,<<1>>>>'),
            'Disabled': ('Attempt(i) ==', 'Attempt(i) == IF i=6 THEN FALSE ELSE'),
            'Misreported': ('Attempt(i) ==', 'Attempt(k) == LET i == IF k=6 THEN 8 ELSE k IN'),
            'Unknown': (
                'Attempt(i) ==',
                "Attempt(i) == IF i=6 THEN /\\ turn' = <<15,~turn[2]>> /\\ Put(p,<<>>,b,<<77>>) /\\ UNCHANGED <<sent,low>> ELSE",
            ),
            'Stutter': ('Attempt(i) ==', 'Attempt(i) == IF i=6 THEN UNCHANGED vars ELSE'),
            'Overflow': ('j>sent', r'j>sent \/ (j=1 /\ n=Bound)'),
            'ExtraState': (
                'Put(2,Append(h,3),b,Append(IF Fault=13 THEN <<>> ELSE suffix,300+n+1))',
                "x' = <<2,Append(h,3),b,Append(suffix,300+n+1),777>>",
            ),
            'NoBranch': (event, 'i=6 -> IF TRUE THEN FALSE ELSE Put'),
            'Partial': (event, r'i=6 -> IF p=2 /\ n=2 THEN FALSE ELSE Put'),
            'ExtraLabel': (attempt, "turn' = <<i,~turn[2],42>>"),
            'ReuseReplay': ('-> n+1\n', '-> low\n'),
            'IgnoredAck': ('i=2 -> n', 'i=2 -> low'),
            'EndOnReject': ('THEN Put(1,h,b,<<-9>>)', 'THEN Stop(TRUE,<<4007>>)'),
            'TimeoutCode': ('Stop(FALSE,<<1000>>)', 'Stop(FALSE,<<4000>>)'),
            'OfflineCursor': ('k>sent', 'k>n'),
        }
        for name, (old, new) in edits.items():
            if source.count(old) != 1:
                raise ValueError(old)
            # Preserve the indentation of the conjunction in Attempt.
            text = source.replace(old, new)
            if old == 'Attempt(i) ==':
                text = text.replace(new + ' /\\', new + '\n              /\\')
            (root / f'{name}.tla').write_bytes(text.replace('MODULE Gateway', 'MODULE ' + name).encode())
            (root / f'{name}.cfg').write_bytes(config.encode())
            args.append(f'{name}.cfg:{name}.tla')
        subprocess.run(
            [sys.executable, str(runner), '--heap', '512m', '--all', 'logs', *args, '--', '-noGenerateSpecTE'], cwd=root
        )
        for name in [*faults, *edits]:
            prop = {'Unfair': 'Progress', 'Invented': 'Property line'}.get(name, '')
            log = (root / 'logs' / f'{name}.log').read_text(errors='replace')
            if not any(
                prop in line and ('violated' in line or 'not satisfied' in line)
                for line in log.splitlines()
                if line.startswith('Error:')
            ):
                raise AssertionError(log)
            errors = [line for line in log.splitlines() if line.startswith('Error:')]
            print(name, errors[0], *[l for l in log.splitlines() if 'distinct states found' in l or 'Finished in' in l])


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
