"""Run individual source mutations against the same tests, never writing to the checkout."""

import asyncio
import inspect
import itertools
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
    ('I1', 'threshold', '50 <= threshold <= 250', '50 <= threshold < 250'),
    ('I1', 'presence_fields', "self.presence = d.get('presence')", 'self.presence = None'),
    ('R4', 'presence_fields', "and 'afk' in d", 'and True'),
    ('R4', 'presence_fields', "and 'since' in d", 'and True'),
    ('R4', 'presence_fields', "and isinstance(a.get('name'), str)", 'and True'),
    ('R4', 'presence_fields', "and type(a.get('type')) is int", ''),
    ('I1', 'legacy', "if isinstance(activity, dict) and 'game' in activity", 'if False'),
    ('I4', 'poll', 'and not self.intents & 32768:', 'and True:'),
    ('I3', 'poll', 'DM_BITS = {12, 13, 14, 25}', 'DM_BITS = {12, 13, 14}'),
    ('M1', 'extra_members', 'lookup.pop(key, None)', 'lookup.get(key)'),
    ('M2', 'extra_members', 'if missing:', 'if missing and found:'),
    ('V1', 'refused', "('self_deaf', 'self_mute')", "('self_deaf',)"),
    ('V1', 'refused', "or 'channel_id' not in d", 'or False'),
    ('I3', 'thread_schema', "payloads.validate('thread_member', m, allow_extra=True)", 'pass'),
    ('I3', 'thread_schema', "payloads.validate('presence_update', m['presence'], allow_extra=True)", 'pass'),
    ('H1', 'yield_memory', 'self.hosts.get(URL(url).path, Plan())', 'Plan()'),
    ('H4', 'plausible', 'if d in self.sent:', 'if True:'),
    ('H4', 'memory_read', 'if d in self.sent:', 'if d == max(self.sent):'),
    ('S2', 'impossible', 'seq not in session.delivered', 'seq > len(session.events)'),
    ('C3', 'retention', 'lifetime: float = 115', 'lifetime: float = 114'),
    ('G1', 'manual_replies', 'if self.manual_guilds:', 'if False:'),
    ('M2', 'manual_replies', 'conn.manual_members = plan.manual_members', 'conn.manual_members = False'),
    ('S3', 'wrong_resume', "if 'session_id' not in d:", 'if False:'),
    ('H1', 'heartbeat', 'heartbeat_interval=self.interval', 'heartbeat_interval=0'),
    ('H2', 'heartbeat', 'packet(11)', 'packet(1)'),
    ('H2', 'heartbeat', 'self.owed = True', 'self.owed = False'),
    ('H3', 'heartbeat', 'now > c.deadline', 'now >= c.deadline'),
    ('H3', 'heartbeat', 'if timeout is None else timeout', 'if True else timeout'),
    ('H3', 'heartbeat_deadline', 'interval / 1000 + 1', 'interval / 1000'),
    ('H3', 'heartbeat_deadline', 'interval * 60 / 41250', '60.0'),
    ('H4', 'heartbeat', 'if self.session and d is not None:', 'if self.session and d:'),
    ('P1', 'wire_size', 'if not isinstance(raw, str):', 'if not isinstance(raw, str) or len(raw.encode()) > 4096:'),
    ('P1', 'wire_size', 'if not isinstance(raw, str):', 'if not isinstance(raw, str) or len(raw.encode()) >= 20000:'),
    ('H3', 'measured_close', "c.reject(1000, 'heartbeat timeout')", "c.reject(4000, 'heartbeat timeout')"),
    ('H3', 'measured_close', 'interval * 60 / 41250', 'interval / 1000'),
    ('C3', 'measured_close', "reason != 'decode'", 'True'),
    ('C3', 'measured_close', "reason != 'decode'", 'False'),
    ('R4', 'presence_fields', "and 'status' in d", 'and True'),
    ('R4', 'presence_legacy_update', "d = dict(d, status='online')", 'pass'),
    ('R4', 'presence_legacy_update', 'd = self.normalize_presence(d)', 'pass'),
    ('R4', 'windows', 'times.clear()', 'prune(times, now, 20)'),
    (
        'R4',
        'windows_of_a_session',
        'times = self.session.status_times',
        "times = self.__dict__.setdefault('status_times', deque())",
    ),
    ('M1', 'extra_members', 'min(limit or 100, 100)', 'min(limit, 100)'),
    ('M1', 'extra_members', "if snow(d.get('guild_id')) and not g:", 'if False:'),
    ('S2', 'confirmed', 'self.session.min_seq = max(self.session.min_seq, d)', 'pass'),
    ('S2', 'confirmed', 'session.min_seq = len(session.events)', 'session.min_seq = seq'),
    ('S2', 'confirmed', 'if seq < session.min_seq:', 'if False:'),
    ('S2', 'wrong_resume', "self.gateway.violations.append('resume sequence')", 'session.expire()'),
    (
        'S2',
        'wrong_resume',
        "if self.gateway.revoked or d.get('token') != self.gateway.token:\n            self.gateway.violations",
        'if False:\n            self.gateway.violations',
    ),
    ('I1', 'measured_login', "if 'properties' in d and props is None:", 'if False:'),
    ('P2', 'measured_login', "url.query.get('v', '6')", "url.query.get('v', '10')"),
    ('P2', 'schema', 'payloads.validate(kind, data, allow_extra=True)', 'pass'),
    ('P2', 'extra_fields', 'payloads.validate(kind, data, allow_extra=True)', 'payloads.validate(kind, data)'),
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
    (
        'C1',
        'wrong_resume',
        "self.gateway.violations.append('resume sequence')",
        "return self.reject(4007, 'resume sequence')",
    ),
    ('C2', 'client_disconnect', '(1000, 1001)', '(1000,)'),
    ('C2', 'client_disconnect', 'code not in (1000', 'code in (1000'),
    ('C3', 'disconnect', 'RECONNECT - {4001, 4005, 4007, 4009}', 'RECONNECT'),
    ('C3', 'disconnect', 'code in RESUMABLE or code in (1000, 1006)', 'False'),
    ('C3', 'parameters', 'now < self.disconnected + lifetime', 'now <= self.disconnected + lifetime'),
    ('S1', 'replay', 'len(self.events) + 1', 'len(self.events) + 2'),
    ('S2', 'replay', 'session.events[seq:]', 'session.events[seq:][::-1]'),
    ('S2', 'replay', "session.emit('RESUMED', {})", 'pass'),
    ('S2', 'parameters', 'session.version, session.encoding', 'self.version, self.encoding'),
    ('S2', 'parameters', 'if (session.version,', 'if self.url != URL(session.resume_url) or (session.version,'),
    ('S3', 'replay', 'if not data and self.session', 'if data and self.session'),
    ('S3', 'parameters', 'elif first == 7:', 'elif first == 77:'),
    (
        'R1',
        'rates',
        'if op == 1:\n            if d is not None',
        'if op == 1:\n            self.times.append(now)\n            if d is not None',
    ),
    ('R1', 'rates', 'len(self.times) >= 120', 'len(self.times) > 120'),
    ('R1', 'rates', 'self.times, now, 60', 'self.times, now, 59'),
    ('R2', 'buckets', 'shard % gw.max_concurrency', 'shard'),
    ('R2', 'buckets', 'gw.buckets[key] + 5', 'gw.buckets[key] + 4'),
    ('R2', 'buckets', 'if previous and sum', 'if False and sum'),
    ('R3', 'day', '1000 if len(self.guilds)', '1001 if len(self.guilds)'),
    ('R3', 'day', 'self.starts, now, 86400', 'self.starts, now, 86401'),
    ('R3', 'day', 'gw.revoked = True', 'gw.revoked = False'),
    ('R3', 'day', 'round(left * 1000)', 'round(left)'),
    ('R3', 'measured_daily_limit', 'gw.starts.append(gw.now())  # Measured', 'pass  # Measured'),
    ('R3', 'measured_daily_limit', "if answer == 4013 and 'session_id' not in d:", 'if False:'),
    ('R3', 'measured_daily_limit', "if answer == 4013 and 'session_id' not in d:", 'if answer == 4013:'),
    ('R3', 'measured_daily_limit', "if answer == 4013 and 'session_id' not in d:", "if 'session_id' not in d:"),
    ('R4', 'presence_rate', 'len(times) >= 5', 'len(times) >= 6'),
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
    ('M1', 'members', 'min(limit or 100, 100)', 'limit'),
    ('M1', 'members', 'elif len(found) < 100:', 'elif len(found) <= 100:'),
    ('M1', 'members', 'startswith(normalize(q))', 'endswith(normalize(q))'),
    ('M2', 'members', '<= 32', '< 32'),
    ('M2', 'members', '(len(found) + 999)', '(len(found) + 998)'),
    ('M2', 'members', 'chunk_index=index', 'chunk_index=0'),
    ('M2', 'members', "meta['not_found'] = missing", "meta['not_found'] = []"),
    ('M2', 'members', 'and session.intents & 256:', ':'),
    ('M3', 'members', 'now + 30', 'now + 31'),
    ('M3', 'members', 'until > now', 'until >= now and gid in self.gateway.requests'),
    ('M3', 'members', 'retry_after=float(until - now)', 'retry_after=0.0'),
    ('V1', 'other_requests', 'self.voice(data)', '[]'),
    ('V1', 'other_requests', "return self.invalid('voice')", 'return None'),
    ('Z1', 'compressed_packets', 'data = zlib.compress(raw.encode())', 'pass'),
    ('Z1', 'compressed_packets', 'elif self.conn.packets and item', 'elif item'),
    ('Z1', 'compressed_packets', "self.conn.packets and item['t'] in ('READY', 'GUILD_CREATE')", 'self.conn.packets'),
    ('Z1', 'compressed_packets', "('READY', 'GUILD_CREATE')", "('READY',)"),
    ('Z1', 'compressed_packets', "('READY', 'GUILD_CREATE')", "('READY', 'GUILD_CREATE', 'GUILD_MEMBERS_CHUNK')"),
    ('seen', 'seen', 'self.reading and self.messages.empty()', 'self.messages.empty()'),
    ('reply', 'reply_waits_for_the_reader', 'asyncio.wait(reading, timeout=0.1)', 'asyncio.wait(reading, timeout=0)'),
    ('reply', 'reply_waits_for_the_reader', 'asyncio.wait(reading, timeout=0.1)', 'asyncio.wait(reading)'),
    ('Z2', 'same_wire', 'zlib.Z_SYNC_FLUSH', 'zlib.Z_FINISH'),
    ('Z3', 'same_wire', 'self.encoder.FLUSH_BLOCK', 'self.encoder.FLUSH_FRAME'),
    ('S2', 'identity', 'session_id=session.id', "session_id='bogus'"),
    ('I1', 'identity', 'v=self.version,', 'v=7,'),
    ('I1', 'identity', "application=dict(id=gw.user['id']", "application=dict(id='975'"),
    (
        'S2',
        'identity',
        'if not session or not session.alive',
        'if not session or len(self.gateway.sessions)>1 or not session.alive',
    ),
    ('H4', 'bad_heartbeat', 'type(d) is not int or d < 0', 'False'),
    ('I1', 'login_errors', "type(d.get('capabilities', 0)) is not int", 'False'),
    ('I1', 'legacy', "props.get(k, props.get('$' + k))", 'props.get(k)'),
    ('I1', 'login_errors', "type(d.get('compress', False)) is not bool", "type(d.get('compress', False)) not in (bool,str)"),
    ('R4', 'windows', 'now >= times[0] + 20', 'now > times[0] + 20'),
    ('R1', 'rates', 'prune(self.times, now, 60', 'self.session or prune(self.times, now, 60'),
    (
        'R4',
        'activities',
        'if not presence(d):',
        "if 'activities' in d and not presence(d):",
    ),
    ('R4', 'activities', "a['type'] in range(6)", 'True'),
    ('P2', 'parameters', "conn.compression not in (None, 'zlib-stream', 'zstd-stream')", "conn.compression == 'zlib'"),
    (
        'S2',
        'identity',
        'session.disconnected = None',
        "session.disconnected = None\n        session.events[0]['d']['session_id']='wrong'",
    ),
    ('M2', 'members', 'len(self.events) + 1', "1 if name=='GUILD_MEMBERS_CHUNK' else len(self.events)+1"),
    ('I3', 'subscriptions', 'VOICE_CHANNEL_EFFECT_SEND VOICE_STATE_UPDATE', 'VOICE_CHANNEL_EFFECT_SEND'),
    ('I3', 'subscriptions', "25: 'MESSAGE_POLL_VOTE_ADD MESSAGE_POLL_VOTE_REMOVE'", "25: ''"),
    ('I3', 'subscriptions', "5: 'WEBHOOKS_UPDATE'", "5: ''"),
    ('M1', 'selectors', 'if not q and not limit:', 'if not q:'),
    ('M1', 'selectors', 'ids = [ids]', "return self.invalid('scalar')"),
    ('M1', 'selectors', 'if not all(snow(i) for i in ids):', 'if not all(type(i) is int and snow(i) for i in ids):'),
    (
        'C3',
        'retention_deadline',
        'if now < self.disconnected + lifetime:',
        'if not lifetime or now < self.disconnected + lifetime:',
    ),
    ('C3', 'retention_deadline', 'session.disconnected = None', 'session.disconnected = session.disconnected'),
    ('C3', 'retention_deadline', 'session.disconnected = None', 'session.disconnected = 1'),
    (
        'S1',
        'repeated',
        'if self.connection is not None:\n            self.connection.enqueue(event)',
        "if self.connection is not None and not (name=='USER_UPDATE' and len(self.connection.data(1))==4 and self.connection.owed):\n            self.connection.enqueue(event)",
    ),
    ('C3', 'expiry', 'self.session.disconnected = self.gateway.now()', 'self.session.disconnected = None'),
    ('R3', 'identity', 'gw.starts.append(now)', "if 'shard' not in d: gw.starts.append(now)"),
    (
        'S1',
        'repeated',
        'def route(self, name, data: dict):',
        "def route(self, name, data: dict):\n        if name=='USER_UPDATE' and self.connection and self.connection.data(1)==[1,1,1] and self.connection.owed: return",
    ),
    ('S2', 'second_resume', 'previous.signal(9, False)', 'previous.close(4000)'),
    ('S2', 'invalidated', 'self.sent.clear()\n        session = self.session', 'session = self.session'),
    ('S3', 'invalidated', 'if op in (2, 6):', "if op in (2, 6) and self.out[-1]['op'] != 9:"),
    ('I4', 'nested_messages', "if data.get('referenced_message'):", 'if False:'),
    ('I4', 'nested_messages', "if 'message_snapshots' in data:", 'if False:'),
    ('I3', 'thread_intent', "GUILD['THREAD_MEMBERS_UPDATE'] = 1 | 2", "GUILD['THREAD_MEMBERS_UPDATE'] = 2"),
    ('M1', 'invalid_members', "type(d.get('limit', 0)) is not int", 'False'),
    (
        'G2',
        'outage',
        "if g.get('unavailable') or self.manual_members:\n                return\n            lookup",
        'if self.manual_members:\n                return\n            lookup',
    ),
    ('H4', 'delivered_cursor', 'conn.buffered = True', 'conn.buffered = False'),
    ('H4', 'memory_read', 'if self.session and d is not None:', 'if self.session:'),
    ('H4', 'bad_heartbeat', 'if self.session and d is not None:', 'if d is not None:'),
    ('S2', 'identity', 'self.out.append(deepcopy(event))', 'self.out.append(event)'),
]


