"""Pass the path of the TLC runner, then a scratch directory outside the repository."""

from pathlib import Path
import subprocess
import sys


CONTRACT_FAULTS = {
    'MissFirst': ('<<now, 1, second', '<<now, 0, second'),
    'MissSecond': ('<<now, first, 1', '<<now, first, 0'),
    'GhostFirst': ('<<now, first, 1', '<<now, IF now=0 THEN 1 ELSE first, 1'),
    'LieCancel': ('"Cancelled2", failed', '"Cancelled1", failed'),
    'DropArrive': ('second, kind, "None"', 'second, "Idle", "None"'),
    'StuckRelease': ('second, "Idle", "None", failed', 'second, source, "None", failed'),
    'LoopSoon': ('THEN source ELSE "Idle"', 'THEN source ELSE source'),
    'LosePromise': ('THEN source ELSE "Idle"', 'THEN "Idle" ELSE "Idle"'),
    'FakeError': ('<<now, first, 1, source, "None", failed', '<<now, first, 1, source, "None", TRUE'),
    'ExtraTime': ('OTHER -> <<now,', 'OTHER -> <<2,'),
    'JumpOnClose': ("Close == Open /\\ s' = <<now,", "Close == Open /\\ s' = <<2,"),
    'CancelWrongTime': (
        "CancelSecond == Open /\\ s' = <<now,",
        "CancelSecond == Open /\\ s' = <<IF first=0 THEN 2 ELSE now,",
    ),
    'DropReadyOnError': ('second, source, "None", TRUE', 'second, "Idle", "None", TRUE'),
    'LoseSibling': ('first, 0, source, "Cancelled2"', '0, 0, source, "Cancelled2"'),
    'LateTwo': ('<<2, 0, 0, "Idle", "Two"', '<<1, 0, 0, "Idle", "Two"'),
    'ForgetSecond': ('<<now, first, 1, source, "None", failed', '<<now, first, 1, source, "None", FALSE'),
    'DisableFirst': ('now < 1', 'now < 0'),
    'AllowLateSecond': ('now < 2', 'now <= 2'),
    'CancelReportsError': ('"Cancelled1", failed', '"Cancelled1", TRUE'),
    'CancelLosesSource': ('second, source, "Cancelled1"', 'second, "Idle", "Cancelled1"'),
    'SwapSource': ('second, kind, "None"', 'second, IF kind = "IO" THEN "Soon" ELSE kind, "None"'),
    'OverwritePromise': ('kind = "Thread"', 'kind # "Socket"'),
    'ReleaseAnywhere': ('Open /\\ source \\in {"Wait", "Socket"}', 'Open'),
    'InventReady': ('IF Fault = "hang" THEN "Wait"', 'IF TRUE THEN "Soon"'),
    'HideError': ('source, "None", TRUE', 'source, "None", failed'),
    'NoTerminalStep': ('Done == ~Open', 'Done == FALSE'),
    'Reopen': ('Done == ~Open /\\ UNCHANGED s', 'Done == ~Open /\\ s\' = [s EXCEPT ![5] = "None"]'),
    'FailCleanClose': ('failed /\\ Fault # "ignore"', 'TRUE'),
}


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
    # Change only the action under test. Contracts is independent of Fault.
    source = Path('Clock.tla').read_text()
    for fault, (before, after) in CONTRACT_FAULTS.items():
        assert source.count(before) == 1, fault
        model = source.replace('MODULE Clock', 'MODULE ' + fault).replace(before, after)
        (scratch / (fault + '.tla')).write_text(model)
        (scratch / (fault + '.cfg')).write_text('SPECIFICATION Spec\nCONSTANT Fault = "none"\nINVARIANT Contracts\n')
        configs.append(f'{fault}.cfg:{fault}.tla')
        faults[fault] = 'Contracts'
    subprocess.run(args + ['--all', str(scratch), *configs, '--', '-noGenerateSpecTE'], cwd=scratch)
    for fault, prop in faults.items():
        log = (scratch / (fault + '.log')).read_text()
        assert 'violated' in log and ('Temporal properties' in log or prop in log), log[-1000:]


if __name__ == '__main__':
    check(*sys.argv[1:])
