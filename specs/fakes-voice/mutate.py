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
    (
        'G1',
        'complete_graph',
        'events.append(self.allocate(self.renamed(), new_token=not keeps_token))',
        'self.allocate(self.renamed(), new_token=not keeps_token)',
    ),
    ('G2', 'complete_graph', 'full and not move_members', 'full'),
    ('G3', 'gateway', "self.token = f't{self.generation}'", "self.token = 'same'"),
    ('G3', 'gateway', 'self.expired.add(self.token)', 'pass'),
    ('G3', 'measured_moves', 'requested and self.channel is not None', 'False'),
    ('G3', 'complete_graph', 'requested and self.channel is not None', 'False'),
    ('G3', 'measured_moves', "return f'voice{self.generation + 1}.", "return f'voice2."),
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
    ('U1', 'udp_and_sinks', 'if self.candidates and', 'if False and'),
    ('U2', 'complete_graph', 'if self.mode is not None:\n            return', 'if False:\n            return'),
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
    ('U4', 'strict_wire', 'if self.last_nonce is not None and', 'if False and'),
    ('S1', 'complete_graph', 'if self.objection:', 'if False:'),
    ('S1', 'audio_overtakes_speaking', 'self.rules.expects(addr) and self.rules.objection:', 'False:'),
    ('S1', 'audio_overtakes_speaking', 'await link.seen()\n            self.settle', 'self.settle'),
    ('S1', 'audio_overtakes_speaking', 'for packet, address in early:', 'for packet, address in []:'),
    ('S1', 'audio_without_speaking', 'link.push(self.rules.reject(4020, link.objection))', 'pass'),
    ('S1', 'audio_without_speaking_until_the_end', "self.place.violations.append(f'4020 {link.objection}')", 'pass'),
    ('S1', 'audio_without_speaking_until_the_end', 'if link.ended.is_set() and not link.left:', 'if False:'),
    ('S1', 'audio_without_speaking', 'self.rules.datagrams.extend(packet for packet, _ in early)', 'pass'),
    ('S1', 'memory_audio_without_speaking', 'self.left = not self.ended.is_set()', 'pass'),
    ('S1', 'connection_breaks_before_speaking', ' and ws.close_code != 1006', ''),
    ('S1', 'server_stops_before_speaking', 'self.settle(link)\n            link.end(1000)', 'link.end(1000)'),
    (
        'S1',
        'server_stops_while_speaking_arrives',
        'until(lambda: not any(link.early for link in self.links)), 1)',
        'until(lambda: True), 1)',
    ),
    ('S1', 'discovery_before_speaking', "data[:1] != b'\\0' and self.owner", 'self.owner'),
    ('S1', 'judge_error', 'self.errors.append(exc)\n\n    def settle', 'pass\n\n    def settle'),
    ('S1', 'transport', 'packet = bytes(packet)', 'pass'),
    ('seen', 'link_seen', 'self.reading and self.outbox.empty()', 'self.outbox.empty()'),
    ('S1', 'strict_wire', "not 0 <= data['ssrc'] < 2**32", 'False'),
    ('S1', 'complete_graph', "self.announced.append(data['ssrc'])", 'self.announced.append(self.ssrc)'),
    ('S1', 'complete_graph', 'if self.announced[-1] != self.ssrc:', 'if False:'),
    ('S1', 'last_announced_ssrc', 'if self.announced[-1] != self.ssrc:', 'if self.ssrc not in self.announced:'),
    ('S1', 'last_announced_ssrc', 'if self.announced[-1] != self.ssrc:', 'if self.announced[0] != self.ssrc:'),
    ('S1', 'last_announced_ssrc', "self.announced.append(data['ssrc'])", "mask and self.announced.append(data['ssrc'])"),
    (
        'S1',
        'audio_overtakes_wrong_speaking',
        'self.rules.expects(addr) and self.rules.objection:',
        'not self.rules.announced:',
    ),
    (
        'S1',
        'audio_after_wrong_speaking',
        'self.owner.objection = self.rules.objection',
        "self.owner.objection = 'audio before speaking'",
    ),
    ('S1', 'ssrc_of_each_session', 'p.next_ssrc += 4', 'pass'),
    ('S1', 'ssrc_of_each_session', 'if self.given_ssrc is None:', 'if True:'),
    ('S1', 'complete_graph', 'p.next_ssrc += 4', 'pass'),
    ('S1', 'strict_wire', '0 <= mask <= 7', '0 <= mask <= 8'),
    ('S1', 'strict_wire', "data['delay'] != 0", 'False'),
    ('S2', 'udp_and_sinks', 'self.wants = data', 'self.wants.update(data)'),
    ('S2', 'udp_and_sinks', '0 <= value <= 100', '0 <= value <= 101'),
    ('R1', 'complete_graph', 'Frame(RESUMED, None)', 'Frame(READY, None)'),
    ('R1', 'replay', 'if code in (4006, 4009', 'if code in (4009'),
    ('R2', 'complete_graph', 'if self.acked < self.floor:', 'if False:'),
    ('R2', 'complete_graph', '*replay]', '*reversed(replay)]'),
    ('R3', 'replay', 'self.buffer.sent + 1) % 65536', 'self.buffer.sent + 1) % 65535'),
    ('C1', 'advice', "4021: 'stop'", "4021: 'resume'"),
    ('C1', 'advice', "4015: 'resume'", "4015: 'stop'"),
    ('D1', 'package_and_recovery', "struct.pack('>H', seq)", "struct.pack('<H', seq)"),
    ('D2', 'transport', 'if self.dave.version and', 'if False and'),
    ('D3', 'complete_graph', 'if tid != self.pending:', 'if False:'),
    ('D3', 'epochs', 'self.ready and self.others_ready', 'self.ready'),
    ('D4', 'complete_graph', 'if self.pending == 0:', 'if False:'),
    ('D5', 'epochs', 'self.now() >= self.started', 'self.now() > self.started'),
    ('D6', 'complete_graph', '            self.readd = True', '            self.readd = False'),
    ('D7', 'complete_graph', 'self.epoch += 1\n            self.readd', 'self.epoch += 2\n            self.readd'),
    ('D8', 'complete_graph', 'self.prepare_epoch(1), self.prepare(0, 1)', 'self.prepare(0, 1)'),
    ('D9', 'package_and_recovery', "r.vector() != struct.pack('>Q', user)", 'not r.vector()'),
    ('D9', 'package_and_recovery', 'if not result or result[0] % N != first:', 'if False:'),
    ('D9', 'wire_key_package', 'data in self.used_packages', 'False'),
    ('D9', 'wire_key_package', 'if r.take(17) !=', 'if False and r.take(17) !='),
    ('D10', 'package_and_recovery', 'self.mls = Mls(channel)', 'self.mls = Mls(channel + 1)'),
    ('D11', 'first_valid_commit', 'del self.proposals[ref]', 'pass'),
    ('D12', 'commit_fields', 'sorted(seen) != sorted(self.proposals)', 'False'),
    ('D12', 'commit_fields', 'if r.number(8) != self.epoch:', 'if r.number(8) < 0:'),
    ('D12', 'commit_fields', 'if self.additions:', 'if self.additions and r.pos < len(data):'),
    ('D13', 'package_and_recovery', 'self.bot_leaf if r.dave.readd else None', 'None'),
    # Independent substitutions. Preserve their numbers for reproducibility.
    ('M02', 'graph_place', 'if self.generation != p.generation:', 'if self.generation is None:'),
    ('M03', 'policy', '4009, 4014, 4021, 4022', '4009, 4014, 4022'),
    ('M05', 'graph_session', 'self.buffer.acknowledge(ack)', 'self.buffer.acked=0; self.buffer.acknowledge(ack)'),
    ('M07', 'policy', 'self.version >= 8 and op not in UNNUMBERED', 'op not in UNNUMBERED'),
    ('M12', 'transition_history', 'if not self.version:', 'if False:'),
    ('M13', 'transition_history', 'self.pending = tid', 'self.pending = tid if tid != 0 else 1'),
    ('M14', 'transition_history', 'if op == INVALID and tid in self.membership_ids:', 'if op == INVALID:'),
    ('M15', 'transition_history', 'if self.pending is not None or type(tid)', 'if type(tid)'),
    (
        'M18',
        'transition_history',
        'self.preparing = version\n        self.started',
        'self.preparing = 0 if op == WELCOME and tid == 0 else version\n        self.started',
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
    ('M24', 'delivery', "self.gates['sent'].wait()", 'asyncio.sleep(0)'),
    (
        'M25',
        'policy',
        'and self.heartbeat_timeout is not None',
        'and self.authenticated and self.heartbeat_timeout is not None',
    ),
    ('M26', 'policy', 'if code in (4006, 4009, 4014, 4021, 4022):', 'if code in (4006, 4014, 4021, 4022):'),
    ('M28', 'media', 'and self.generation == self.place.generation and self.source', 'and self.source'),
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
        'self.place.update(dict(guild_id=guild_id, channel_id=channel_id, self_deaf=self_deaf',
        'self.place.update(dict(guild_id=guild_id, channel_id=channel_id, self_deaf=False',
    ),
    ('cut', 'graph_session', 'return [Close(code)]', 'return [Close(4014 if code == 4015 else code)]'),
    ('audio', 'graph_session', 'self.audio.append(frame)', 'if not self.audio:self.audio.append(frame)'),
    ('reply', 'graph_dave', "return self.emit(self.dave.answer(op, data['transition_id']))", 'return []'),
    ('hello', 'graph_session', 'return [Frame(HELLO,', 'return [Frame(6,{}),Frame(HELLO,'),
    ('snapshot', 'history', 'return self._wire\n', 'return self._wire + " "\n'),
    # Remaining second-review cases. IDs refer to the table of survivors.
    ('R04', 'socket_gates', "self.gates['open'].wait()", 'asyncio.sleep(0)'),
    ('R05', 'socket_gates', "self.server.gates['close'].wait()", 'asyncio.sleep(0)'),
    (
        'R08',
        'socket_gates',
        "if parsed.netloc != self.place.endpoint or not self.serves(parsed.netloc) or parsed.scheme != 'wss':",
        'if False:',
    ),
    ('R10', 'discovery_order', 'self.delayed.popleft()', 'self.delayed.pop()'),
    ('R12', 'graph_place', 'self.received.append(raw)\n        if isinstance(raw, bytes):', 'if isinstance(raw, bytes):'),
    ('R13', 'host_change', 'self.asked.set()', 'pass'),
    (
        'R15',
        'deadline_reset',
        'if self.version >= 8:\n                ack',
        'if self.version >= 8 and self.buffer.sent:\n                ack',
    ),
    ('R22', 'policy', 'if self.version < 8 else dict(t=nonce)', 'if self.version < 7 else dict(t=nonce)'),
    ('R24', 'script', 'self.membership_ids.discard(tid)\n            if self.pending', 'pass\n            if self.pending'),
    ('R25', 'script', 'self.membership_ids.discard(tid)\n        elif op', 'pass\n        elif op'),
    ('R32', 'source_binding', 'self.speaking.append(mask)', 'self.speaking.append(1)'),
    (
        'R34',
        'deadline_reset',
        'self.last_beat = self.now()\n        return [Frame(HELLO',
        "self.last_beat = getattr(self,'last_beat',self.now())\n        return [Frame(HELLO",
    ),
    ('R35', 'policy', '4014, 4021, 4022):', '4014, 4021):'),
    (
        'R37',
        'nonce',
        'self.speaking, self.wants, self.commits = [], {}, []',
        "self.speaking, self.wants, self.commits = [], getattr(self,'wants',{}), []",
    ),
    ('R38', 'group_ownership', 'self.dave.package = data', 'self.dave.package = self.dave.package or data'),
    ('R39', 'group_ownership', 'self.additions.pop(ref, None)', 'pass'),
    (
        'leave',
        'gateway',
        'self.generation += 1\n            self.endpoint = self.join_host',
        'self.endpoint = self.join_host',
    ),
    ('initial_sequence', 'replay', '(self.buffer.sent + 1) % 65536', 'self.buffer.sent % 65536'),
    (
        'new_session_id',
        'measured_moves',
        'if channel is not None and session is not None:\n            self.session = str(session)',
        "if channel is not None and changed:\n            self.session = f's{self.generation + 1}'",
    ),
    ('null', 'gateway', 'self.endpoint = endpoint\n        if new', 'self.endpoint = endpoint or HOST\n        if new'),
    (
        'peer_ready',
        'graph_group',
        'self.others_ready, self.ready, self.readd = True',
        'self.others_ready, self.ready, self.readd = False',
    ),
    ('wrapper', 'wire_key_package', 'data = data[4:]', 'pass'),
    ('legacy_echo', 'policy', 'nonce if self.version < 8 else', '0 if self.version < 8 else'),
    ('validate', 'envelope', 'validate_event(frame, self.server.rules.version)', 'pass'),
    ('early_speak', 'graph_session', 'if op == SPEAKING:', 'if op == SPEAKING and self.mode is not None:'),
    ('new_session', 'ssrc_of_each_session', 'self.announced = []  #', "self.announced = getattr(self, 'announced', [])  #"),
    ('early_speak', 'early_speaking', 'if op == SPEAKING:', 'if op == SPEAKING and self.mode is not None:'),
    ('history_ack', 'strict_wire', 'if not self.acked <= absolute <= self.sent:', 'if absolute > self.sent:'),
    ('upper_tid', 'script', 'not 0 <= tid < 65536:', 'not 0 <= tid <= 65536:'),
    ('fresh_nonce', 'nonce', 'self.last_nonce = None', 'self.last_nonce = getattr(self,"last_nonce",None)'),
    (
        'repeated_ack',
        'graph_session',
        'self.buffer.evict(self.buffer.acked)',
        """self.buffer.evict(self.buffer.acked)
                if self.buffer.acked==1 and self.buffer.sent==3 and getattr(self,'once',False):
                    self.buffer.evict(2)
                self.once=True""",
    ),
    (
        'third_resume',
        'graph_session',
        'return [Frame(RESUMED',
        """if getattr(self,'resumes',0)>1:
                self.mode=None
                self.announced=[]
            self.resumes=getattr(self,'resumes',0)+1
            return [Frame(RESUMED""",
    ),
    (
        'late_speaking',
        'graph_session',
        "self.announced.append(data['ssrc'])",
        """self.announced.append(data['ssrc'])
                if len(self.received)>10:
                    self.announced.clear()""",
    ),
    ('violation', 'graph_session', "self.violations.append(f'{code} {reason}')", 'pass'),
    ('initial_package', 'commit_fields', 'if not self.dave.epoch and not self.package:', 'if False:'),
    ('ownership', 'group_ownership', 'self.check_owner()\n        return [', 'return ['),
    ('late_ready', 'group_ownership', 'tid in self.finished and', 'False and'),
    ('detached', 'detached_tick', 'return frames if self.authenticated else []', 'return frames'),
    ('decreasing_nonce', 'nonce', 'counter <= self.last_nonce', 'counter == self.last_nonce'),
    ('sender_loss', 'playback', 'counter <= self.last_nonce', 'counter != self.last_nonce + 1'),
    ('exit_cancel', 'cancel_exit', 'await asyncio.shield(cleanup)', 'await cleanup'),
    (
        'ordinary_discovery',
        'wrong_discovery_port',
        'self.candidates[ip, port] = address',
        'if self.sees_port is not None: self.candidates[ip, port] = address',
    ),
    ('udp_error', 'udp_error', 'self.errors.append(exc)\n\n    async def judge', 'pass\n\n    async def judge'),
    ('media_owner', 'say_requires_current_transport', 'or self.rules.generation != self.place.generation', 'or False'),
    ('held_writes', 'socket_gates', 'self.pending.clear()\n        self.outbox', 'self.outbox'),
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
        if name
        in {
            'history',
            'policy',
            'audio_overtakes_speaking',
            'audio_overtakes_wrong_speaking',
            'audio_after_wrong_speaking',
            'audio_without_speaking',
            'audio_without_speaking_until_the_end',
            'memory_audio_without_speaking',
            'connection_breaks_before_speaking',
            'server_stops_before_speaking',
            'server_stops_while_speaking_arrives',
            'discovery_before_speaking',
            'judge_error',
            'link_seen',
            'transition_history',
            'delivery',
            'host_change',
            'media',
            'reset_group',
            'deadline_reset',
            'discovery_order',
            'script',
            'envelope',
            'group_ownership',
            'nonce',
            'playback',
            'cancel_exit',
            'wrong_discovery_port',
            'udp_error',
            'source_binding',
            'socket_gates',
            'detached_tick',
            'say_requires_current_transport',
        }
        else ''
    )
    tests = runpy.run_path(str(TESTS / f'test_fakes_voice{suffix}.py'))
    if graph:
        tests['test_complete_graph']({name[6:]})
    elif name in ('user', 'session', 'server'):
        tests['test_identity'](name + '_id', dict(user=4004, session=4006, server=4011)[name])
    elif name == 'transport':
        tests['test_transport'](tests['MODE'])
    elif name == 'link_seen':
        asyncio.run(tests['test_link_seen'](memory=True))
    elif name == 'audio_without_speaking':
        asyncio.run(tests['test_audio_without_speaking'](late=False, before=None))
    elif name == 'audio_after_wrong_speaking':
        asyncio.run(tests['test_audio_without_speaking'](late=False, before=tests['MISSPEAK']))
    elif name in ('audio_overtakes_speaking', 'audio_overtakes_wrong_speaking'):
        asyncio.run(tests['test_audio_overtakes_speaking'](tests['MISSPEAK'] if 'wrong' in name else None))
    elif name == 'audio_without_speaking_until_the_end':
        asyncio.run(tests['test_' + name](memory=False, before=None))
    elif name == 'server_stops_before_speaking':
        asyncio.run(tests['test_' + name](memory=False))
    elif name == 'memory_audio_without_speaking':
        asyncio.run(tests['test_audio_without_speaking_until_the_end'](memory=True, before=None))
    elif name == 'early_speaking':
        tests['test_early_speaking'](1)
    elif name == 'last_announced_ssrc':
        for announced in ([2], [1, 2], [2, 1]):
            for flags in (0, 1):
                tests['test_last_announced_ssrc'](announced, early=False, flags=flags)
    elif name == 'cancel_exit':
        asyncio.run(tests['test_cancel_exit'](memory=True, move=True))
    elif name == 'wrong_discovery_port':
        asyncio.run(tests['test_wrong_discovery_port'](memory=True))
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
            area = {
                'G1': 'place',
                'G2': 'place',
                'G3': 'place',
                'D3': 'dave',
                'D4': 'dave',
                'D6': 'group',
                'D7': 'group',
                'D8': 'dave',
            }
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
