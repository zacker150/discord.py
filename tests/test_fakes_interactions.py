"""Wire schemas, complete TLC replay, and examples beyond the finite alphabet."""

from collections import deque
from copy import copy
from functools import lru_cache
from typing import Any
from pathlib import Path

import pytest

from fakes import payloads
from fakes.interactions import Interactions, Invalid
from fakes.messages import Ids

CHANNEL = '/channels/1/messages'
COMMANDS = '/applications/1/commands'
GUILD = '/applications/1/guilds/2/commands'
BUTTON = dict(type=2, style=1, label='ok', custom_id='ok')
ROW = dict(type=1, components=[BUTTON])
LABEL: dict = dict(type=18, label='Name', component=dict(type=4, style=1, custom_id='name'))
MODAL = dict(title='Title', custom_id='form', components=[LABEL])
COMMAND = dict(name='go', description='go')


def fields(payload, **schema):
    for key, expected in schema.items():
        value = payload[key]
        assert type(value) in (expected if isinstance(expected, tuple) else (expected,)), (key, value)
        if key in ('id', 'application_id', 'channel_id', 'version') and expected is str:
            assert value.isdecimal() and 0 < int(value) < 2**64


def user(payload):
    fields(payload, id=str, username=str, discriminator=str, avatar=(str, type(None)), global_name=(str, type(None)))


def metadata(payload):
    fields(payload, id=str, type=int, user=dict, authorizing_integration_owners=dict)
    user(payload['user'])
    if payload['type'] == 3:
        fields(payload, interacted_message_id=str)
    if payload['type'] == 5:
        metadata(payload['triggering_interaction_metadata'])


def message(payload):
    fields(
        payload,
        id=str,
        channel_id=str,
        author=dict,
        content=str,
        timestamp=str,
        edited_timestamp=(str, type(None)),
        tts=bool,
        mention_everyone=bool,
        mentions=list,
        mention_roles=list,
        attachments=list,
        embeds=list,
        pinned=bool,
        type=int,
        flags=int,
        components=list,
    )
    user(payload['author'])
    for item in payload['mentions']:
        user(item)
    for item in payload['attachments']:
        fields(item, id=str, filename=str, size=int, url=str, proxy_url=str)
    if 'poll' in payload:
        poll = payload['poll']
        fields(poll, question=dict, answers=list, expiry=str, allow_multiselect=bool, layout_type=int, results=dict)
        assert 'duration' not in poll
        fields(poll['question'], text=str)
        for answer in poll['answers']:
            fields(answer, answer_id=int, poll_media=dict)
            fields(answer['poll_media'], text=str)
        fields(poll['results'], is_finalized=bool, answer_counts=list)
    if 'interaction_metadata' in payload:
        fields(payload, application_id=str, webhook_id=str)
        metadata(payload['interaction_metadata'])


def interaction(payload):
    fields(
        payload,
        id=str,
        application_id=str,
        type=int,
        token=str,
        version=int,
        app_permissions=str,
        entitlements=list,
        authorizing_integration_owners=dict,
        attachment_size_limit=int,
    )
    assert payload['version'] == 1
    if 'guild_id' in payload:
        assert 'user' not in payload
        fields(payload['member'], user=dict, permissions=str)
        user(payload['member']['user'])
    else:
        user(payload['user'])
    kind = payload['type']
    if kind != 1:
        fields(payload, data=dict, locale=str)
    if kind in (2, 4):
        fields(payload['data'], id=str, name=str, type=int)
    if kind == 3:
        fields(payload['data'], custom_id=str, component_type=int, id=int)
        if payload['data']['component_type'] in (3, 5, 6, 7, 8):
            fields(payload['data'], values=list)
    if kind == 5:
        fields(payload['data'], custom_id=str, components=list)
    if 'message' in payload:
        assert kind in (3, 5)
        message(payload['message'])
    else:
        assert kind != 3


def schema(path, status, headers, body):
    if status == 204:
        assert body is None
        return
    assert headers['Content-Type'] == 'application/json'
    if status >= 400:
        fields(body, code=int, message=str)
    elif path.endswith('/callback'):
        fields(body, interaction=dict)
        fields(body['interaction'], id=str, type=int)
        if 'response_message_id' in body['interaction']:
            fields(
                body['interaction'], response_message_id=str, response_message_loading=bool, response_message_ephemeral=bool
            )
        if 'resource' in body:
            resource = body['resource']
            if resource['type'] == 12:
                fields(resource['activity_instance'], id=str)
            else:
                assert resource['type'] in (4, 7)
                message(resource['message'])
                if 'response_message_id' in body['interaction']:
                    assert body['interaction']['response_message_id'] == resource['message']['id']
    elif '/commands' in path:
        for cmd in body if isinstance(body, list) else [body]:
            if '/guilds/' in path:
                fields(cmd, guild_id=str)
                assert not set(cmd).intersection(('dm_permission', 'integration_types', 'contexts'))
            if 'dm_permission' in cmd:
                fields(cmd, dm_permission=bool)
            if 'default_permission' in cmd:
                fields(cmd, default_permission=(bool, type(None)))
            if 'integration_types' in cmd:
                fields(cmd, integration_types=list)
            if 'contexts' in cmd:
                fields(cmd, contexts=(list, type(None)))
            fields(
                cmd,
                id=str,
                application_id=str,
                name=str,
                type=int,
                version=str,
                description=str,
                default_member_permissions=(str, type(None)),
            )
    elif path.endswith('users/@me'):
        user(body)
    elif path.endswith('applications/@me'):
        fields(
            body,
            id=str,
            name=str,
            icon=(str, type(None)),
            description=str,
            bot_public=bool,
            bot_require_code_grant=bool,
            verify_key=str,
            flags=int,
        )
    else:
        message(body)


def paths(event):
    callback = f'/interactions/{event["id"]}/{event["token"]}/callback'
    webhook = f'/webhooks/{event["application_id"]}/{event["token"]}'
    return callback, webhook, webhook + '/messages/@original'


def send(api, method, path, data=None, status=200, code=None, at: float = 0, files=None, **query) -> Any:
    actual, headers, result = api.handle(method, path, query, data, lambda: at, files)
    schema(path, actual, headers, result)
    assert actual == status, (actual, result)
    if code is not None:
        assert result['code'] == code
        api.assert_clean(code)
    return result


def store(api, age, phase):
    (response,) = api.responses.values()
    original = api.messages.get(response.original)
    flags = original['flags'] if original else 0
    state = 0 if not original else 1 if flags & 128 else {'initial': 2, 'edited': 3}[original['content']]
    assert len(api.messages) == len(response.followups) + bool(original)
    return age, response.accepted, state, flags & ~128, len(response.followups), phase


def step(api, age, i):
    if i == 12:
        return age + 1, (i, 0, 0, 0, 0, 0)
    (response,) = api.responses.values()
    callback, hook, original = paths(response.event)
    flags = 64 if i in (2, 4, 11) else 0
    query = {}
    if i <= 6:
        method, path = 'POST', callback
        kind = (0, 4, 4, 5, 5, 4, 7)[i]
        data = {'type': kind, 'data': {'flags': flags}}
        if kind == 4:
            data['data']['content'] = 'initial'
        if i != 5:
            query['with_response'] = '1'
    elif i <= 9:
        method, path = ('GET', 'PATCH', 'DELETE')[i - 7], original
        data = {'content': 'edited'} if i == 8 else None
    else:
        method, path, data = 'POST', hook, {'content': 'edited', 'flags': flags}
    status, headers, body = api.handle(method, path, query, data, lambda: (0, 4, 901)[age])
    schema(path, status, headers, body)
    if status != 200:
        code = body['code'] if body else 0
        api.assert_clean(*([code] if code else []))
        return age, (i, status, code, 0, 0, 0)
    if i <= 6:
        info = body['interaction']
        assert (info['id'], info['type']) == (response.event['id'], 2)
        assert info['response_message_id'] == response.original
        assert info['response_message_loading'] == (i in (3, 4))
        assert info['response_message_ephemeral'] == bool(flags)
        if 'resource' not in body:
            return age, (i, status, 0, 3, 0, flags)
        assert body['resource']['type'] == 4
        body = body['resource']['message']
    assert body == api.messages[body['id']]
    resource = 1 if body['id'] == response.original else 2
    state = {'': 1, 'initial': 2, 'edited': 3}[body['content']]
    assert bool(body['flags'] & 128) == (state == 1)
    return age, (i, status, 0, resource, state, body['flags'] & ~128)


def branch(api):
    # Writes replace messages. Copy only mutable stores and the one response.
    other = copy(api)
    (token,) = api.responses
    response = copy(api.responses[token])
    response.followups = response.followups.copy()
    other.responses = {token: response}
    other.store = copy(api.store)
    other.messages = other.store.messages = api.messages.copy()
    other.store.sources = api.store.sources.copy()
    other.events = other.store.events = api.events.copy()
    other.requests, other.violations = api.requests.copy(), []
    return other


@lru_cache(None)
def graph_data():
    graph = Path(__file__).resolve().parents[1] / 'specs' / 'fakes-interactions' / 'graph.txt'
    outputs, rows = graph.read_text().strip().split('\n\n')
    alphabet = [tuple(map(int, line.split())) for line in outputs.splitlines()]
    states, edges = [], {}
    for index, line in enumerate(rows.splitlines()):
        state = line.split()
        states.append(tuple(map(int, state[:6])))
        successors = [tuple(map(int, edge.split('/'))) for edge in state[7:]]
        for last in map(int, state[6].split(',')):
            edges[index, last] = successors
    return alphabet, states, edges


def start():
    api = Interactions()
    interaction(api.deliver(lambda: 0, owners={'1': '1'}))
    return (0, 0), api, '', frozenset()


