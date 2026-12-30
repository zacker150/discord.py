"""Run individual source mutations against the same tests, never writing to the checkout."""

import asyncio
import inspect
from pathlib import Path
import runpy
import sys
import types
import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / 'tests'
SOURCE = TESTS / 'fakes/gateway.py'
sys.path[:0] = [str(ROOT), str(TESTS)]

# rule, witness, original, replacement. One mutation per execution.
CASES = [
    ('H1', 'heartbeat', 'heartbeat_interval=self.interval', 'heartbeat_interval=0'),
    ('H2', 'heartbeat', 'packet(11)', 'packet(1)'),
    ('H2', 'heartbeat', 'self.owed = True', 'self.owed = False'),
    ('H3', 'heartbeat', 'now > c.deadline', 'now >= c.deadline'),
    ('H3', 'heartbeat', 'self.gateway.interval / 1000', 'self.gateway.interval / 10'),
    ('H4', 'heartbeat', 'd != len(self.session.events)', 'False'),
    ('P1', 'wire_size', 'len(raw.encode())', 'len(raw)'),
    ('P1', 'wire_size', '> 4096', '>= 4096'),
    ('P2', 'schema', 'payloads.validate(kind, data)', 'pass'),
    ('P2', 'parameters', "conn.encoding != 'json'", 'False'),
    ('I1', 'login_errors', '50 <= threshold', '49 <= threshold'),
    (
        'I1',
        'login_errors',
        'not isinstance(props, dict)\n            or not all',
        'not isinstance(props, dict)\n            and not all',
    ),
    ('I1', 'login_errors', "not presence(d['presence'])", 'False'),
    ('I2', 'login_errors', 'intents & ~VALID', 'False'),
    ('I2', 'login_errors', 'intents & PRIVILEGED', '0 & PRIVILEGED'),
    ('I3', 'intents', 'if required and', 'if False and'),
    ('I3', 'intents', "name == 'GUILD_MEMBER_UPDATE' and", 'False and'),
    ('I3', 'thread_intent', "name == 'THREAD_MEMBERS_UPDATE' and", 'False and'),
    ('I4', 'intents', "content='', embeds=[]", "content='leak', embeds=[]"),
    ('I4', 'intents', "data.get('mentions', [])", '[]'),
    ('C1', 'protocol_errors', "4001, 'opcode'", "4002, 'opcode'"),
    ('C1', 'protocol_errors', "4003, 'unauthenticated'", "4001, 'unauthenticated'"),
    ('C1', 'login_errors', "4004, 'authentication'", "4001, 'authentication'"),
    ('C1', 'protocol_errors', "4005, 'duplicate login'", "4001, 'duplicate login'"),
    ('C1', 'protocol_errors', "4007, 'resume sequence'", "4001, 'resume sequence'"),
    ('C2', 'client_disconnect', '(1000, 1001)', '(1000,)'),
    ('C2', 'client_disconnect', 'code not in (1000', 'code in (1000'),
    ('C3', 'disconnect', 'RECONNECT - {4007, 4009}', 'RECONNECT'),
    ('C3', 'disconnect', 'code in self.policy.survive', 'False'),
    ('C3', 'parameters', 'now >= self.expires', 'now > self.expires'),
    ('S1', 'replay', 'len(self.events) + 1', 'len(self.events) + 2'),
    ('S2', 'replay', 'session.events[seq:]', 'session.events[seq:][::-1]'),
    ('S2', 'replay', "session.emit('RESUMED', self.policy.resumed)", 'pass'),
    ('S2', 'parameters', 'session.version, session.encoding', 'self.version, self.encoding'),
    ('S2', 'parameters', 'self.url != URL(self.gateway.resume_url)', 'False'),
    ('S3', 'replay', 'if not data and self.session', 'if data and self.session'),
    ('S3', 'parameters', 'elif first == 7:', 'elif first == 77:'),
    ('R1', 'rates', 'len(self.times) >= 120', 'len(self.times) > 120'),
    ('R1', 'rates', 'self.times, now, 60', 'self.times, now, 59'),
    ('R2', 'buckets', 'shard % gw.max_concurrency', 'shard'),
    ('R2', 'buckets', 'gw.buckets[key] + 5', 'gw.buckets[key] + 4'),
    ('R2', 'buckets', 'self.policy.startup_order\n', 'False\n'),
    ('R3', 'day', '1000 if len(self.guilds)', '1001 if len(self.guilds)'),
    ('R3', 'day', 'self.starts, now, 86400', 'self.starts, now, 86401'),
    ('R3', 'day', 'gw.revoked = True', 'gw.revoked = False'),
    ('R3', 'day', 'round(left * 1000)', 'round(left)'),
    ('R4', 'rates', 'len(self.status_times) >= 5', 'len(self.status_times) >= 6'),
    ('D1', 'guild_changes', '(int(k) >> 22)', '(int(k) >> 23)'),
    ('D1', 'guild_changes', 'else self.shard == 0', 'else True'),
    ('D1', 'sharding_required', 'len(guilds) > 2500', 'len(guilds) > 2501'),
    ('D1', 'sharding_required', 'pair[1] % gw.shard_multiple', 'False'),
    ('G1', 'guild_changes', "guilds=[payloads.unavailable_guild(g['id']) for g in guilds]", 'guilds=[]'),
    ('G1', 'guild_changes', "session.route('GUILD_CREATE',", "session.route('GUILD_DELETE',"),
    ('G2', 'guild_changes', "data['unavailable'] = True", "data['unavailable'] = False"),
    ('G2', 'guild_changes', 'del self.guilds[key]', 'pass'),
    ('G3', 'initial_members', 'size > 75000', 'size >= 75000'),
    ('G3', 'initial_members', 'size > self.threshold', 'size >= self.threshold'),
    ('G3', 'initial_members', 'not self.intents & 256', 'False'),
    ('G3', 'initial_members', 'uid in voice', 'False'),
    ('G3', 'initial_members', "or m.get('nick')", ''),
    ('G3', 'initial_members', "or m['roles']", ''),
    ('G3', 'initial_members', 'uid in online', 'False'),
    ('G3', 'initial_members', "state.items() if k != 'guild_id'", 'state.items() if True'),
    ('M1', 'invalid_members', 'not session.intents & 2', 'False'),
    ('M1', 'members', 'min(limit, 100)', 'limit'),
    ('M1', 'members', '[:100]', '[:101]'),
    ('M1', 'members', 'startswith(normalize(q))', 'endswith(normalize(q))'),
    ('M2', 'members', '<= 32', '< 32'),
    ('M2', 'members', '(len(found) + 999)', '(len(found) + 998)'),
    ('M2', 'members', 'chunk_index=index', 'chunk_index=0'),
    ('M2', 'members', "meta['not_found'] = missing", "meta['not_found'] = []"),
    ('M2', 'members', 'and session.intents & 256:', ':'),
    ('M3', 'members', 'now + 30', 'now + 31'),
    ('M3', 'members', 'until > now', 'until >= now and gid in self.gateway.requests'),
    ('M3', 'members', 'retry_after=float(until - now)', 'retry_after=0.0'),
    ('V1', 'other_requests', 'self.gateway.voice(self, d)', 'pass'),
    ('V1', 'other_requests', "return self.invalid('voice')", 'return None'),
    ('A1', 'other_requests', "soundboard_sounds=g['soundboard_sounds']", 'soundboard_sounds=[{}]'),
    ('A1', 'other_requests', 'f: c.get(f)', 'f: 2'),
    ('Z1', 'payload_compression', 'and self.policy.payload_compression', 'and False'),
    ('Z2', 'same_wire', 'zlib.Z_SYNC_FLUSH', 'zlib.Z_FINISH'),
    ('Z3', 'same_wire', 'self.encoder.FLUSH_BLOCK', 'self.encoder.FLUSH_FRAME'),
]


