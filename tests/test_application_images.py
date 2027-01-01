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

import discord
import pytest
from discord.appinfo import PartialAppInfo

from fakes import payloads as p

ICON, COVER = '1' * 32, '2' * 32


def objects(**images):
    """Everything that has the images of an application, as the library makes it from Discord's data."""
    state = discord.Client(intents=discord.Intents.none())._connection
    data = p.application(8, **images)
    channel = discord.PartialMessageable(state=state, id=5)
    message = discord.Message(state=state, channel=channel, data=p.message(6, channel_id='5', application=data))  # type: ignore
    return {
        'message': message.application,
        'app info': discord.AppInfo(state=state, data=data),  # type: ignore
        'partial app info': PartialAppInfo(state=state, data=data),  # type: ignore
    }


def cover_of(application):
    return application.cover if isinstance(application, discord.MessageApplication) else application.cover_image


KINDS = ['message', 'app info', 'partial app info']


# https://docs.discord.com/developers/reference#image-formatting-cdn-endpoints has the same path for both images
@pytest.mark.parametrize('kind', KINDS)
def test_links(kind):
    application = objects(icon=ICON, cover_image=COVER)[kind]
    for asset, key in [(application.icon, ICON), (cover_of(application), COVER)]:
        link = f'https://cdn.discordapp.com/app-icons/8/{key}'
        assert asset.url == f'{link}.png?size=1024'
        assert asset.key == key and not asset.is_animated()
        assert asset.replace(size=64, format='webp').url == f'{link}.webp?size=64'


@pytest.mark.parametrize('images', [{}, {'icon': ICON}, {'cover_image': COVER}], ids=['neither', 'only-icon', 'only-cover'])
@pytest.mark.parametrize('kind', KINDS)
def test_missing_images(kind, images):
    application = objects(**images)[kind]
    assert (application.icon is not None) == ('icon' in images)
    assert (cover_of(application) is not None) == ('cover_image' in images)


@pytest.mark.parametrize('kind', KINDS)
def test_new_image_is_a_new_asset(kind):
    """The link of a message's application had no hash, so a changed image compared equal to the old one."""
    old, new = objects(icon=ICON, cover_image=ICON)[kind], objects(icon=COVER, cover_image=COVER)[kind]
    assert old.icon != new.icon and cover_of(old) != cover_of(new)