def advance(history, op):
    # IDs are observations at creation, independent of the fake's mutable response pointers.
    node, api, original, follows = history
    alphabet, states, edges = graph_data()
    age, _, prior, _, _, phase = states[node[0]]
    out, target = edges[node][op - 1]
    expected = alphabet[out]
    assert expected[0] == op
    other = branch(api)
    new_age, actual = step(other, age, op)
    assert actual == expected, (node, op)
    assert len(other.requests) == len(api.requests) + int(op != 12)
    assert len(api.requests) % 2 == phase
    assert store(other, new_age, len(other.requests) % 2) == states[target], (node, op)
    status = expected[1]
    event = []
    before, after = api.messages, other.messages
    if status in (200, 204) and op != 7:
        if op == 9:
            assert set(before) - set(after) == {original}
            if not before[original]['flags'] & 64:
                event = [('MESSAGE_DELETE', dict(id=original, channel_id='1'))]
        else:
            creating = op <= 6 or (op >= 10 and prior != 1)
            if creating:
                (ident,) = set(after) - set(before)
                assert ident != original and ident not in follows
                if op <= 6:
                    original = ident
                else:
                    follows = follows | {ident}
            else:
                ident = original
            msg = after[ident]
            assert msg['id'] == ident and msg['channel_id'] == '1'
            if not msg['flags'] & 64:
                event = [('MESSAGE_CREATE' if creating else 'MESSAGE_UPDATE', msg)]
    assert other.events == api.events + event
    (response,) = other.responses.values()
    assert response.original == original and response.followups == follows
    assert set(after) == follows | ({original} if states[target][2] else set())
    assert all(after[k] == before[k] for k in before if k != original or op == 7 or status >= 400)
    return (target, out), other, original, follows


def replay(ops):
    history = start()
    for op in ops:
        history = advance(history, op)


def test_alternate_histories():
    replay([1] * 20)
    replay([1, 12, 7, 7, 7, 7, 10, 10, 10, 10, 11])
    for initial in (1, 2, 5):
        replay([initial, 11, 10, 11, 10, 8, 7, 9])
    replay([3, 10, 11, 10, 11, 10, 8, 9])


def test_tlc_graph():
    _, states, edges = graph_data()
    # Each prefix occurs once in this tree. Carry the first two paths to each
    # node forward. Only the initial node has no predecessor.
    todo = deque([start()])
    visits = {}
    compared = 0
    while todo:
        history = todo.popleft()
        node = history[0]
        if visits.get(node) == 2:
            continue
        visits[node] = visits.get(node, 0) + 1
        age = states[node[0]][0]
        assert len(edges[node]) == (11 if age == 2 else 12)
        for op in range(1, len(edges[node]) + 1):
            successor = advance(history, op)
            if visits.get(successor[0], 0) < 2:
                todo.append(successor)
            compared += 1
    assert visits.keys() == edges.keys()
    assert [node for node in visits if visits[node] == 1] == [(0, 0)]
    assert (len(visits), sum(map(len, edges.values())), compared) == (3411, 39708, 79404)


def test_delivery_and_cleanup():
    with pytest.raises(AssertionError, match='Unknown route'):
        with Interactions() as api:
            api.handle('GET', '/missing', {}, None, lambda: 0)
    with Interactions(late_code=10062, expired_code=50027, inclusive=False, loading_get=False) as api:
        for route in ('/users/@me', '/oauth2/applications/@me', '/applications/@me'):
            assert send(api, 'GET', route)['id'] == '1'
        event = api.deliver(lambda: 0, guild_id=2)
        interaction(event)
        twin = api.replay(event['token'])
        assert event == twin and event is not twin
        callback, hook, original = paths(twin)
        send(api, 'POST', callback, dict(type=5), 204)
        send(api, 'GET', original, None, 404, 10008)
        send(api, 'POST', callback, dict(type=5), 404, 10062, at=3)
        send(api, 'POST', hook, dict(content='hi'), 401, 50027, at=900)
        send(api, 'POST', callback.replace(event['id'], '0', 1), {}, 404, 10062)
        assert api.requests[-1][-1] == 404
        assert api.responses[twin['token']].accepted == 5


def test_followups():
    with Interactions() as api:
        callback, hook, original = paths(api.deliver(lambda: 0))
        for flag in (4, 128, 4096, 32768, True):
            send(api, 'POST', callback, dict(type=5, data={'flags': flag}), 400, 50035)
        for flag in (1, 128, True):
            send(api, 'POST', callback, dict(type=4, data=dict(flags=flag, content='bad')), 400, 50035)
        send(api, 'POST', callback, dict(type=5, data={'flags': 64}), 204)
        for override in ('username', 'avatar_url'):
            send(api, 'POST', hook, {override: 'no', 'content': 'a'}, 400, 50035)
        send(api, 'POST', hook, dict(content='a'), 400, 50035, thread_id='1')
        send(api, 'POST', hook, dict(content='a', flags=8192), 400, 50035)
        first = send(api, 'PATCH', original, dict(content='private', flags=0))
        assert first['flags'] == 64 and not api.events
        send(api, 'GET', CHANNEL + '/' + first['id'], None, 404, 10008)
        for _ in range(7):
            follow = send(api, 'POST', hook, dict(content='hi', flags=4096), wait='false')
            assert follow['interaction_metadata']['original_response_message_id'] == first['id']
            path = hook + '/messages/' + follow['id']
            assert send(api, 'GET', path) == follow
            assert send(api, 'PATCH', path, dict(content='bye'))['content'] == 'bye'
            send(api, 'DELETE', path, None, 204)
            send(api, 'GET', path, None, 404, 10008)
        plain = send(api, 'POST', hook, dict(content='x', thread_name='new'))
        assert 'thread_name' not in plain and plain['channel_id'] == '1'
        other, other_hook, _ = paths(api.deliver(lambda: 0))
        send(api, 'POST', other, dict(type=5), 204)
        other_message = send(api, 'POST', other_hook, dict(content='a'))
        send(api, 'GET', hook + '/messages/' + other_message['id'], None, 404, 10008)


@pytest.mark.parametrize('kind,allowed', [(1, [1]), (2, [4, 5, 9]), (3, [4, 5, 6, 7, 9]), (4, [8]), (5, [4, 5])])
def test_callback_matrix(kind, allowed):
    with Interactions() as api:
        for code in (1, 2, 4, 5, 6, 7, 8, 9, 10, 12):
            if kind == 3:
                msg = send(api, 'POST', CHANNEL, dict(components=[ROW]))
                event = api.click(lambda: 0, msg['id'], 'ok')
            elif kind == 5:
                opening = api.deliver(lambda: 0)
                send(api, 'POST', paths(opening)[0], dict(type=9, data=MODAL), 204)
                event = api.submit(lambda: 0, opening['token'], {'name': 'A'})
                assert 'message' not in event
            else:
                event = api.deliver(lambda: 0, kind=kind)
            interaction(event)
            data = {4: dict(content='a'), 7: dict(content='b'), 8: dict(choices=[]), 9: MODAL}.get(code, {})
            callback, _, original = paths(event)
            if code not in allowed:
                send(api, 'POST', callback, dict(type=code, data=data), 400, 50035)
            else:
                result = send(api, 'POST', callback, dict(type=code, data=data), with_response='True')
                assert result['interaction']['type'] == kind
                if code in (4, 7):
                    assert result['resource']['type'] == code
                assert ('resource' in result) == (code in (4, 7))
                if code in (6, 7):
                    assert send(api, 'GET', original)['id'] == event['message']['id']


def test_modals_and_selections():
    with Interactions() as api:
        select = dict(type=3, custom_id='sel', options=[dict(label='a', value='a')])
        msg = send(api, 'POST', CHANNEL, dict(components=[ROW, dict(type=1, components=[select])]))
        event = api.click(lambda: 0, msg['id'], 'sel', values=['a'])
        interaction(event)
        assert event['data']['values'] == ['a']
        callback = paths(event)[0]
        for change in (
            dict(components=[]),
            dict(components=[LABEL] * 6),
            dict(components=[ROW]),
            dict(custom_id=''),
            dict(title='x' * 46),
            dict(custom_id='x' * 101),
            dict(components=[dict(LABEL, label='x' * 46)]),
        ):
            send(api, 'POST', callback, dict(type=9, data={**MODAL, **change}), 400, 50035)
        for change in (
            dict(min_length=-1),
            dict(max_length=4001),
            dict(value='x' * 4001),
            dict(placeholder='x' * 101),
            dict(disabled=False),
            dict(style=3),
        ):
            bad = dict(LABEL, component={**LABEL['component'], **change})
            send(api, 'POST', callback, dict(type=9, data=dict(MODAL, components=[bad])), 400, 50035)
        modal = dict(MODAL, components=[LABEL, dict(LABEL, component=select)])
        send(api, 'POST', callback, dict(type=9, data=modal), 204)
        # An answer closes the modal, so both tries come before it
        for code, submitted in [(c, api.submit(lambda: 0, event['token'], dict(name='A', sel=['a']))) for c in (6, 7)]:
            interaction(submitted)
            assert submitted['message'] == msg
            assert submitted['data']['components'][0]['component']['value'] == 'A'
            update, _, original = paths(submitted)
            send(api, 'POST', update, dict(type=code, data={} if code == 6 else {'content': 'abc'}), 204)
            assert send(api, 'GET', original)['id'] == msg['id']
        assert api.messages[msg['id']]['content'] == 'abc'
        assert event['message']['content'] == ''
        disabled = dict(ROW, components=[dict(BUTTON, disabled=True)])
        send(api, 'PATCH', CHANNEL + '/' + msg['id'], dict(components=[disabled]))
        with pytest.raises(Invalid):
            api.click(lambda: 0, msg['id'], 'ok')
        assert [e for e, _ in api.events] == ['MESSAGE_CREATE', 'MESSAGE_UPDATE', 'MESSAGE_UPDATE']


