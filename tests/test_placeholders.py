"""Images and videos that a bot receives: their small previews, sending them back, and downloading those in components."""

from __future__ import annotations

import copy
import io
import time
from types import SimpleNamespace

import discord
import pytest

from fake_views import CHANNEL, GUILD, on_fake_clock
from fakes import payloads

PREVIEW = {'placeholder': '/PcBAoBQydvKesabEIoMsdg=', 'placeholder_version': 1}
NOTHING = {'placeholder': None, 'placeholder_version': None}
URL = 'https://cdn.invalid/3/a.png'
PICTURE = dict(id='3', filename='a.png', size=3, url=URL, proxy_url=URL, **PREVIEW)
WHERE = dict(guild_id=GUILD, channel_id=CHANNEL)
MEDIA = ('media', 'file')  # The fields of components that have a picture or a file


def read(media):
    return {name: getattr(media, name) for name in PREVIEW}


def picture():
    return discord.File(io.BytesIO(b'png'), 'a.png')


def media_of(components):
    """The payloads of all media in these components."""
    found = []
    for component in components:
        found += [component[name] for name in MEDIA if name in component]
        children = [*component.get('items', ()), *component.get('components', ())]
        if 'accessory' in component:
            children.append(component['accessory'])
        found += media_of(children)
    return found


@pytest.mark.parametrize('data', [{}, dict.fromkeys(PREVIEW)], ids=['missing', 'null'])
def test_without_a_placeholder(data):
    state = discord.Client(intents=discord.Intents.none())._connection
    plain = {name: value for name, value in PICTURE.items() if name not in PREVIEW}
    assert read(discord.Attachment(data={**plain, **data}, state=state)) == NOTHING
    component = {'type': 11, 'media': {'url': URL, **data}}
    assert read(discord.components.ThumbnailComponent(component, state).media) == NOTHING
    assert read(discord.Embed.from_dict({'image': {'url': URL, **data}}).image) == NOTHING
    assert read(discord.UnfurledMediaItem(URL)) == NOTHING


@on_fake_clock
async def test_message_that_keeps_its_attachment(d):
    sent = await d.channel.send(file=picture())
    assert read(sent.attachments[0]) == NOTHING
    d.messages[str(sent.id)]['attachments'][0].update(PREVIEW)
    message = await d.channel.fetch_message(sent.id)
    assert read(message.attachments[0]) == PREVIEW

    edited = await message.edit(content='new', attachments=message.attachments)
    _, _, _, body, _, status = d.api.requests[-1]
    assert status == 200 and body['attachments'][0]['id'] == message.attachments[0].id
    assert not PREVIEW.keys() & body['attachments'][0].keys(), 'not a field of the request'
    assert read(edited.attachments[0]) == PREVIEW


def test_forwarded_attachment():
    state = discord.Client(intents=discord.Intents.none())._connection
    reference = dict(type=1, channel_id='1', message_id='2')
    original = payloads.message(2, attachments=[PICTURE])
    copy = {name: original[name] for name in ('type', 'content', 'embeds', 'attachments', 'timestamp', 'edited_timestamp')}
    data = payloads.message(4, message_reference=reference, message_snapshots=[dict(message=copy)])
    message = discord.Message(state=state, channel=discord.Object(1), data=data)
    assert read(message.message_snapshots[0].attachments[0]) == PREVIEW


@on_fake_clock
async def test_attachment_of_a_slash_command(d):
    @discord.app_commands.CommandTree(d.client).command()
    async def x(interaction, file: discord.Attachment):
        files.append(file)

    files = []
    option = dict(name='file', type=11, value='3')
    data = dict(id='5', name='x', type=1, options=[option], resolved=dict(attachments={'3': PICTURE}))
    await d.interact(d.api.deliver(time.time, data=data, **WHERE))
    assert [read(file) for file in files] == [PREVIEW]


@on_fake_clock
async def test_uploaded_file_in_a_modal(d):
    upload = discord.ui.FileUpload(custom_id='upload', min_values=1, max_values=1)
    modal = discord.ui.Modal(title='Form').add_item(discord.ui.Label(text='File', component=upload))
    interaction = await d.command()
    await interaction.response.send_modal(modal)
    await d.interact(
        d.api.submit(time.time, interaction.token, {'upload': ['3']}, resolved=dict(attachments={'3': PICTURE}))
    )
    assert read(upload.values[0]) == PREVIEW


