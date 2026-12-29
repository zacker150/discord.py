"""StuckPassthrough: after a downgrade, a call that is encrypted again still accepts unencrypted audio from others."""

import asyncio

from fake_discord import ALICE, NEW_DAVEY, Discord, Mls, Peer, found, until

import davey


async def accepts_plaintext(transition_id, executed):
    discord = Discord()
    await discord.connect()
    voice, mls = discord.voice, Mls(100)
    voice.send(25, mls.sender)
    voice.send(21, {'transition_id': 3, 'protocol_version': 0})
    if executed:
        voice.send(22, {'transition_id': 3})
    voice.send(24, {'epoch': 1, 'protocol_version': 1})
    assert await until(lambda: len(voice.key_packages()) == 2)
    alice = Peer(mls, ALICE, 100)
    result = alice.commit(mls.add(0, voice.key_packages()[-1]))
    alice.enter(commit=result.commit)
    voice.send(30, bytes([0, transition_id]) + result.welcome)
    if transition_id:
        voice.send(22, {'transition_id': transition_id})
    session = discord.state.dave_session
    assert await until(lambda: session.epoch)
    await asyncio.sleep(0.05)

    # What expires, expires: a disabled passthrough mode stays open for ten seconds, an enabled one for good.
    calls = []
    if NEW_DAVEY:  # NoDaveyTransitions: without this there is no decryptor to look at.
        session.prepare_transition(0, 1)
    calls.append(session.can_passthrough(ALICE))
    await asyncio.sleep(10.5)
    calls.append(session.can_passthrough(ALICE))
    try:
        heard = session.decrypt(ALICE, davey.MediaType.audio, b'\xfcforged and never encrypted')
    except ValueError as exc:
        heard = str(exc)
    return calls[-1], f'{heard!r}', discord.bot.dave_protocol_version


async def main():
    zero, cancelled, control = await asyncio.gather(
        accepts_plaintext(0, True), accepts_plaintext(4, False), accepts_plaintext(4, True)
    )
    found(
        'StuckPassthrough',
        zero[0] and cancelled[0] and not control[0],
        f'11 s later at version 1: welcome with transition 0 accepts plaintext={zero[0]} ({zero[1]}); '
        f'downgrade never executed={cancelled[0]}; ordinary upgrade={control[0]}',
    )


asyncio.run(main())