def test_feature_gates_and_autocomplete():
    with Interactions(activities=True, monetized=True, legacy_modal=True) as api:
        for kind in (10, 12):
            cb = paths(api.deliver(lambda: 0))[0]
            result = send(api, 'POST', cb, dict(type=kind), with_response='true')
            if kind == 12:
                assert result['resource']['activity_instance']['id'] == result['interaction']['activity_instance_id']
        cb = paths(api.deliver(lambda: 0, kind=4))[0]
        choice = dict(name='abc', value='abc')
        send(api, 'POST', cb, dict(type=8, data=dict(choices=[choice] * 26)), 400, 50035)
        send(api, 'POST', cb, dict(type=8, data=dict(choices=[choice] * 25)), 204)
        cb = paths(api.deliver(lambda: 0))[0]
        send(
            api, 'POST', cb, dict(type=9, data=dict(MODAL, components=[dict(type=1, components=[LABEL['component']])])), 204
        )


def test_component_limits():
    def row(*items):
        return dict(type=1, components=list(items))

    def button(i):
        return dict(BUTTON, custom_id=str(i))

    with Interactions() as api:
        select = dict(type=3, custom_id='s', options=[dict(label='a', value='a')])
        for rows in (
            [row(button(i)) for i in range(6)],
            [row(*(button(i) for i in range(6)))],
            [row(BUTTON, select)],
            [row(BUTTON, BUTTON)],
            [row(button(''))],
            [row(button('a' * 101))],
            [row(dict(BUTTON, label='a' * 81))],
            [row(dict(BUTTON, style=5, url='https://example.org'))],
            [row(dict(type=2, style=6, label='a', sku_id='1'))],
            [row(dict(BUTTON, url='a'))],
            [row(dict(select, options=select['options'] * 26))],
            [row(dict(select, placeholder='x' * 151))],
            [row(dict(select, max_values=26))],
            [row(dict(type=5, custom_id='x', default_values=[]))],
            [dict(type=10, content='v2')],
        ):
            send(api, 'POST', CHANNEL, dict(components=rows), 400, 50035)
        text = dict(type=10, content='a')
        for items in (
            [dict(type=17, components=[text] * 40)],
            [dict(text, content='x' * 2001)] * 2,
            [dict(type=9, components=[text] * 4, accessory=BUTTON)],
            [dict(text, id=1)] * 2,
            [dict(type=12, items=[])],
            [dict(type=13, file={'url': 'http://bad'})],
            [dict(type=24, items=[])],
            [dict(type=17, components=[dict(type=17)])],
            [row(dict(type=25, groups=[]))],
        ):
            send(api, 'POST', CHANNEL, dict(components=items, flags=32768), 400, 50035)
        panel: Any = [dict(type=17, components=[dict(text, id=1), dict(text, id=0)] + [dict(text) for _ in range(37)])]
        result = send(api, 'POST', CHANNEL, dict(components=panel, flags=32768))
        container = result['components'][0]
        assert container['id'] == 2 and container['components'][-1]['id'] == 40
        assert panel[0]['components'][1]['id'] == 0
        route = CHANNEL + '/' + result['id']
        assert send(api, 'PATCH', route, dict(flags=0))['flags'] == 32768
        send(api, 'PATCH', route, dict(content='oops'), 400, 50035)
        send(api, 'DELETE', route, None, 204)
        send(api, 'GET', route, None, 404, 10008)


def test_v2_legacy_fields_on_create():
    base = dict(flags=32768, components=[dict(type=10, content='display')])
    empty = [
        dict(content=''),
        dict(content=None),
        dict(embeds=[]),
        dict(embeds=None),
        dict(poll=None),
        dict(sticker_ids=[]),
        dict(sticker_ids=None),
        dict(content='', embeds=[], sticker_ids=[]),
    ]
    nonempty = [dict(content='x'), dict(embeds=[dict(title='x')]), dict(sticker_ids=['1']), dict(poll=poll_data())]
    with Interactions() as api:
        api.store.stickers['1'] = dict(id='1', name='sticker', format_type=1)
        callback, hook, _ = paths(api.deliver(lambda: 0, guild_id='2'))
        send(api, 'POST', callback, dict(type=4, data=dict(content='initial')), 204)

        def incoming(body):
            return api.store.write(body, 0, '1', api._id, author=api.user, incoming=True, allow_stickers=False)

        for legacy in empty + nonempty:
            data = dict(base, **legacy)
            if legacy in nonempty:
                send(api, 'POST', CHANNEL, data, 400, 50035)
            else:
                created = send(api, 'POST', CHANNEL, data)
                assert created['flags'] == 32768 and created['components'][0]['content'] == 'display'
                assert not any(created.get(k) for k in ('content', 'embeds', 'poll', 'sticker_items'))
            if legacy in nonempty or 'sticker_ids' in legacy:
                send(api, 'POST', hook, data, 400, 50035)
                with pytest.raises(Invalid) as exc:
                    incoming(data)
                assert (exc.value.status, exc.value.code) == (400, 50035)
            else:
                for msg in (send(api, 'POST', hook, data), incoming(data)):
                    assert msg['flags'] == 32768 and msg['components'][0]['content'] == 'display'
                    assert msg['content'] == '' and msg['embeds'] == [] and 'poll' not in msg


def test_message_rules():
    with Interactions() as api:
        send(api, 'POST', CHANNEL, {}, 400, 50006)
        for bad in (
            dict(content='a' * 2001),
            dict(embeds=[{}] * 11),
            dict(embeds=[dict(description='a' * 3001)] * 2),
            dict(embeds=[dict(title='a' * 257)]),
            dict(embeds=[dict(fields=[dict(name='a', value='x')] * 26)]),
            dict(content='x', flags=64),
            dict(content='x', flags=32768),
            dict(content='x', nonce='x' * 26),
            dict(content='x', allowed_mentions=dict(parse=['roles'], roles=['1'])),
            dict(content='x', allowed_mentions=dict(users=[str(i + 1) for i in range(101)])),
        ):
            send(api, 'POST', CHANNEL, bad, 400, 50035)
        text = '<@1> <@&2> @everyone'
        msg = send(api, 'POST', CHANNEL, dict(content=text))
        assert msg['mention_everyone'] and msg['mention_roles'] == ['2'] and msg['mentions'][0]['id'] == '1'
        route = CHANNEL + '/' + msg['id']
        assert send(api, 'GET', route) == msg
        assert send(api, 'POST', CHANNEL, dict(content='ok', message_reference=dict(message_id=msg['id'])))['type'] == 19
        send(api, 'PATCH', route, dict(flags=32768, components=[dict(type=10, content='a')]), 400, 50035)
        new = send(api, 'PATCH', route, dict(content=None, flags=32768, components=[dict(type=10, content='<@3>')]))
        assert new['content'] == '' and new['mentions'][0]['id'] == '3' and not new['mention_everyone']
        callback = paths(api.deliver(lambda: 0))[0]
        response = send(api, 'POST', callback, dict(type=4, data=dict(content=text)), with_response=1)['resource']['message']
        assert not response['mention_everyone'] and response['mentions'] and not response['mention_roles']
        send(api, 'POST', CHANNEL, dict(flags=8192), 400, 50160)
        file = dict(id=0, filename='test.ogg')
        files = {'0': ('test.ogg', b'audio')}
        send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[file]), 400, 50161, files=files)
        audio = dict(file, duration_secs=1.0, waveform='AA==')
        send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[audio], content='x'), 400, 50159, files=files)
        voice = send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[audio]), files=files)
        send(api, 'PATCH', CHANNEL + '/' + voice['id'], dict(content='x'), 400, 50162)


def test_command_transactions():
    with Interactions() as api:
        menu = dict(name='Go Here', type=2)
        items = [COMMAND, menu, dict(menu, type=3), dict(name='Launch', type=4, description='a')]
        result = send(api, 'PUT', COMMANDS, items)
        assert [item['type'] for item in result] == [1, 2, 3, 4]
        send(api, 'PUT', GUILD, items, 400, 50035)
        guild = send(api, 'PUT', GUILD, items[:3])
        assert all(item['guild_id'] == '2' for item in guild)
        send(api, 'PUT', COMMANDS, [COMMAND, COMMAND], 400, 40041)
        assert send(api, 'GET', COMMANDS) == result
        assert send(api, 'PUT', COMMANDS, []) == []
        send(api, 'PUT', COMMANDS, [COMMAND, COMMAND], 400, 40041)
        assert send(api, 'GET', COMMANDS) == []
        assert send(api, 'GET', GUILD) == guild
        cmd = send(api, 'POST', COMMANDS, COMMAND, 201)
        renamed = send(api, 'POST', COMMANDS, dict(COMMAND, description='new'))
        assert cmd['id'] == renamed['id'] and cmd['version'] != renamed['version']
        path = COMMANDS + '/' + cmd['id']
        assert send(api, 'PATCH', path, dict(name='renamed'))['description'] == 'new'
        assert send(api, 'GET', path)['name'] == 'renamed'
        send(api, 'DELETE', path, None, 204)
        send(api, 'GET', path, None, 404, 10063)
        for kind, limit in ((1, 100), (2, 15), (3, 15), (4, 1)):
            batch = [dict(type=kind, name=str(i), description='a' if kind in (1, 4) else '') for i in range(limit + 1)]
            send(api, 'PUT', COMMANDS, batch, 400, 30032)
            assert len(send(api, 'PUT', COMMANDS, batch[:-1])) == limit


