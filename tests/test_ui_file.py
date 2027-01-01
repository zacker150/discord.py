"""Files in the components of a message that the bot got from Discord and sends back."""

from __future__ import annotations

import io
from types import SimpleNamespace

import discord
from discord.components import _component_factory
import pytest

from fake_views import on_fake_clock

CDN = 'https://cdn.discordapp.com/attachments/10/99/'
SIGNED = '?ex=6a1b2c3d&is=6a19dabd&hm=0123456789abcdef&'


def upload(name='a.txt', content=b'old', **kwargs):
    return discord.File(io.BytesIO(content), name, **kwargs)


def layout(*items):
    view = discord.ui.LayoutView()
    for item in items:
        view.add_item(item)
    return view


def files(message):
    """The file components of a message, also those in containers."""
    items = [child for c in message.components for child in getattr(c, 'children', [c])]
    return [c for c in items if c.type is discord.ComponentType.file]


def received(*components):
    """What LayoutView.from_message needs of a message with these components."""
    return SimpleNamespace(components=[_component_factory(c) for c in components])


def received_file(name='a.txt', shown='a.txt'):
    media = dict(url=CDN + name + SIGNED, proxy_url=CDN + name + SIGNED, attachment_id='99')
    return dict(type=13, id=1, file=media, spoiler=False, name=shown, size=3)


@pytest.mark.parametrize('file', [dict(name='a.txt'), dict(name='my-file_1.tar.gz'), dict(name='a.txt', spoiler=True)])
@pytest.mark.parametrize('wrap', [lambda item: item, discord.ui.Container], ids=['top', 'container'])
@on_fake_clock
async def test_edit_with_the_received_view(d, file, wrap):
    f = upload(**file)
    message = await d.channel.send(view=layout(wrap(discord.ui.File(f))), file=f)
    sent = files(message)[0].media
    for text in ('first edit', 'second edit'):
        view = discord.ui.LayoutView.from_message(message).add_item(discord.ui.TextDisplay(text))
        message = await message.edit(view=view)
        (component,) = files(message)
        assert component.media.url == sent.url and component.media.attachment_id == sent.attachment_id
        assert component.spoiler == file.get('spoiler', False)
        assert message.components[-1].content == text


@on_fake_clock
async def test_edit_in_answer_to_a_click(d):
    button = discord.ui.ActionRow(discord.ui.Button(custom_id='ok'))
    f = upload()
    message = await d.channel.send(view=layout(discord.ui.File(f), button), file=f)
    interaction = await d.click(message.id)
    view = discord.ui.LayoutView.from_message(interaction.message)
    await interaction.response.edit_message(view=view.add_item(discord.ui.TextDisplay('clicked')))
    edited = d.messages[str(message.id)]
    assert [c['type'] for c in edited['components']] == [13, 1, 10]
    assert edited['components'][0]['file']['attachment_id'] == str(files(message)[0].media.attachment_id)


@on_fake_clock
async def test_edit_that_replaces_or_removes_the_file(d):
    f = upload()
    message = await d.channel.send(view=layout(discord.ui.File(f)), file=f)

    # Without its attachment, there is nothing that the component could show
    view = discord.ui.LayoutView.from_message(message)
    d.rest.expect(400)
    with pytest.raises(discord.HTTPException) as refused:
        await message.edit(view=view, attachments=[])
    assert refused.value.status == 400
    d.api.assert_clean(50035)

    # An upload with the same name takes its place
    f = upload(content=b'longer')
    edited = await message.edit(view=view, attachments=[f])
    assert files(edited)[0].size == 6 and files(edited)[0].media.attachment_id != files(message)[0].media.attachment_id

    # So does one with another name, if the component is pointed at it
    view = discord.ui.LayoutView.from_message(edited)
    f = upload('b.txt')
    view.children[0].media = f  # type: ignore
    edited = await edited.edit(view=view, attachments=[f])
    assert files(edited)[0].name == 'b.txt'

    # An edit can remove the file and leave the component. A new upload with that name fills it again.
    empty = await edited.edit(attachments=[])
    assert files(empty)[0].name is None and files(empty)[0].media.attachment_id is None
    view = discord.ui.LayoutView.from_message(empty)
    assert files(await empty.edit(view=view, attachments=[upload('b.txt', b'newer')]))[0].size == 5


@pytest.mark.parametrize(
    'shown, in_url, name',
    [
        # As Discord stores them
        ('a.txt', 'a.txt', 'a.txt'),
        ('SPOILER_a.txt', 'SPOILER_a.txt', 'SPOILER_a.txt'),
        ('my file (1).txt', 'my_file_1.txt', 'my_file_1.txt'),
        ('q?x#y&z.txt', 'qxyz.txt', 'qxyz.txt'),
        # Discord has no such names, but the link could have them
        ('a b.txt', 'a%20b.txt', 'a b.txt'),
        ('a?b%25.txt', 'a%3Fb%2525.txt', 'a?b%25.txt'),
    ],
)
def test_name_comes_from_the_link(shown, in_url, name):
    message = received(received_file(in_url, shown=shown))
    expected = dict(type=13, id=1, file=dict(url='attachment://' + name), spoiler=False)
    assert message.components[0].to_dict() == expected
    assert discord.ui.LayoutView.from_message(message).to_components() == [expected]
    assert message.components[0].media.url == CDN + in_url + SIGNED  # type: ignore  # still good for a download


@pytest.mark.parametrize('url', ['https://example.com/b.txt?x=1', 'attachment://b.txt', 'attachment://b%20c.txt'])
def test_link_from_the_user_stays(url):
    """Discord decides what it accepts."""
    for change in ('url', 'media'):
        item = discord.ui.LayoutView.from_message(received(received_file())).children[0]
        setattr(item, change, url)
        assert item.to_component_dict()['file'] == {'url': url}
    assert discord.ui.File(url).to_component_dict()['file'] == {'url': url}


@pytest.mark.parametrize('url', ['attachment://a.txt', CDN + 'a.txt'])
def test_link_without_an_attachment_stays(url):
    """Discord sends the first one if an edit has removed the file but not the component."""
    data = dict(type=13, id=1, file=dict(url=url), spoiler=False, name=None, size=None)
    (item,) = discord.ui.LayoutView.from_message(received(data)).children
    assert item.to_component_dict()['file'] == {'url': url}


def test_link_changed_in_place():
    item = discord.ui.LayoutView.from_message(received(received_file())).children[0]
    item.media.url = 'attachment://b%20c.txt'  # type: ignore
    assert item.to_component_dict()['file'] == {'url': 'attachment://b%20c.txt'}


def test_pictures_keep_their_link():
    """Discord accepts it for them."""
    media = received_file('a.png')['file']
    message = received(
        dict(type=12, id=1, items=[dict(media=media, spoiler=False)]),
        dict(type=9, id=2, components=[dict(type=10, id=3, content='x')], accessory=dict(type=11, id=4, media=media)),
    )
    gallery, section = discord.ui.LayoutView.from_message(message).to_components()
    assert gallery['items'][0]['media'] == section['accessory']['media'] == {'url': media['url']}
