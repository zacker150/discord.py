"""Discord's side of interactions. One instance per application, no transport or clock.

Give the applications of one test the same Ids. Their tokens contain the application ID, so a
transport can find the instance that a callback belongs to. Discord's own tokens are opaque.

Use 'with Interactions() as api' to fail at cleanup on unexpected client errors.
Pass the same clock to event creation and handle(). Send the returned dictionaries
through the gateway parser whenever (and as often as) the test wants.
"""

from __future__ import annotations

import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from fakes import payloads
from fakes.messages import (
    ALL_MENTIONS,
    DEFAULT_UPLOAD,
    SELECTS,
    V2,
    LOADING,
    EPHEMERAL,
    SILENT,
    VOICE,
    MessageStore,
    Invalid,
    array,
    boolean,
    check,
    components,
    file_types,
    integer,
    string,
)

LIMITS = {1: 100, 2: 15, 3: 15, 4: 1}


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


LOCALES = set(
    (
        'id da de en-GB en-US es-ES es-419 fr hr it lt hu nl no pl pt-BR ro fi sv-SE '
        'vi tr cs el bg ru uk hi th zh-CN ja zh-TW ko'
    ).split()
)


def project_localizations(data, locale):
    for key in ('name', 'description'):
        translations = data.pop(key + '_localizations', None)
        if translations and locale in translations:
            data[key + '_localized'] = translations[locale]
    for key in ('options', 'choices'):
        for child in data.get(key, []):
            project_localizations(child, locale)


# Application Command Naming: ^[-_\u02BC\p{L}\p{N}\p{sc=Deva}\p{sc=Thai}]{1,32}$
# re has no \p. U+02BC is a letter anyway. The two scripts are the ranges in Scripts.txt of Unicode 18.
NAME_EXTRA = re.compile(
    '[-_\u0900-\u0950\u0955-\u0963\u0966-\u097f\ua8e0-\ua8ff\U00011b00-\U00011b0a\u0e01-\u0e3a\u0e40-\u0e5b]'
)


def localized(data, field, maximum, slash=False):
    translations = data.get(field + '_localizations')
    check(translations is None or isinstance(translations, dict) and translations.keys() <= LOCALES, 'Invalid localizations')
    values = [data[field], *(data.get(field + '_localizations') or {}).values()]
    for value in values:
        string(value, maximum, 1)
        if slash:
            check(
                value == value.lower() and all(NAME_EXTRA.match(c) or unicodedata.category(c)[0] in 'LN' for c in value),
                'Invalid slash name',
            )
    if translations:
        data[field + '_localizations'] = {k: v for k, v in translations.items() if v != data[field]}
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
        if 'channel_types' in item:
            check(
                kind == 7
                and isinstance(item['channel_types'], list)
                and all(
                    type(t) is int and t in (0, 1, 2, 3, 4, 5, 10, 11, 12, 13, 14, 15, 16) for t in item['channel_types']
                ),
                'Invalid channel types',
            )
            check(len(item['channel_types']) == len(set(item['channel_types'])), 'Duplicate channel type')
        if 'file_types' in item:
            check(kind == 11, 'Expected attachment option')
            file_types(item)
    return length


GLOBAL_FIELDS = {'contexts', 'integration_types', 'dm_permission'}
COMMAND_FIELDS = GLOBAL_FIELDS | {
    'name',
    'name_localizations',
    'description',
    'description_localizations',
    'options',
    'default_member_permissions',
    'default_permission',
    'nsfw',
    'handler',
    'type',
}


def command_request(entry, guild, *, bulk, ignore_guild_contexts, accept_null_contexts):
    check(isinstance(entry, dict), 'Expected a command')
    allowed = COMMAND_FIELDS | ({'id', 'application_id', 'version', 'guild_id'} if bulk else set())
    check(entry.keys() <= allowed, 'Unknown command field')
    data = {key: deepcopy(value) for key, value in entry.items() if key in COMMAND_FIELDS}
    if accept_null_contexts:
        for key in ('contexts', 'integration_types'):
            if data.get(key) is None:
                data.pop(key, None)
    if guild:
        check(ignore_guild_contexts or not GLOBAL_FIELDS.intersection(data), 'Global-only command field')
    if 'id' in entry:
        check(type(entry['id']) in (str, int) and re.fullmatch('[0-9]{1,20}', str(entry['id'])), 'Invalid command ID')
    return data