def test_command_validation():
    with Interactions(global_daily_limit=True) as api:
        option = dict(COMMAND, type=3)
        choice = dict(name='x' * 100, value='x' * 100)
        for changes in (
            dict(name=''),
            dict(name='A'),
            dict(name='a b'),
            dict(name='a' * 33),
            dict(name='!'),
            dict(description=''),
            dict(description='x' * 101),
            dict(type=2),
            dict(handler=1),
            dict(name_localizations={'fr': 'A'}),
            dict(type=2, description='', options=[]),
            dict(options=[dict(option, name=str(i)) for i in range(26)]),
            dict(options=[option, option]),
            dict(options=[option, dict(option, name='b', required=True)]),
            dict(options=[dict(option, type=1, options=[dict(option, type=1)])]),
            dict(options=[dict(option, choices=[choice], autocomplete=True)]),
            dict(options=[dict(option, choices=[choice] * 26)]),
            dict(options=[dict(option, max_length=6001)]),
            dict(options=[dict(option, choices=[dict(choice, value='x' * 101)])]),
            dict(options=[dict(option, type=11, file_types=['bad'])]),
            dict(options=[dict(option, name=str(i), choices=[choice] * 25) for i in range(2)]),
        ):
            send(api, 'PUT', COMMANDS, [{**COMMAND, **changes}], 400, 50035)
        for n in range(2):
            batch = [dict(COMMAND, name=f'名字{n}_{i}') for i in range(100)]
            send(api, 'PUT', COMMANDS, batch)
            send(api, 'PUT', COMMANDS, batch)
        send(api, 'POST', COMMANDS, dict(name='Menu', type=2), 400, 30034)
        send(api, 'POST', COMMANDS, dict(name='Menu', type=2), 201, at=86400)


def test_extended_components():
    with Interactions() as api:
        text = dict(type=10, content='body')
        action = dict(type=26, custom_id='act', label='Action')
        menu = dict(type=25, groups=[dict(components=[action])])
        section = dict(type=9, components=[text], accessory=menu)
        collapse = dict(type=24, items=[dict(label='Details', components=[section])])
        panel = send(api, 'POST', CHANNEL, dict(components=[collapse], flags=32768))
        click = api.click(lambda: 0, panel['id'], 'act')
        assert click['data']['component_type'] == 26
        for bad in (
            dict(type=14, spacing=3),
            dict(type=17, components=[], accent_color=-1),
            dict(section, accessory=dict(type=11, media={'url': 'x'}, description='x' * 1025)),
            dict(
                section,
                accessory=dict(
                    menu,
                    groups=[
                        dict(components=[dict(action, custom_id=str(i)) for i in range(5)]),
                        dict(components=[dict(action, custom_id=str(i)) for i in range(5, 9)]),
                    ],
                ),
            ),
        ):
            send(api, 'POST', CHANNEL, dict(components=[bad], flags=32768), 400, 50035)
        option = dict(label='foo', value='yes')
        items = [
            dict(type=21, custom_id='radio', options=[option, dict(option, value='no')]),
            dict(type=22, custom_id='group', options=[option]),
            dict(type=23, custom_id='check'),
            dict(type=28, custom_id='rgb'),
        ]
        cb = paths(click)[0]
        for invalid in (
            dict(items[0], options=[option]),
            dict(items[1], options=[]),
            dict(items[3], default=2**24),
            dict(type=19, custom_id='u', max_values=11),
            dict(type=19, custom_id='u', min_values=0),
            dict(type=19, custom_id='u', file_types=['.py'] * 11),
        ):
            send(api, 'POST', cb, dict(type=9, data=dict(MODAL, components=[dict(LABEL, component=invalid)])), 400, 50035)
        modal = dict(MODAL, components=[dict(LABEL, component=item) for item in items] + [text])
        send(api, 'POST', cb, dict(type=9, data=modal), 204)
        form = api.submit(lambda: 0, click['token'], dict(radio='no', group=['yes'], check=True, rgb=0x112233))
        interaction(form)
        assert form['data']['components'][2]['component']['value'] is True
        with pytest.raises(Invalid):
            api.submit(lambda: 0, click['token'], dict(radio='no', group=['yes'], check='yes', rgb=0))
        assert form['data']['components'][3]['component']['value'] == 0x112233
        answer = send(api, 'POST', paths(form)[0], dict(type=4, data=dict(content='done')), with_response='1')
        assert answer['resource']['message']['interaction_metadata']['triggering_interaction_metadata']['id'] == click['id']


def test_edits_and_policies():
    with Interactions(accept_null_content=True, count_completion=True) as api:
        event = api.deliver(lambda: 0, owners={'1': '1'})
        cb, hook, original = paths(event)
        send(api, 'POST', cb, dict(type=5), 400, 50035, with_response='yes')
        send(api, 'POST', cb, dict(type=5), 204, with_response='false')
        first = send(api, 'POST', hook, dict(content='a', embeds=[dict(title='title')]))
        assert send(api, 'PATCH', original, dict(flags=4))['embeds'] == []
        assert send(api, 'PATCH', original, dict(flags=0))['embeds'] == first['embeds']
        send(api, 'PATCH', original, dict(poll={'question': {}}), 400, 50035)
        for _ in range(4):
            send(api, 'POST', hook, dict(content=None, embeds=[dict(title='title')]))
        send(api, 'POST', hook, dict(content='no'), 400, 40094)
        private = send(api, 'POST', CHANNEL, dict(content='a', components=[ROW]))
        send(api, 'GET', '/channels/2/messages/' + private['id'], None, 404, 10008)
        send(api, 'POST', CHANNEL, dict(message_reference=dict(message_id='1'), content='a'), 404, 10008)
        send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='f')] * 11), 400, 30015)
        send(
            api,
            'POST',
            CHANNEL,
            dict(attachments=[dict(id=0, filename='f', description='x' * 1025)]),
            400,
            50035,
            files={'0': ('f', b'x')},
        )
        file = send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='f')]), files={'0': ('f', b'x')})
        attachment = file['attachments'][0]
        update = send(
            api, 'PATCH', CHANNEL + '/' + file['id'], dict(attachments=[dict(id=attachment['id'], description='y')])
        )
        assert update['attachments'] == [dict(attachment, description='y')]


def test_command_fields():
    with Interactions() as api:
        for extra in (
            dict(nsfw=1),
            dict(default_member_permissions=2),
            dict(contexts=[3]),
            dict(integration_types=[2]),
            dict(options=[dict(COMMAND, type=4, min_value=-(2**53))]),
            dict(options=[dict(COMMAND, type=10, max_value=2**53 + 1)]),
            dict(options=[dict(COMMAND, type=4, choices=[dict(name='big', value=2**53)])]),
        ):
            send(api, 'POST', COMMANDS, {**COMMAND, **extra}, 400, 50035)
        cmd = send(api, 'POST', COMMANDS, dict(COMMAND, name_localizations={'fr': 'aller'}), 201)
        assert send(api, 'GET', COMMANDS, with_localizations='1') == [cmd]
        assert 'name_localizations' not in send(api, 'GET', COMMANDS)[0]
        send(api, 'GET', '/applications/2/commands', None, 404, 10002)
        send(api, 'PUT', COMMANDS, [cmd, cmd], 400, 40041)
        assert send(api, 'PUT', COMMANDS, [dict(cmd, name='new')])[0]['id'] == cmd['id']


def test_click_context_and_followup_limit():
    with Interactions() as api:
        event = api.deliver(lambda: 0, channel_id=9, guild_id=4, user_id=7, owners={'1': '1'})
        cb, hook, _ = paths(event)
        send(api, 'POST', cb, dict(type=5), 204)
        msg = send(api, 'POST', hook, dict(components=[ROW]))
        click = api.click(lambda: 0, msg['id'], 'ok')
        for key in ('guild_id', 'channel_id', 'channel', 'member', 'context', 'authorizing_integration_owners'):
            assert click[key] == event[key]
        alternate = api.click(lambda: 0, msg['id'], 'ok', user_id=8, owners={'0': '4'})
        assert alternate['member']['user']['id'] == '8'
        assert alternate['authorizing_integration_owners'] == {'0': '4'}
        cb, hook, _ = paths(click)
        send(api, 'POST', cb, dict(type=6), 204)
        for _ in range(5):
            follow = send(api, 'POST', hook, dict(content='answer'))
            assert follow['interaction_metadata']['interacted_message_id'] == msg['id']
            send(api, 'DELETE', hook + '/messages/' + follow['id'], None, 204)
        send(api, 'POST', hook, dict(content='extra'), 400, 40094)


def test_numeric_original():
    for count in (True, False):
        for numeric in (True, False):
            with Interactions(count_completion=count, numeric_original=numeric) as api:
                cb, hook, original = paths(api.deliver(lambda: 0, owners={'1': '1'}))
                send(api, 'POST', cb, dict(type=5, data=dict(flags=64)), 204)
                message = send(api, 'POST', hook, dict(content='done'))
                path = hook + '/messages/' + message['id']
                assert send(api, 'GET', original) == message
                if numeric:
                    assert send(api, 'GET', path) == message
                    assert send(api, 'PATCH', path, dict(content='edit'))['id'] == message['id']
                    send(api, 'DELETE', path, None, 204)
                    send(api, 'GET', original, None, 404, 10008)
                else:
                    send(api, 'GET', path, None, 404, 10008)
                for _ in range(5 - int(count)):
                    send(api, 'POST', hook, dict(content='ok'))
                send(api, 'POST', hook, dict(content='no'), 400, 40094)


