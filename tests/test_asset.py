"""
The MIT License (MIT)

Copyright (c) 2015-present Rapptz

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest
from discord.asset import Asset, VALID_ASSET_FORMATS, VALID_STATIC_FORMATS

BASE = 'https://cdn.discordapp.com'
WEBP = 'webp?size=1024&animated=true'


class State:
    """Hands out the link as the content, in place of a download."""

    def __init__(self):
        self.http = self

    async def get_from_cdn(self, url):
        return url.encode()


STATE = State()

# The links of every kind of asset before and after animated ones became webp, or one link if it
# didn't change: name: (method, arguments, path without extension, before, after)
TABLE = {
    'avatar': ('_from_avatar', (1, 'x'), '/avatars/1/x', 'png?size=1024'),
    'animated avatar': ('_from_avatar', (1, 'a_x'), '/avatars/1/a_x', 'gif?size=1024', WEBP),
    'default avatar': ('_from_default_avatar', (3,), '/embed/avatars/3', 'png'),
    'server avatar': ('_from_guild_avatar', (1, 2, 'x'), '/guilds/1/users/2/avatars/x', 'png?size=1024'),
    'animated server avatar': ('_from_guild_avatar', (1, 2, 'a_x'), '/guilds/1/users/2/avatars/a_x', 'gif?size=1024', WEBP),
    'member banner': ('_from_guild_banner', (1, 2, 'x'), '/guilds/1/users/2/banners/x', 'png?size=1024'),
    'animated member banner': ('_from_guild_banner', (1, 2, 'a_x'), '/guilds/1/users/2/banners/a_x', 'gif?size=1024', WEBP),
    'user banner': ('_from_user_banner', (1, 'x'), '/banners/1/x', 'png?size=512'),
    'animated user banner': ('_from_user_banner', (1, 'a_x'), '/banners/1/a_x', 'gif?size=512', WEBP.replace('1024', '512')),
    'server icon': ('_from_guild_icon', (1, 'x'), '/icons/1/x', 'png?size=1024'),
    'animated server icon': ('_from_guild_icon', (1, 'a_x'), '/icons/1/a_x', 'gif?size=1024', WEBP),
    'server banner': ('_from_guild_image', (1, 'x', 'banners'), '/banners/1/x', 'png?size=1024'),
    'animated server banner': ('_from_guild_image', (1, 'a_x', 'banners'), '/banners/1/a_x', 'gif?size=1024', WEBP),
    'avatar decoration': ('_from_avatar_decoration', ('a_x',), '/avatar-decoration-presets/a_x', 'png?size=96'),
    'role icon': ('_from_icon', (1, 'x', 'role'), '/role-icons/1/x', 'png?size=1024'),
    'application icon': ('_from_app_icon', (1, 'x', 'icon'), '/app-icons/1/icon', 'png?size=1024'),
    'application cover': ('_from_cover_image', (1, 'x'), '/app-assets/1/store/x', 'png?size=1024'),
    'event cover': ('_from_scheduled_event_cover_image', (1, 'x'), '/guild-events/1/x', 'png?size=1024'),
    'sticker pack banner': ('_from_sticker_banner', (5,), '/app-assets/710982414301790216/store/5', 'png'),
    'server tag': ('_from_primary_guild', (1, 'x'), '/guild-tag-badges/1/x', 'png?size=64'),
    'nameplate': ('_from_user_collectible', ('n/x/',), '/assets/collectibles/n/x/static', 'png'),
    'animated nameplate': ('_from_user_collectible', ('n/x/', True), '/assets/collectibles/n/x/asset', 'webm'),
}
# (asset, path without extension, before, after)
KINDS = [
    pytest.param(getattr(Asset, method)(STATE, *args), BASE + path, ends[0], ends[-1], id=name)
    for name, (method, args, path, *ends) in TABLE.items()
]
every_kind = pytest.mark.parametrize('asset, path, before, after', KINDS)


def test_every_kind_is_in_the_table():
    assert {name for name in vars(Asset) if name.startswith('_from_')} == {method for method, *_ in TABLE.values()}


@every_kind
def test_default_link(asset, path, before, after):
    assert asset.url == str(asset) == f'{path}.{after}'
    extension, _, query = after.partition('?')
    assert asset.format == extension
    size = query.partition('&')[0]
    assert asset.size == (int(size.removeprefix('size=')) if size else None)


@pytest.mark.parametrize('asset, path, before, after', [kind for kind in KINDS if kind.values[2] != kind.values[3]])
def test_gif_is_still_available(asset, path, before, after):
    assert asset.with_format('gif').url == f'{path}.{before}'
    assert asset.replace(format='gif').url == f'{path}.{before}'


def steps(asset):
    """Every way to change an asset: how, and the (format, size) that it asks for."""
    formats = sorted(VALID_ASSET_FORMATS if asset.is_animated() else VALID_STATIC_FORMATS)
    for size in (16, 1024):
        yield (lambda a, s=size: a.with_size(s)), (None, size)
        yield (lambda a, s=size: a.replace(size=s)), (None, size)
    for format in formats:
        yield (lambda a, f=format: a.with_format(f)), (format, None)
        yield (lambda a, f=format: a.replace(format=f)), (format, None)
        yield (lambda a, f=format: a.replace(format=f, size=64)), (format, 64)
    # For animated assets these do nothing
    static = None if asset.is_animated() else 'webp'
    yield (lambda a: a.with_static_format('webp')), (static, None)
    yield (lambda a: a.replace(static_format='webp')), (static, None)
    yield (lambda a: a.replace(format='png', static_format='webp')), (static or 'png', None)
    yield (lambda a: a.replace()), (None, None)


@every_kind
def test_changes_in_any_order(asset, path, before, after):
    """The last format and the last size count, and a webp of an animated asset is animated."""
    for changes in itertools.product(list(steps(asset)), repeat=2):
        result, format, size = asset, asset.format, asset.size
        for change, (new_format, new_size) in changes:
            result = change(result)
            format, size = new_format or format, new_size or size
        query = [f'size={size}'] if size else []
        if asset.is_animated() and format == 'webp':
            query.append('animated=true')
        expected = f'{path}.{format}' + ('?' + '&'.join(query) if query else '')
        assert result.url == expected
        assert (result.format, result.size) == (format, size)
        assert (result.key, result.is_animated()) == (asset.key, asset.is_animated())


@every_kind
def test_refused_changes(asset, path, before, after):
    for format in ('webm', 'bmp', '') + (() if asset.is_animated() else ('gif',)):
        with pytest.raises(ValueError):
            asset.with_format(format)
        with pytest.raises(ValueError):
            asset.replace(format=format)
    for size in (0, 15, 100, 8192):
        with pytest.raises(ValueError):
            asset.with_size(size)
        with pytest.raises(ValueError):
            asset.replace(size=size)
    if not asset.is_animated():
        with pytest.raises(ValueError):
            asset.with_static_format('gif')
        with pytest.raises(ValueError):
            asset.replace(static_format='gif')


def test_same_link_means_equal():
    avatar = Asset._from_avatar(STATE, 1, 'a_x')
    same = [
        Asset._from_avatar(STATE, 1, 'a_x'),
        avatar.with_size(1024),
        avatar.with_format('webp'),
        avatar.with_format('gif').with_size(64).with_format('webp').with_size(1024),
        avatar.with_size(64).replace(format='png').replace(format='webp', size=1024),
    ]
    assert {avatar, *same} == {avatar}
    assert avatar != avatar.with_format('gif') and avatar != avatar.with_size(64)


# Links that users make assets with. Each is followed by what these calls make of it:
CALLS = {
    'replace()': lambda a: a.replace(),
    'size': lambda a: a.with_size(64),
    'webp': lambda a: a.with_format('webp'),
    'png': lambda a: a.with_format('png'),
    'replace webp': lambda a: a.replace(format='webp'),
    'replace both': lambda a: a.replace(format='webp', size=64),
}
# A string is what the library always did. A pair is what it did before, and what it does now.
OWN = {
    ('https://cdn.discordapp.com/attachments/1/2/clip.png?ex=6a&is=6b&hm=6c&', False): [
        'https://cdn.discordapp.com/attachments/1/2/clip.png?ex=6a&is=6b&hm=6c&',
        'https://cdn.discordapp.com/attachments/1/2/clip.png?size=64',
        'https://cdn.discordapp.com/attachments/1/2/clip.webp?ex=6a&is=6b&hm=6c&',
        'https://cdn.discordapp.com/attachments/1/2/clip.png?ex=6a&is=6b&hm=6c&',
        (
            'https://cdn.discordapp.com/attachments/1/2/clip.webp',
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?ex=6a&is=6b&hm=6c&',
        ),
        'https://cdn.discordapp.com/attachments/1/2/clip.webp?size=64',
    ],
    ('https://cdn.discordapp.com/attachments/1/2/clip.gif?ex=6a&is=6b&hm=6c&', True): [
        'https://cdn.discordapp.com/attachments/1/2/clip.gif?ex=6a&is=6b&hm=6c&',
        'https://cdn.discordapp.com/attachments/1/2/clip.gif?size=64',
        (
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?ex=6a&is=6b&hm=6c&',
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?ex=6a&is=6b&hm=6c&animated=true',
        ),
        'https://cdn.discordapp.com/attachments/1/2/clip.png?ex=6a&is=6b&hm=6c&',
        (
            'https://cdn.discordapp.com/attachments/1/2/clip.webp',
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?ex=6a&is=6b&hm=6c&animated=true',
        ),
        (
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?size=64',
            'https://cdn.discordapp.com/attachments/1/2/clip.webp?size=64&animated=true',
        ),
    ],
    ('https://example.com/x.webp?size=32', True): [
        'https://example.com/x.webp?size=32',
        'https://example.com/x.webp?size=64',
        ('https://example.com/x.webp?size=32', 'https://example.com/x.webp?size=32&animated=true'),
        'https://example.com/x.png?size=32',
        ('https://example.com/x.webp', 'https://example.com/x.webp?size=32&animated=true'),
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
    ],
    ('https://example.com/x.webp?size=32&animated=true', True): [
        'https://example.com/x.webp?size=32&animated=true',
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
        'https://example.com/x.webp?size=32&animated=true',
        ('https://example.com/x.png?size=32&animated=true', 'https://example.com/x.png?size=32'),
        ('https://example.com/x.webp', 'https://example.com/x.webp?size=32&animated=true'),
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
    ],
    ('https://example.com/x.webp?animated=true&size=32&a=1', True): [
        'https://example.com/x.webp?animated=true&size=32&a=1',
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
        'https://example.com/x.webp?animated=true&size=32&a=1',
        ('https://example.com/x.png?animated=true&size=32&a=1', 'https://example.com/x.png?size=32&a=1'),
        ('https://example.com/x.webp', 'https://example.com/x.webp?animated=true&size=32&a=1'),
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
    ],
    ('https://example.com/x.webp?animated=false&a=1', True): [
        'https://example.com/x.webp?animated=false&a=1',
        'https://example.com/x.webp?size=64',
        ('https://example.com/x.webp?animated=false&a=1', 'https://example.com/x.webp?a=1&animated=true'),
        ('https://example.com/x.png?animated=false&a=1', 'https://example.com/x.png?a=1'),
        ('https://example.com/x.webp', 'https://example.com/x.webp?a=1&animated=true'),
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
    ],
    ('https://example.com/x.webp?animated=true&a=1', False): [
        'https://example.com/x.webp?animated=true&a=1',
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
        'https://example.com/x.webp?animated=true&a=1',
        'https://example.com/x.png?animated=true&a=1',
        ('https://example.com/x.webp', 'https://example.com/x.webp?animated=true&a=1'),
        ('https://example.com/x.webp?size=64', 'https://example.com/x.webp?size=64&animated=true'),
    ],
    ('https://example.com/v1.2/x?a=1&a=2', False): [
        'https://example.com/v1.2/x?a=1&a=2',
        'https://example.com/v1.2/x?size=64',
        'https://example.com/v1.2/x.webp?a=1&a=2',
        'https://example.com/v1.2/x.png?a=1&a=2',
        ('https://example.com/v1.2/x.webp', 'https://example.com/v1.2/x.webp?a=1&a=2'),
        'https://example.com/v1.2/x.webp?size=64',
    ],
    ('https://example.com/v1.2%2Fx?flag', True): [
        'https://example.com/v1.2%2Fx?flag',
        'https://example.com/v1.2%2Fx?size=64',
        ('https://example.com/v1.2/x.webp?flag', 'https://example.com/v1.2%2Fx.webp?flag&animated=true'),
        ('https://example.com/v1.2/x.png?flag', 'https://example.com/v1.2%2Fx.png?flag'),
        ('https://example.com/v1.2/x.webp', 'https://example.com/v1.2%2Fx.webp?flag&animated=true'),
        ('https://example.com/v1.2/x.webp?size=64', 'https://example.com/v1.2%2Fx.webp?size=64&animated=true'),
    ],
    ('https://example.com/a%20b/c%2Fd.png?r=a%2Bb+c', False): [
        ('https://example.com/a%20b/c%2Fd.png?r=a%252Bb+c', 'https://example.com/a%20b/c%2Fd.png?r=a%2Bb+c'),
        'https://example.com/a%20b/c%2Fd.png?size=64',
        ('https://example.com/a%20b/c/d.webp?r=a%252Bb+c', 'https://example.com/a%20b/c%2Fd.webp?r=a%2Bb+c'),
        ('https://example.com/a%20b/c/d.png?r=a%252Bb+c', 'https://example.com/a%20b/c%2Fd.png?r=a%2Bb+c'),
        ('https://example.com/a%20b/c/d.webp', 'https://example.com/a%20b/c%2Fd.webp?r=a%2Bb+c'),
        ('https://example.com/a%20b/c/d.webp?size=64', 'https://example.com/a%20b/c%2Fd.webp?size=64'),
    ],
    ('https://example.com/x.tar.gz?size=32#part', False): [
        'https://example.com/x.tar.gz?size=32#part',
        'https://example.com/x.tar.gz?size=64#part',
        ('https://example.com/x.tar.webp?size=32', 'https://example.com/x.tar.webp?size=32#part'),
        ('https://example.com/x.tar.png?size=32', 'https://example.com/x.tar.png?size=32#part'),
        ('https://example.com/x.tar.webp', 'https://example.com/x.tar.webp?size=32#part'),
        ('https://example.com/x.tar.webp?size=64', 'https://example.com/x.tar.webp?size=64#part'),
    ],
}


@pytest.mark.parametrize(
    'link, animated, call, expected',
    [
        pytest.param(
            link, animated, CALLS[name], result if isinstance(result, str) else result[1], id=f'{name}-{animated}-{link}'
        )
        for (link, animated), results in OWN.items()
        for name, result in zip(CALLS, results, strict=True)
    ],
)
def test_own_link(link, animated, call, expected):
    asset = Asset(STATE, url=link, key='k', animated=animated)
    changed = call(asset)
    assert changed.url == expected
    if call is CALLS['size'] or call is CALLS['replace both']:
        assert changed.size == 64
        assert call(changed) == changed
    if call is CALLS['size']:
        assert asset.replace(size=64) == changed
    if call is CALLS['webp'] and not animated:
        assert asset.with_static_format('webp') == asset.replace(static_format='webp') == changed


@pytest.mark.parametrize('animated', [False, True])
@pytest.mark.parametrize('link', ['HTTPS://Example.com:443/\u2713 x.png?a=%2B&', 'https://example.com/x.png?', 'x%2e.png#'])
def test_replace_without_a_change(link, animated):
    asset = Asset(STATE, url=link, key='k', animated=animated)
    assert asset.replace().url == link
    if animated:
        assert asset.replace(static_format='png').url == asset.with_static_format('png').url == link


@pytest.mark.parametrize(
    'query, size',
    [('size=64', 64), ('a=1&size=64&b', 64), ('', None), ('size=', None), ('size=big', None), ('size=6.4', None)]
    + [('size=-64', None), ('size=+64', None), ('size=%2064', None), ('size=%C2%B2', None), ('size=6_4', None)],
)
def test_size_of_own_link(query, size):
    assert Asset(STATE, url=f'https://example.com/x.png?{query}', key='k').size == size


@pytest.mark.parametrize(
    'url',
    [
        'https://cdn.discordapp.com/attachments/1/2/clip.mp4?ex=6a&is=6b&hm=6c&',
        'https://cdn.discordapp.com/avatars/1/a_x.gif?size=1024',
        'https://example.com/no-extension',
    ],
)
@pytest.mark.parametrize('animated', [False, True])
def test_own_asset_keeps_its_link(url, animated):
    """Extensions make assets, too. The link that they pass isn't touched."""
    assert Asset(STATE, url=url, key='k', animated=animated).url == url


