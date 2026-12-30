"""Run the actual assertions against one isolated copy of the rules at a time. No source files change."""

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
    ('S2', 'udp_and_sinks', '0 <= v <= 100', '0 <= v <= 101'),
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
    ('D4', 'complete_graph', 'if tid == 0:', 'if False:'),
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
]


def check(text, name):
    module = types.ModuleType('fakes.voice')
    module.__package__ = 'fakes'
    sys.modules['fakes.voice'] = module
    exec(compile(text, str(SOURCE), 'exec'), module.__dict__)
    suffix = '_model' if name == 'complete_graph' else ''
    tests = runpy.run_path(str(TESTS / f'test_fakes_voice{suffix}.py'))
    if name in ('user', 'session', 'server'):
        tests['test_identity'](name + '_id', dict(user=4004, session=4006, server=4011)[name])
    elif name == 'transport':
        tests['test_transport'](module.__dict__['MODE'])
    else:
        tests['test_' + name]()


def main():
    sys.path.insert(0, str(TESTS))
    text = SOURCE.read_text()
    for name in sorted({row[1] for row in EDITS}):
        check(text, name)
    survivors = []
    for rule, name, old, new in EDITS:
        if text.count(old) != 1:
            raise AssertionError((old, text.count(old)))
        compile(text.replace(old, new), str(SOURCE), 'exec')
        try:
            check(text.replace(old, new), name)
        except (Exception, pytest.fail.Exception) as exc:
            print('killed', rule, name, old, type(exc).__name__)
        else:
            survivors.append((rule, name, old))
    print(len(EDITS) - len(survivors), 'killed, survivors', survivors)
    return bool(survivors)


if __name__ == '__main__':
    sys.exit(main())
