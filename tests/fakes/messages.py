"""Shared, transport-independent validation and storage for Discord messages."""

from __future__ import annotations

import datetime
import re
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from typing import Optional
from urllib.parse import quote, unquote

from fakes import payloads

EPHEMERAL, LOADING, SILENT, VOICE, FORWARD, V2 = 64, 128, 4096, 8192, 16384, 32768
# The fields of a forwarded message that its copy has
COPIED = 'type content embeds attachments timestamp edited_timestamp flags mentions mention_roles components sticker_items'
SELECTS = (3, 5, 6, 7, 8)
LAYOUT = (1, 9, 10, 12, 13, 14)
ALL_MENTIONS = ('users', 'roles', 'everyone')
DEFAULT_UPLOAD = 20 << 20
NONCE_SECONDS = 300


def snowflake(value):
    return bool(re.fullmatch(r'[0-9]{1,20}', str(value))) and int(value) < 2**64


class Invalid(ValueError):
    def __init__(self, message, code=50035, status=400, *, field=''):
        self.field = field
        super().__init__(message)
        self.code = code
        self.status = status


def check(condition, message, code=50035, status=400):
    if not condition:
        raise Invalid(message, code, status)


def string(value, maximum, minimum=0):
    check(isinstance(value, str) and minimum <= len(value) <= maximum, f'Expected {minimum} to {maximum} characters')
    return value


def validate_nonce(value):
    check(
        type(value) is str and len(value) <= 25 or type(value) is int and -(2**63) <= value < 2**63,
        'Bad nonce',
    )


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

    if 'file_types' in data:
        data['file_types'] = [value.lower() for value in data['file_types']]


def button_fields(c, kind):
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
        check(not {'label', 'emoji'}.intersection(c) and snowflake(c['sku_id']), 'Invalid premium button')
    return interactive


def selection(c, kind, modal):
    cap = 25 if kind in SELECTS else 10
    if kind in (3, 21, 22):
        for option in array(c['options'], cap, 2 if kind == 21 else 1):
            string(option['label'], 100)
            string(option['value'], 100)
            string(option.get('description', ''), 100)
            check(type(option.get('default', False)) is bool, 'Invalid option default')
    if kind != 21:
        high = integer(c.get('max_values', len(c.get('options', [])) if kind == 22 else 1), 1, cap)
        low = integer(c.get('min_values', 1), int(modal and c.get('required', True)), high)
        if 'default_values' in c:
            types = {5: ('user',), 6: ('role',), 7: ('role', 'user'), 8: ('channel',)}
            check(kind in types, 'No entity defaults on this control')
            for default in array(c['default_values'], high, low):
                check(default['type'] in types[kind] and snowflake(default['id']), 'Bad default')
    if kind in SELECTS:
        string(c.get('placeholder', ''), 150)
    if 'channel_types' in c:
        check(
            kind == 8 and isinstance(c['channel_types'], list) and all(type(t) is int for t in c['channel_types']),
            'Invalid channel types',
        )
        check(len(set(c['channel_types'])) == len(c['channel_types']), 'Duplicate channel types')
    if kind == 19:
        file_types(c)


def text_input(c):
    integer(c['style'], 1, 2)
    integer(c.get('min_length', 0), 0, integer(c.get('max_length', 4000), 1, 4000))
    string(c.get('value', ''), 4000)
    string(c.get('placeholder', ''), 100)


def components(items, *, modal=False, v2=False, legacy_modal=False, filenames=()):
    """C1-C9. Validate on a private copy and assign IDs after collecting all explicit ones.

    Without filenames, the components come from a stored message, where files have links.
    """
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
            interactive = button_fields(c, kind)
        elif kind in (*SELECTS, 19, 21, 22):
            selection(c, kind, modal)
        elif kind == 4:
            text_input(c)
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
            if filenames is not None:
                check(c['file']['url'].startswith('attachment://'), 'Expected file attachment')
                check(c['file']['url'][len('attachment://') :] in filenames, 'Missing file attachment')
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
        elif kind == 23:
            check('required' not in c and type(c.get('default', False)) is bool, 'Invalid checkbox')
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


def file_components(items):
    for c in items:
        if c['type'] == 13:
            yield c
        elif c['type'] == 17:
            yield from file_components(c['components'])
        elif c['type'] == 24:
            for group in c['items']:
                yield from file_components(group['components'])


