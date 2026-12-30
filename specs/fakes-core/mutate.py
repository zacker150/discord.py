"""Run each fault against a pristine copy. A collection or infrastructure error is not a kill."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
# ID, literal source, replacement, test module / optional node
CLOCK = [
    ('C1', 'return max(now, deadline)', 'return now - 1', 'graph'),
    ('C2', 'self._scheduled[0].when()', 'self._scheduled[-1].when()', 'graph'),
    (
        'C2-rounding',
        'self._clock_resolution = math.ulp',
        'self._clock_resolution = 1 + math.ulp',
        'clock::test_adjacent_deadlines',
    ),
    (
        'C3',
        'return super().call_at(when, callback, *args, context=context)',
        'super().call_at(when, callback, *args, context=context)\n        return super().call_at(when, callback, *args, context=context)',
        'graph',
    ),
    ('C4', 'if external:', 'if False:', 'graph'),
    ('C5', 'if sockets:', 'if False:', 'graph'),
    ('C5-ready', 'if ready:', 'if ready and not sockets:', 'graph'),
    ('C6', "raise Hang('nothing left to wake the loop')", 'return now', 'graph'),
    ('C7', 'return max(now, deadline)', 'return now', 'graph'),
    ('C8', 'for task in list(self._tasks):', 'for task in []:', 'clock::test_unhandled'),
    ('C8-handler', 'self.errors.append(context)', 'None', 'graph'),
    ('C9', 'task.cancel()', 'pass', 'clock::test_cleanup_and_patches'),
    ('C9-clock', 'perf_counter=loop.time', 'perf_counter=time.perf_counter', 'clock::test_cleanup_and_patches'),
    ('C9-date', 'loop.time() + loop.wall_offset', 'loop.time()', 'clock::test_datetime'),
    ('C10', 'seconds < 0', 'False', 'clock::test_turns'),
    ('C10-socket', 'if loop._sockets() or loop._external or loop._workers:', 'if False:', 'clock::test_socket_guard'),
    ('C11', 'self._now = _advance(self._now, seconds)', 'self._now = seconds', 'clock::test_thread_clock'),
    ('C12', 'if self._settling and not self._ready and not _due(self):', 'if self._settling:', 'clock::test_turns'),
    (
        'history-timer',
        "getattr(super(), '_run_once')()",
        "getattr(super(), '_run_once')()\n        if self.time()==1 and self._scheduled and self._scheduled[0].when()==2: self._scheduled[0]._callback=lambda *args:None",
        'graph',
    ),
    (
        'history-ready',
        "getattr(super(), '_run_once')()",
        "getattr(super(), '_run_once')()\n        if self.time()==1 and self._scheduled and self._scheduled[0].when()==2: self.call_at(3, lambda: None)",
        'graph',
    ),
    ('lost-generator', 'self.run_until_complete(self.shutdown_asyncgens())', 'break', 'clock::test_cleanup_waves'),
    (
        'one-cleanup-wave',
        'self.run_until_complete(asyncio.wait(tasks))',
        'self.run_until_complete(asyncio.wait(tasks))\n            break',
        'clock::test_cleanup_waves',
    ),
    (
        'skip-ignored',
        'loop._now = _advance(loop.time(), seconds)',
        '_advance(loop.time(), seconds)',
        'clock::test_clock_options',
    ),
    ('ignore-wall-start', 'wall_start + loop.time()', '1700000000 + loop.time()', 'clock::test_clock_options'),
    (
        'context-lost',
        'super().call_at(when, callback, *args, context=context)',
        'super().call_at(when, callback, *args, context=None)',
        'clock::test_settle_and_context',
    ),
    (
        'shadow-ready',
        'events = self._select(0)',
        "events = self._select(0)\n        if self.time()==1 and self._ready and self._ready[0]._args == ('soon',): self.call_soon(lambda: None)",
        'graph',
    ),
    ('thread-ignores-zero', 'if seconds and self.before_sleep:', 'if self.before_sleep:', 'clock::test_clock_options'),
    ('ignore-external-skip', 'loop._sockets() or loop._external', 'loop._sockets()', 'clock::test_clock_options'),
    (
        'do-not-propagate-until-errors',
        'future.set_exception(error)',
        'future.set_result(None)',
        'clock::test_settle_and_context',
    ),
    ('time-patch-mandatory', 'if patch_time else', 'if True else', 'clock::test_clock_options'),
]
PAYLOADS = [
    ('P18', 'if unknown:', 'if False:', 'dispatch_details'),
    ('P19', "all('pending' in m", 'all(True', 'dispatch_details'),
    ('P19-user', "'user' not in data['member']", 'True', 'dispatch_details'),
    ('P20', "data['name'] is not None", 'True', 'dispatch_details'),
    ('P21', "data['type'] == 12", 'True', 'dispatch_details'),
    ('P21-message', "data['type'] in (4, 7)", 'True', 'dispatch_details'),
    ('P1', 'int(value) < 2**64', 'True', 'boundaries'),
    ('P1-string', "r'[0-9]{1,20}'", r"r'\d{1,20}'", 'boundaries'),
    ('P2', 'milliseconds=1)) << 22)', 'milliseconds=1)) << 21)', 'boundaries'),
    ('P3', "if base == 'message'", 'if False', 'boundaries'),
    ('P4', "partial or name.endswith('?')", 'True', 'all_fields'),
    ('P4-optional', "partial or name.endswith('?')", 'partial', 'all_fields'),
    ('P5', "spec.startswith('?') or spec == 'null'", 'True', 'all_fields'),
    ('P6', 'type(value) in _PRIMITIVES[spec]', 'True', 'all_fields'),
    ('P6-list', 'for i, element in enumerate(value):', 'for i, element in enumerate([]):', 'enums_and_nested_fields'),
    ('P7', 'item in enum, field', 'True, field', 'enums_and_nested_fields'),
    ('P8', "re.fullmatch('[0-9]+', value)", 'True', 'enums_and_nested_fields'),
    ('P9', "role['id'] == data['id']", 'True', 'enums_and_nested_fields'),
    ('P10', 'count == 1 if', 'True if', 'enums_and_nested_fields'),
    ('P10-tag', 'else count <= 1', 'else True', 'enums_and_nested_fields'),
    ('P11', "data['type'] in (10, 11, 12)", 'True', 'enums_and_nested_fields'),
    ('P12', "data['unavailable'], path", 'True, path', 'events'),
    ('P13', 'len(value) == 2', 'True', 'events'),
    ('P14', "'guild_id' not in v", 'True', 'enums_and_nested_fields'),
    ('P15', "len(data['members']) <= 1000", 'True', 'events'),
    ('P15-nonce', '.encode()) <= 32', ') <= 32', 'events'),
    ('P15-index', "data['chunk_index'] < data['chunk_count']", "data['chunk_index'] <= data['chunk_count']", 'events'),
    ('P16', "'user' not in data, path", 'True, path', 'resolved'),
    ('P16-dm', "'member' not in data", 'True', 'resolved'),
    ('P17', "key in data.get('users', {})", 'True', 'resolved'),
    ('P17-id', "entry.get('id', key) == key", 'True', 'resolved'),
    ('P17-member', "not {'deaf', 'mute', 'user'}.intersection(member_data)", 'True', 'resolved'),
    ('P17-channel', 'entry.keys() <= set(allowed)', 'True', 'resolved'),
    ('P17-thread', "'thread_metadata' in entry", 'True', 'resolved'),
]


def main(folder):
    tests = folder / 'tests'
    tests.mkdir()
    (tests / 'fakes').mkdir()
    specs = folder / 'specs/fakes-core'
    specs.mkdir(parents=True)
    shutil.copy(ROOT / 'specs/fakes-core/clock.graph', specs)
    for file in (ROOT / 'tests').glob('test_fakes_core*.py'):
        shutil.copy(file, tests)
    for file in ('__init__.py', 'clock.py', 'payloads.py', 'schema.json'):
        shutil.copy(ROOT / 'tests/fakes' / file, tests / 'fakes')
    survivors = []
    for module, cases in [('clock', CLOCK), ('payloads', PAYLOADS)]:
        path = tests / 'fakes' / (module + '.py')
        source = path.read_text(encoding='utf8')
        for rule, before, after, node in cases:
            assert source.count(before) == 1, rule
            path.write_bytes(source.replace(before, after).encode())
            if module == 'payloads':
                node = 'payloads::test_' + node
            name, *suffix = node.split('::')
            target = 'tests/test_fakes_core_' + name + '.py' + ('::' + suffix[0] if suffix else '')
            result = subprocess.run(
                [sys.executable, '-B', '-m', 'pytest', '-xq', target],
                cwd=folder,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            if result.returncode == 0:
                survivors.append(rule)
            elif result.returncode != 1 or b'FAILED' not in result.stdout:
                raise RuntimeError(result.stdout.decode(errors='replace'))
            print(rule, 'survived' if rule in survivors else 'killed', flush=True)
            path.write_bytes(source.encode())
    print('Survivors:', survivors)
    return bool(survivors)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as temp:
        sys.exit(main(Path(temp)))