def command_response(data, ident, application, version, guild):
    # A request can reset dm_permission with null. An object may omit it but cannot emit null.
    result = dict(data, id=ident, application_id=application, version=version)
    if guild:
        result['guild_id'] = guild
        for key in GLOBAL_FIELDS:
            result.pop(key, None)
    if result.get('dm_permission') is None:
        result.pop('dm_permission', None)
    return result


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
        check(data.get('description_localizations') is None, 'Menu description localizations')
    for key in ('nsfw', 'dm_permission', 'default_permission'):
        if key in data:
            check(type(data[key]) is bool or key == 'dm_permission' and data[key] is None, 'Invalid command boolean')
    for key, maximum in (('integration_types', 1), ('contexts', 2)):
        if key in data:
            check(isinstance(data[key], list), 'Invalid command context')
            for value in data[key]:
                integer(value, 0, maximum)
            check(len(data[key]) == len(set(data[key])), 'Duplicate command context')
    permissions = data.setdefault('default_member_permissions', None)
    check(permissions is None or isinstance(permissions, str) and re.fullmatch(r'[0-9]+', permissions), 'Bad permissions')
    check(length + options(data.get('options', [])) <= 8000, 'Command too large')
    return kind, data['name']


@dataclass
class Response:
    event: dict
    started: float
    accepted: int = 0
    original: str = ''
    followups: set = field(default_factory=set)
    completions: int = 0
    modal: dict = field(default_factory=dict)
    trigger: dict = field(default_factory=dict)
    submissions: list = field(default_factory=list)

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