def link_files(items, uploads):
    """Discord looks up the files by name in every edit, and returns their links, which it refuses in a request."""
    named = {a['filename']: a for a in uploads}  # the last one counts
    for c in file_components(items):
        name = unquote(c['file']['url'].rpartition('/')[2])
        if name in named:
            a = named[name]
            media = dict(url=a['url'], proxy_url=a['proxy_url'], attachment_id=a['id'])
            c.update(file=media, name=name, size=a['size'])
        else:
            # An edit without components has removed the file
            c.update(file=dict(url='attachment://' + name), name=None, size=None)


def embeds(items):
    total = 0
    for item in array(items, 10):
        fields = [(item, 'title', 256), (item, 'description', 4096)]
        for part, key, limit in (('footer', 'text', 2048), ('author', 'name', 256)):
            if part in item:
                fields.append((item[part], key, limit))
        for entry in array(item.get('fields', []), 25):
            entry.setdefault('inline', False)
            check(type(entry['inline']) is bool, 'Invalid embed field inline')
            fields.extend([(entry, 'name', 256), (entry, 'value', 1024)])
        for source, key, limit in fields:
            if source is not item or key in source:
                source[key] = string(source[key].strip(), limit)
                total += len(source[key])
        item['type'] = 'rich'
        if 'color' in item:
            integer(item['color'], 0, 0xFFFFFF)
        for key in ('provider', 'video'):
            item.pop(key, None)
        for key in ('image', 'thumbnail'):
            if key in item:
                check(isinstance(item[key]['url'], str), 'Invalid embed URL')
                for ignored in ('height', 'width', 'proxy_url', 'placeholder', 'placeholder_version'):
                    item[key].pop(ignored, None)
    check(total <= 6000, 'Embeds too large')


def mentions(message, allowed, defaults, refresh, reply_author):
    texts = [message['content']]

    def collect(value):
        if isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, dict):
            if value.get('type') == 10:
                texts.append(value['content'])
            else:
                for key in ('items', 'components'):
                    collect(value.get(key))

    if message['flags'] & V2:
        collect(message['components'])
    if allowed is None:
        allowed = {'parse': defaults}
    check(type(allowed.get('replied_user', False)) is bool, 'Invalid replied_user')
    parse = allowed.get('parse', [])
    check(isinstance(parse, (list, tuple)) and set(parse) <= {'users', 'roles', 'everyone'}, 'Invalid mentions')
    check(len(parse) == len(set(parse)), 'Duplicate mention category')
    for key, pattern in (('users', r'<@!?([0-9]+)>'), ('roles', r'<@&([0-9]+)>')):
        ids = array(allowed.get(key, []), 100)
        check(all(map(snowflake, ids)), 'Invalid mention ID')
        ids = set(map(str, ids))
        check(len(ids) == len(allowed.get(key, [])), 'Duplicate mention ID')
        check(not (ids and key in parse), 'Conflicting mentions')
        if not refresh:
            continue
        matches = (i for text in texts for i in re.findall(pattern, text))
        found = [i for i in dict.fromkeys(matches) if snowflake(i) and (key in parse or i in ids)]
        if key == 'users':
            users = {i: payloads.rest_user(payloads.user(i)) for i in found}
            if reply_author and allowed.get('replied_user'):
                users[reply_author['id']] = deepcopy(reply_author)
            message['mentions'] = list(users.values())
        else:
            message['mention_roles'] = found
    if refresh:
        message['mention_everyone'] = 'everyone' in parse and any(re.search(r'@(?:everyone|here)\b', text) for text in texts)


def attachments(data, previous, files, new_id, at, voice, limit):
    existing = {a['id']: deepcopy(a) for a in previous}
    pending = dict(files or {})
    if 'attachments' in data:
        meta = data['attachments']
    else:
        meta = [{'id': i} for i in pending]  # Discord removes the files from before
    check(isinstance(meta, list), 'Invalid attachments')
    check(max(len(meta), len(pending)) <= 10, 'Too many attachments', 30015)
    result = []
    for index, item in enumerate(meta):
        field = f'attachments.{index}'
        if not isinstance(item, dict) or not snowflake(item.get('id')):
            raise Invalid('Invalid attachment ID', field=field + '.id')
        key = str(item['id'])
        for name in ('filename', 'title', 'waveform'):
            if name in item and not isinstance(item[name], str):
                raise Invalid('Expected a string', field=field + '.' + name)
        if 'duration_secs' in item and type(item['duration_secs']) not in (int, float):
            raise Invalid('Expected a number', field=field + '.duration_secs')
        attachment: dict
        if key in existing:
            attachment = existing.pop(key)
        else:
            if key not in pending:
                raise Invalid('Missing file part', field=field + '.id')
            name, content = pending.pop(key)
            check(isinstance(name, str) and isinstance(content, bytes), 'Invalid file part')
            check(len(content) <= limit, 'File too large', 50045)
            ident = new_id(at)
            url = f'https://cdn.invalid/{ident}/{quote(name)}'
            attachment = dict(id=ident, filename=name, size=len(content), url=url, proxy_url=url)
        if 'description' in item:
            attachment['description'] = string(item['description'], 1024)
        if 'is_spoiler' in item:
            check(type(item['is_spoiler']) is bool, 'Invalid spoiler flag')
            attachment['flags'] = (attachment.get('flags', 0) & ~8) | (8 if item['is_spoiler'] else 0)
        if voice:
            check(
                type(item.get('duration_secs')) in (int, float) and isinstance(item.get('waveform'), str),
                'Missing voice metadata',
                50161,
            )
            attachment.update(duration_secs=item['duration_secs'], waveform=item['waveform'])
        result.append(attachment)
    check(not pending, 'Missing upload IDs')
    return result