def test_mention_defaults_and_serialization():
    with Interactions() as api:
        text = '@everyone <@&42>'
        m = send(api, 'POST', CHANNEL, dict(content=text, components=[ROW], allowed_mentions=dict(parse=[])))
        e = api.click(lambda: 0, m['id'], 'ok')
        b = send(api, 'POST', paths(e)[0], dict(type=7, data=dict(content=text)), with_response=1)['resource']['message']
        assert b['mention_everyone'] and b['mention_roles'] == ['42']
        m = send(api, 'POST', paths(api.deliver(lambda: 0))[0], dict(type=4, data=dict(content=text)), with_response=1)[
            'resource'
        ]['message']
        b = send(api, 'PATCH', CHANNEL + '/' + m['id'], dict(content=text))
        assert not b['mention_everyone'] and not b['mention_roles']
        for mentions in (dict(users=['bad']), dict(roles=['-1']), dict(parse=['bad']), dict(replied_user=1)):
            send(api, 'POST', CHANNEL, dict(components=[ROW], allowed_mentions=mentions), 400, 50035)
            send(api, 'PATCH', CHANNEL + '/' + m['id'], dict(allowed_mentions=mentions), 400, 50035)
        image = dict(url='x', width=10, height=20, proxy_url='y', placeholder='AAAA', placeholder_version=1)
        rich = dict(title='secret', provider={}, video={}, image=image)
        msg = send(api, 'POST', CHANNEL, dict(flags=4, embeds=[rich]))
        assert msg['embeds'] == [] and api.events[-1] == ('MESSAGE_CREATE', msg) and api.messages[msg['id']] == msg
        path = CHANNEL + '/' + msg['id']
        for flag in (64, -1, 4096):
            send(api, 'PATCH', path, dict(flags=flag), 400, 50035)
        edited = send(api, 'PATCH', path, dict(flags=0))
        assert edited['embeds'] == [dict(type='rich', title='secret', image=dict(url='x'))]
        assert api.events[-1] == ('MESSAGE_UPDATE', edited)
        send(api, 'DELETE', path, None, 204)
        assert api.events[-1] == ('MESSAGE_DELETE', dict(id=msg['id'], channel_id='1'))


def test_stickers_and_uploads():
    with Interactions() as api:
        api.store.stickers['1'] = dict(id='1', name='sticker', format_type=1)
        assert send(api, 'POST', CHANNEL, dict(sticker_ids=['1']))['sticker_items'][0]['id'] == '1'
        send(api, 'POST', CHANNEL, dict(content='x', sticker_ids=['1'] * 4), 400, 50035)
        audio = dict(id=0, filename='a', duration_secs=1, waveform='YQ==')
        files = {'0': ('a', b'abc')}
        send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[audio], sticker_ids=['1']), 400, 50159, files=files)
        component = dict(type=13, file=dict(url='attachment://a'))
        body = dict(flags=32768, components=[component])
        send(api, 'POST', CHANNEL, body, 400, 50035)
        m = send(api, 'POST', CHANNEL, body, files=files)
        (stored,) = m['components']
        media = stored['file']
        assert m['attachments'] == [] and media['url'] == f'https://cdn.invalid/{media["attachment_id"]}/a'
        assert stored == dict(component, id=1, file=dict(media, proxy_url=media['url']), name='a', size=3)
        path = CHANNEL + '/' + m['id']
        for nested in ([stored], [dict(type=17, components=[stored])]):
            send(api, 'PATCH', path, dict(components=nested), 400, 50035)
        nested = [dict(type=17, components=[component]), dict(type=24, items=[dict(label='x', components=[component])])]
        box, carousel = send(api, 'PATCH', path, dict(components=nested))['components']
        for c in (box, carousel['items'][0]):
            assert c['components'][0]['file'] == media
        # An edit without components keeps them, and looks up the file by its name
        assert send(api, 'PATCH', path, dict(flags=32768))['components'] == [box, carousel]
        send(api, 'PATCH', path, dict(components=[component]))
        for change in (dict(attachments=[]), dict(flags=32768)):
            (gone,) = send(api, 'PATCH', path, change)['components']
            assert gone == dict(component, id=1, name=None, size=None)
        send(api, 'PATCH', path, dict(components=[component]), 400, 50035)
        (found,) = send(api, 'PATCH', path, {}, files={'0': ('a', b'abcd')})['components']
        assert found['size'] == 4 and found['file']['attachment_id'] != media['attachment_id']
        # The last one of a name counts
        m = send(api, 'POST', CHANNEL, body, files={'0': ('a', b'1'), '1': ('a', b'22')})
        assert m['components'][0]['size'] == 2
        bad_url = dict(component, file=dict(url='x' * len('attachment://') + 'a'))
        send(api, 'POST', CHANNEL, dict(body, components=[bad_url]), 400, 50035, files=files)
        send(api, 'POST', CHANNEL, dict(body, shared_client_theme={}), 400, 50035, files=files)
        for metadata in ([dict(id=5)], [dict(id=0)] * 2, [], [dict(id=0, is_spoiler=1)]):
            send(api, 'POST', CHANNEL, dict(attachments=metadata), 400, 50035, files=files)
        send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='a')]), 400, 50035)
        m = send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, size=99, is_spoiler=True)]), files=files)
        attachment = m['attachments'][0]
        assert (attachment['size'], attachment['flags'], attachment['filename']) == (3, 8, 'a')
        cb, hook, orig = paths(api.deliver(lambda: 0, attachment_size_limit=3))
        send(api, 'POST', cb, dict(type=4), 400, 50045, files={'0': ('a', b'abcd')})
        resp = send(api, 'POST', cb, dict(type=4), files=files, with_response=1)
        assert resp['resource']['message']['attachments'][0]['size'] == 3
        send(api, 'PATCH', orig, dict(attachments=[dict(id=1)]), 400, 50035, files=files)
        assert send(api, 'POST', hook, dict(content=None), files=files)['attachments'][0]['size'] == 3


def test_modal_field_types():
    with Interactions() as api:
        cb = paths(api.deliver(lambda: 0))[0]
        option = dict(label='yes', value='yes', default='yes')
        for bad in (
            dict(type=23, required=True),
            dict(type=23, default='yes'),
            dict(type=21, options=[option, option]),
            dict(type=22, options=[option]),
        ):
            form = dict(MODAL, components=[dict(LABEL, component=dict(bad, custom_id='a'))])
            send(api, 'POST', cb, dict(type=9, data=form), 400, 50035)
        select = dict(type=5, custom_id='u', min_values=0)
        send(api, 'POST', CHANNEL, dict(components=[dict(type=1, components=[select])]))
        bad = dict(select, default_values=[dict(type='role', id='3')])
        send(api, 'POST', CHANNEL, dict(components=[dict(type=1, components=[bad])]), 400, 50035)
        form = dict(MODAL, components=[dict(LABEL, component=dict(select, required=False))])
        send(api, 'POST', cb, dict(type=9, data=form), 204)


def test_metadata_and_request_log():
    with Interactions(activities=True) as api:
        app = send(api, 'GET', '/applications/@me')
        assert int(app['flags_new']) == app['flags'] == 1 << 17
        target = send(api, 'POST', CHANNEL, dict(content='target'))
        data = dict(id='3', name='Inspect', type=3, target_id=target['id'], resolved=dict(messages={target['id']: target}))
        event = api.deliver(lambda: 0, data=data)
        cb = paths(event)[0]
        body = dict(type=4, data=dict(content='reply'))
        msg = send(api, 'POST', cb, body, with_response='true')['resource']['message']
        assert msg['referenced_message'] == target
        assert api.requests[-1][:4] == ('POST', cb, dict(with_response='true'), body)
        api.handle('POST', cb, {}, body, lambda: 0)
        assert api.violations and api.violations[-1][:3] == (40060, 'POST', cb)
        api.assert_clean(40060)


def test_command_schemas_and_matching():
    with Interactions(locale='fr', accept_null_contexts=False, ignore_guild_contexts=False) as api:
        first = send(api, 'POST', COMMANDS, dict(COMMAND, dm_permission=None), 201)
        assert 'dm_permission' not in first
        second = send(api, 'POST', COMMANDS, dict(COMMAND, name='second'), 201)
        path = COMMANDS + '/' + second['id']
        assert send(api, 'GET', path) == second
        assert 'dm_permission' not in send(api, 'PATCH', path, dict(dm_permission=None))
        for bad in (
            dict(default_permission=None),
            dict(integration_types=None),
            dict(contexts=None),
            dict(name_localizations=[]),
            dict(name_localizations={'zz': 'a'}),
            dict(default_member_permissions='²'),
            dict(options=[dict(COMMAND, type=3, channel_types=[0])]),
        ):
            send(api, 'POST', COMMANDS, dict(COMMAND, **bad), 400, 50035)
            send(api, 'PATCH', path, bad, 400, 50035)
        for bad in (dict(contexts=[1]), dict(integration_types=[1]), dict(dm_permission=True)):
            send(api, 'POST', GUILD, dict(COMMAND, **bad), 400, 50035)
        send(api, 'PUT', COMMANDS, [dict(COMMAND, id='77')], 404, 10063)
        changed = dict(id=first['id'], name='menu', type=2)
        send(api, 'PUT', COMMANDS, [changed], 400, 50035)
        choice = dict(name='n', value='v', name_localizations={'fr': 'nom'})
        option = dict(COMMAND, type=3, choices=[choice], description_localizations={'fr': 'oui'})
        upload = dict(COMMAND, type=11, name='file', file_types=['.PDF'])
        sub = dict(COMMAND, type=1, options=[option, upload])
        result = send(api, 'PUT', COMMANDS, [dict(COMMAND, options=[sub])])
        assert result[0]['id'] == first['id']
        assert result[0]['options'][0]['options'][1]['file_types'] == ['.pdf']
        listed = send(api, 'GET', COMMANDS)[0]['options'][0]['options'][0]
        assert listed['description_localized'] == 'oui' and 'description_localizations' not in listed
        assert listed['choices'] == [dict(name='n', value='v', name_localized='nom')]
        assert send(api, 'GET', COMMANDS, with_localizations=True) == result
    with Interactions(bulk_match_name=False, bulk_change_type=True, ignore_guild_contexts=True) as api:
        item = send(api, 'POST', GUILD, dict(COMMAND, contexts=[1], integration_types=[1], dm_permission=False), 201)
        assert not set(item).intersection(('contexts', 'integration_types', 'dm_permission'))
        replacement = send(api, 'PUT', GUILD, [COMMAND])[0]
        assert replacement['id'] != item['id']
        menu = dict(type=2, name='menu', id=replacement['id'])
        assert send(api, 'PUT', GUILD, [menu])[0]['id'] == menu['id']


