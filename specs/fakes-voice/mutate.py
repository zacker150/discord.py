"""Run the actual assertions against one isolated copy of the rules at a time. No source files change."""

import asyncio
import inspect
import runpy
import sys
import types
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[2] / 'tests'
SOURCE = TESTS / 'fakes' / 'voice.py'

# ID, check, original fragment, replacement. Each edit must hit exactly once.
EDITS = [
    ('G1', 'complete_graph', 'events.append(self.allocate(self.endpoint))', 'self.allocate(self.endpoint)'),
    ('G2', 'complete_graph', 'full and not move_members', 'full'),
    ('G3', 'gateway', "return f't{self.generation}'", "return 'same'"),
    ('G4', 'gateway', 'not p.endpoint or not p.channel', 'not p.channel'),
    ('G5', 'gateway', 'self_mute=data[', 'self_mute=not data['),
    ('V1', 'version', 'version < 4', 'version < 3'),
    ('V2', 'version', 'min(version, 8)', 'version'),
    ('A1', 'complete_graph', "data['token'] != p.token", 'False'),
    ('A1', 'user', "data['user_id'] != p.user", 'False'),
    ('A1', 'server', "data['server_id'] != p.guild", 'False'),
    ('A1', 'session', "data['session_id'] != p.session", 'False'),
    ('A2', 'complete_graph', "4003, 'identify first'", "4004, 'identify first'"),
    ('A2', 'complete_graph', 'return self.reject(4005,', 'return self.reject(4004,'),
    ('A2', 'version', "4002, 'malformed credentials'", "4020, 'malformed credentials'"),
    ('A2', 'strict_wire', "4001, 'unknown binary opcode'", "4002, 'unknown binary opcode'"),
    ('A2', 'strict_wire', "4020, 'invalid JSON'", "4002, 'invalid JSON'"),
    ('A3', 'complete_graph', "4001, 'unknown JSON opcode'", "4002, 'unknown JSON opcode'"),
    ('A4', 'version', 'min(maximum, self.peer_version, 1)', 'maximum'),
    ('A4', 'complete_graph', 'if not version and not self.legacy:', 'if False:'),
    ('H1', 'replay', 'else dict(t=nonce)', 'else dict(t=0)'),
    ('H1', 'strict_wire', 'type(nonce) is not int', 'not isinstance(nonce, int)'),
    ('H2', 'strict_wire', "self.buffer.acknowledge(data.get('seq_ack', -1))", 'pass'),
    ('H3', 'deadline', 'self.now() >= self.last_beat', 'self.now() > self.last_beat'),
    ('U1', 'udp_and_sinks', 'DISCOVERY.pack(2, 70', 'DISCOVERY.pack(2, 74'),
    ('U1', 'udp_and_sinks', '(1, 70, self.ssrc)', '(1, size, ssrc)'),
    ('U1', 'udp_and_sinks', 'if self.discovered and', 'if False and'),
    ('U2', 'complete_graph', 'if self.mode is not None:', 'if False:'),
    ('U2', 'complete_graph', "4012, 'unknown transport'", "4004, 'unknown transport'"),
    ('U3', 'complete_graph', 'if mode not in self.modes:', 'if False:'),
    ('U3', 'replay', 'secret_key=list(KEY)', 'secret_key=list(KEY[:-1])'),
    (
        'U4',
        'transport',
        'packet[header:-4], packet[:header], nonce + bytes(20)',
        'packet[header:-4], None, nonce + bytes(20)',
    ),
    ('U4', 'strict_wire', 'or packet[1] != 120', 'or packet[1] != 121'),
    ('U4', 'strict_wire', 'if self.contiguous_nonce and', 'if False and'),
    ('S1', 'complete_graph', 'if not self.speaking or', 'if self.speaking and'),
    ('S1', 'strict_wire', "data['ssrc'] != self.ssrc", 'False'),
    ('S1', 'strict_wire', '0 <= mask <= 7', '0 <= mask <= 8'),
    ('S1', 'strict_wire', "data['delay'] != 0", 'False'),
    ('S2', 'udp_and_sinks', 'self.wants = data', 'self.wants.update(data)'),
    ('S2', 'udp_and_sinks', '0 <= value <= 100', '0 <= value <= 101'),
    ('R1', 'complete_graph', 'Frame(RESUMED, None)', 'Frame(READY, None)'),
    ('R1', 'replay', 'if code in (4006, 4009', 'if code in (4009'),
    ('R2', 'complete_graph', 'if self.acked < self.floor:', 'if False:'),
    ('R2', 'complete_graph', '*replay]', '*reversed(replay)]'),
    ('R3', 'replay', 'self.first + self.sent) % 65536', 'self.first + self.sent) % 65535'),
    ('C1', 'advice', "4021: 'stop'", "4021: 'resume'"),
    ('C1', 'advice', "4015: 'resume'", "4015: 'stop'"),
    ('D1', 'package_and_recovery', "struct.pack('>H', self.seq)", "struct.pack('<H', self.seq)"),
    ('D2', 'transport', 'if self.dave.version and', 'if False and'),
    ('D3', 'complete_graph', 'tid != self.pending', 'False'),
    ('D3', 'epochs', 'self.ready and self.others_ready', 'self.ready'),
    ('D4', 'complete_graph', 'if self.pending == 0:', 'if False:'),
    ('D5', 'epochs', 'self.now() >= self.started', 'self.now() > self.started'),
    ('D6', 'complete_graph', 'self.readd = True', 'self.readd = False'),
    ('D7', 'complete_graph', 'self.epoch += 1\n            self.readd', 'self.epoch += 2\n            self.readd'),
    ('D8', 'complete_graph', 'self.prepare_epoch(1), self.prepare(0, 1)', 'self.prepare(0, 1)'),
    ('D9', 'package_and_recovery', "r.vector() != struct.pack('>Q', user)", 'not r.vector()'),
    ('D9', 'package_and_recovery', 'if not result or result[0] % N != first:', 'if False:'),
    ('D9', 'wire_key_package', 'data in self.used_packages', 'False'),
    ('D9', 'wire_key_package', 'if r.take(17) !=', 'if False and r.take(17) !='),
    ('D10', 'package_and_recovery', 'self.mls = Mls(channel)', 'self.mls = Mls(channel + 1)'),
    ('D11', 'first_valid_commit', 'del self.proposals[ref]', 'pass'),
    ('D12', 'first_valid_commit', 'sorted(seen) != sorted(self.proposals)', 'False'),
    ('D12', 'first_valid_commit', 'if r.number(8) != self.epoch:', 'if r.number(8) < 0:'),
    ('D12', 'first_valid_commit', 'if self.additions:', 'if self.additions and r.pos < len(data):'),
    ('D13', 'package_and_recovery', 'self.bot_leaf if r.dave.readd else None', 'None'),
    # Independent substitutions. Preserve their numbers for reproducibility.
    ('M02', 'graph_place', 'if self.generation != p.generation:', 'if self.generation is None:'),
    ('M03', 'policy', '4009, 4014, 4021, 4022', '4009, 4014, 4022'),
    ('M05', 'graph_session', 'self.buffer.acknowledge(ack)', 'self.buffer.acked=0; self.buffer.acknowledge(ack)'),
    ('M06', 'history', 'return self.close(self.missed)', 'return self.close(4006)'),
    ('M07', 'policy', 'if self.version < 8 and not', 'if False and not'),
    ('M10', 'history', 'if self.newest:', 'if False:'),
    ('M12', 'transition_history', 'if not self.version:', 'if False:'),
    ('M13', 'transition_history', 'self.pending = tid', 'self.pending = tid if tid != 0 else 1'),
    ('M14', 'transition_history', 'if op == INVALID and tid in self.membership_ids:', 'if op == INVALID:'),
    ('M15', 'transition_history', 'if self.pending is not None or type(tid)', 'if type(tid)'),
    (
        'M18',
        'transition_history',
        'self.operation, self.preparing = op, version',
        'self.operation, self.preparing = op, (0 if op == WELCOME and tid == 0 else version)',
    ),
    ('M19', 'transition_history', 'if self.mode is None:', 'if self.mode is None and op != PACKAGE:'),
    (
        'M20',
        'transition_history',
        'self.dave = Transitions(',
        'previous = getattr(self,"dave",None)\n        self.dave = Transitions(',
    ),
    ('M21', 'delivery', 'if ssrc is None or self.rules.wanted(ssrc):', 'if True:'),
    ('M22', 'host_change', 'self.udp.sendto(packet, address)', 'pass'),
    ('M23', 'delivery', 'if self.server.loss[frame.op]:', 'if False:'),
    ('M24', 'delivery', "self.gates['sent'].wait()", 'asyncio.sleep(0)'),
    (
        'M25',
        'policy',
        'if self.heartbeat_timeout is not None and',
        'if self.authenticated and self.heartbeat_timeout is not None and',
    ),
    ('M26', 'policy', 'if code in (4006, 4009, 4014, 4021, 4022):', 'if code in (4006, 4014, 4021, 4022):'),
    ('M28', 'media', 'or self.generation != self.place.generation', 'or False'),
    ('M29', 'media', 'if self.mode == AES:', 'if self.mode == AES and len(self.audio) == 0:'),
    ('M30', 'history', 'self.acked = absolute', 'self.acked = 0 if self.sent > 500 else absolute'),
    (
        'M31',
        'reset_group',
        'if self.dave.version and not frame.endswith',
        'if self.dave.version and self.dave.epoch == 0 and not frame.endswith',
    ),
    (
        'M32',
        'policy',
        'if type(version) is not int or version < 4:',
        'if type(version) is not int or version < 4 or version == 7:',
    ),
    ('M33', 'policy', 'if op == WANTS and self.version >= 5:', 'if op == WANTS:'),
    (
        'M34',
        'delivery',
        'self.place.update(\n                dict(guild_id=guild_id, channel_id=channel_id, self_deaf=self_deaf',
        'self.place.update(\n                dict(guild_id=guild_id, channel_id=channel_id, self_deaf=False',
    ),
    ('cut', 'graph_session', 'return [Close(code)]', 'return [Close(4014 if code == 4015 else code)]'),
    ('audio', 'graph_session', 'self.audio.append(frame)', 'if not self.audio:self.audio.append(frame)'),
    ('reply', 'graph_dave', "return self.emit(self.dave.answer(op, data['transition_id']))", 'return []'),
    ('hello', 'graph_session', 'return [self.hello()] if self.hello_first else []', 'return [self.hello(),Frame(6,{})]'),
    ('snapshot', 'history', 'return self._wire', 'return self._encode()'),
]