def check(source, name):
    module = types.ModuleType('fakes.gateway')
    sys.modules[module.__name__] = module
    exec(compile(source, str(SOURCE), 'exec'), module.__dict__)
    wire = name in (
        'same_wire',
        'compressed_packets',
        'seen',
        'reply_waits_for_the_reader',
        'threshold',
        'delivered_cursor',
        'yield_memory',
        'plausible',
        'memory_read',
        'manual_replies',
    )
    suffix = '_wire' if wire else '_model' if name == 'repeated' else ''
    test = runpy.run_path(str(TESTS / f'test_fakes_gateway{suffix}.py'))['test_' + name]
    if name == 'same_wire':
        for method in ['zlib-stream', 'zstd-stream']:
            test.hypothesis.inner_test(method, ['a', 'b'], 1)
    elif name == 'seen':
        asyncio.run(test(memory=True))
    elif inspect.iscoroutinefunction(test):
        asyncio.run(test())
    elif hasattr(test, 'pytestmark'):
        grids = []
        for mark in test.pytestmark:
            labels, values = mark.args
            grids.append([dict(zip(labels.split(','), row if ',' in labels else (row,))) for row in values])
        for args in itertools.product(*grids):
            test(**{key: value for group in args for key, value in group.items()})
    else:
        test()


def main():
    source = SOURCE.read_text(encoding='utf8')
    for test in sorted(set(case[1] for case in CASES)):
        check(source, test)
    survivors = []
    for rule, test, old, new in CASES:
        if source.count(old) != 1:
            raise ValueError(old, source.count(old))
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