def _deprecated(event):
    """Message Interaction Object. The name includes subcommands and subcommand groups."""
    names, options = [event['data']['name']], event['data'].get('options')
    while options and options[0]['type'] in (1, 2):
        names.append(options[0]['name'])
        options = options[0].get('options')
    result = dict(id=event['id'], type=2, name=' '.join(names))
    if 'member' in event:
        member = {key: value for key, value in event['member'].items() if key not in ('user', 'permissions')}
        return dict(result, user=event['member']['user'], member=member)
    return dict(result, user=event['user'])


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
        accept_null_content=True,
        numeric_original=True,
        bulk_match_name=True,
        bulk_change_type=False,
        global_daily_limit=False,
        accept_null_contexts=True,
        ignore_guild_contexts=True,
        allow_blank_optional=True,
        use_deleted_snapshot=False,
        locale=None,
        callback_details=True,
        pre_ack_code=10015,
        post_after_delete=True,
        channel_contexts=None,
        ids=None,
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
        self.accept_null_content = accept_null_content
        self.numeric_original = numeric_original
        self.bulk_match_name = bulk_match_name
        self.bulk_change_type = bulk_change_type
        self.global_daily_limit = global_daily_limit
        self.accept_null_contexts = accept_null_contexts
        self.ignore_guild_contexts = ignore_guild_contexts
        self.locale = locale
        self.callback_details = callback_details
        self.pre_ack_code = pre_ack_code
        self.post_after_delete = post_after_delete
        self.channel_contexts = channel_contexts or {}
        self.store = MessageStore(ids=ids)
        self.ids = self.store.ids
        self.allow_blank_optional = allow_blank_optional
        self.use_deleted_snapshot = use_deleted_snapshot
        self.messages = self.store.messages
        self.responses: dict[str, Response] = {}
        self.commands: dict[str, dict] = {}
        self.creates: dict[tuple, int] = {}
        self.events = self.store.events
        self.requests = []
        self.violations = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *args):
        if exc_type is None:
            self.assert_clean()

    def assert_clean(self, *expected):
        assert [v[0] for v in self.violations] == list(expected), self.violations
        self.violations.clear()

    def _id(self, at):
        return self.ids(at)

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
        fields: dict = dict(
            type=kind,
            **({'data': data} if data is not None else {}),
            application_id=self.app,
            channel_id=str(channel_id),
            channel=channel,
            token=f'interaction-{self.app}-{ident}',
            authorizing_integration_owners=owners if owners is not None else {'0': str(guild_id) if guild else '0'},
            app_permissions='0' if guild else str(0x4000 | 0x8000 | 0x20000 | 0x40000),
            context=0 if guild else 1,
            attachment_size_limit=DEFAULT_UPLOAD,
        )
        if guild:
            member = payloads.member(user_id, permissions='0')
            member.pop('pending', None)
            fields.update(guild_id=str(guild_id), guild_locale='en-US', member=member)
        else:
            fields['user'] = payloads.user(user_id)
        event = payloads.interaction(ident, **fields)
        if kind == 1:
            event.pop('data', None)
            event.pop('locale', None)
        if source is not None:
            if isinstance(source, dict):
                event['message'] = source
            else:
                check(str(source) in self.messages, 'Unknown source message', 10008, 404)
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

    def click(self, now, message_id, custom_id, *, values=None, resolved=None, user_id=None, **kwargs):
        message = self.messages[str(message_id)]
        context = deepcopy(self.store.sources[str(message_id)].context)
        actor = context.pop('user_id', 1)
        if user_id is None:
            user_id = actor
        if str(user_id) != str(actor):
            context.pop('member', None)
            context.pop('user', None)
        if 'guild_id' in kwargs and kwargs['guild_id'] != context.get('guild_id'):
            for key in ('channel', 'member', 'user', 'context', 'guild_locale', 'app_permissions', 'owners'):
                context.pop(key, None)
        if 'channel_id' in kwargs:
            context.pop('channel', None)
        context.setdefault('channel_id', message['channel_id'])
        context.update(kwargs)
        if message['flags'] & EPHEMERAL:
            check(message['interaction_metadata']['user']['id'] == str(user_id), 'Private message')
        node = components(
            deepcopy(message['components']),
            v2=bool(message['flags'] & V2),
            filenames=None,
        )[custom_id]
        check(not node.get('disabled'), 'Disabled component')
        data: dict = dict(component_type=node['type'], custom_id=custom_id, id=node['id'])
        if node['type'] in SELECTS:
            data['values'] = array(values, node.get('max_values', 1), node.get('min_values', 1))
            if node['type'] == 3:
                check(set(data['values']) <= {o['value'] for o in node['options']}, 'Unknown selection')
            else:
                check(isinstance(resolved, dict), 'Missing resolved entities')
                data['resolved'] = resolved
        return self.deliver(now, kind=3, source=message_id, data=data, user_id=user_id, **context)

    def submit(self, now, token, answers, *, resolved=None):
        response = self.responses[token]
        event = response.event
        form = response.modal
        check(bool(form), 'No modal to submit')
        check(not any(submission.accepted for submission in response.submissions), 'The modal is closed')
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
                minimum = max(int(required), node.get('min_length', 0))
                if self.allow_blank_optional and not required and answer == '':
                    minimum = 0
                child['value'] = string(answer, node.get('max_length', 4000), minimum)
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
        source = event.get('message', {}).get('id')
        if source and source not in self.messages and self.use_deleted_snapshot:
            source = event['message']
        submitted = self.deliver(
            now,
            kind=5,
            data=data,
            source=source,
            trigger=meta,
            **self._context(event),
        )
        response.submissions.append(self.responses[submitted['token']])
        return submitted

    @staticmethod
    def _context(event):
        fields = (
            'guild_id',
            'guild_locale',
            'channel',
            'channel_id',
            'user',
            'member',
            'locale',
            'context',
            'app_permissions',
            'attachment_size_limit',
        )
        result = {key: deepcopy(event[key]) for key in fields if key in event}
        actor = event['user'] if 'user' in event else event['member']['user']
        result.update(owners=deepcopy(event['authorizing_integration_owners']), user_id=actor['id'])
        return result

    def handle(self, method, path, query, body, now, files=None) -> tuple:
        """Return (status, headers, body). The input path starts after the API version."""
        at = now()
        try:
            status, result = self._route(method, path, query, deepcopy(body), at, files)
        except (Invalid, KeyError, AttributeError, TypeError, IndexError) as exc:
            error = exc if isinstance(exc, Invalid) else Invalid(f'Invalid field: {exc}')
            status, result = error.status, {'code': error.code, 'message': str(error)}
            self.violations.append((error.code, method, path, str(error)))
        self.requests.append((method, path, dict(query), deepcopy(body), at, status))
        output: Any = deepcopy(result)
        return status, {} if status == 204 else {'Content-Type': 'application/json'}, output

    def _route(self, method, path, query, body, at, files):
        if method == 'GET':
            if path == '/users/@me':
                return 200, payloads.current_user(self.user)
            if path in ('/oauth2/applications/@me', '/applications/@me'):
                flags = 1 << 17 if self.activities else 0
                return 200, payloads.current_application(self.user, flags=flags)
        command = re.fullmatch(r'/applications/(\d+)(?:/guilds/(\d+))?/commands(?:/(\d+))?', path)
        if command:
            check(command[1] == self.app, 'Unknown application', 10002, 404)
            return self._commands(method, command[2], command[3], body, query, at)
        channel = re.fullmatch(r'/channels/(\d+)/messages(?:/(\d+))?', path)
        if channel:
            if not channel[2] and method == 'POST':
                return 200, self._write(body, at, channel[1], files=files)
            message = self.messages.get(channel[2])
            check(
                message and message['channel_id'] == channel[1] and not message['flags'] & EPHEMERAL,
                'Unknown message',
                10008,
                404,
            )
            return self._existing(method, message, body, at, files=files)
        callback = re.fullmatch(r'/interactions/(\d+)/([^/]+)/callback', path)
        if callback and method == 'POST':
            response = self.responses.get(callback[2])
            check(response and response.event['id'] == callback[1], 'Unknown interaction', 10062, 404)
            return self._callback(response, body, query, at, files)
        hook = re.fullmatch(r'/webhooks/(\d+)/([^/]+)(?:/messages/(@original|\d+))?', path)
        if hook:
            response = self.responses.get(hook[2])
            check(hook[1] == self.app and response, 'Unknown webhook', 10015, 404)
            check(response and response.accepted, 'Unacknowledged interaction', self.pre_ack_code, 404)
            return self._webhook(response, method, hook[3], body, query, at, files)
        raise Invalid('Unknown route', 0, 404)

    def _expired(self, response, at, seconds):
        age = at - response.started
        if age == seconds:
            # Subtraction can round either side of a deadline onto the deadline.
            age = Fraction(at) - Fraction(response.started)
        return age > seconds if self.inclusive else age >= seconds

    def _callback(self, response, body, query, at, files):
        late = self._expired(response, at, 3)
        if response.accepted and (not late or self.late_code == 40060):
            raise Invalid('Already acknowledged', 40060)
        check(not late, 'Unknown interaction', 10062, 404)
        include = boolean(query.get('with_response', False))
        event = response.event
        kind = event['type']
        allowed = {1: [1], 2: [4, 5, 9], 3: [4, 5, 6, 7, 9], 4: [8], 5: [4, 5]}[kind]
        if kind == 5 and 'message' in event:
            allowed.extend((6, 7))
        if kind in (2, 3, 5):
            if self.activities:
                allowed.append(12)
            if self.monetized:
                allowed.append(10)
        code = body['type']
        check(type(code) is int and code in allowed, 'Invalid callback for interaction')
        data = body.get('data', {})
        check(isinstance(data, dict), 'Invalid callback data')
        check(not files or code in (4, 7), 'Unexpected upload')
        info = {'id': event['id'], 'type': kind}
        result = {'interaction': info}
        if code in (4, 5, 6, 7):
            if code in (6, 7):
                if event['message']['id'] not in self.messages:
                    raise Invalid('Unknown message', 10008, 404)
                message = self.messages[event['message']['id']]
                if code == 7:
                    message = self._write(data, at, event['channel_id'], response, previous=message, files=files)
            else:
                if code == 5:
                    check(
                        set(data) <= {'flags'} and type(data.get('flags', 0)) is int and data.get('flags', 0) in (0, 64),
                        'Defer accepts only ephemeral',
                    )
                message = self._write(data, at, event['channel_id'], response, loading=code == 5, files=files)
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
        if not self.callback_details:
            result['interaction'] = {'id': event['id'], 'type': kind}
        if include:
            payloads.validate('interaction_callback_response', result)
        response.accepted = code
        return (200, result) if include else (204, None)

    def _webhook(self, response, method, ident, data, query, at, files):
        if self._expired(response, at, 900):
            if self.expired_code == 50027:
                raise Invalid('Invalid webhook token', 50027, 401)
            raise Invalid('Unknown webhook', 10015, 404)
        if ident:
            original = ident == '@original'
            check(
                original or ident in response.followups or (self.numeric_original and ident == response.original),
                'Unknown message',
                10008,
                404,
            )
            message = self.messages.get(response.original if original else ident)
            check(
                message and (self.loading_get or method != 'GET' or not message['flags'] & LOADING),
                'Unknown message',
                10008,
                404,
            )
            return self._existing(method, message, data, at, response, files=files)
        check(method == 'POST', 'Expected follow-up POST')
        check('thread_id' not in query and not {'username', 'avatar_url'}.intersection(data), 'Unsupported override')
        previous = self.messages.get(response.original)
        check(self.post_after_delete or previous or not response.original, 'Unknown message', 10008, 404)
        completing = bool(previous and previous['flags'] & LOADING)
        event = response.event
        if set(event['authorizing_integration_owners']) == {'1'}:
            check(len(response.followups) + response.completions < 5, 'Follow-up limit reached', 40094)
        message = self._write(
            data, at, event['channel_id'], response, previous=previous if completing else None, post=True, files=files
        )
        if not completing:
            response.followups.add(message['id'])
        elif self.count_completion:
            response.completions += 1
        return 200, message

    def _existing(self, method, message, data, at, response=None, *, files=None):
        if method == 'GET':
            return 200, message
        if method == 'DELETE':
            self.store.delete(message)
            return 204, None
        check(method == 'PATCH', 'Expected GET, PATCH or DELETE')
        return 200, self._write(data, at, message['channel_id'], response, previous=message, files=files)

    def _write(self, data, at, channel, response=None, *, previous=None, loading=False, post=False, files=None):
        fields: dict = {}
        context = self.channel_contexts.get(channel, {})
        if response:
            check('message_reference' not in data, 'Unexpected reference')
            context = self._context(response.event)
            if not previous:
                meta = response.metadata()
                fields.update(application_id=self.app, webhook_id=self.app, interaction_metadata=meta)
                if post and response.original:
                    meta['original_response_message_id'] = response.original
                if not post and meta['type'] == 2:
                    fields['type'] = 23 if response.event['data']['type'] in (2, 3) else 20
                    # The docs exclude answers to components. They don't say whether follow-ups have the field, nor
                    # answers to a modal, which has no command name. Here they don't.
                    fields['interaction'] = _deprecated(response.event)
                    if 'target_message_id' in meta:
                        fields['message_reference'] = dict(channel_id=channel, message_id=meta['target_message_id'])
                        fields['referenced_message'] = response.event['data']['resolved']['messages'][
                            meta['target_message_id']
                        ]
                if meta['type'] == 3:
                    fields['message_reference'] = dict(channel_id=channel, message_id=meta['interacted_message_id'])
        mask = 4 | V2
        if not previous or post:
            mask |= SILENT | (EPHEMERAL if response else 0) | (0 if post else VOICE)
        write_options = dict(
            new_id=self._id,
            author=self.user,
            fields=fields,
            context=context,
            defaults=('users',) if response else ALL_MENTIONS,
            files=files,
            mask=mask,
            limit=context.get('attachment_size_limit', DEFAULT_UPLOAD),
            loading=loading,
            allow_null=self.accept_null_content,
            allow_stickers=not response,
        )
        if not response and not previous:
            message, _ = self.store.send(data, at, channel, **write_options)
            return message
        return self.store.write(data, at, channel, previous=previous, **write_options)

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

        elif method == 'GET':
            result = deepcopy(list(current.values()))
            if not boolean(query.get('with_localizations', False)):
                for command in result:
                    project_localizations(command, self.locale)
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
            cmd = command_request(
                entry,
                guild,
                bulk=bulk,
                ignore_guild_contexts=self.ignore_guild_contexts,
                accept_null_contexts=self.accept_null_contexts,
            )
            if ident:
                cmd = {**{k: v for k, v in deepcopy(current[ident]).items() if k in COMMAND_FIELDS}, **cmd}
            key = validate_command(cmd, guild, self.activities)
            old = entry.get('id') if bulk else ident
            if old is None:
                old = by_name.get(key) if not bulk or self.bulk_match_name else None
            else:
                old = str(old)
                check(old in current, 'Unknown command', 10063, 404)
                check(self.bulk_change_type or current[old]['type'] == key[0], 'Command type changed')
            new_id = old or self._id(at)
            check(not bulk or new_id not in pending, 'Duplicate command ID', 40041)
            created += int(not old)
            cmd = command_response(cmd, new_id, self.app, self._id(at), guild)
            pending[new_id] = cmd
            result.append(cmd)
        keys = {(c['type'], c['name']) for c in pending.values()}
        check(len(keys) == len(pending), 'Duplicate command', 40041)
        for kind, maximum in LIMITS.items():
            check(sum(k == kind for k, _ in keys) <= maximum, 'Too many commands', 30032)
        day = (guild, at // 86400)
        total = self.creates.get(day, 0) + created
        if guild or self.global_daily_limit:
            check(total <= 200, 'Daily command create limit', 30034)
        self.creates[day] = total
        self.commands[guild] = pending
        return (200, result) if bulk else (201 if created else 200, result[0])
