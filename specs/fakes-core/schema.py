"""Refresh Discord field tables. Without --write print a diff and fail on drift."""

import argparse
import datetime
import difflib
import hashlib
import json
from pathlib import Path
import re
import urllib.request

ROOT = Path(__file__).resolve().parent
TARGET = ROOT.parents[1] / 'tests/fakes/schema.json'
PAGES = ['resources/' + name for name in 'user guild channel message voice application emoji sticker webhook'.split()] + [
    'events/gateway-events',
    'interactions/receiving-and-responding',
    'topics/permissions',
    'reference',
]
BASE = 'https://docs.discord.com/developers/'
# The User Command Interaction example supplies the resolved-member exception.
EXAMPLE = BASE + 'interactions/application-commands.md'
PYTHON = 'https://docs.python.org/3.14/library/asyncio-'
# Keep the mapping explicit so a renamed section fails regeneration.
SECTIONS = """
User
User Primary Guild
Avatar Decoration Data
Collectible
Nameplate
Guild
Guild Member
Incidents Data
Welcome Screen
Welcome Screen Channel
Role
Role Tags
Role Colors Object
Channel
Overwrite
Thread Metadata
Thread Member
Default Reaction
Forum Tag
Message
Message Activity
Message Reference
Message Snapshot
Message Call Object
Reaction
Reaction Count Details
Embed
Embed Image
Embed Audio
Embed Video
Embed Provider
Embed Author
Embed Footer
Embed Field
Attachment
Channel Mention
Role Subscription Data Object
Shared Client Theme Object
Message Interaction
Application Command Interaction Metadata
Message Component Interaction Metadata
Modal Submit Interaction Metadata
Voice State
Application
Install Params
Application Integration Type Configuration Object
Emoji
Sticker
Sticker Item
Sticker Pack
Webhook
Interaction
Application Command Data
Message Component Data
Modal Submit Data
Resolved Data
Application Command Interaction Data Option
Interaction Callback Object
Interaction Callback Response Object
Interaction Callback Resource Object
Interaction Callback Activity Instance Resource
Hello
Ready Event Fields
Guild Create Extra Fields
Guild Members Chunk Event Fields
Message Create Extra Fields
Voice Server Update Event Fields
Gateway Voice State Update
Presence Update Event Fields
Client Status Object
Activity
Activity Timestamps
Activity Party
Activity Assets
Activity Emoji
Activity Secrets
Activity Buttons
""".strip().splitlines()

ENUMS = {
    'user.premium_type': 'Premium Types',
    'channel.type': 'Channel Types',
    'channel.video_quality_mode': 'Video Quality Modes',
    'channel.default_sort_order': 'Sort Order Types',
    'channel.default_forum_layout': 'Forum Layout Types',
    'guild.verification_level': 'Verification Level',
    'guild.default_message_notifications': 'Default Message Notification Level',
    'guild.explicit_content_filter': 'Explicit Content Filter Level',
    'guild.mfa_level': 'MFA Level',
    'guild.nsfw_level': 'Guild Age-Restriction Level',
    'guild.premium_tier': 'Premium Tier',
    'guild.features': 'Guild Features',
    'application.event_webhooks_status': 'Application Event Webhook Status',
    'application.integration_types_config': 'Application Integration Types',
    'interaction.type': 'Interaction Type',
    'interaction.context': 'Interaction Context Types',
    'interaction_callback.type': 'Interaction Type',
    'interaction_callback_resource.type': 'Interaction Callback Type',
    'message.type': 'Message Types',
    'message_reference.type': 'Message Reference Types',
    'message_activity.type': 'Message Activity Types',
    'embed.type': 'Embed Types',
    'shared_client_theme.base_theme': 'Base Theme Types',
    'channel_mention.type': 'Channel Types',
    'webhook.type': 'Webhook Types',
    'sticker.type': 'Sticker Types',
    'sticker.format_type': 'Sticker Format Types',
    'activity.type': 'Activity Types',
    'activity.status_display_type': 'Status Display Types',
}