def test_source_overrides_and_private_user():
    with Interactions(callback_details=False) as api:
        e = api.deliver(lambda: 0, user_id=7, guild_id=4)
        cb = paths(e)[0]
        result = send(api, 'POST', cb, dict(type=4, data=dict(components=[ROW], flags=64)), with_response=True)
        assert result['interaction'] == dict(id=e['id'], type=2)
        m = result['resource']['message']
        assert api.click(lambda: 0, m['id'], 'ok')['member'] == e['member']
        with pytest.raises(Invalid):
            api.click(lambda: 0, m['id'], 'ok', user_id=8)
        dm = api.click(lambda: 0, m['id'], 'ok', guild_id=None, channel_id=10)
        assert 'member' not in dm and dm['channel']['id'] == '10' and dm['user']['id'] == '7'


def test_daily_scope_and_optional_policies():
    with Interactions(pre_ack_code=10062, post_after_delete=False) as api:
        cb, hook, orig = paths(api.deliver(lambda: 0))
        send(api, 'GET', orig, None, 404, 10062)
        send(api, 'POST', cb, dict(type=5), 204)
        send(api, 'DELETE', orig, None, 204)
        send(api, 'POST', hook, dict(content='late'), 404, 10008)
        for scope in (GUILD, COMMANDS):
            for prefix in ('a', 'b'):
                send(api, 'PUT', scope, [dict(COMMAND, name=prefix + str(i)) for i in range(100)])
        send(api, 'PUT', GUILD, [COMMAND], 400, 30034)
        send(api, 'PUT', COMMANDS, [COMMAND])


def test_store_author_thread_and_source():
    with Interactions() as api:
        # A transport selects the effective author and thread before storage.
        author = payloads.user(2, username='override', avatar='avatar', bot=True)
        context = {'guild_id': '4', 'owners': {'0': '4'}}
        msg = api.store.write(
            dict(content='@everyone', components=[ROW]),
            0,
            '9',
            api._id,
            author=author,
            fields={'webhook_id': '2'},
            defaults=('users',),
            context=context,
        )
        assert msg['author'] == payloads.rest_user(author) and msg['channel_id'] == '9' and msg['webhook_id'] == '2'
        context.clear()
        assert api.click(lambda: 0, msg['id'], 'ok')['guild_id'] == '4'
        edited = api.store.write(dict(content='@everyone'), 1, '9', api._id, previous=msg)
        assert edited['author'] == payloads.rest_user(author) and not edited['mention_everyone']
        assert api.events[-1] == ('MESSAGE_UPDATE', edited)
        api.store.delete(edited)
        assert msg['id'] not in api.store.sources


def test_command_nulls_and_localizations():
    for path in (COMMANDS, GUILD):
        for method in ('POST', 'PUT'):
            with Interactions(locale='en-US') as api:
                command: dict = dict(COMMAND, contexts=None, integration_types=None, default_member_permissions=None)
                for key in ('contexts', 'integration_types', 'default_member_permissions'):
                    bad = {**command, key: 'text'}
                    send(api, method, path, [bad] if method == 'PUT' else bad, 400, 50035)
                command['name_localizations'] = {'en-US': 'go', 'fr': 'aller'}
                command['options'] = [dict(COMMAND, type=3, description_localizations={'en-US': 'go'})]
                if method == 'PUT':
                    result = send(api, method, path, [command])[0]
                else:
                    result = send(api, method, path, command, 201)
                assert result['default_member_permissions'] is None
                assert result['name_localizations'] == {'fr': 'aller'}
                assert not result['options'][0].get('description_localizations')
                projected = send(api, 'GET', path)[0]
                assert 'name_localized' not in projected and 'description_localized' not in projected['options'][0]
    with Interactions() as api:
        send(api, 'PUT', GUILD, [dict(COMMAND, contexts=[0], integration_types=[1])])
        send(api, 'POST', GUILD, dict(COMMAND, integration_types=[-1]), 400, 50035)
        send(api, 'POST', GUILD, dict(COMMAND, dm_permission='text'), 400, 50035)
        send(api, 'POST', COMMANDS, dict(COMMAND, options=[dict(COMMAND, type=4, min_value=0.5)]), 400, 50035)


def test_message_store_boundary():
    with Interactions() as api:
        store = api.store
        for bad in (
            dict(components=[{}]),
            dict(embeds=[dict(title=7)]),
            dict(content='x', allowed_mentions=[]),
            dict(attachments=[{}]),
            dict(poll={'question': None}),
            dict(embeds=[{'fields': [None]}]),
        ):
            with pytest.raises(Invalid):
                store.write(bad, 0, '1', api._id, author=api.user)
        with pytest.raises(Invalid):
            store.delete({})
        assert not api.events and not api.messages
        file = {'0': ('name', b'abc')}
        result = store.write(dict(content=None), 0, '1', api._id, author=api.user, files=file)
        assert result['content'] == '' and result['attachments'][0]['size'] == 3
        with pytest.raises(Invalid):
            store.write(dict(content=None), 0, '1', api._id, author=api.user, files=file, allow_null=False)
        data = dict(content='reply', nonce='once', enforce_nonce=True, tts=True)
        sent = [send(api, 'POST', CHANNEL, data) for _ in range(2)]
        assert sent[0] == sent[1]
        assert api.events[-1] == ('MESSAGE_CREATE', sent[0])
        assert sum(event == ('MESSAGE_CREATE', sent[0]) for event in api.events) == 1
        assert all(m['nonce'] == 'once' and m['tts'] is True for m in sent)


def test_edit_fields_and_uploads():
    for channel in (True, False):
        with Interactions() as api:
            files = {'0': ('a', b'abc')}
            data = dict(content='old', embeds=[dict(title='x')], components=[ROW], flags=4)
            if channel:
                msg = send(api, 'POST', CHANNEL, data, files=files)
                path = CHANNEL + '/' + msg['id']
            else:
                cb, _, path = paths(api.deliver(lambda: 0))
                send(api, 'POST', cb, dict(type=4, data=data), 204, files=files)
                msg = send(api, 'GET', path)
            newer = send(api, 'PATCH', path, {}, files={'0': ('b', b'1234')})
            assert [a['filename'] for a in newer['attachments']] == ['b']
            retained = newer['attachments'][-1]
            send(api, 'PATCH', path, dict(attachments=[retained, retained]), 400, 50035)
            assert send(api, 'GET', path) == newer
            cleared = send(
                api,
                'PATCH',
                path,
                dict(content=None, flags=None, allowed_mentions=None, embeds=None, components=None, poll=None),
            )
            assert cleared['flags'] == 0 and cleared['content'] == '' and cleared['embeds'] == cleared['components'] == []
            assert cleared['attachments'] == newer['attachments']
            assert send(api, 'PATCH', path, dict(content='new', attachments=None))['attachments'] == []
            send(api, 'PATCH', path, dict(sticker_ids=['1']), 400, 50035)
            # A message with a file can become a V2 message
            body = dict(content=None, flags=32768, components=[dict(type=13, file=dict(url='attachment://a'))])
            assert send(api, 'PATCH', path, body, files=files)['components'][0]['size'] == len(files['0'][1])


def test_mention_sources():
    with Interactions() as api:
        for pieces in (('<@', '42>'), ('<@&', '88>'), ('@every', 'one')):
            parts = [dict(type=10, content=part) for part in pieces]
            msg = send(api, 'POST', CHANNEL, dict(flags=32768, components=[dict(type=17, components=parts)]))
            assert not (msg['mentions'] or msg['mention_roles'] or msg['mention_everyone'])
        author = payloads.user('7', username='Original')
        target = api.store.write(dict(content='hello'), 0, '1', api._id, author=author)
        reply = dict(content='reply', message_reference=dict(message_id=target['id']))
        for enabled in (True, False):
            sent = send(api, 'POST', CHANNEL, dict(reply, allowed_mentions=dict(replied_user=enabled)))
            assert sent['type'] == 19 and sent['mentions'] == ([payloads.rest_user(author)] if enabled else [])
        system = api.store.write(dict(content='system'), 0, '1', api._id, author=author, fields=dict(type=7))
        send(api, 'POST', CHANNEL, dict(reply, message_reference=dict(message_id=system['id'])), 400, 50035)


def test_modal_source_and_optional_fields():
    for permissive in (True, False):
        with Interactions(allow_blank_optional=permissive, use_deleted_snapshot=permissive) as api:
            msg = send(api, 'POST', CHANNEL, dict(components=[ROW]))
            click = api.click(lambda: 0, msg['id'], 'ok')
            text = dict(LABEL['component'], required=False, min_length=2)
            form = dict(MODAL, components=[dict(LABEL, component=text)])
            send(api, 'POST', paths(click)[0], dict(type=9, data=form), 204)

            def submit(name):
                return api.submit(lambda: 0, click['token'], dict(name=name))

            with pytest.raises(Invalid):
                submit('a')
            if permissive:
                assert submit('')['data']['components'][0]['component']['value'] == ''
            else:
                with pytest.raises(Invalid):
                    submit('')
            send(api, 'DELETE', CHANNEL + '/' + msg['id'], None, 204)
            if permissive:
                submitted = submit('ok')
                assert submitted['message'] == msg
                send(api, 'POST', paths(submitted)[0], dict(type=7, data=dict(content='new')), 404, 10008)
            else:
                with pytest.raises(Invalid, match='Unknown source message'):
                    submit('ok')
            assert not api.messages


