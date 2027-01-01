"""Run the deterministic tests on individual mutations without modifying the checkout."""

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
tests = import_module('test_fakes_interactions')

# One targeted source edit per line. A missing or ambiguous site fails the run.
EDITS = r"""
DEP|fields['interaction'] = _deprecated(response.event)|pass
DEP|names.append(options[0]['name'])|pass
DEP|if key not in ('user', 'permissions')|if True
I1|if response.accepted and|if False and
I2|self._expired(response, at, 3)|self._expired(response, at, 5)
I3|self._expired(response, at, 900)|self._expired(response, at, 902)
I4|if include else (204, None)|if True else (204, None)
I4|response_message_loading=code == 5|response_message_loading=False
I4|response_message_ephemeral=bool|response_message_ephemeral=not bool
I5|2: [4, 5, 9]|2: [4, 5]
I5|if kind == 5 and 'message' in event:|if False:
I5|if self.activities:|if True:
I5|if self.monetized:|if True:
I6|choices(data['choices'])|pass
I7|data.get('flags', 0) in (0, 64)|True
I8|response.event['id'] == callback[1]|True
I9|return deepcopy(self.responses[token].event)|return {}
I10|event['message'] = self.messages[str(source)]|event['message'] = {}
I10|result['triggering_interaction_metadata'] = self.trigger|pass
I10|any(submission.accepted for submission in response.submissions)|False
I11|check(not node.get('disabled')|check(True
I12|return 200, payloads.current_user(self.user)|return 200, {}
F1|del self.messages[message['id']]|pass
F1|if method == 'GET':\n            return 200, message|if False:\n            return 200, message
F2|previous=previous if completing else None|previous=None
F2|msg['flags'] &= ~LOADING|msg['flags'] &= ~(LOADING + EPHEMERAL)
F3|len(response.followups) + response.completions < 5|len(response.followups) + response.completions < 6
F3|elif self.count_completion:|elif True:
F3|if set(event['authorizing_integration_owners']) == {'1'}:|if True:
F4|original or ident in response.followups|True
F4|response and response.accepted|response
F4|return 200, message\n\n    def _existing|return 204, None\n\n    def _existing
F5|'thread_id' not in query|True
F5|{'username', 'avatar_url'}|{'username'}
C1|key not in names|True
C1|string(c['custom_id'], 100, 1)|string(c['custom_id'], 101, 1)
C1|len(used) == sum(bool(i) for i in ids)|True
C1|while next_id in used:|while False:
C2|array(c['components'], 5, 1)|array(c['components'], 6, 1)
C2|choices + SELECTS if len(children) == 1|choices + SELECTS if True
C2|40 if v2 else 5|40 if v2 else 6
C3|('url' in c) == link|True
C3|80, 0 if button else 1|81, 0 if button else 1
C3|not {'label', 'emoji'}.intersection(c)|True
C4|25 if kind in SELECTS else 10|26 if kind in SELECTS else 10
C4|string(c.get('placeholder', ''), 150)|string(c.get('placeholder', ''), 151)
C4|array(c['default_values'], high, low)|array(c['default_values'], high, 0)
C5|string(data['title'], 45)|string(data['title'], 46)
C5|string(data['custom_id'], 100, 1)|string(data['custom_id'], 101, 1)
C5|else 5, int(modal)|else 5, 0
C5|not modal or 'disabled' not in c|True
C5|string(c['label'], 45)|string(c['label'], 46)
C6|integer(c['style'], 1, 2)|integer(c['style'], 1, 3)
C6|integer(c.get('max_length', 4000), 1, 4000)|integer(c.get('max_length', 4000), 1, 4001)
C6|string(c.get('value', ''), 4000)|string(c.get('value', ''), 4001)
C6|string(c.get('placeholder', ''), 100)|string(c.get('placeholder', ''), 101)
C7|len(nodes) <= 40|len(nodes) <= 41
C7|total <= 4000|total <= 4002
C7|array(c['components'], 3, 1)|array(c['components'], 4, 1)
C7|array(c['items'], 10, 1)|array(c['items'], 10, 0)
C7|c['file']['url'].startswith('attachment://')|True
C7|integer(c.get('spacing', 1), 1, 2)|integer(c.get('spacing', 1), 1, 3)
C7|integer(c['accent_color'], 0, 0xFFFFFF)|integer(c['accent_color'], -1, 0xFFFFFF)
C7|    string(item['description'], 1024)|    string(item['description'], 1025)
M7|= string(item['description'], 1024)|= string(item['description'], 1025)
C8|not menu or count <= 8|True
C8|8 if menu else 10, 1|8 if menu else 10, 0
C9|2 if kind == 21 else 1|1
C9|integer(c.get('default', 0), 0, 0xFFFFFF)|integer(c.get('default', 0), 0, 0x1000000)
C9|int(modal and c.get('required', True))|0
C9|data.get('file_types', []), 10|data.get('file_types', []), 11
M1|string(msg['content'], 2000)|string(msg['content'], 2001)
M1|loading or any(msg.get(k)|True or any(msg.get(k)
M2|check(not flags & ~mask|check(True
M2|if v2:\n            if incoming and previous:|if False:\n            if incoming and previous:
M2|not any(msg.get(k) for k in other)|not any(k in data for k in other)
M2|msg['flags'] & ~4|msg['flags'] & ~(4 + V2)
M2|msg['flags'] & 4:|False:
M3|array(items, 10)|array(items, 11)
M3|total <= 6000|total <= 6002
M3|'title', 256|'title', 257
M3|item.get('fields', []), 25|item.get('fields', []), 26
M4|('users',) if response|() if response
M4|not (ids and key in parse)|True
M4|allowed.get(key, []), 100|allowed.get(key, []), 101
M5|not message['flags'] & EPHEMERAL,\n|True,\n
M5|if not msg['flags'] & EPHEMERAL:|if True:
M5|message['channel_id'] == channel[1]|True
M6|len(value) <= 25|True
M6|msg.update(type=19|msg.update(type=0
M7|max(len(meta), len(pending)) <= 10|max(len(meta), len(pending)) <= 11
M7|if key in existing:|if False:
M8|not previous['flags'] & VOICE|True
M8|len(msg['attachments']) == 1|True
M8|type(item.get('duration_secs')) in (int, float) and isinstance(item.get('waveform'), str)|False
M8|not any(msg.get(k) for k in (*other, 'components'))|True
M9|not previous or not data['poll']|True
A1|value == value.lower()|True
A1|localized(data, 'name', 32|localized(data, 'name', 33
A1|localized(data, 'description', 100)|localized(data, 'description', 101)
A1|data.setdefault('description', '') == ''|True
A2|not guild or kind != 4|True
A2|'handler' not in data or|True or
A2|'options' not in data or|True or
A3|array(items, 25):\n        kind|array(items, 26):\n        kind
A3|item['name'] not in names|True
A3|not (optional and required)|True
A3|parent == 0 or|True or
A4|not (item.get('autocomplete') and 'choices' in item)|True
A4|len(string(value, 100))|len(string(value, 101))
A4|integer(value, 1 - 2**53, 2**53 - 1)|pass
A4|integer(item.get('max_length', 6000), 1, 6000)|integer(item.get('max_length', 6000), 1, 6001)
A4|-bound <= low <= high <= bound|True
A5|<= 8000|<= 18000
A6|len(keys) == len(pending)|True
A6|1: 100, 2: 15|1: 101, 2: 15
A6|2: 15, 3: 15|2: 16, 3: 15
A6|3: 15, 4: 1|3: 16, 4: 1
A6|4: 1}|4: 2}
A7|total <= 200|total <= 201
A7|created += int(not old)|created += 1
A8|{} if bulk else current.copy()|current.copy()
A8|new_id = old or self._id(at)|new_id = self._id(at)
A8|201 if created else 200|201
A8|del current[ident]|pass
A8|command[1] == self.app|True
A9|if not boolean(query.get('with_localizations', False)):|if False:
A9|permissions is None or|True or
A9|('contexts', 2)|('contexts', 3)
I4|{'type': code, 'message': message}|{'type': 4, 'message': message}
F4|return 200, message\n\n    def _existing|return 200, dict(message,id='999') if len(response.followups)==4 and message['content']=='edited' else message\n\n    def _existing
M5|'MESSAGE_DELETE'|'MESSAGE_UPDATE'
M5|channel_id=message['channel_id']|channel_id='999'
M5|self.emit('MESSAGE_UPDATE' if previous else 'MESSAGE_CREATE', event)|self.emit('MESSAGE_UPDATE' if previous else 'MESSAGE_CREATE', event if previous else {})
I10|result['interacted_message_id'] = event['message']['id']|result['interacted_message_id'] = '999'
I10|fields['referenced_message'] = response.event['data']['resolved']['messages'][\n                            meta['target_message_id']\n                        ]|fields['referenced_message'] = None
R1|dict(query)|{}
R1|error.code, method, path|error.code, 'GET', '/'
A8|return 200, current[ident]|return 200, next(iter(current.values()))
A8|old in current|True
C4|int(modal and c.get('required', True))|1
C9|type(answer) is bool|True
C9|child['value'] = answer\n            elif kind in (21, 28):|child['value'] = False\n            elif kind in (21, 28):
M3|('provider', 'video')|()
F4|return 200, message\n\n    def _existing|if len(response.followups)==4 and data.get('content')=='edited' and [m['flags'] for k,m in self.messages.items() if k in response.followups][:3]==[64,0,64]:\n            return 200,dict(message,content='initial')\n        return 200, message\n\n    def _existing
F1|return 200, self._write(data, at, message['channel_id'], response, previous=message, files=files)|msg = self._write(data, at, message['channel_id'], response, previous=message, files=files)\n        if response and response.followups and response.original == msg['id']:\n            del self.messages[msg['id']]\n            response.original = msg['id'] = str(int(msg['id']) + 1000)\n            self.messages[msg['id']] = msg\n        return 200, msg
I12|payloads.current_application(self.user, flags=flags)|payloads.current_application(self.user, flags=0)
I10|context.pop('user_id', 1)|context.pop('user_id', 1) and 1
F4|self.numeric_original and ident == response.original|False
C4|default['type'] in types[kind]|True
C9|type(option.get('default', False)) is bool|True
C9|'required' not in c and type(c.get('default', False)) is bool|True
M7|len(content) <= limit|True
M7|size=len(content)|size=0
M7|8 if item['is_spoiler'] else 0|0
M7|check(not pending,|check(True,
M4|all(map(snowflake, ids)), 'Invalid mention ID'|True, 'Invalid mention ID'
M4|defaults, context = source.mentions, source.context|context = source.context
M10|array(data['sticker_ids'], 3)|array(data['sticker_ids'], 4)
C7|in filenames, 'Missing file attachment'|is not None, 'Missing file attachment'
A9|key == 'dm_permission' and data[key] is None|False
A9|ignore_guild_contexts or not GLOBAL_FIELDS.intersection(data)|True
A9|re.fullmatch(r'[0-9]+', permissions)|permissions.isdigit()
A9|project_localizations(child, locale)|pass
A4|value.lower() for value in data['file_types']|value for value in data['file_types']
A8|self.bulk_change_type or current[old]['type'] == key[0]|True
A8|if not bulk or self.bulk_match_name else None|if True else None
I11|data['resolved'] = resolved\n        return self.deliver(now, kind=3|data['resolved'] = {}\n        return self.deliver(now, kind=3
I11|data['values'] = array(values, node.get('max_values', 1), node.get('min_values', 1))|data['values'] = list(reversed(array(values, node.get('max_values', 1), node.get('min_values', 1))))
I14|context.update(kwargs)|context.pop('locale', None)\n        context.update(kwargs)
I11|set(data['values']) <= {o['value'] for o in node['options']}|True
I11|id=outer['id']|id=9999
C9|answer in [o['value'] for o in node['options']]|True
C9|integer(answer, 0, 0xFFFFFF)|integer(answer, 0, 0x1000000)
I11|id=node['id'], custom_id=name|id=node['id'], custom_id='bad'
A2|integer(data['handler'], 1, 2)|integer(data['handler'], 1, 3)
A12|integer(value, 0, maximum)|integer(value, -1, maximum)
A4|valid = (int,) if kind == 4|valid = (int, float) if kind == 4
C3|string(c['url'], 512, 1)|string(c['url'], 513, 1)
C4|string(option['label'], 100)|string(option['label'], 101)
C4|string(option['value'], 100)|string(option['value'], 101)
C4|string(option.get('description', ''), 100)|string(option.get('description', ''), 101)
C5|string(c.get('description', ''), 100)|string(c.get('description', ''), 101)
M3|'footer', 'text', 2048|'footer', 'text', 2049
M3|'author', 'name', 256|'author', 'name', 257
M3|entry, 'value', 1024|entry, 'value', 1025
M3|entry, 'name', 256|entry, 'name', 257
M3|'description', 4096|'description', 4097
M6|msg['nonce'] = data['nonce']|msg['nonce'] = 'replaced'
M6|msg['tts'] = tts if tts is not None else False|msg['tts'] = False
M7|attachment['description'] = string(item['description'], 1024)|attachment['description'] = string(item['description'], 1024)[:1]
M8|duration_secs=item['duration_secs']|duration_secs=0
M9|question=question,|question={},
M7|existing.pop(key)|existing[key]
M10|(not previous or not ids)|True
I15|result['target_user'] = data['resolved']['users'][data['target_id']]|result['target_user'] = dict(data['resolved']['users'][data['target_id']],id='998')
I1|if response.accepted and|if response.accepted and not (len(self.requests)==19 and at==0) and
F4|return 200, message\n\n    def _existing|if len(response.followups)==5 and at==4 and sum(r[0]=='GET' for r in self.requests)>=4:\n            return 200, dict(message,flags=0)\n        return 200, message\n\n    def _existing
M9|answer_id=ident|answer_id=0
M9|datetime.timedelta(hours=hours)|datetime.timedelta(hours=1)
M9|is_finalized=False|is_finalized=True
M9|check('poll' not in previous|check(True
M9|array(data['answers'], 10, 1)|array(data['answers'], 11, 1)
M9|string(question['text'], 300)|string(question['text'], 301)
M9|string(media['text'], 55)|string(media['text'], 56)
M9|32 * 24|32 * 24 + 1
M7|existing = {a['id']: deepcopy(a) for a in previous}|existing = {}
M4|if reply_author and allowed.get('replied_user')|if False
M6|target['type'] in (0, 19, 20, 21, 23, 46)|True
M4|collect(message['components'])|collect(message['components'])\n        texts = [''.join(texts)]
A11|if v != data[field]|if True
I10|self.use_deleted_snapshot = use_deleted_snapshot|self.use_deleted_snapshot = False
C6|if self.allow_blank_optional and|if False and
A12|accept_null_contexts=True|accept_null_contexts=False
"""