@on_fake_clock
async def test_components_of_a_message(d):
    view = discord.ui.LayoutView()
    section = discord.ui.Section('text', accessory=discord.ui.Thumbnail('attachment://a.png'))
    gallery = discord.ui.MediaGallery(discord.MediaGalleryItem('attachment://a.png'))
    view.add_item(discord.ui.Container(section, gallery, discord.ui.File('attachment://a.png')))
    sent = await d.channel.send(view=view, file=picture())
    stored = media_of(d.messages[str(sent.id)]['components'])
    assert len(stored) == 3
    for media in stored:
        media.update(PREVIEW)

    message = await d.channel.fetch_message(sent.id)
    section, gallery, file = message.components[0].children
    assert [read(media) for media in (section.accessory.media, gallery.items[0].media, file.media)] == [PREVIEW] * 3

    view = discord.ui.LayoutView.from_message(message)
    section, gallery, file = view.children[0].children
    assert [read(media) for media in (section.accessory.media, gallery.items[0].media, file.media)] == [PREVIEW] * 3

    await message.edit(view=view)
    _, _, _, body, _, status = d.api.requests[-1]
    assert status == 200 and media_of(body['components']) == [{'url': 'attachment://a.png'}] * 3, 'only the URL can be set'


def cards():
    """A container with a picture in a thumbnail, in a gallery and as a file."""
    text = dict(type=10, content='text')
    section = dict(type=9, components=[text], accessory=dict(type=11, media=dict(url=URL)))
    gallery = dict(type=12, items=[dict(media=dict(url=URL))])
    return [dict(type=17, components=[section, gallery, dict(type=13, file=dict(url=URL))])]


def pictures(container):
    section, gallery, file = container.children
    return [section.accessory.media, gallery.items[0].media, file.media]


async def download(d, media):
    """In each of the three ways."""
    answer = SimpleNamespace(handle=lambda *args, **kwargs: (200, {}, b'picture'))
    d.rest.mount(answer, ('GET', '/3/a.png'))
    assert await media.read() == b'picture'
    await media.save(saved := io.BytesIO())
    assert saved.getvalue() == b'picture'
    file = await media.to_file()
    assert (file.filename, file.fp.read()) == ('a.png', b'picture')


@pytest.mark.parametrize('kind', ['thumbnail', 'gallery', 'file'])
@on_fake_clock
async def test_download_from_components(d, kind):
    index = ['thumbnail', 'gallery', 'file'].index(kind)
    sent = await d.channel.send('text')
    d.messages[str(sent.id)].update(content='', flags=1 << 15, components=cards())
    message = await d.channel.fetch_message(sent.id)
    await download(d, pictures(message.components[0])[index])
    item = discord.ui.LayoutView.from_message(message).children[0]
    await download(d, pictures(item)[index])
    await download(d, pictures(item.copy())[index])


@on_fake_clock
async def test_download_after_an_update(d):
    """The gateway brings the components to a message that the bot has cached."""
    sent = await d.channel.send('text')
    cached = discord.utils.get(d.client.cached_messages, id=sent.id)
    d.messages[str(sent.id)].update(content='', flags=1 << 15, components=cards())
    d.server.dispatch('MESSAGE_UPDATE', dict(d.messages[str(sent.id)], guild_id=str(GUILD)))
    await d.seen()
    for media in pictures(cached.components[0]):
        await download(d, media)


@on_fake_clock
async def test_copies_of_received_components(d):
    """They share the client, which can't be copied, and nothing else."""
    data = payloads.message(4, flags=1 << 15, components=cards())
    message = discord.Message(state=d.state, channel=d.channel, data=data)
    item = discord.ui.LayoutView.from_message(message).children[0]
    for original, copied in ((message.components[0], copy.deepcopy(message.components)[0]), (item, item.copy())):
        for old, new in zip(pictures(original), pictures(copied)):
            new.url = 'https://cdn.invalid/other.png'
            assert old.url == URL
    for child in (*item.children, item.children[0].accessory):
        assert child.copy() is not child


@pytest.mark.parametrize('part', ['image', 'thumbnail', 'video'])
def test_embed(part):
    """An embed keeps what Discord sent, like the size of the picture, until the bot sets another picture."""
    data = {'type': 'rich', 'flags': 0, part: {'url': URL, 'width': 5, **PREVIEW}}
    embed = discord.Embed.from_dict(data)
    assert read(getattr(embed, part)) == PREVIEW
    assert embed.to_dict() == data
    assert embed.copy() == embed
    other = discord.Embed.from_dict({**data, part: {'url': URL, 'width': 5}})
    assert embed != other and read(getattr(other, part)) == NOTHING
    if part != 'video':
        getattr(embed, f'set_{part}')(url=URL)
        assert read(getattr(embed, part)) == NOTHING