def test_an_answer_closes_the_modal():
    with Interactions() as api:
        opening = api.deliver(lambda: 0)
        send(api, 'POST', paths(opening)[0], dict(type=9, data=MODAL), 204)
        first, second = [api.submit(lambda: 0, opening['token'], {'name': 'A'}) for _ in range(2)]
        send(api, 'POST', paths(first)[0], dict(type=6), 400, 50035)
        api.submit(lambda: 0, opening['token'], {'name': 'A'})
        send(api, 'POST', paths(second)[0], dict(type=5), 204)
        with pytest.raises(Invalid, match='The modal is closed'):
            api.submit(lambda: 0, opening['token'], {'name': 'A'})


def test_deprecated_interaction():
    command = dict(
        id='2', name='tag', type=1, options=[dict(name='edit', type=2, options=[dict(name='title', type=1, options=[])])]
    )
    for guild in (True, False):
        options = dict(guild_id=5, channel_id=1) if guild else dict(context=1, channel_id=1)
        with Interactions() as api:
            event = api.deliver(lambda: 0, data=command, user_id=7, **options)
            callback, hook = paths(event)[:2]
            components = [dict(type=1, components=[dict(type=2, style=1, label='x', custom_id='x')])]
            send(api, 'POST', callback, dict(type=5), with_response='1')
            reply = send(api, 'PATCH', hook + '/messages/@original', dict(content='hi', components=components))
            info = reply['interaction']
            assert (info['id'], info['type'], info['name'], info['user']['id']) == (event['id'], 2, 'tag edit title', '7')
            assert ('member' in info) == guild and not {'user', 'permissions'} & set(info.get('member', ()))
            payloads.validate('message', reply)
            assert 'interaction' not in send(api, 'POST', hook, dict(content='follow-up'))
            click = api.click(lambda: 0, reply['id'], 'x', user_id=7)
            answer = send(api, 'POST', paths(click)[0], dict(type=4, data=dict(content='clicked')), with_response='1')
            assert 'interaction' not in answer['resource']['message']


def test_interaction_fields():
    with Interactions(channel_contexts={'1': dict(locale='fr')}) as api:
        choices = [dict(label=x, value=x) for x in 'ab']
        selects = [dict(type=3, custom_id='letters', options=choices, max_values=2), dict(type=5, custom_id='user')]
        msg = send(api, 'POST', CHANNEL, dict(components=[dict(type=1, components=[s]) for s in selects]))
        with pytest.raises(Invalid):
            api.click(lambda: 0, msg['id'], 'letters', values=['bad'])
        click = api.click(lambda: 0, msg['id'], 'letters', values=['b', 'a'])
        assert click['locale'] == 'fr' and click['data']['values'] == ['b', 'a']
        resolved = dict(users={'7': payloads.user(7)})
        user_click = api.click(lambda: 0, msg['id'], 'user', values=['7'], resolved=resolved)
        assert user_click['data']['resolved'] == resolved
        command = dict(id='2', name='Inspect', type=2, target_id='7', resolved=resolved)
        event = api.deliver(lambda: 0, data=command)
        reply = send(api, 'POST', paths(event)[0], dict(type=4, data=dict(content='hi')), with_response='1')
        assert reply['resource']['message']['interaction_metadata']['target_user'] == resolved['users']['7']
        radio = dict(type=21, custom_id='pick', options=choices)
        color = dict(type=28, custom_id='color')
        form = dict(
            MODAL,
            components=[
                dict(LABEL, id=i, component=dict(node, id=i + 1))
                for i, node in ((3, LABEL['component']), (5, radio), (7, color))
            ],
        )
        send(api, 'POST', paths(click)[0], dict(type=9, data=form), 204)
        values = dict(name='abc', pick='b', color=0xFFFFFF)
        for bad in (dict(values, pick='other'), dict(values, color=0x1000000)):
            with pytest.raises(Invalid):
                api.submit(lambda: 0, click['token'], bad)
        submitted = api.submit(lambda: 0, click['token'], values)
        assert submitted['data']['components'] == [
            dict(type=18, id=i, component=dict(type=kind, id=i + 1, custom_id=name, value=values[name]))
            for i, kind, name in ((3, 4, 'name'), (5, 21, 'pick'), (7, 28, 'color'))
        ]


def poll_data() -> dict:
    return dict(question=dict(text='Pick'), answers=[dict(poll_media=dict(text=c)) for c in 'ab'])


def test_poll_projection():
    with Interactions() as api:
        data = poll_data()
        msg = send(api, 'POST', CHANNEL, dict(poll=data))
        assert msg['poll'] == dict(
            question=data['question'],
            answers=[dict(answer_id=i, **a) for i, a in enumerate(data['answers'], 1)],
            layout_type=1,
            allow_multiselect=False,
            expiry='2023-11-15T22:13:20+00:00',
            results=dict(is_finalized=False, answer_counts=[]),
        )
        assert api.events == [('MESSAGE_CREATE', msg)]
        path = CHANNEL + '/' + msg['id']
        for change in (dict(content='new'), dict(poll=None), dict(flags=4)):
            send(api, 'PATCH', path, change, 400, 520003)
        assert send(api, 'GET', path) == msg and len(api.events) == 1
        cb, hook, orig = paths(api.deliver(lambda: 0))
        send(api, 'POST', cb, dict(type=5), 204)
        completed = send(api, 'POST', hook, dict(poll=dict(data, duration=1, allow_multiselect=True)), at=5)
        assert completed['poll']['expiry'] == '2023-11-14T23:13:25+00:00' and completed['poll']['allow_multiselect']
        send(api, 'PATCH', orig, dict(content='new'), 400, 520003)
        normal = send(api, 'POST', CHANNEL, dict(content='normal'))
        send(api, 'PATCH', CHANNEL + '/' + normal['id'], dict(poll=data), 400, 50035)


