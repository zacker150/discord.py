import pytest
from discord.webhook import sync


@pytest.fixture(autouse=True)
def forget_limits(monkeypatch):
    """With fix.patch, all sync webhooks share the limits they were told about. Each test starts without any."""
    resets = getattr(sync.WebhookAdapter, '_resets', None)
    if resets is not None:
        monkeypatch.setattr(sync.WebhookAdapter, '_resets', type(resets)())