def check(source, name):
    module = types.ModuleType('fakes.gateway')
    sys.modules[module.__name__] = module
    exec(compile(source, str(SOURCE), 'exec'), module.__dict__)
    wire = name in ('same_wire', 'payload_compression')
    test = runpy.run_path(str(TESTS / ('test_fakes_gateway_wire.py' if wire else 'test_fakes_gateway.py')))['test_' + name]
    if name == 'same_wire':
        for method in ['zlib-stream', 'zstd-stream']:
            test.hypothesis.inner_test(method, ['a', 'b'], 1)
    elif inspect.iscoroutinefunction(test):
        asyncio.run(test())
    elif hasattr(test, 'pytestmark'):
        labels, values = test.pytestmark[0].args
        for row in values:
            test(*(row if ',' in labels else (row,)))
    else:
        test()


def main():
    source = SOURCE.read_text(encoding='utf8')
    for test in sorted(set(case[1] for case in CASES)):
        check(source, test)
    survivors = []
    for rule, test, old, new in CASES:
        assert source.count(old) == 1, (old, source.count(old))
        broken = source.replace(old, new)
        compile(broken, str(SOURCE), 'exec')
        try:
            check(broken, test)
        except (Exception, pytest.fail.Exception) as exc:
            print(rule, old, 'caught by', test, type(exc).__name__)
        else:
            survivors.append((rule, old))
    print(len(CASES) - len(survivors), 'killed,', len(survivors), 'survived', survivors)
    return bool(survivors)


if __name__ == '__main__':
    sys.exit(main())