def test_limits_and_copied_fields():
    # Each factory changes one dimension. Compare all supplied fields recursively
    # except those with a separate documented response representation.
    def contains(actual, expected):
        if isinstance(expected, dict):
            for key, value in expected.items():
                contains(actual[key], value)
        elif isinstance(expected, list):
            assert len(actual) == len(expected)
            for a, b in zip(actual, expected):
                contains(a, b)
        else:
            assert actual == expected

    def row(node):
        return dict(components=[dict(type=1, components=[node])])

    def v2(node):
        return dict(flags=32768, components=[node])

    def label(node):
        return dict(MODAL, components=[dict(LABEL, component=node)])

    def option(**fields):
        return dict(COMMAND, options=[{**COMMAND, 'type': 3, **fields}])

    def budget(n):
        # Two options and 40 choices. Four 2-character names/descriptions
        # plus the command's own two fields contribute 12 characters.
        choice = dict(name='a' * 100, value='x' * 100)
        last = dict(choice, value='x' * (n - 7912))
        return dict(
            COMMAND,
            options=[
                dict(COMMAND, type=3, name='aa', choices=[choice] * 20),
                dict(COMMAND, type=3, name='bb', choices=[choice] * 19 + [last]),
            ],
        )

    pick = dict(type=3, custom_id='s', options=[dict(label='a', value='a')])
    text = dict(type=10, content='a')
    media = dict(media=dict(url='https://example.org/a'))
    choices = [dict(label=str(i), value=str(i)) for i in range(26)]
    cases = [
        ('message', 2000, lambda n: dict(content='x' * n, tts=True)),
        ('message', 25, lambda n: dict(content='x', nonce='x' * n)),
        ('message', 10, lambda n: dict(embeds=[dict(title='a')] * n)),
        ('message', 256, lambda n: dict(embeds=[dict(title='x' * n)])),
        ('message', 4096, lambda n: dict(embeds=[dict(description='x' * n)])),
        ('message', 2048, lambda n: dict(embeds=[dict(footer=dict(text='x' * n))])),
        ('message', 256, lambda n: dict(embeds=[dict(author=dict(name='x' * n))])),
        ('message', 25, lambda n: dict(embeds=[dict(fields=[dict(name='x', value='y')] * n)])),
        ('message', 256, lambda n: dict(embeds=[dict(fields=[dict(name='x' * n, value='y')])])),
        ('message', 1024, lambda n: dict(embeds=[dict(fields=[dict(name='x', value='y' * n)])])),
        ('message', 6000, lambda n: dict(embeds=[dict(description='x' * 3000), dict(description='y' * (n - 3000))])),
        ('message', 100, lambda n: dict(content='x', allowed_mentions=dict(users=[str(i + 1) for i in range(n)]))),
        ('message', 100, lambda n: dict(content='x', allowed_mentions=dict(roles=[str(i + 1) for i in range(n)]))),
        ('message', 3, lambda n: dict(sticker_ids=[str(i + 1) for i in range(n)])),
        (
            'message',
            5,
            lambda n: dict(components=[dict(type=1, components=[dict(BUTTON, custom_id=str(i))]) for i in range(n)]),
        ),
        (
            'message',
            5,
            lambda n: dict(components=[dict(type=1, components=[dict(BUTTON, custom_id=str(i)) for i in range(n)])]),
        ),
        ('message', 100, lambda n: row(dict(BUTTON, custom_id='x' * n))),
        ('message', 80, lambda n: row(dict(BUTTON, label='x' * n))),
        ('message', 512, lambda n: row(dict(type=2, style=5, url='https://example.org/'.ljust(n, 'a')))),
        ('message', 25, lambda n: row(dict(pick, options=choices[:n]))),
        ('message', 25, lambda n: row(dict(pick, options=choices[:25], max_values=n))),
        ('message', 150, lambda n: row(dict(pick, placeholder='x' * n))),
        ('message', 40, lambda n: dict(flags=32768, components=[text] * n)),
        ('message', 4000, lambda n: v2(dict(text, content='x' * n))),
        ('message', 3, lambda n: v2(dict(type=9, components=[text] * n, accessory=BUTTON))),
        ('message', 10, lambda n: v2(dict(type=12, items=[media] * n))),
        ('message', 1024, lambda n: v2(dict(type=12, items=[dict(media, description='x' * n)]))),
        ('message', 10, lambda n: v2(dict(type=24, items=[dict(label='a', components=[text])] * n))),
        (
            'message',
            8,
            lambda n: dict(
                flags=32768,
                **row(
                    dict(type=25, groups=[dict(components=[dict(type=26, label='a', custom_id=str(i)) for i in range(n)])])
                ),
            ),
        ),
        ('message', 0xFFFFFF, lambda n: v2(dict(type=17, accent_color=n, components=[text]))),
        ('message', 2**32 - 1, lambda n: v2(dict(text, id=n))),
        ('modal', 45, lambda n: dict(MODAL, title='t' * n)),
        ('modal', 100, lambda n: dict(MODAL, custom_id='t' * n)),
        ('modal', 5, lambda n: dict(MODAL, components=[text] * (n - 1) + [LABEL])),
        ('modal', 45, lambda n: dict(MODAL, components=[dict(LABEL, label='x' * n)])),
        ('modal', 100, lambda n: dict(MODAL, components=[dict(LABEL, description='x' * n)])),
        ('modal', 4000, lambda n: label(dict(LABEL['component'], value='x' * n))),
        ('modal', 4000, lambda n: label(dict(LABEL['component'], max_length=n))),
        ('modal', 100, lambda n: label(dict(LABEL['component'], placeholder='x' * n))),
        ('modal', 10, lambda n: label(dict(type=19, custom_id='f', max_values=n))),
        ('modal', 10, lambda n: label(dict(type=19, custom_id='f', file_types=['.txt'] * n))),
        ('modal', 10, lambda n: label(dict(type=21, custom_id='r', options=choices[:n]))),
        ('modal', 10, lambda n: label(dict(type=22, custom_id='r', options=choices[:n]))),
        ('modal', 0xFFFFFF, lambda n: label(dict(type=28, custom_id='color', default=n))),
        ('command', 32, lambda n: dict(COMMAND, name='a' * n)),
        ('command', 100, lambda n: dict(COMMAND, description='x' * n)),
        ('command', 25, lambda n: dict(COMMAND, options=[dict(COMMAND, name=str(i), type=3) for i in range(n)])),
        ('command', 25, lambda n: option(choices=[dict(name=str(i), value=str(i)) for i in range(n)])),
        ('command', 100, lambda n: option(choices=[dict(name='x' * n, value='x')])),
        ('command', 100, lambda n: option(choices=[dict(name='x', value='x' * n)])),
        ('command', 6000, lambda n: option(max_length=n)),
        ('command', 2**53 - 1, lambda n: option(type=4, max_value=n)),
        ('command', 2**53, lambda n: option(type=10, max_value=n)),
        ('command', 2, lambda n: dict(COMMAND, type=4, handler=n)),
        ('command', 1, lambda n: dict(COMMAND, integration_types=[n])),
        ('command', 2, lambda n: dict(COMMAND, contexts=[n])),
        ('command', 8000, budget),
        ('message', 300, lambda n: dict(poll=dict(poll_data(), question=dict(text='x' * n)))),
        ('message', 55, lambda n: dict(poll=dict(poll_data(), answers=[dict(poll_media=dict(text='x' * n))] * 2))),
        (
            'message',
            10,
            lambda n: dict(poll=dict(poll_data(), answers=[dict(poll_media=dict(text=str(i))) for i in range(n)])),
        ),
        ('message', 768, lambda n: dict(poll=dict(poll_data(), duration=n))),
    ]
    for key in ('label', 'value', 'description'):
        cases.append(('message', 100, lambda n, key=key: row(dict(pick, options=[{**choices[0], key: 'x' * n}]))))
    for kind, limit, build in cases:
        with Interactions(activities=True) as api:
            api.store.stickers.update({str(i): dict(id=str(i), name='sticker', format_type=1) for i in range(1, 5)})
            for n in (limit, limit + 1):
                data = build(n)
                bad = n > limit
                if kind == 'modal':
                    event = api.deliver(lambda: 0)
                    send(api, 'POST', paths(event)[0], dict(type=9, data=data), 400 if bad else 204, 50035 if bad else None)
                    result = api.responses[event['token']].modal
                elif kind == 'command':
                    result = send(api, 'POST', COMMANDS, data, 400 if bad else 201, 50035 if bad else None)
                else:
                    result = send(api, 'POST', CHANNEL, data, 400 if bad else 200, 50035 if bad else None)
                if not bad:
                    if 'sticker_ids' in data:
                        assert [item['id'] for item in result['sticker_items']] == data.pop('sticker_ids')
                    data.pop('allowed_mentions', None)
                    if 'poll' in data:
                        data['poll'].pop('duration', None)
                    contains(result, data)
                    if kind == 'message':
                        assert api.events[-1] == ('MESSAGE_CREATE', result)

    with Interactions() as api:
        for n in (10, 11):
            files = {str(i): (str(i), b'x') for i in range(n)}
            result = send(api, 'POST', CHANNEL, {}, 400 if n == 11 else 200, 30015 if n == 11 else None, files=files)
            if n == 10:
                assert len(result['attachments']) == 10
        for n in (1024, 1025):
            audio = dict(id=0, description='x' * n, duration_secs=1.25, waveform='YQ==')
            result = send(
                api,
                'POST',
                CHANNEL,
                dict(flags=8192, attachments=[audio]),
                400 if n == 1025 else 200,
                50035 if n == 1025 else None,
                files={'0': ('test.ogg', b'abc')},
            )
            if n == 1024:
                audio.pop('id')
                contains(result['attachments'][0], dict(audio, filename='test.ogg', size=3))


def test_slash_name_characters():
    # The accepted ones include U+02BC and each edge of the Devanagari and Thai scripts.
    good = '-_\u02bc\u00e9\u4e00\u0661\u0900\u0950\u0955\u0963\u0966\u097f\ua8e0\ua8ff\U00011b0a\u0e01\u0e3a\u0e40\u0e5b'
    # Two punctuation marks, an accent and the currency symbol have the scripts' names, but belong to all scripts.
    # The last two are unassigned neighbours of the Thai letters.
    bad = ' .!\u00c9\u0964\u0965\u0951\u0e3f\u0301\u0e00\u0e5c'
    with Interactions() as api:
        for char in good:
            assert send(api, 'POST', COMMANDS, dict(COMMAND, name='a' + char), 201)['name'] == 'a' + char
        for char in bad:
            send(api, 'POST', COMMANDS, dict(COMMAND, name='a' + char), 400, 50035)


def test_shared_ids():
    # The two applications of one test. Discord never gives out an ID twice.
    ids = Ids()
    apps = [Interactions(app, ids=ids) for app in (1, 2)]
    events = [api.deliver(lambda: 0) for api in apps for _ in range(2)]
    assert len({event['id'] for event in events}) == len({event['token'] for event in events}) == 4
    sent = apps[0].store.write({'content': 'hi'}, 0, '1', author=payloads.user(7))
    assert sent['author']['id'] == '7' and int(sent['id']) == int(events[-1]['id']) + 1
    # Without shared IDs the tokens still tell the applications apart.
    one, two = (Interactions(app).deliver(lambda: 0) for app in (1, 2))
    assert one['id'] == two['id'] and one['token'] != two['token']


def test_ids_keep_their_time():
    ids = Ids()
    assert [int(ids(at)) >> 22 for at in (5, 5, 6, 5)] == [
        int(payloads.snowflake(1700000000 + at)) >> 22 for at in (5, 5, 6, 5)
    ]
    assert len({ids(at) for at in (5, 6, 5, 6)}) == 4
    # A millisecond has 2**22 IDs. The next one would have the timestamp of the following millisecond.
    api = Interactions()
    first = int(payloads.snowflake(1700000000))
    api.ids.used[first] = 2**22 - 1
    assert int(api.deliver(lambda: 0)['id']) >> 22 == first >> 22
    with pytest.raises(RuntimeError, match='No free ID'):
        api.deliver(lambda: 0)
    api.deliver(lambda: 0.001)


def test_listeners():
    seen = []
    with Interactions() as api:
        api.store.listeners.append(lambda *event: seen.append(event))
        sent = send(api, 'POST', CHANNEL, {'content': 'a'})
        path = f'{CHANNEL}/{sent["id"]}'
        send(api, 'PATCH', path, {'content': 'b'})
        seen[-1][1]['content'] = 'changed by a listener'
        assert send(api, 'GET', path)['content'] == api.events[-1][1]['content'] == 'b'
        send(api, 'DELETE', path, None, 204)
        assert [name for name, _ in seen] == [name for name, _ in api.events]
        assert [name for name, _ in seen] == ['MESSAGE_CREATE', 'MESSAGE_UPDATE', 'MESSAGE_DELETE']
        event = api.deliver(lambda: 0)
        send(api, 'POST', paths(event)[0], {'type': 4, 'data': {'content': 'private', 'flags': 64}}, 204)
        assert len(seen) == 3

        def broken(name, data):
            raise ValueError('bug in the test')

        # The bot must not see this as a rejected request.
        api.store.listeners.append(broken)
        with pytest.raises(RuntimeError, match='MESSAGE_CREATE'):
            api.handle('POST', CHANNEL, {}, {'content': 'c'}, lambda: 0)
