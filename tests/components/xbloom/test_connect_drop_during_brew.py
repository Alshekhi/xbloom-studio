"""A Connect session ending under a brew is not announced.

The brew Home Assistant is following gets the machine back on a link of its
own, so "connection lost" would be followed by "your coffee is ready" for a
brew that never stopped. The session marks such an ending `during_brew`, and
the live-control blueprint stays quiet on it. Every other ending is still
announced.
"""
import pytest

from .blueprint_render import render

BLUEPRINT = "live_control_announce.yaml"


def _connect(event_type: str, **data) -> dict:
    return {"id": "0", "platform": "event",
            "event": {"event_type": event_type, "data": data}}


@pytest.mark.parametrize("lang", ["en", "ar"])
@pytest.mark.parametrize("event_type, reason", [
    ("xbloom_connect_failed", "connection_lost"),
    ("xbloom_connect_auto_stopped", "idle_timeout"),
])
def test_an_ending_during_a_brew_is_not_announced(lang, event_type, reason):
    out = render(BLUEPRINT, _connect(event_type, reason=reason, during_brew=True),
                 inputs={"language": lang})
    assert out["message"].strip() == ""


@pytest.mark.parametrize("lang, said", [
    ("en", "Failed to connect to xBloom, connection lost"),
    ("ar", "تعذر الاتصال بإكس بلوم، انقطع الاتصال"),
])
def test_a_drop_outside_a_brew_is_still_announced(lang, said):
    out = render(BLUEPRINT, _connect("xbloom_connect_failed", reason="connection_lost"),
                 inputs={"language": lang})
    assert out["message"].strip() == said