def run(source):
    messages = ModuleType('fakes.messages')
    module = ModuleType('mutant')
    with patch.dict(sys.modules, {'fakes.messages': messages, 'mutant': module}):
        exec(compile(source['messages'], 'messages.py', 'exec'), vars(messages))
        exec(compile(source['interactions'], 'interactions.py', 'exec'), vars(module))
        with patch.multiple(tests, Interactions=getattr(module, 'Interactions'), Invalid=getattr(module, 'Invalid')):
            for name, test in vars(tests).items():
                if not name.startswith('test_') or name == 'test_tlc_graph':
                    continue
                if name == 'test_callback_matrix':
                    for args in test.pytestmark[0].args[1]:
                        test(*args)
                else:
                    test()
            tests.test_tlc_graph()


if __name__ == '__main__':
    original = {
        name: (ROOT / 'tests/fakes' / f'{name}.py').read_text(encoding='utf-8') for name in ('messages', 'interactions')
    }
    run(original)
    survivors = []
    edits = EDITS.strip().splitlines()
    for line in edits:
        rule, old, new = line.replace('\\n', '\n').split('|')
        assert sum(text.count(old) for text in original.values()) == 1, line
        try:
            run({name: text.replace(old, new) for name, text in original.items()})
        except (AssertionError, KeyError, ValueError, tests.pytest.fail.Exception):
            continue
        survivors.append(line)
        print('Survived', line)
    print(len(edits) - len(survivors), 'killed,', len(survivors), 'survived')
    sys.exit(bool(survivors))