def check(sources, name):
    for path in sources:
        module = types.ModuleType('fakes.' + path.stem)
        module.__package__ = 'fakes'
        sys.modules[module.__name__] = module
        exec(compile(sources[path], str(path), 'exec'), module.__dict__)
    sys.modules.pop('test_fakes_voice', None)
    graph = name.startswith('graph_')
    suffix = (
        '_model'
        if graph
        else '_lifecycle'
        if name in {'history', 'policy', 'transition_history', 'delivery', 'host_change', 'media', 'reset_group'}
        else ''
    )
    tests = runpy.run_path(str(TESTS / f'test_fakes_voice{suffix}.py'))
    if graph:
        tests['test_complete_graph']({name[6:]})
    elif name in ('user', 'session', 'server'):
        tests['test_identity'](name + '_id', dict(user=4004, session=4006, server=4011)[name])
    elif name == 'transport':
        tests['test_transport'](tests['MODE'])
    else:
        result = tests['test_' + name]()
        if inspect.iscoroutine(result):
            asyncio.run(result)


def main():
    sys.path.insert(0, str(TESTS))
    sources = {p: p.read_text() for p in (SOURCE.with_name('voice_peer.py'), SOURCE)}
    cases = []
    for rule, name, old, new in EDITS:
        if name == 'complete_graph':
            area = {'G1': 'place', 'G2': 'place', 'D3': 'dave', 'D4': 'dave', 'D6': 'group', 'D7': 'group', 'D8': 'dave'}
            name = 'graph_' + area.get(rule, 'session')
        matches = [p for p, text in sources.items() if old in text]
        assert len(matches) == 1 and sources[matches[0]].count(old) == 1, old
        path = matches[0]
        mutated = sources[path].replace(old, new)
        if rule == 'M20':
            assert mutated.count('    @property\n    def group(self):') == 1
            mutated = mutated.replace(
                '    @property\n    def group(self):',
                '        if previous: self.dave.group = previous.group\n\n    @property\n    def group(self):',
            )
        compile(mutated, str(path), 'exec')
        cases.append((rule, name, path, old, mutated))
    for name in sorted({row[1] for row in cases}):
        check(sources, name)
    survivors = []
    for rule, name, path, old, mutated in cases:
        try:
            check({**sources, path: mutated}, name)
        except (Exception, pytest.fail.Exception) as exc:
            print('killed', rule, name, old, type(exc).__name__, flush=True)
        else:
            survivors.append((rule, name, old))
    print(len(cases) - len(survivors), 'killed, survivors', survivors)
    return bool(survivors)


if __name__ == '__main__':
    sys.exit(main())
