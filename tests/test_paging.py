"""Every async iterator that gets its items in pages, against a server that lists them as Discord documents it.

Expected is what the iterator's documentation says about `limit`, `before`, `after` and the order, for lists of any length.
An iterator whose order isn't documented only has to give the right items, each once. Set PAGING_LONG=1 for more examples.
"""

from __future__ import annotations

import asyncio
import datetime
import functools
import importlib
import inspect
import os
import pkgutil
import re
import time
from typing import Any, Callable, NamedTuple, Optional

import discord
import pytest
from discord.http import HTTPClient
from hypothesis import HealthCheck, given, settings, strategies as st

from fakes import payloads
from fakes.clock import fake_clock, run
from fakes.http import Limits, Rest, memory

LONG = os.getenv('PAGING_LONG') == '1'
GUILD, TEXT, FORUM, MESSAGE, EVENT, SKU = 10, 20, 21, 30, 40, 50
USER, OTHER = 70, 71
EPOCH = payloads.EPOCH
START = 1000  # Milliseconds after EPOCH of the first item
UTC = datetime.timezone.utc


def id_of(index):
    """Two items share each millisecond, so a date isn't the same as an ID."""
    return (START + index // 2 << 22) + index % 2


def date_of(id):
    return EPOCH + datetime.timedelta(milliseconds=id >> 22)


def stamp_of(index):
    """When item `index` was pinned or archived. That is another order than the one of the IDs."""
    return date_of(id_of(index)) + datetime.timedelta(microseconds=index % 2)


def thread_id(index, n):
    """The thread that was archived as number `index` of `n`. The last one created was the first one archived."""
    return id_of(n - 1 - index)


user = functools.lru_cache(None)(payloads.user)


@functools.lru_cache(None)
def member(id):
    return payloads.member(id, user=user(id))


@functools.lru_cache(None)
def message(id):
    return payloads.message(id, channel_id=str(TEXT), guild_id=str(GUILD), author=user(USER))


def thread(id, index):
    times = dict(archived=True, auto_archive_duration=60, archive_timestamp=stamp_of(index).isoformat(), locked=False)
    return payloads.thread(id, parent_id=str(TEXT), guild_id=str(GUILD), thread_metadata=times)


class Lists:
    """Discord with one list of `n` items. It refuses a request that Discord's docs don't allow."""

    def __init__(self, n):
        self.n = n
        self.ids = [id_of(i) for i in range(n)]
        self.requests = 0
        self.queries = []

    def handle(self, method, path, query, body, now, *, files):
        self.requests += 1
        self.queries.append(dict(query))
        for pattern, answer in self.routes:
            if re.fullmatch(pattern, path):
                data = answer(self, dict(query))
                return (400, {}, dict(message=data, code=0)) if isinstance(data, str) else (200, {}, data)
        raise AssertionError(path)

    def page(self, query, most, *, least=1, newest_first=False, keys=None, read=int):
        """Items next to `before` or `after`, as indexes. Without both, the page starts at the first item of the order."""
        limit = int(query.pop('limit'))
        before, after = query.pop('before', None), query.pop('after', None)
        assert not query, f'Unknown parameters {query}'
        if not least <= limit <= most:
            return f'limit {limit}'
        keys = self.ids if keys is None else keys
        if before is not None:  # If there are both, Discord ignores `after`
            found = [i for i, key in enumerate(keys) if key < read(before)][-limit:]
        elif after is not None:
            found = [i for i, key in enumerate(keys) if key > read(after)][:limit]
        else:
            found = list(range(self.n))[-limit:] if newest_first else list(range(self.n))[:limit]
        return found[::-1] if newest_first else found

    def objects(self, query, make, most, **options):
        found = self.page(query, most, **options)
        return found if isinstance(found, str) else [make(self.ids[i]) for i in found]

    def messages(self, query):
        if len({'before', 'after', 'around'} & set(query)) > 1:
            return 'before, after and around are mutually exclusive'
        if 'around' not in query:
            return self.objects(query, message, 100, newest_first=True)
        limit, around = int(query['limit']), int(query['around'])
        if not 1 <= limit <= 100:
            return f'limit {limit}'
        older, newer = [i for i in self.ids if i < around], [i for i in self.ids if i > around]
        half = limit // 2
        found = [*older[len(older) - min(half, len(older)) :], *(i for i in self.ids if i == around), *newer[:half]]
        return [message(i) for i in reversed(found)]

    def pins(self, query):
        found = self.page(query, 50, newest_first=True, keys=[stamp_of(i) for i in range(self.n)], read=read_time)
        if isinstance(found, str):
            return found
        items = [dict(pinned_at=stamp_of(i).isoformat(), message=message(thread_id(i, self.n))) for i in found]
        return dict(items=items, has_more=bool(found) and found[-1] > 0)

    def archive(self, query):
        found = self.page(
            query, 100, least=2, newest_first=True, keys=[stamp_of(i) for i in range(self.n)], read=read_time
        )
        if isinstance(found, str):
            return found
        threads = [thread(thread_id(i, self.n), i) for i in found]
        return dict(threads=threads, members=[], has_more=bool(found) and found[-1] > 0)

    def joined(self, query):
        found = self.page(query, 100, least=2, newest_first=True)
        if isinstance(found, str):
            return found
        return dict(threads=[thread(self.ids[i], i) for i in found], members=[], has_more=bool(found) and found[-1] > 0)

    def guilds(self, query):
        assert query.pop('with_counts') == '1'
        make = lambda id: dict(id=str(id), name='guild', icon=None, banner=None, owner=False, permissions='0', features=[])
        return self.objects(query, make, 200)

    def entitlements(self, query):
        """Number 0, 2, 4 and so on are of USER, the others of OTHER. Each third one is deleted."""
        ids, filters = self.ids, {name: query.pop(name) for name in ('user_id', 'exclude_deleted') if name in query}
        assert query.pop('exclude_ended') == '0'
        if 'user_id' in filters:
            ids = [id for i, id in enumerate(ids) if (USER, OTHER)[i % 2] == int(filters['user_id'])]
        if filters.get('exclude_deleted', '1') == '1':
            ids = [id for id in ids if self.ids.index(id) % 3]
        world = Lists(len(ids))
        world.ids = ids
        make = lambda id: dict(id=str(id), sku_id='1', application_id='1', user_id='2', type=8, deleted=False)
        return world.objects(query, make, 100)

    def log(self, query):
        """Number 0, 2, 4 and so on are of USER, the others of OTHER."""
        ids = self.ids
        if 'user_id' in query:
            user_id = int(query.pop('user_id'))
            ids = [id for i, id in enumerate(ids) if (USER, OTHER)[i % 2] == user_id]
        world = Lists(len(ids))
        world.ids = ids
        make = lambda id: dict(id=str(id), user_id=str(USER), target_id=str(GUILD), action_type=1, changes=[])
        entries = world.objects(query, make, 100, newest_first='after' not in query)
        return entries if isinstance(entries, str) else dict(audit_log_entries=entries)

    def subscriptions(self, query):
        assert query.pop('user_id') == str(USER)
        time = EPOCH.isoformat()
        make = lambda id: dict(
            id=str(id), user_id=str(USER), sku_ids=[], entitlement_ids=[], status=0, canceled_at=None, renewal_sku_ids=None,
            current_period_start=time, current_period_end=time,
        )  # fmt: skip
        return self.objects(query, make, 100)

    def event_users(self, query):
        assert query.pop('with_member') == '0'
        return self.objects(query, lambda id: dict(guild_scheduled_event_id=str(EVENT), user=user(id)), 100)

    routes = [
        (f'/channels/{TEXT}/messages', messages),
        (f'/channels/{TEXT}/messages/pins', pins),
        (f'/channels/({TEXT}|{FORUM})/threads/archived/public', archive),
        (f'/channels/{TEXT}/threads/archived/private', archive),
        (f'/channels/{TEXT}/users/@me/threads/archived/private', joined),
        ('/users/@me/guilds', guilds),
        ('/applications/1/entitlements', entitlements),
        (f'/guilds/{GUILD}/members', lambda self, query: self.objects(query, member, 1000)),
        (f'/guilds/{GUILD}/bans', lambda self, query: self.objects(query, lambda id: dict(reason=None, user=user(id)), 1000)),
        (f'/guilds/{GUILD}/audit-logs', log),
        (f'/channels/{TEXT}/polls/{MESSAGE}/answers/1', lambda self, query: dict(users=self.objects(query, user, 100))),
        (f'/channels/{TEXT}/messages/{MESSAGE}/reactions/x', lambda self, query: self.objects(query, user, 100)),
        (f'/guilds/{GUILD}/scheduled-events/{EVENT}/users', event_users),
        (f'/skus/{SKU}/subscriptions', subscriptions),
    ]


def read_time(text):
    """Discord takes a time without an offset for UTC."""
    time = datetime.datetime.fromisoformat(text)
    return time if time.tzinfo else time.replace(tzinfo=UTC)


class Bot:
    """A client that is logged in, and the objects that have the iterators. `count` is the number that they have cached."""

    def __init__(self, client, count=0):
        self.client = client
        state = client._connection
        channels = [payloads.channel(TEXT), payloads.channel(FORUM, type=15)]
        self.guild = discord.Guild(data=payloads.guild(GUILD, channels=channels), state=state)
        state._add_guild(self.guild)
        self.text, self.forum = self.guild.get_channel(TEXT), self.guild.get_channel(FORUM)
        reaction = dict(emoji=dict(id=None, name='x'), count=count, me=False)
        answer = dict(answer_id=1, poll_media=dict(text='a'))
        poll = dict(question=dict(text='q'), answers=[answer], expiry='2015-01-01T01:00:00+00:00', allow_multiselect=False)
        poll['results'] = dict(is_finalized=False, answer_counts=[dict(id=1, count=count, me_voted=False)])
        data = {**message(MESSAGE), 'reactions': [reaction], 'poll': poll}
        self.message = state.create_message(channel=self.text, data=data)
        event = dict(id=str(EVENT), guild_id=str(GUILD), name='e', entity_type=3, status=1, privacy_level=2)
        event.update(scheduled_start_time=EPOCH.isoformat(), user_count=count)
        self.event = discord.ScheduledEvent(state=state, data=event)
        sku = dict(id=str(SKU), type=5, application_id='1', name='s', slug='s', flags=0)
        self.sku = discord.SKU(state=state, data=sku)


def use(n, ask, count=0):
    """What `ask(bot)` returns, and the server with `n` items."""
    lists = Lists(n)
    rest = Rest(limits=Limits(global_limit=10**9))
    rest.mount(lists, ('GET', '/(channels|guilds|skus)/.*|/users/@me/guilds|/applications/1/.*'), auth=True)

    async def main():
        with memory(rest):
            async with discord.Client(intents=discord.Intents.all()) as client:
                await client.login('bot')
                return await ask(Bot(client, count))

    return run(main()), lists


class Paged(NamedTuple):
    page: int
    call: Callable[..., Any]  # bot, **arguments
    bounds: str = ''  # The names of the arguments that it has. A '^' means that it takes only one of both.
    dates: bool = False  # Whether the bounds can be dates, too
    ordered: bool = False  # Whether it has oldest_first
    newest: Callable[[dict], bool] = lambda query: 'before' in query  # Which end of the list it starts from
    sort: Optional[Callable[[dict], bool]] = None  # Whether the order is newest first. None: it isn't documented.
    key: Callable[[int], Any] = id_of  # What the order and the bounds are about
    id: Callable[[int, int], int] = lambda index, n: id_of(index)


def descending(query):
    return not query.get('oldest_first', 'after' in query)


def event_descending(query):
    return not query.get('oldest_first', 'after' in query or 'before' not in query)


always = lambda query: True
by_time = dict(bounds='before', dates=True, newest=always, sort=always, key=stamp_of, id=thread_id)
ITERATORS = {
    'Messageable.history': Paged(
        100, lambda bot, **q: bot.text.history(**q), 'before after', True, True, descending, descending
    ),
    'Messageable.pins': Paged(
        50,
        lambda bot, **q: bot.text.pins(**q),
        ordered=True,
        **{**by_time, 'sort': lambda query: not query.get('oldest_first')},  # type: ignore
    ),
    'TextChannel.archived_threads': Paged(100, lambda bot, **q: bot.text.archived_threads(**q), **by_time),
    'TextChannel.archived_threads private': Paged(
        100, lambda bot, **q: bot.text.archived_threads(private=True, **q), **by_time
    ),
    'TextChannel.archived_threads joined': Paged(
        100, lambda bot, **q: bot.text.archived_threads(private=True, joined=True, **q), 'before', True, newest=always, sort=always
    ),
    'ForumChannel.archived_threads': Paged(100, lambda bot, **q: bot.forum.archived_threads(**q), **by_time),
    'Client.fetch_guilds': Paged(200, lambda bot, **q: bot.client.fetch_guilds(**q), 'before after', True),
    'Client.entitlements': Paged(
        100, lambda bot, **q: bot.client.entitlements(exclude_deleted=False, **q), 'before^after', True
    ),
    'Guild.fetch_members': Paged(1000, lambda bot, **q: bot.guild.fetch_members(**q), 'after', True),
    'Guild.bans': Paged(1000, lambda bot, **q: bot.guild.bans(**q), 'before^after'),
    'Guild.audit_logs': Paged(
        100, lambda bot, **q: bot.guild.audit_logs(**q), 'before after', True, True, descending, descending
    ),
    'PollAnswer.voters': Paged(100, lambda bot, **q: bot.message.poll.get_answer(1).voters(**q), 'after'),
    'Reaction.users': Paged(100, lambda bot, **q: bot.message.reactions[0].users(**q), 'after'),
    'ScheduledEvent.users': Paged(
        100, lambda bot, **q: bot.event.users(**q), 'before after', False, True, event_descending, event_descending
    ),
    'SKU.subscriptions': Paged(
        100, lambda bot, **q: bot.sku.subscriptions(user=discord.Object(USER), **q), 'before^after', True
    ),
}  # fmt: skip
DEFAULTS = {name: 100 for name in ITERATORS}
DEFAULTS.update({'Messageable.pins': 50, 'Client.fetch_guilds': 200, 'Guild.fetch_members': 1000, 'Guild.bans': 1000})
DEFAULTS.update({'PollAnswer.voters': None, 'Reaction.users': None, 'ScheduledEvent.users': None, 'SKU.subscriptions': 50})


def expected(name, n, query):
    """The IDs, from the documentation. `query` has an index, or the type and the index, for each bound."""
    paged = ITERATORS[name]
    found = range(n)
    for bound, (kind, index) in ((b, query[b]) for b in ('before', 'after') if b in query):
        if kind is not discord.Object:
            limit = [date_of(id_of(index))] * 2
            key = lambda i: stamp_of(i) if paged.key is stamp_of else date_of(id_of(i))
        elif paged.key is stamp_of:  # The creation date of the object counts
            limit, key = [date_of(id_of(index))] * 2, stamp_of
        else:
            limit, key = [id_of(index)] * 2, id_of
        found = [i for i in found if (key(i) < limit[0] if bound == 'before' else key(i) > limit[1])]
    limit = query.get('limit', DEFAULTS[name])
    if limit is not None:
        found = found[max(0, len(found) - limit) :] if paged.newest(query) else found[:limit]
    found = [paged.id(i, n) for i in found]
    return found[::-1] if paged.sort and paged.sort(query) else found


def arguments(query):
    made = {name: query[name] for name in ('limit', 'oldest_first') if name in query}
    for bound in {'before', 'after', 'around'} & set(query):
        kind, index = query[bound]
        made[bound] = discord.Object(id_of(index)) if kind is discord.Object else date_of(id_of(index)).astimezone(kind)
        if kind is None:
            made[bound] = made[bound].replace(tzinfo=None)
    return made


def ids(items):
    return [getattr(item, 'user', item).id if isinstance(item, discord.guild.BanEntry) else item.id for item in items]


def check(name, n, query, count=0):
    async def ask(bot):
        return ids([item async for item in ITERATORS[name].call(bot, **arguments(query))])

    found, lists = use(n, ask, count)
    wanted = expected(name, n, query)
    if ITERATORS[name].sort is None:
        found, wanted = sorted(found), sorted(wanted)
    assert found == wanted
    assert lists.requests <= len(wanted) // ITERATORS[name].page + 1


def edges(page):
    return [0, 1, 2, page - 1, page, page + 1, 2 * page - 1, 2 * page, 2 * page + 1]


@st.composite
def queries(draw, name):
    paged = ITERATORS[name]
    size = st.sampled_from(edges(paged.page)) | st.integers(0, 2 * paged.page + 50)
    n = draw(size)
    query = {}
    if draw(st.booleans()):
        query['limit'] = draw(st.none() | size)
    bounds = re.findall(r'\w+', paged.bounds)
    if '^' in paged.bounds:
        bounds = [draw(st.sampled_from(bounds))]
    kinds = st.sampled_from([discord.Object, UTC, None]) if paged.dates else st.just(discord.Object)
    for bound in bounds:
        if draw(st.booleans()):
            query[bound] = draw(kinds), draw(st.integers(0, n + 1))
    if paged.ordered and draw(st.booleans()):
        query['oldest_first'] = draw(st.booleans())
    return n, query, draw(st.integers(0, n))


def profile(page):
    examples = 2000 if LONG else 100
    return settings(
        max_examples=examples * 100 // max(page, 100),
        deadline=None,
        derandomize=True,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


@pytest.mark.parametrize('name', ITERATORS)
def test_items(name):
    """`limit`, `before`, `after` and `oldest_first` in any combination. The cached number of users can be too low."""

    @profile(ITERATORS[name].page)
    @given(queries(name))
    def property(drawn):
        n, query, count = drawn
        check(name, n, query, count)

    property()


@pytest.mark.parametrize('name', ITERATORS)
def test_edges(name):
    """Every length next to the end of a page, with every such limit."""
    sizes = edges(ITERATORS[name].page)
    for n in sizes if ITERATORS[name].page < 1000 else sizes[3:6] + sizes[-1:]:
        check(name, n, {})
        for limit in (None, *(sizes if ITERATORS[name].page < 1000 else sizes[3:7])):
            check(name, n, dict(limit=limit))


@profile(100)
@given(st.data())
def test_around(data):
    """The messages next to one, in the order that is asked for, and not more than `limit` + 1."""
    n = data.draw(st.integers(0, 150))
    index = st.integers(0, n + 1)
    query: Any = dict(limit=data.draw(st.integers(0, 101)), around=(discord.Object, data.draw(index)))
    for bound in ('before', 'after'):
        if data.draw(st.booleans()):
            query[bound] = discord.Object, data.draw(index)
    if data.draw(st.booleans()):
        query['oldest_first'] = data.draw(st.booleans())

    async def ask(bot):
        return ids([item async for item in bot.text.history(**arguments(query))])

    found, _ = use(n, ask)
    window = expected('Messageable.history', n, {**query, 'limit': None})
    middle = id_of(query['around'][1])
    assert found == [id for id in window if id in found]
    assert len(found) <= query['limit'] + 1
    if query['limit']:
        half = min(query['limit'], 100) // 2
        for side in ([id for id in window if id < middle], [id for id in window if id > middle]):
            # Only the server's page counts for the limit, so what before and after leave out isn't replaced
            near = sorted(side, key=lambda id: abs(id - middle))
            assert set(near) & set(found) == set(near[: len(set(near) & set(found))])
            if 'before' not in query and 'after' not in query:
                assert len(set(near) & set(found)) == min(half, len(near))
        assert (middle in found) == (middle in window)


@pytest.mark.parametrize('name, call, kept', [
    ('of a user', lambda bot, **q: bot.client.entitlements(user=discord.Object(USER), **q), lambda i: i % 2 == 0 and i % 3),
    ('with deleted', lambda bot, **q: bot.client.entitlements(exclude_deleted=False, **q), lambda i: True),
    ('by default', lambda bot, **q: bot.client.entitlements(**q), lambda i: i % 3),
    ('log of a user', lambda bot, **q: bot.guild.audit_logs(user=discord.Object(OTHER), **q), lambda i: i % 2),
])  # fmt: skip
@pytest.mark.parametrize('bound', [{}, dict(after=discord.Object(0)), dict(before=discord.Object(id_of(1000)))])
def test_filter(name, call, kept, bound):
    """A filter applies to every page, whichever way they are read."""

    async def ask(bot):
        return ids([item async for item in call(bot, limit=None, **bound)])

    found, _ = use(450, ask)
    assert sorted(found) == [id_of(i) for i in range(450) if kept(i)]


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='The time zone can only be set on Unix')
@pytest.mark.parametrize('name', [name for name, paged in ITERATORS.items() if paged.dates])
@pytest.mark.parametrize('zone', ['UTC-9', 'UTC+9'])
def test_naive_date(name, zone, monkeypatch):
    """A date without a time zone is local time. In UTC, where CI runs, test_items can't tell."""
    try:
        with monkeypatch.context() as patch:
            patch.setenv('TZ', zone)
            time.tzset()
            check(name, 5, {ITERATORS[name].bounds.split('^')[0].split()[0]: (None, 2), 'limit': None})
    finally:
        time.tzset()


@pytest.mark.parametrize('oldest_first, bound', [(True, {}), (False, {'before': '9223372036854775807'})])
def test_first_request_of_event_users(oldest_first, bound):
    """Discord lists the newest users only below a bound. It was seen to accept the highest signed 64 bit number."""

    async def ask(bot):
        return ids([item async for item in bot.event.users(oldest_first=oldest_first)])

    _, lists = use(3, ask)
    assert lists.queries == [{'limit': '100', 'with_member': '0', **bound}]


def test_oldest_pins_first():
    """51 pins are two pages. Both were reversed, but not the order of the two."""
    check('Messageable.pins', 51, dict(limit=None, oldest_first=True))


@pytest.mark.filterwarnings('ignore:.*is deprecated')
def test_await_pins():
    async def ask(bot):
        return ids(await bot.text.pins(limit=None, oldest_first=True))

    found, _ = use(120, ask)
    assert found == [thread_id(i, 120) for i in range(120)]


@pytest.mark.parametrize('name', ITERATORS)
def test_rest_of_a_list_after_the_client_was_closed(name):
    """The next start of the client doesn't ask for it."""

    async def ask(bot):
        items = aiter(ITERATORS[name].call(bot, limit=None))
        await anext(items)
        await bot.client.close()
        bot.client.clear()
        await bot.client.login('bot')
        with pytest.raises(RuntimeError, match='Session is closed. The client was closed'):
            async for _ in items:
                pass

    _, lists = use(2 * ITERATORS[name].page, ask)
    assert lists.requests == 1


@pytest.mark.parametrize('number', [0, 1, 2, 3, 4, 5, 6, 7])
@pytest.mark.parametrize('size', [1, 2, 3, 7, 8])
@fake_clock
async def test_chunks(number, size):
    async def numbers():
        for i in range(number):
            yield i

    chunks = [chunk async for chunk in discord.utils.as_chunks(numbers(), size)]
    assert chunks == [list(range(number))[i : i + size] for i in range(0, number, size)]


def test_all_iterators():
    """A new async iterator has to be in the table."""
    found = set()
    for info in pkgutil.walk_packages(discord.__path__, 'discord.'):
        if info.name.endswith('__main__') or info.name.startswith('discord.types'):
            continue
        module = importlib.import_module(info.name)
        for owner in (module, *(c for c in vars(module).values() if inspect.isclass(c) and c.__module__ == module.__name__)):
            for name, value in vars(owner).items():
                if not inspect.isfunction(value) or value.__module__ != module.__name__:
                    continue
                if inspect.isasyncgenfunction(value) or 'AsyncIterator[' in str(value.__annotations__.get('return', '')):
                    found.add(value.__qualname__)
    helpers = {
        'Messageable.__pins',  # pins() is the public part of it
        '_PinsIterator.__aiter__',
        'Messageable.pins',
        '_achunk',  # as_chunks()
        'as_chunks',
        '_edit_turn',  # a context manager
    }
    assert found - helpers == {name.split()[0] for name in ITERATORS} - helpers
