"""Run each fault against a pristine copy. A collection or infrastructure error is not a kill."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
# ID, literal source, replacement, test module / optional node
CLOCK = [
    (
        'swallow-outcome',
        '(error := task.exception()) is not None',
        'isinstance(error := task.exception(), Exception)',
        'clock::test_generator_failures',
    ),
    ('guard-ignores-time', ' or self._now != self._moment', '', 'clock::test_long_runs'),
    (
        'guard-ignores-workers',
        'self._external or self._workers or self._now',
        'self._external or self._now',
        'clock::test_long_runs',
    ),
    ('guard-names-nothing', 'if self._turns > self.endless - 10:', 'if False:', 'clock::test_endless_loop'),
    ('overwrite-cause', 'if primary.__cause__ is None:', 'if True:', 'clock::test_explicit_cause'),
    ('drop-context', 'primary.__context__ = cleanup', 'pass', 'clock::test_explicit_cause'),
    ('abandon-stalled', 'self._cancel(pending)', 'break', 'clock::test_stalled_finalizer'),
    (
        'drop-ready',
        'or self._ready or _due(self) or self._asyncgens',
        'or self._asyncgens',
        'clock::test_last_ready_callback',
    ),
    ('drop-due', 'or _due(self) or self._asyncgens', 'or self._asyncgens', 'clock::test_overdue_timer'),
    (
        'visible-wait',
        'self.run_until_complete(finished)',
        'self.run_until_complete(asyncio.wait(tasks))',
        'clock::test_cleanup_waits_for_peers',
    ),
    (
        'competing-close',
        'self._cancel(tasks - set(self._finalizing.values()))',
        'for gen in self._asyncgens: self.call_soon(self._start_finalizer, gen)\n                    self._cancel(tasks - set(self._finalizing.values()))',
        'clock::test_background_context_manager',
    ),
    (
        'cancel-shield',
        'self.run_until_complete(until(lambda: not self._finalizing))',
        'self.stop()\n                        self.run_forever()\n                        self._cancel(asyncio.all_tasks(self) - set(self._finalizing.values()))',
        'clock::test_retained_flush[shield]',
    ),
    ('stale-worker', 'any(not f.done() for f in loop._workers)', 'loop._workers', 'clock::test_completed_executor'),
    ('mask-primary', 'raise primary from cleanup', 'raise cleanup from primary', 'clock::test_primary_failure[ValueError]'),
    ('anonymous-hang', '{list(self._finalizing)!r} {pending!r}', '', 'clock::test_stalled_finalizer'),
    (
        'stale-error',
        'task = super().create_task(coro, **kwargs)',
        'task = super().create_task(coro, **kwargs)\n        self.errors.clear()',
        'clock::test_sticky_errors',
    ),
    (
        'phantom-timer',
        'self._selector.select = self._poll',
        'self._selector.select = self._poll\n        self.call_at(3, lambda: None) if self.now == 2 else None',
        'clock::test_initial_state_and_nested_promises',
    ),
    ('nested', 'self._external += 1', 'self._external = 1', 'clock::test_initial_state_and_nested_promises'),
    (
        'wakePipe',
        "getattr(super(), '_make_self_pipe')()",
        "raise AssertionError('missing pipe')",
        'clock::test_pipe_registration',
    ),
    ('realOffset', 'loop._fake_offset, seconds', 'loop._fake_offset, seconds * 2', 'clock::test_real_drain_and_offset'),
    (
        'readyContext',
        'return super().call_soon(callback, *args, context=context)',
        'return super().call_soon(callback, *args, context=None)',
        'clock::test_due_and_ready',
    ),
    (
        'due',
        'if self._settling and not self._ready and not _due(self):',
        'if self._settling and not self._ready:',
        'clock::test_due_and_ready',
    ),
    (
        'customPool',
        'if executor is None:',
        "if executor is not None: raise ValueError('no custom pool')\n        if executor is None:",
        'clock::test_executor_delivery',
    ),
    ('realDrain', 'if loop._ready or _due(loop):', 'if False:', 'clock::test_real_drain_and_offset'),
    (
        'guard-order',
        'wrapped = asyncio.wrap_future(job, loop=self)\n        job.add_done_callback(lambda done: self.call_soon_threadsafe(self._workers.discard, done))\n        self._workers.add(wrapped)',
        'job.add_done_callback(lambda done: self.call_soon_threadsafe(self._workers.discard, done))\n        wrapped = asyncio.wrap_future(job, loop=self)',
        'clock::test_executor_delivery',
    ),
    ('delivery-race', 'self._workers.add(wrapped)', 'pass', 'clock::test_job_finishes_during_registration'),
    (
        'early-cancel',
        'set(self._finalizing.values())',
        'set()',
        'clock::test_running_finalizers',
    ),
    ('immediate-context', 'if not check():', 'if not condition():', 'clock::test_predicate_context'),
    ('leaked-pipe', 'sock.close()', 'pass', 'clock::test_pipe_registration'),
    ('C13', 'weakref.WeakSet()', 'set()', 'clock::test_task_lifetime'),
    ('C14', 'or any(not f.done() for f in loop._workers):', ':', 'clock::test_worker_timers_and_cancellation'),
    ('C10-precision', 'target + loop._clock_resolution == target', 'False', 'clock::test_clock_precision'),
    (
        'C12-context',
        'functools.partial(contextvars.copy_context().run, condition)',
        'condition',
        'clock::test_settle_and_context',
    ),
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
    (
        'C10-socket',
        'if loop._sockets() or loop._external or any(not f.done() for f in loop._workers):',
        'if False:',
        'clock::test_socket_guard',
    ),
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
    ('lost-generator', 'self._start_finalizer(agen)', 'pass', 'clock::test_cleanup_waves'),
    (
        'one-cleanup-wave',
        'self._cancel(pending)\n                tasks = asyncio.all_tasks(self)',
        'self._cancel(pending)\n                break',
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
    (
        'padded-target',
        "_number(reference['message_id']) == _number(target['id'])",
        "reference['message_id'] == target['id']",
        'numeric_ids',
    ),
    (
        'padded-guild',
        "_number(reference['guild_id']) == _number(data['guild_id'])",
        "reference['guild_id'] == data['guild_id']",
        'numeric_ids',
    ),
    (
        'padded-channel',
        "_number(reference['channel_id']) == _number(target['channel_id'])",
        "reference['channel_id'] == target['channel_id']",
        'numeric_ids',
    ),
    ('padded-key', "_number(entry['id']) == _number(key)", "entry['id'] == key", 'numeric_ids'),
    ('padded-role', "_number(role['id']) == _number(data['id'])", "role['id'] == data['id']", 'numeric_ids'),
    (
        'padded-owner',
        "_number(owners['0']) == _number(data.get('guild_id', '0'))",
        "owners['0'] == data.get('guild_id', '0')",
        'numeric_ids',
    ),
    ('padded-member', '_number(key) in users', "key in data.get('users', {})", 'numeric_ids'),
    ('midnight', 'T(?:[01][0-9]|2[0-3])', 'T[0-9]{2}', 'time_grammar'),
    (
        'decimal-context',
        'numerator * 1000 // denominator - 1420070400000',
        'int((Decimal(str(at)) - 1420070400) * 1000)',
        'time_grammar',
    ),
    ('orphan-copy', 'bool(snapshots) == forward', 'True', 'attribution'),
    ('missing-source', "'message_id' in data, path", 'True, path', 'attribution'),
    ('reply-channel', 'same == (kind != 21)', 'True', 'attribution'),
    ('reply-guild', "_number(reference['guild_id']) == _number(data['guild_id'])", 'True', 'attribution'),
    ('starter-content', "('content', 'embeds', 'attachments')", "('embeds', 'attachments')", 'attribution'),
    ('actor', "'user' in data['member']", 'True', 'incoming_context'),
    ('context', "(data['context'] == 0) == ('guild_id' in data)", 'True', 'incoming_context'),
    ('archived', "not entry.get('thread_metadata', {}).get('archived')", 'True', 'incoming_context'),
    ('active-offline', "not data.get('client_status')", 'True', 'incoming_context'),
    ('resolved-flags', "('roles', 'joined_at')", "('roles', 'joined_at', 'flags')", 'incoming_context'),
    ('revalidation', "if kind == 'message':", "if kind == 'message' and 'guild_id' in data:", 'incoming_context'),
    (
        'stickerEnum',
        'if enum and value is not None',
        'if kind!="sticker_item" and enum and value is not None',
        'nested_wire_types',
    ),
    (
        'voiceEndpoint',
        'if spec in _PRIMITIVES:',
        "if path.endswith('.endpoint'): return\n    if spec in _PRIMITIVES:",
        'nested_wire_types',
    ),
    (
        'flagString',
        "if key in ('permissions', 'app_permissions', 'allow', 'deny', 'flags_new'):",
        "if key in ('permissions', 'app_permissions', 'allow', 'deny'):",
        'nested_wire_types',
    ),
    ('userInstall', "_id(entry, path + '.' + key)", 'pass', 'nested_wire_types'),
    (
        'embedFields',
        'if spec in _PRIMITIVES:',
        "if spec=='array of embed field objects':return\n    if spec in _PRIMITIVES:",
        'nested_wire_types',
    ),
    (
        'forbidLabel',
        "if kind == 'activity':",
        "if kind == 'activity':\n        if len(data.get('buttons',[]))==1:raise ValueError(path)",
        'nested_wire_types',
    ),
    (
        'badThreadDuration',
        'if enum and value is not None',
        "if key!='auto_archive_duration' and enum and value is not None",
        'nested_wire_types',
    ),
    (
        'appConfig',
        "_object('application_integration_type_configuration', entry, path + '.' + key)",
        'pass',
        'nested_wire_types',
    ),
    ('P18', 'if unknown:', 'if False:', 'dispatch_details'),
    ('P19', "all('pending' in m", 'all(True', 'dispatch_details'),
    ('P19-user', "'user' not in data['member']", 'True', 'dispatch_details'),
    ('P20', "data['name'] is not None", 'True', 'dispatch_details'),
    ('P21', "data['type'] == 12", 'True', 'dispatch_details'),
    ('P21-message', "data['type'] in (4, 7)", 'True', 'dispatch_details'),
    ('P1', '_number(value) < 2**64', 'True', 'boundaries'),
    ('P1-string', "r'[0-9]+'", r"r'\d+'", 'boundaries'),
    ('P2', 'millis << 22)', 'millis << 21)', 'boundaries'),
    ('P3', "if base == 'message' and", 'if False and', 'boundaries'),
    ('P4', "partial or name.endswith('?')", 'True', 'all_fields'),
    ('P4-optional', "partial or name.endswith('?')", 'partial', 'all_fields'),
    ('P5', "spec.startswith('?') or spec == 'null'", 'True', 'all_fields'),
    ('P6', 'type(value) in _PRIMITIVES[spec]', 'True', 'all_fields'),
    ('P6-list', 'for i, element in enumerate(value):', 'for i, element in enumerate([]):', 'enums_and_nested_fields'),
    ('P7', 'item in enum, field', 'True, field', 'enums_and_nested_fields'),
    ('P8', "re.fullmatch('[0-9]+', value)", 'True', 'enums_and_nested_fields'),
    ('P9', "_number(role['id']) == _number(data['id'])", 'True', 'enums_and_nested_fields'),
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
    ('P16-dm', "'member' not in data, path + '.member'", "True, path + '.member'", 'resolved'),
    ('P17', '_number(key) in users', 'True', 'resolved'),
    ('P17-id', "_number(entry['id']) == _number(key)", 'True', 'resolved'),
    ('P17-member', "not {'deaf', 'mute', 'user'}.intersection(member_data)", 'True', 'resolved'),
    ('P17-channel', 'entry.keys() <= set(allowed)', 'True', 'resolved'),
    ('P17-thread', "'thread_metadata' in entry", 'True', 'resolved'),
    ('P22', "len(data.get('buttons', [])) <= 2", 'True', 'incoming_activity_and_colors'),
    ('P22-labels', "'buttons': 'string'", "'buttons': 'activity_buttons'", 'incoming_activity_and_colors'),
    ('P23', "data.get('flags', 0) & 64", 'False', 'message_events'),
    ('P23-webhook', "if 'webhook_id' in data:", 'if False:', 'message_events'),
    ('P23-member', "if 'member' in mention:", 'if False:', 'message_events'),
    ('P24', 'kind in (19, 21, 23)', 'True', 'message_events'),
    ('P24-snapshot', "data['message'].keys() <= set(allowed.split())", 'True', 'message_events'),
    ('P25', "'values' in data, path", 'True, path', 'interaction_details'),
    ('P25-xor', "('value' in data) != ('options' in data)", 'True', 'interaction_details'),
    ('P26', "_number(owners['0']) == _number(data.get('guild_id', '0'))", 'True', 'interaction_details'),
    ('P27', "data['color'] == data['colors']['primary_color']", 'True', 'incoming_activity_and_colors'),
    ('P28', "0 <= data['flags'] < 2**31", 'True', 'incoming_activity_and_colors'),
    ('P28-low', "data['flags'] == _low_flags(data['flags_new'])", 'True', 'incoming_activity_and_colors'),
    ('nondecimal-app-perms', "'permissions', 'app_permissions',", "'permissions',", 'wire_rules'),
    ('bad-role-tags', "elif spec == 'null':", "elif spec == 'null': return\n    elif False:", 'wire_rules'),
    ('date-naive', 'result.tzinfo is not None', 'True', 'wire_rules'),
    ('no-max-shard-types', 'and all(type(i) is int for i in value)', '', 'events'),
    ('allow-overwrite', 'if enum and value', "if kind!='overwrite' and enum and value", 'wire_rules'),
    ('reject-private-thread', "(10, 11, 12), path + '.type'", "(10, 11), path + '.type'", 'wire_rules'),
    (
        'reject-optional-nick',
        'fields = _FIELDS[kind]',
        "fields = _FIELDS[kind]\n    if kind=='guild_member' and isinstance(data.get('nick'),str): raise ValueError(path)",
        'wire_rules',
    ),
    ('guild-id', "owner_id='1',\n        afk_channel_id", "owner_id='0',\n        afk_channel_id", 'wire_rules'),
    (
        'discard-message-guild',
        'data.update(overrides)',
        "data.update(overrides)\n        if make.__name__=='message': data.pop('guild_id',None)",
        'wire_rules',
    ),
    ('bad-version', 'if enum and value', "if key!='version' and enum and value", 'wire_rules'),
    (
        'skip-metadata',
        "if 'interaction_metadata' in kind:",
        "if 'interaction_metadata' in kind: return\n        if False:",
        'wire_rules',
    ),
    ('ignore-snowflake-keys', '_id(key, path)', 'pass', 'wire_rules'),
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