def tables(page):
    heading = ''
    for block in page.replace('\\', '').split('\n\n'):
        block = block.strip()
        if block.startswith('#'):
            heading = block.lstrip('# ')
        if block.startswith('|'):
            rows = []
            for line in block.splitlines():
                line = re.sub(r'\[([^]]+)\]\([^)]+\)', r'\1', line)
                rows.append([cell.strip(' \x60') for cell in line.strip('|').split('|')])
            yield re.sub(' Structure$', '', heading), rows


def extract(pages):
    fields, enums = {}, {}
    for page in pages:
        for title, rows in tables(page):
            if title in ENUMS.values():
                col = 0 if rows[0][0] in ('ID', 'Value', 'Feature') or title == 'Embed Types' else 1
                values = [row[col] for row in rows[2:]]
                enums[title] = values if title in ('Guild Features', 'Embed Types') else list(map(int, values))
            if title not in SECTIONS or rows[0][:2] != ['Field', 'Type']:
                continue
            name = re.sub(r' (Object|Event Fields|Extra Fields)$', '', title).lower().replace(' ', '_')
            assert name not in fields, name
            fields[name] = {re.findall(r'^\w+\??', row[0])[0]: row[1].lower() for row in rows[2:]}
            assert len(fields[name]) == len(rows) - 2, title
    assert len(fields) == len(SECTIONS), sorted(fields)
    # The unavailable guild example and READY's application description have no separate type table.
    fields['unavailable_guild'] = {'id': fields['guild']['id'], 'unavailable': fields['guild_create']['unavailable?']}
    fields['guild_delete'] = {'id': 'snowflake', 'unavailable?': 'boolean'}
    fields['ready_application'] = {k.rstrip('?'): fields['application'][k] for k in ('id', 'flags?', 'flags_new?')}
    fields['ready']['application'] = 'ready application object'
    fields['guild_create'] = {**fields['guild'], **fields['guild_create']}
    fields['message_create'] = {**fields['message'], **fields['message_create']}
    values = {field: enums[table] for field, table in ENUMS.items()}
    for kind in (
        'message_interaction',
        'application_command_interaction_metadata',
        'message_component_interaction_metadata',
        'modal_submit_interaction_metadata',
    ):
        values[kind + '.type'] = values['interaction.type']
    values['message_create.channel_type'] = values['channel.type']
    values['presence_update.status'] = ['idle', 'dnd', 'online', 'offline']
    for platform in fields['client_status']:
        values['client_status.' + platform.rstrip('?')] = ['idle', 'dnd', 'online']
    values['interaction.version'] = [1]
    values['thread_metadata.auto_archive_duration'] = [60, 1440, 4320, 10080]
    values['channel.default_auto_archive_duration'] = values['thread_metadata.auto_archive_duration']
    values['overwrite.type'] = [0, 1]
    values['sticker_item.format_type'] = values['sticker.format_type']
    return {'objects': fields, 'enums': values}


def refresh(cache, write):
    pages = []
    sources = {}
    urls = [BASE + p + '.md' for p in PAGES] + [EXAMPLE]
    urls.extend(PYTHON + p + '.html' for p in ('eventloop', 'task', 'runner', 'dev'))
    for url in urls:
        if cache:
            raw = (cache / url.split('/')[-1].replace('.html', '.md')).read_bytes()
        else:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})) as response:
                raw = response.read()
        sources[url] = hashlib.sha256(raw).hexdigest()
        if url.startswith(BASE) and url != EXAMPLE:
            pages.append(raw.decode())
    result = extract(pages)
    result['sources'] = sources
    data = json.dumps(result, indent=2, sort_keys=True) + '\n'
    old = TARGET.read_text() if TARGET.exists() else ''
    if data != old:
        print(''.join(difflib.unified_diff(old.splitlines(True), data.splitlines(True), 'checked in', 'retrieved')))
        if not write:
            raise SystemExit(1)
        TARGET.write_bytes(data.encode())
        print('Update the retrieval date and hashes in README.md:', datetime.date.today())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    refresh(args.cache, args.write)
