import discord
import pytest

from fakes import payloads
from fakes.clock import fake_clock
from state_world import World


def event(status, privacy_level=2):
    times = dict(scheduled_start_time='2024-01-01T00:00:00+00:00', scheduled_end_time=None)
    return dict(id='5', guild_id='1', name='e', entity_type=3, privacy_level=privacy_level, status=status, **times)


@pytest.mark.parametrize('status', list(discord.EventStatus))
@fake_clock
async def test_privacy_level_does_not_follow_the_status(status):
    """Discord has one privacy level, 2. An event that is scheduled, active, completed or canceled has status 1 to 4."""
    async with World() as w:
        w.state.parsers['GUILD_CREATE'](payloads.guild(1))
        seen = {}
        w.state.dispatch = lambda name, *args: seen.update({name: args})
        w.state.parsers['GUILD_SCHEDULED_EVENT_CREATE'](event(1))
        w.state.parsers['GUILD_SCHEDULED_EVENT_UPDATE'](event(status.value))
        before, after = seen['scheduled_event_update']
        assert (before.status, before.privacy_level) == (discord.EventStatus.scheduled, discord.PrivacyLevel.guild_only)
        assert (after.status, after.privacy_level) == (status, discord.PrivacyLevel.guild_only)


def test_privacy_level_is_read():
    """Discord could add a level. 1 was "public", which it has removed."""
    made = discord.ScheduledEvent(state=None, data=event(status=2, privacy_level=1))  # type: ignore
    assert made.privacy_level.value == 1