def test_subclass_with_the_old_constructor():
    class Own(Asset):
        def __init__(self, state, *, url, key, animated=False):
            super().__init__(state, url=url, key=key, animated=animated)

    asset = Own._from_avatar(STATE, 1, 'a_x')
    for changed, end in [
        (asset.with_size(64), 'webp?size=64&animated=true'),
        (asset.with_format('webp'), WEBP),
        (asset.replace(size=64, format='png'), 'png?size=64'),
        (asset.with_static_format('png'), WEBP),
        (asset.replace(), WEBP),
    ]:
        assert type(changed) is Own
        assert changed.url == f'{BASE}/avatars/1/a_x.{end}'


@pytest.mark.parametrize(
    'asset, name',
    [
        pytest.param(Asset._from_avatar(STATE, 1, 'x'), 'x.png', id='static'),
        pytest.param(Asset._from_avatar(STATE, 1, 'a_x'), 'a_x.webp', id='animated'),
        pytest.param(Asset._from_avatar(STATE, 1, 'a_x').with_format('gif'), 'a_x.gif', id='gif'),
        pytest.param(Asset._from_user_collectible(STATE, 'n/x/', animated=True), 'asset.webm', id='nameplate'),
    ],
)
def test_file_has_the_extension_of_its_content(asset, name):
    file = asyncio.run(asset.to_file())
    assert file.filename == name
    assert file.fp.read() == asset.url.encode()