def unix(at):
    """Relative clocks start at a fixed Unix time."""
    return at if at >= 1420070400 else 1700000000 + at


def timestamp(at):
    return datetime.datetime.fromtimestamp(unix(at), datetime.timezone.utc)


# During an HTTP request: functions that wait until the bots have got the events of this request.
ARRIVALS: ContextVar[Optional[list]] = ContextVar('arrivals', default=None)


class Ids:
    """Create snowflakes. IDs are unique across all of Discord, so give fakes that meet in one test the same instance.

    Each ID holds the millisecond of its creation, also if the clock goes back or another fake's clock is ahead.
    """

    def __init__(self):
        self.used = {}

    def __call__(self, at):
        at = unix(at)
        first = int(payloads.snowflake(at))
        index = self.used.get(first, 0)
        # Snowflakes have 22 bits below the timestamp. The docs don't say what Discord does without a free one.
        if index >= 1 << 22:
            raise RuntimeError('No free ID in this millisecond. Let the clock advance')
        self.used[first] = index + 1
        return str(first + index)


def create_poll(data, at):
    """Project creation fields to a fresh poll with no votes."""
    question = data['question']
    check(set(question) == {'text'}, 'Poll questions support text only')
    string(question['text'], 300)
    duration = data.get('duration', 24)
    if duration is None:
        duration = 24
    # Discord discards a fractional hour before applying the duration limits.
    if type(duration) is float:
        duration = int(duration)
    hours = integer(duration, 1, 32 * 24)
    multiple = data.get('allow_multiselect', False)
    check(type(multiple) is bool, 'Invalid poll multiselect')
    layout = integer(data.get('layout_type', 1), 1, 1)
    answers = []
    for ident, entry in enumerate(array(data['answers'], 10, 1), 1):
        media = entry['poll_media']
        string(media['text'], 55)
        if 'emoji' in media:
            emoji = media['emoji']
            check(
                isinstance(emoji, dict) and (snowflake(emoji.get('id')) or isinstance(emoji.get('name'), str)),
                'Invalid poll emoji',
            )
        answers.append(dict(answer_id=ident, poll_media=media))
    return dict(
        question=question,
        answers=answers,
        expiry=(timestamp(at) + datetime.timedelta(hours=hours)).isoformat(),
        allow_multiselect=multiple,
        layout_type=layout,
        results=dict(is_finalized=False, answer_counts=[]),
    )


