"""Discord's side of interactions. One instance per application, no transport or clock.

Use 'with Interactions() as api' to fail at cleanup on unexpected client errors.
Pass the same clock to event creation and request(). Send the returned dictionaries
through the gateway parser whenever (and as often as) the test wants.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from fakes import payloads

EPHEMERAL, LOADING, SILENT, VOICE, V2 = 64, 128, 4096, 8192, 32768
SELECTS = (3, 5, 6, 7, 8)
LAYOUT = (1, 9, 10, 12, 13, 14)
LIMITS = {1: 100, 2: 15, 3: 15, 4: 1}


class Invalid(ValueError):
    def __init__(self, message, code=50035, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def check(condition, message, code=50035, status=400):
    if not condition:
        raise Invalid(message, code, status)


def string(value, maximum, minimum=0):
    check(isinstance(value, str) and minimum <= len(value) <= maximum, f'Expected {minimum} to {maximum} characters')
    return value


def integer(value, low, high):
    check(type(value) is int and low <= value <= high, f'Expected integer in {low}..{high}')
    return value


def array(value, maximum, minimum=0) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise Invalid(f'Expected {minimum} to {maximum} entries')
    return value


def boolean(value):
    check(str(value) in ('True', 'true', '1', 'False', 'false', '0'), 'Invalid boolean query')
    return str(value) in ('True', 'true', '1')


def file_types(data):
    for item in array(data.get('file_types', []), 10):
        check(
            isinstance(item, str) and (item in ('image', 'video', 'audio') or re.fullmatch(r'\..+', item)), 'Bad file type'
        )


def components(items, *, modal=False, v2=False, legacy_modal=False):
    """C1-C9. Validate on a private copy and assign IDs after collecting all explicit ones."""
    nodes = []
    names = {}
    total = 0

    def visit(c, allowed):
        nonlocal total
        kind = c['type']
        check(type(kind) is int and kind in allowed, f'Invalid component {kind} at this position')
        nodes.append(c)
        check(not modal or 'disabled' not in c, 'Disabled field in modal')
        for key in ('required', 'disabled', 'spoiler'):
            check(type(c.get(key, False)) is bool, f'Invalid {key}')
        interactive = kind in (*SELECTS, 4, 19, 21, 22, 23, 28)
        if kind == 1:
            children = array(c['components'], 5, 1)
            for child in children:
                if modal:
                    check(len(children) == 1, 'Expected one legacy input')
                    visit(child, (4,))
                else:
                    choices = (2, 25) if v2 else (2,)
                    visit(child, choices + SELECTS if len(children) == 1 else choices)
        elif kind in (2, 26):
            button = kind == 2
            style = integer(c['style'] if button else c.get('style', 1), 1, 6 if button else 3)
            string(c.get('label', ''), 80, 0 if button else 1)
            if 'description' in c:
                string(c['description'], 100, 1)
            link = style == (5 if button else 3)
            interactive = not link and style != 6
            check(('url' in c) == link and ('sku_id' in c) == (style == 6), 'Button style conflicts with URL or SKU')
            if link:
                string(c['url'], 512, 1)
            if style == 6:
                check(not {'label', 'emoji'}.intersection(c) and str(c['sku_id']).isdigit(), 'Invalid premium button')
        elif kind in (*SELECTS, 19, 21, 22):
            cap = 25 if kind in SELECTS else 10
            if kind in (3, 21, 22):
                for option in array(c['options'], cap, 2 if kind == 21 else 1):
                    string(option['label'], 100)
                    string(option['value'], 100)
                    string(option.get('description', ''), 100)
            if kind != 21:
                high = integer(c.get('max_values', len(c.get('options', [])) if kind == 22 else 1), 1, cap)
                low = integer(c.get('min_values', 1), int(modal and c.get('required', True)), high)
                if 'default_values' in c:
                    for default in array(c['default_values'], high, low):
                        check(default['type'] in ('user', 'role', 'channel') and str(default['id']).isdigit(), 'Bad default')
            string(c.get('placeholder', ''), 150)
            if kind == 19:
                file_types(c)
        elif kind == 4:
            integer(c['style'], 1, 2)
            integer(c.get('min_length', 0), 0, integer(c.get('max_length', 4000), 1, 4000))
            string(c.get('value', ''), 4000)
            string(c.get('placeholder', ''), 100)
        elif kind == 9:
            for child in array(c['components'], 3, 1):
                visit(child, (10,))
            visit(c['accessory'], (2, 11, 25))
        elif kind == 10:
            total += len(string(c['content'], 4000))
        elif kind in (11, 12):
            for item in array(c['items'], 10, 1) if kind == 12 else [c]:
                check(isinstance(item['media']['url'], str), 'Invalid media')
                if item.get('description') is not None:
                    string(item['description'], 1024)
        elif kind == 13:
            check(c['file']['url'].startswith('attachment://'), 'Expected file attachment')
        elif kind == 14:
            integer(c.get('spacing', 1), 1, 2)
        elif kind == 17:
            if c.get('accent_color') is not None:
                integer(c['accent_color'], 0, 0xFFFFFF)
            for child in array(c['components'], 40):
                visit(child, LAYOUT + (24,))
        elif kind == 18:
            string(c['label'], 45)
            string(c.get('description', ''), 100)
            visit(c['component'], (*SELECTS, 4, 19, 21, 22, 23, 28))
        elif kind in (24, 25):
            menu = kind == 25
            count = 0
            for group in array(c['groups'] if menu else c['items'], 8 if menu else 10, 1):
                if not menu or 'label' in group:
                    string(group['label'], 80 if menu else 100, 1)
                if 'description' in group:
                    string(group['description'], 100, 1)
                for child in array(group['components'], 8 if menu else 40, 1):
                    visit(child, (26,) if menu else LAYOUT)
                    count += 1
            check(not menu or count <= 8, 'Too many menu actions')
        elif kind == 28:
            integer(c.get('default', 0), 0, 0xFFFFFF)
        check(('custom_id' in c) == interactive, 'Unexpected or missing custom_id')
        if interactive:
            key = string(c['custom_id'], 100, 1)
            check(key not in names, 'Duplicate custom_id')
            names[key] = c

    allowed = (10, 18) + ((1,) if legacy_modal else ()) if modal else LAYOUT + (17, 24) if v2 else (1,)
    for index, item in enumerate(array(items, 40 if v2 else 5, int(modal))):
        items[index] = deepcopy(item)
        visit(items[index], allowed)
    check(len(nodes) <= 40 and total <= 4000, 'Component or text budget exceeded')
    ids = [integer(c.get('id', 0), 0, 2**32 - 1) for c in nodes]
    used = set(ids) - {0}
    check(len(used) == sum(bool(i) for i in ids), 'Duplicate component ID')
    next_id = 1
    for node in nodes:
        if not node.get('id'):
            while next_id in used:
                next_id += 1
            node['id'] = next_id
            next_id += 1
    return names


def choices(items, kind=None):
    length = 0
    for item in array(items, 25):
        length += localized(item, 'name', 100)
        value = item['value']
        if isinstance(value, str):
            check(kind in (None, 3), 'Expected numeric choice')
            length += len(string(value, 100))
        else:
            check(kind in (None, 4, 10) and type(value) in (int, float) and abs(value) <= 2**53, 'Invalid choice')
            if kind == 4:
                integer(value, 1 - 2**53, 2**53 - 1)
    return length


def localized(data, field, maximum, slash=False):
    values = [data[field], *(data.get(field + '_localizations') or {}).values()]
    for value in values:
        string(value, maximum, 1)
        if slash:
            check(
                value == value.lower()
                and all(
                    c in '-_ʼ'
                    or unicodedata.category(c)[0] in 'LN'
                    or unicodedata.name(c, '').startswith(('DEVANAGARI ', 'THAI '))
                    for c in value
                ),
                'Invalid slash name',
            )
    return max(map(len, values))


def options(items, parent=0):
    names = set()
    optional = False
    length = 0
    for item in array(items, 25):
        kind = integer(item['type'], 1, 11)
        check(parent == 0 or (kind == 1 if parent == 2 else kind > 2), 'Bad option nesting')
        length += localized(item, 'name', 32, True) + localized(item, 'description', 100)
        check(item['name'] not in names, 'Duplicate option')
        names.add(item['name'])
        required = item.get('required', False)
        check(type(required) is bool and not (optional and required), 'Required option after optional')
        optional = not required
        if kind <= 2:
            check('required' not in item, 'Required subcommand')
            length += options(item.get('options', []), kind)
        else:
            check('options' not in item, 'Nested parameter')
        if 'autocomplete' in item or 'choices' in item:
            check(kind in (3, 4, 10) and type(item.get('autocomplete', False)) is bool, 'Invalid autocomplete type')
            check(not (item.get('autocomplete') and 'choices' in item), 'Choices with autocomplete')
            length += choices(item.get('choices', []), kind)
        if 'min_value' in item or 'max_value' in item:
            check(kind in (4, 10), 'Expected numeric option')
            bound = 2**53 - int(kind == 4)
            low, high = item.get('min_value', -bound), item.get('max_value', bound)
            valid = (int,) if kind == 4 else (int, float)
            check(type(low) in valid and type(high) in valid and -bound <= low <= high <= bound, 'Invalid number range')
        if 'min_length' in item or 'max_length' in item:
            check(kind == 3, 'Expected string option')
            integer(item.get('min_length', 0), 0, integer(item.get('max_length', 6000), 1, 6000))
        if 'file_types' in item:
            check(kind == 11, 'Expected attachment option')
            file_types(item)
    return length


def validate_command(data, guild, activities):
    kind = integer(data.setdefault('type', 1), 1, 4)
    check(not guild or kind != 4, 'Guild entry point')
    check('handler' not in data or kind == 4 and activities, 'Handler requires an activity')
    if 'handler' in data:
        integer(data['handler'], 1, 2)
    check('options' not in data or kind == 1, 'Only slash commands have options')
    length = localized(data, 'name', 32, kind == 1)
    if kind in (1, 4):
        length += localized(data, 'description', 100)
    else:
        check(data.setdefault('description', '') == '', 'Unexpected menu description')
    for key in ('nsfw', 'dm_permission', 'default_permission'):
        if key in data:
            check(type(data[key]) is bool or key == 'default_permission' and data[key] is None, 'Invalid command boolean')
    for key, maximum in (('integration_types', 1), ('contexts', 2)):
        if key in data and data[key] is not None:
            check(isinstance(data[key], list), 'Invalid command context')
            for value in data[key]:
                integer(value, 0, maximum)
    permissions = data.setdefault('default_member_permissions', None)
    check(permissions is None or isinstance(permissions, str) and permissions.isdigit(), 'Bad permissions')
    check(length + options(data.get('options', [])) <= 8000, 'Command too large')
    return kind, data['name']


def embeds(items):
    total = 0
    for item in array(items, 10):
        fields = [(item, 'title', 256), (item, 'description', 4096)]
        for part, key, limit in (('footer', 'text', 2048), ('author', 'name', 256)):
            if part in item:
                fields.append((item[part], key, limit))
        for entry in array(item.get('fields', []), 25):
            fields.extend([(entry, 'name', 256), (entry, 'value', 1024)])
        for source, key, limit in fields:
            if source is not item or key in source:
                source[key] = string(source[key].strip(), limit)
                total += len(source[key])
        item['type'] = 'rich'
        for key in ('provider', 'video'):
            item.pop(key, None)
    check(total <= 6000, 'Embeds too large')


def mentions(message, allowed, webhook):
    text = message['content']

    def collect(value):
        if isinstance(value, list):
            return ''.join(map(collect, value))
        if isinstance(value, dict):
            if value.get('type') == 10:
                return value['content']
            return collect(list(value.values()))
        return ''

    if message['flags'] & V2:
        text = collect(message['components'])
    if allowed is None:
        allowed = {'parse': ['users'] if webhook else ['users', 'roles', 'everyone']}
    parse = allowed.get('parse', [])
    check(isinstance(parse, list) and set(parse) <= {'users', 'roles', 'everyone'}, 'Invalid mentions')
    for key, pattern in (('users', r'<@!?([0-9]+)>'), ('roles', r'<@&([0-9]+)>')):
        ids = array(allowed.get(key) or [], 100)
        check(not (ids and key in parse), 'Conflicting mentions')
        found = [i for i in dict.fromkeys(re.findall(pattern, text)) if key in parse or i in ids]
        if key == 'users':
            message['mentions'] = [payloads.user(i) for i in found]
        else:
            message['mention_roles'] = found
    message['mention_everyone'] = 'everyone' in parse and ('@everyone' in text or '@here' in text)


@dataclass
class Response:
    event: dict
    started: float
    accepted: int = 0
    original: str = ''
    followups: set = field(default_factory=set)
    modal: dict = field(default_factory=dict)
    trigger: dict = field(default_factory=dict)

    def metadata(self):
        event = self.event
        result = {key: event[key] for key in ('id', 'type', 'authorizing_integration_owners')}
        result['user'] = event['user'] if 'user' in event else event['member']['user']
        if self.trigger:
            result['triggering_interaction_metadata'] = self.trigger
        elif event['type'] == 3:
            result['interacted_message_id'] = event['message']['id']
        elif event['type'] == 2:
            data = event['data']
            if data['type'] == 2:
                result['target_user'] = data['resolved']['users'][data['target_id']]
            elif data['type'] == 3:
                result['target_message_id'] = data['target_id']
        return result


class Interactions:
    """A synchronous route handler. See specs/fakes-interactions for the policy choices."""

    def __init__(
        self,
        application_id=1,
        *,
        late_code=40060,
        expired_code=10015,
        inclusive=True,
        activities=False,
        monetized=False,
        legacy_modal=False,
        loading_get=True,
        count_completion=False,
        modal_updates=True,
        daily_window=0,
        callback_types=None,
        accept_null_content=False,
    ):
        check(late_code in (40060, 10062) and expired_code in (10015, 50027), 'Unknown error policy')
        self.app = str(application_id)
        self.user = payloads.user(self.app, bot=True)
        self.late_code = late_code
        self.expired_code = expired_code
        self.inclusive = inclusive
        self.activities = activities
        self.monetized = monetized
        self.legacy_modal = legacy_modal
        self.loading_get = loading_get
        self.count_completion = count_completion
        self.modal_updates = modal_updates
        self.daily_window = daily_window
        self.callback_types = callback_types or {}
        self.accept_null_content = accept_null_content
        self.messages: dict[str, dict] = {}
        self.responses: dict[str, Response] = {}
        self.commands: dict[str, dict] = {}
        self.creates: dict[tuple, int] = {}
        self.events = []
        self.requests = []
        self.violations = []
        self._last = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *args):
        if exc_type is None:
            self.assert_clean()

    def assert_clean(self, *expected):
        assert [v[0] for v in self.violations] == list(expected), self.violations
        self.violations.clear()

    def _id(self, at):
        # Relative clocks start at a fixed Unix time.
        base = int(payloads.snowflake(at if at >= 1420070400 else 1700000000 + at))
        self._last = max(base, self._last + 1)
        return str(self._last)

    def deliver(
        self,
        now,
        *,
        kind=2,
        data=None,
        user_id=1,
        channel_id=1,
        guild_id=None,
        owners=None,
        source=None,
        trigger=None,
        **overrides,
    ):
        """Create a new event. Keep the returned snapshot for delayed delivery, or use replay()."""
        at = now()
        ident = self._id(at)
        guild = guild_id is not None
        channel = payloads.channel(channel_id, type=0 if guild else 1, permissions='0')
        event: dict = dict(
            payloads.interaction(
                ident,
                type=kind,
                **({'data': data} if data is not None else {}),
                application_id=self.app,
                user=payloads.user(user_id),
                channel_id=str(channel_id),
                channel=channel,
                token=f'interaction-{ident}',
                authorizing_integration_owners=owners if owners is not None else {'0': str(guild_id) if guild else '0'},
                app_permissions='0' if guild else str(0x4000 | 0x8000 | 0x20000 | 0x40000),
                context=0 if guild else 1,
                attachment_size_limit=20 << 20,
            )
        )
        if guild:
            event.pop('user', None)
            event.update(guild_id=str(guild_id), guild_locale='en-US', member=payloads.member(user_id, permissions='0'))
        if kind == 1:
            event.pop('data', None)
            event.pop('locale', None)
        if source is not None:
            event['message'] = self.messages[str(source)]
        check(
            (kind == 3 or kind == 5 and bool(trigger) and trigger['type'] == 3) == (source is not None),
            'Missing or unexpected source message',
        )
        check(kind != 5 or trigger, 'Use submit() or supply the triggering interaction metadata')
        event.update(overrides)
        payloads.validate('interaction', event)
        self.responses[event['token']] = Response(deepcopy(event), at, trigger=deepcopy(trigger or {}))
        return deepcopy(event)

    def replay(self, token):
        return deepcopy(self.responses[token].event)

    def click(self, now, message_id, custom_id, *, values=None, resolved=None, user_id=1, **kwargs):
        message = self.messages[str(message_id)]
        if message['flags'] & EPHEMERAL:
            check(message['interaction_metadata']['user']['id'] == str(user_id), 'Private message')
        node = components(deepcopy(message['components']), v2=bool(message['flags'] & V2))[custom_id]
        check(not node.get('disabled'), 'Disabled component')
        data: dict = dict(component_type=node['type'], custom_id=custom_id, id=node['id'])
        if node['type'] in SELECTS:
            data['values'] = array(values, node.get('max_values', 1), node.get('min_values', 1))
            if node['type'] == 3:
                check(set(data['values']) <= {o['value'] for o in node['options']}, 'Unknown selection')
            else:
                check(isinstance(resolved, dict), 'Missing resolved entities')
                data['resolved'] = resolved
        return self.deliver(
            now, kind=3, source=message_id, data=data, user_id=user_id, channel_id=message['channel_id'], **kwargs
        )

    def submit(self, now, token, answers, *, resolved=None):
        response = self.responses[token]
        event = response.event
        form = response.modal
        check(bool(form), 'No modal to submit')
        submitted = []
        for outer in form['components']:
            item = dict(type=outer['type'], id=outer['id'])
            submitted.append(item)
            if outer['type'] == 10:
                continue
            node = outer['component'] if outer['type'] == 18 else outer['components'][0]
            name, kind = node['custom_id'], node['type']
            answer = answers.get(name)
            required = node.get('required', True)
            child = dict(type=kind, id=node['id'], custom_id=name)
            if kind == 4:
                child['value'] = string(answer, node.get('max_length', 4000), max(int(required), node.get('min_length', 0)))
            elif kind == 23:
                check(type(answer) is bool, 'Expected checkbox answer')
                child['value'] = answer
            elif kind in (21, 28):
                if answer is not None or required:
                    if kind == 21:
                        check(answer in [o['value'] for o in node['options']], 'Unknown option')
                    else:
                        integer(answer, 0, 0xFFFFFF)
                child['value'] = answer
            else:
                maximum = len(node['options']) if kind == 22 else 1
                child['values'] = array(
                    answer, node.get('max_values', maximum), node.get('min_values', 1) if required or answer else 0
                )
                if kind in (3, 22):
                    check(set(answer) <= {o['value'] for o in node['options']}, 'Unknown option')
                else:
                    check(isinstance(resolved, dict), 'Missing resolved entities')
            if outer['type'] == 18:
                item['component'] = child
            else:
                item['components'] = [child]
        data = dict(custom_id=form['custom_id'], components=submitted)
        if resolved is not None:
            data['resolved'] = resolved
        meta = response.metadata()
        return self.deliver(
            now,
            kind=5,
            data=data,
            source=event.get('message', {}).get('id'),
            trigger=meta,
            user_id=meta['user']['id'],
            channel_id=event['channel_id'],
            guild_id=event.get('guild_id'),
            owners=event['authorizing_integration_owners'],
        )

    def request(self, method, path, query, body, now) -> tuple:
        """Return (status, headers, body). The input path starts after the API version."""
        at = now()
        try:
            status, result = self._route(method, path, query, deepcopy(body), at)
        except (Invalid, KeyError, AttributeError, TypeError, IndexError) as exc:
            error = exc if isinstance(exc, Invalid) else Invalid(f'Invalid field: {exc}')
            status, result = error.status, {'code': error.code, 'message': str(error)}
            self.violations.append((error.code, method, path, str(error)))
        self.requests.append((method, path, dict(query), deepcopy(body), at, status))
        output: Any = deepcopy(result)
        if status == 200 and isinstance(output, dict):
            message = output.get('resource', {}).get('message') if path.endswith('/callback') else output
            if message and 'embeds' in message and message.get('flags', 0) & 4:
                message['embeds'] = []
        return status, {} if status == 204 else {'Content-Type': 'application/json'}, output

    def _route(self, method, path, query, body, at):
        if method == 'GET':
            if path == '/users/@me':
                return 200, self.user
            if path in ('/oauth2/applications/@me', '/applications/@me'):
                return 200, payloads.application(self.app, bot=self.user, flags=1 << 17 if self.activities else 0)
        command = re.fullmatch(r'/applications/(\d+)(?:/guilds/(\d+))?/commands(?:/(\d+))?', path)
        if command:
            check(command[1] == self.app, 'Unknown application', 10002, 404)
            return self._commands(method, command[2], command[3], body, query, at)
        channel = re.fullmatch(r'/channels/(\d+)/messages(?:/(\d+))?', path)
        if channel:
            if not channel[2] and method == 'POST':
                return 200, self._write(body, at, channel[1])
            message = self.messages.get(channel[2])
            check(
                message and message['channel_id'] == channel[1] and not message['flags'] & EPHEMERAL,
                'Unknown message',
                10008,
                404,
            )
            return self._existing(method, message, body, at)
        callback = re.fullmatch(r'/interactions/(\d+)/([^/]+)/callback', path)
        if callback and method == 'POST':
            response = self.responses.get(callback[2])
            check(response and response.event['id'] == callback[1], 'Unknown interaction', 10062, 404)
            return self._callback(response, body, query, at)
        hook = re.fullmatch(r'/webhooks/(\d+)/([^/]+)(?:/messages/(@original|\d+))?', path)
        if hook:
            response = self.responses.get(hook[2])
            check(hook[1] == self.app and response and response.accepted, 'Unknown webhook', 10015, 404)
            return self._webhook(response, method, hook[3], body, query, at)
        raise Invalid('Unknown route', 0, 404)

    def _expired(self, response, at, seconds):
        age = at - response.started
        if age == seconds:
            # Subtraction can round either side of a deadline onto the deadline.
            age = Fraction(at) - Fraction(response.started)
        return age > seconds if self.inclusive else age >= seconds

    def _callback(self, response, body, query, at):
        late = self._expired(response, at, 3)
        if response.accepted and (not late or self.late_code == 40060):
            raise Invalid('Already acknowledged', 40060)
        check(not late, 'Unknown interaction', 10062, 404)
        include = boolean(query.get('with_response', False))
        event = response.event
        kind = event['type']
        allowed = {1: [1], 2: [4, 5, 9], 3: [4, 5, 6, 7, 9], 4: [8], 5: [4, 5]}[kind]
        if kind == 5 and self.modal_updates and 'message' in event:
            allowed.extend((6, 7))
        if kind in (2, 3, 5):
            if self.activities:
                allowed.append(12)
            if self.monetized:
                allowed.append(10)
        allowed = self.callback_types.get(kind, allowed)
        code = body['type']
        check(type(code) is int and code in allowed, 'Invalid callback for interaction')
        data = body.get('data', {})
        check(isinstance(data, dict), 'Invalid callback data')
        info = {'id': event['id'], 'type': kind}
        result = {'interaction': info}
        if code in (4, 5, 6, 7):
            if code in (6, 7):
                if event['message']['id'] not in self.messages:
                    raise Invalid('Unknown message', 10008, 404)
                message = self.messages[event['message']['id']]
                if code == 7:
                    message = self._write(data, at, event['channel_id'], response, previous=message)
            else:
                if code == 5:
                    check(
                        set(data) <= {'flags'} and type(data.get('flags', 0)) is int and data.get('flags', 0) in (0, 64),
                        'Defer accepts only ephemeral',
                    )
                message = self._write(data, at, event['channel_id'], response, loading=code == 5)
            response.original = message['id']
            info.update(
                response_message_id=message['id'],
                response_message_loading=code == 5,
                response_message_ephemeral=bool(message['flags'] & EPHEMERAL),
            )
            if code in (4, 7):
                result['resource'] = {'type': code, 'message': message}
        elif code == 8:
            choices(data['choices'])
        elif code == 9:
            string(data['custom_id'], 100, 1)
            string(data['title'], 45)
            components(data['components'], modal=True, legacy_modal=self.legacy_modal)
            response.modal = data
        elif code == 12:
            info['activity_instance_id'] = self._id(at)
            result['resource'] = {'type': 12, 'activity_instance': {'id': info['activity_instance_id']}}
        if include:
            payloads.validate('interaction_callback_response', result)
        response.accepted = code
        return (200, result) if include else (204, None)

    def _webhook(self, response, method, ident, data, query, at):
        if self._expired(response, at, 900):
            if self.expired_code == 50027:
                raise Invalid('Invalid webhook token', 50027, 401)
            raise Invalid('Unknown webhook', 10015, 404)
        if ident:
            original = ident == '@original'
            check(original or ident in response.followups, 'Unknown message', 10008, 404)
            message = self.messages.get(response.original if original else ident)
            check(
                message and (self.loading_get or method != 'GET' or not message['flags'] & LOADING),
                'Unknown message',
                10008,
                404,
            )
            return self._existing(method, message, data, at, response)
        check(method == 'POST', 'Expected follow-up POST')
        check('thread_id' not in query and not {'username', 'avatar_url'}.intersection(data), 'Unsupported override')
        previous = self.messages.get(response.original)
        completing = bool(previous and previous['flags'] & LOADING)
        event = response.event
        if set(event['authorizing_integration_owners']) == {'1'}:
            check(len(response.followups) < 5, 'Follow-up limit reached', 40094)
        message = self._write(data, at, event['channel_id'], response, previous=previous if completing else None, post=True)
        if not completing or self.count_completion:
            response.followups.add(message['id'])
        return 200, message

    def _existing(self, method, message, data, at, response=None):
        if method == 'GET':
            return 200, message
        if method == 'DELETE':
            del self.messages[message['id']]
            if not message['flags'] & EPHEMERAL:
                self.events.append(('MESSAGE_DELETE', dict(id=message['id'], channel_id=message['channel_id'])))
            return 204, None
        check(method == 'PATCH', 'Expected GET, PATCH or DELETE')
        return 200, self._write(data, at, message['channel_id'], response, previous=message)

    def _write(self, data, at, channel, response=None, *, previous=None, loading=False, post=False):
        check(isinstance(data, dict), 'Expected a message object')
        flags = data.get('flags', 0)
        check(type(flags) is int, 'Invalid flags')
        if previous:
            check(not previous['flags'] & VOICE, 'Voice messages cannot be edited', 50162)
        if not previous or post:
            mask = 4 | SILENT | V2 | (EPHEMERAL if response else 0) | (0 if post else VOICE)
            check(not flags & ~mask, 'Invalid message flags')
        msg: dict
        if previous:
            msg = deepcopy(previous)
            if 'flags' in data:
                msg['flags'] = (msg['flags'] & ~4) | (flags & (4 | V2))
            msg['flags'] &= ~LOADING
            msg['edited_timestamp'] = datetime.datetime.fromtimestamp(
                at if at >= 1420070400 else 1700000000 + at, datetime.timezone.utc
            ).isoformat()
        else:
            msg = dict(
                payloads.message(
                    self._id(at),
                    author=self.user,
                    channel_id=channel,
                    components=[],
                    flags=flags | (LOADING if loading else 0),
                )
            )
            if response:
                meta = response.metadata()
                msg.update(application_id=self.app, webhook_id=self.app, interaction_metadata=meta)
                if post and response.original:
                    meta['original_response_message_id'] = response.original
                if not post and meta['type'] == 2:
                    msg['type'] = 23 if response.event['data']['type'] in (2, 3) else 20
                    if 'target_message_id' in meta:
                        msg['message_reference'] = dict(channel_id=channel, message_id=meta['target_message_id'])
                        msg['referenced_message'] = response.event['data']['resolved']['messages'][meta['target_message_id']]
                if meta['type'] == 3:
                    msg['message_reference'] = dict(channel_id=channel, message_id=meta['interacted_message_id'])
            if 'message_reference' in data and not response:
                ref = data['message_reference']
                target = self.messages.get(str(ref['message_id']))
                check(
                    target and target['channel_id'] == channel or not ref.get('fail_if_not_exists', True),
                    'Unknown message',
                    10008,
                    404,
                )
                if target:
                    msg.update(type=19, message_reference=dict(channel_id=channel, message_id=target['id']))
            if 'nonce' in data:
                check(type(data['nonce']) in (str, int) and len(str(data['nonce'])) <= 25, 'Bad nonce')
                msg['nonce'] = data['nonce']
            check(type(data.get('tts', False)) is bool, 'Invalid tts')
            msg['tts'] = data.get('tts', False)
        for key, empty in (('content', ''), ('components', []), ('embeds', []), ('attachments', [])):
            if key in data:
                msg[key] = (
                    empty if data[key] is None and (previous or key == 'content' and self.accept_null_content) else data[key]
                )
        if 'poll' in data:
            check(not previous or not data['poll'] or previous['flags'] & LOADING, 'Only deferred polls can be added')
            if data['poll'] is None:
                msg.pop('poll', None)
            else:
                check(isinstance(data['poll'], dict), 'Invalid poll')
                msg['poll'] = data['poll']
        string(msg['content'], 2000)
        embeds(msg['embeds'])
        if 'attachments' in data:
            existing = {a['id']: a for a in previous['attachments']} if previous else {}
            attachments = []
            for item in array(msg['attachments'], 10):
                key = str(item['id'])
                if key in existing:
                    attachment = deepcopy(existing[key])
                else:
                    name = item['filename']
                    check(isinstance(name, str), 'Invalid filename')
                    ident = self._id(at)
                    url = f'https://cdn.invalid/{ident}/{name}'
                    attachment = dict(id=ident, filename=name, size=item.get('size', 0), url=url, proxy_url=url)
                if 'description' in item:
                    attachment['description'] = string(item['description'], 1024)
                if msg['flags'] & VOICE:
                    check(
                        type(item.get('duration_secs')) in (int, float) and isinstance(item.get('waveform'), str),
                        'Missing voice metadata',
                        50161,
                    )
                    attachment.update(duration_secs=item['duration_secs'], waveform=item['waveform'])
                attachments.append(attachment)
            msg['attachments'] = attachments
        if msg['flags'] & VOICE:
            check(len(msg['attachments']) == 1, 'One audio attachment required', 50160)
            check(not any(msg.get(k) for k in ('content', 'embeds', 'components', 'poll')), 'Extra voice content', 50159)
        v2 = bool(msg['flags'] & V2)
        if v2:
            check(
                not any(msg.get(k) for k in ('content', 'embeds', 'poll'))
                and not data.get('sticker_ids')
                and not (response and msg['attachments']),
                'V2 message cannot contain other content',
            )
        components(msg['components'], v2=v2)
        check(
            loading or any(msg.get(k) for k in ('content', 'embeds', 'components', 'attachments', 'poll')),
            'Cannot send an empty message',
            50006,
        )
        if 'content' in data or v2 and 'components' in data:
            mentions(msg, data.get('allowed_mentions'), response is not None)
        try:
            payloads.validate('message', msg)
        except ValueError as exc:
            raise Invalid(str(exc)) from exc
        self.messages[msg['id']] = msg
        if not msg['flags'] & EPHEMERAL:
            self.events.append(('MESSAGE_UPDATE' if previous else 'MESSAGE_CREATE', deepcopy(msg)))
        return msg

    def _commands(self, method, guild, ident, body, query, at):
        current = self.commands.get(guild, {})
        if ident:
            check(ident in current, 'Unknown command', 10063, 404)
            if method == 'GET':
                return 200, current[ident]
            if method == 'DELETE':
                del current[ident]
                return 204, None
            check(method == 'PATCH' and isinstance(body, dict) and 'type' not in body, 'Expected command edit')
            body = {**current[ident], **body, 'id': ident}
        elif method == 'GET':
            result = deepcopy(list(current.values()))
            if not boolean(query.get('with_localizations', False)):
                for command in result:
                    command.pop('name_localizations', None)
                    command.pop('description_localizations', None)
            return 200, result
        else:
            check(method in ('POST', 'PUT'), 'Expected command create or overwrite')
        bulk = method == 'PUT'
        batch = body if bulk else [body]
        check(isinstance(batch, list), 'Expected command list')
        by_name = {(c['type'], c['name']): i for i, c in current.items()}
        pending = {} if bulk else current.copy()
        result = []
        created = 0
        for entry in batch:
            # A Python fixture can reuse the same dict for multiple JSON objects.
            cmd = deepcopy(entry)
            key = validate_command(cmd, guild, self.activities)
            old = cmd.get('id') if bulk or ident else None
            if old is None:
                old = by_name.get(key)
            else:
                old = str(old)
                check(old in current, 'Unknown command', 10063, 404)
            new_id = old or self._id(at)
            check(not bulk or new_id not in pending, 'Duplicate command ID', 40041)
            created += int(not old)
            cmd.update(id=new_id, application_id=self.app, version=self._id(at))
            if guild:
                cmd['guild_id'] = guild
            else:
                cmd.pop('guild_id', None)
            pending[new_id] = cmd
            result.append(cmd)
        keys = {(c['type'], c['name']) for c in pending.values()}
        check(len(keys) == len(pending), 'Duplicate command', 40041)
        for kind, maximum in LIMITS.items():
            check(sum(k == kind for k, _ in keys) <= maximum, 'Too many commands', 30032)
        day = (guild, (at - self.daily_window) // 86400)
        total = self.creates.get(day, 0) + created
        check(total <= 200, 'Daily command create limit', 30034)
        self.creates[day] = total
        self.commands[guild] = pending
        return (200, result) if bulk else (201 if created else 200, result[0])
