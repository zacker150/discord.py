"""What the installed davey does with this library: one call, from joining to a downgrade and back.

Prints one line. "heard" means that Alice, a real davey session, decrypted what the bot sent over UDP.
"""

import asyncio

from fake_discord import ALICE, BOB, Discord, Mls, NEW_DAVEY, Peer, until

import davey


async def main():
    discord = Discord()
    await discord.connect()
    voice, mls, bot, state = discord.voice, Mls(100), discord.bot, discord.state
    alice = Peer(mls, ALICE, 100)
    results = {}

    async def says(text):
        """What reaches Alice of one frame the bot sends: heard, plaintext, unreadable, or silence."""
        voice.audio.clear()
        try:
            bot.send_audio_packet(b'\xfc' + text, encode=False)
        except ValueError as exc:
            return f'raised {exc}'
        if not await until(lambda: voice.audio, 0.2):
            return 'silence'
        if voice.audio[0] == b'\xfc' + text:
            return 'plaintext'
        try:
            return 'heard' if alice.hears(voice.audio[0]) == b'\xfc' + text else 'garbled'
        except ValueError:
            return 'unreadable'

    async def handled():
        voice.send(99, {})
        await until(voice.inbox.empty)
        await asyncio.sleep(0.03)

    async def add_bot(epoch, transition):
        result = alice.commit(mls.add(epoch, voice.key_packages()[-1]))
        alice.enter(commit=result.commit)
        voice.send(30, bytes([0, transition]) + result.welcome)
        await handled()

    voice.send(25, mls.sender)
    await until(voice.key_packages)
    await add_bot(0, 1)
    voice.send(22, {'transition_id': 1})
    await handled()
    results['after joining'] = await says(b'one')

    # Bob joins: the bot has to follow a commit in the group it was welcomed to.
    proposals = mls.add(1, Peer(mls, BOB, 100).dave.get_serialized_key_package())
    voice.send(27, proposals)
    commit = alice.commit(proposals).commit
    voice.send(29, b'\x00\x02' + commit)
    await handled()
    refused = voice.count(31)
    results['before Bob is executed'] = await says(b'two')  # Alice still has only the old key.
    alice.enter(commit=commit)
    voice.send(22, {'transition_id': 2})
    await handled()
    results['after Bob joins'] = await says(b'three') + (', commit refused' if refused else '')

    voice.send(21, {'transition_id': 3, 'protocol_version': 0})
    voice.send(22, {'transition_id': 3})
    await handled()
    results['after a downgrade'] = await says(b'four')

    alice = Peer(mls, ALICE, 100)
    packages = len(voice.key_packages())
    voice.send(24, {'epoch': 1, 'protocol_version': 1})
    await until(lambda: len(voice.key_packages()) > packages)
    results['during the upgrade'] = await says(b'five')
    await add_bot(0, 4)
    voice.send(22, {'transition_id': 4})
    await handled()
    results['after the upgrade'] = await says(b'six')
    # The bot is alone, and the group starts over.
    packages = len(voice.key_packages())
    voice.send(24, {'epoch': 1, 'protocol_version': 1})
    voice.send(21, {'transition_id': 0, 'protocol_version': 1})
    await until(lambda: len(voice.key_packages()) > packages)
    await handled()
    results['alone'] = await says(b'seven')
    print(f'davey {davey.__version__}: ' + '; '.join(f'{when}: {what}' for when, what in results.items()))


asyncio.run(main())