def validate_fields(method):
    """Expose one error type to every transport, including for missing nested fields."""

    @wraps(method)
    def checked(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except Invalid:
            raise
        except (KeyError, TypeError, AttributeError, IndexError, ValueError, OverflowError) as exc:
            raise Invalid(f'Invalid field: {exc}') from exc

    return checked


@dataclass
class Source:
    context: dict
    mentions: tuple
    embeds: list
    uploads: list


class MessageStore:
    """Store serialized messages, with source defaults, suppressed embeds and the uploads of V2 messages kept separately."""

    def __init__(self, *, ids=None):
        self.ids = Ids() if ids is None else ids
        self.messages: dict[str, dict] = {}
        self.sources: dict[str, Source] = {}
        self.stickers: dict[str, dict] = {}
        self.nonces: dict[tuple[str, str], tuple[float, str]] = {}
        self.events = []
        self.listeners = []

    def emit(self, name, data):
        self.events.append((name, data))
        for listener in self.listeners:
            try:
                listener(name, deepcopy(data))
            except Exception as exc:
                # The request was fine, so this must not become an HTTP error.
                raise RuntimeError(f'A listener failed on {name}') from exc

    @validate_fields
    def delete(self, message):
        message = self.messages[message['id']]
        del self.messages[message['id']]
        self.sources.pop(message['id'], None)
        if not message['flags'] & EPHEMERAL:
            self.emit('MESSAGE_DELETE', dict(id=message['id'], channel_id=message['channel_id']))

    def delete_bulk(self, channel, ids):
        deleted = []
        for ident in ids:
            message = self.messages.get(ident)
            if message and message['channel_id'] == channel and not message.get('flags', 0) & EPHEMERAL:
                del self.messages[ident]
                self.sources.pop(ident, None)
                deleted.append(ident)
        if deleted:
            self.emit('MESSAGE_DELETE_BULK', dict(ids=deleted, channel_id=channel))

    def send(self, data, at, channel, *, author, **kwargs):
        """Create a channel message or replay its result without another message event."""
        if not isinstance(data, dict) or 'nonce' not in data:
            return self.write(data, at, channel, author=author, **kwargs), True

        nonce = data['nonce']
        validate_nonce(nonce)
        key = author['id'], str(nonce)
        if data.get('enforce_nonce') is True and key in self.nonces:
            sent_at, ident = self.nonces[key]
            if at - sent_at <= NONCE_SECONDS:
                # Replays still validate the incoming body. Use scratch IDs because
                # neither the validation nor the replay creates a message or attachments.
                validate_options = {**kwargs, 'new_id': Ids(), 'commit': False}
                self.write(data, at, channel, author=author, **validate_options)
                original = self.messages.get(ident)
                check(original is not None and original['channel_id'] == channel, 'Unknown Message', 10008, 404)
                return original, False

        message = self.write(data, at, channel, author=author, **kwargs)
        self.nonces[key] = at, message['id']
        return message, True

    @validate_fields
    def write(
        self,
        data,
        at,
        channel,
        new_id=None,
        *,
        author=None,
        fields=None,
        previous=None,
        context=None,
        defaults=ALL_MENTIONS,
        files=None,
        limit=DEFAULT_UPLOAD,
        mask=None,
        loading=False,
        allow_null=True,
        allow_stickers=True,
        incoming=False,
        interactive=True,
        commit=True,
    ):
        # The caller supplies the effective author, channel and route-specific capabilities.
        new_id = new_id or self.ids
        check(isinstance(data, dict), 'Expected a message object')
        data = deepcopy(data)
        if previous is not None:
            previous = self.messages[previous['id']]
            check('poll' not in previous, 'Cannot edit a poll message', 520003)
            if 'attachments' in data and data['attachments'] is None:
                data['attachments'] = []
            check(channel == previous['channel_id'], 'Unknown message', 10008, 404)
        flags = data.get('flags', 0)
        if flags is None:
            flags = 0
        check(type(flags) is int, 'Invalid flags')
        if mask is None:
            mask = 4 | V2 if previous else 4 | SILENT | V2 | VOICE
        check(not flags & ~mask, 'Invalid message flags')
        if previous:
            check(not previous['flags'] & VOICE, 'Voice messages cannot be edited', 50162)
            source = self.sources[previous['id']]
            defaults, context = source.mentions, source.context
            msg = deepcopy(previous)
            msg['embeds'] = deepcopy(source.embeds)
            if previous['flags'] & V2:
                # Uploads replace the old files, which Discord doesn't find then, even if the edit lists their IDs
                msg['attachments'] = [] if files else deepcopy(source.uploads)
            if 'flags' in data:
                msg['flags'] = (msg['flags'] & ~4) | (flags & (4 | V2))
            msg['flags'] &= ~LOADING
            # Only the event has the microseconds
            edited = timestamp(at)
            msg['edited_timestamp'] = edited.replace(microsecond=edited.microsecond // 1000 * 1000).isoformat()
        else:
            msg = payloads.message(
                new_id(at),
                author=payloads.rest_user(deepcopy(author)),
                channel_id=channel,
                components=[],
                flags=flags | (LOADING if loading else 0),
            )
            msg.update(deepcopy(fields or {}))
            if 'message_reference' in data:
                ref = data['message_reference']
                target = self.messages.get(str(ref['message_id']))
                if ref.get('type', 0) == 1:
                    check(target and not target['flags'] & EPHEMERAL, 'Unknown message', 10008, 404)
                    check(target['type'] in (0, 19, 20, 23) and 'poll' not in target, 'Cannot forward this message')
                    copy = {key: deepcopy(target[key]) for key in COPIED.split() if key in target}
                    msg['message_reference'] = dict(type=1, channel_id=target['channel_id'], message_id=target['id'])
                    msg['message_snapshots'] = [dict(message=copy)]
                    msg['flags'] |= FORWARD
                elif target and target['channel_id'] == channel and not target['flags'] & EPHEMERAL:
                    check(target['type'] in (0, 19, 20, 21, 23, 46), 'Cannot reply to a system message')
                    msg.update(type=19, message_reference=dict(type=0, channel_id=channel, message_id=target['id']))
                else:
                    check(not ref.get('fail_if_not_exists', True), 'Unknown message', 10008, 404)
            if 'nonce' in data:
                validate_nonce(data['nonce'])
                msg['nonce'] = data['nonce']
            check(type(data.get('enforce_nonce', False)) is bool, 'Invalid enforce_nonce')
            tts = data.get('tts')
            check(tts is None or type(tts) is bool, 'Invalid tts')
            msg['tts'] = tts if tts is not None else False
        if not previous and flags & V2:
            # Channel creation treats null legacy lists as empty, just like null content.
            for key in ('embeds', 'sticker_ids'):
                if key in data and data[key] is None:
                    data[key] = []
        if 'sticker_ids' in data:
            ids = array(data['sticker_ids'], 3)
            check(allow_stickers and all(map(snowflake, ids)) and (not previous or not ids), 'Invalid stickers')
            check(all(str(i) in self.stickers for i in ids), 'Invalid sticker sent', 50081)
            msg['sticker_items'] = [deepcopy(self.stickers[str(i)]) for i in ids]
        for key, empty in (('content', ''), ('components', []), ('embeds', [])):
            if key in data:
                msg[key] = empty if data[key] is None and (previous or key == 'content' and allow_null) else data[key]
        if 'poll' in data:
            if incoming and previous and data['poll'] is not None:
                raise Invalid('Cannot edit a poll', 520003)
            check(not previous or not data['poll'] or previous['flags'] & LOADING, 'Only deferred polls can be added')
            if data['poll'] is None:
                msg.pop('poll', None)
            else:
                check(isinstance(data['poll'], dict), 'Invalid poll')
                msg['poll'] = create_poll(data['poll'], at)
        string(msg['content'], 2000)
        embeds(msg['embeds'])
        if files or 'attachments' in data:
            msg['attachments'] = attachments(data, msg['attachments'], files, new_id, at, msg['flags'] & VOICE, limit)
        other = ('content', 'embeds', 'poll', 'sticker_items')
        if msg['flags'] & VOICE:
            check(len(msg['attachments']) == 1, 'One audio attachment required', 50160)
            check(not any(msg.get(k) for k in (*other, 'components')), 'Extra voice content', 50159)
        v2 = bool(msg['flags'] & V2)
        if v2:
            if incoming and previous:
                for key in ('content', 'embeds', 'poll'):
                    check(data.get(key) is None, 'Unexpected V2 field')
            check(
                not any(msg.get(k) for k in other) and 'shared_client_theme' not in data,
                'V2 message cannot contain other content',
            )
        uploads = msg['attachments']
        names = {a['filename'] for a in uploads} if 'components' in data else None
        controls = components(msg['components'], v2=v2, filenames=names)
        link_files(msg['components'], uploads)
        check(interactive or not controls, 'Interactive components require an application')
        check(
            loading or any(msg.get(k) for k in (*other, 'components', 'attachments', 'message_snapshots')),
            'Cannot send an empty message',
            50006,
        )
        reply_author = None
        if msg['type'] == 19:
            reply_author = self.messages.get(msg['message_reference']['message_id'], {}).get('author')
        if v2:
            msg['attachments'] = []  # only the components show the files
        refresh = not previous or 'content' in data or v2 and 'components' in data
        mentions(msg, data.get('allowed_mentions'), defaults, refresh, reply_author)
        rich = msg['embeds']
        if msg['flags'] & 4:
            msg['embeds'] = []
        payloads.validate('message', msg)
        if not commit:
            return msg
        self.sources[msg['id']] = Source(deepcopy(context or {}), defaults, rich, uploads)
        self.messages[msg['id']] = msg
        if not msg['flags'] & EPHEMERAL:
            event = deepcopy(msg)
            if previous:
                event['edited_timestamp'] = edited.isoformat()
            self.emit('MESSAGE_UPDATE' if previous else 'MESSAGE_CREATE', event)
        return msg
