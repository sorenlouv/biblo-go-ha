"""Run the optional volume package in isolated Core, without any real speakers."""
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.core import Context
from homeassistant.helpers.entity import entity_sources
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

PLAYER = "media_player.biblo_go"
VIEW = "view" + "0"*32


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir):
    return hass_tmp_config_dir


@pytest.mark.parametrize("title,album", [("Biblo GO!", None), ("Biblo GO! 2", None), ("Biblo GO! 10", None),
                                         ("A story - Biblo GO!", "Biblo GO! 10")])
async def test_requests_only_while_active(hass, entity_registry, hass_admin_user, title, album):
    user = Context(user_id=hass_admin_user.id)
    data = yaml.safe_load((Path(__file__).parents[1] / "biblo_volume.yaml").read_text())
    speaker = entity_registry.async_get_or_create("media_player", "cast", "test",
                                                   suggested_object_id="cast_a").entity_id
    entity_sources(hass)[speaker] = {"domain":"cast"}
    attrs = dict(app_name="Music Assistant", app_id="C35B0678", media_title=title, media_album_name=album,
                 volume_level=0.1, is_volume_muted=False)
    hass.states.async_set(speaker, "playing", attrs)
    assert await async_setup_component(hass, "template", data)
    await hass.async_block_till_done()

    async def signal(view=VIEW, entity=speaker, active=True):
        hass.bus.async_fire("biblo_volume_view", dict(view=view, speaker=entity, active=active), context=user)
        await hass.async_block_till_done()

    await signal(entity="media_player.unrelated")
    await signal(view="wrong")
    assert hass.states.is_state(PLAYER, "off")
    await signal()
    assert hass.states.is_state(PLAYER, "playing")
    assert hass.states.get(PLAYER).attributes["volume_level"] == 0.1
    requests, calls = [], []
    hass.bus.async_listen("biblo_volume_request", requests.append)
    hass.bus.async_listen("call_service", calls.append)
    for action in ("down", "up", "set"):
        kwargs = {"volume_level":0.07} if action == "set" else {}
        await hass.services.async_call("media_player", "volume_" + action,
                                       {"entity_id":PLAYER, **kwargs}, blocking=True, context=user)
        await hass.async_block_till_done()
        assert requests[-1].context.user_id == user.user_id
        assert requests[-1].data == {"view":VIEW,"change":action, **({"level":0.07} if kwargs else {})}
    assert len(requests) == len(calls) == 3
    await signal(active=False)
    assert hass.states.is_state(PLAYER, "off")
    await signal()
    for other in ("Other", "Biblo GO! radio", "A story", None):
        hass.states.async_set(speaker, "playing", {**attrs, "media_title":other, "media_album_name":"Other"})
        await hass.async_block_till_done()
        assert hass.states.is_state(PLAYER, "off")
    hass.states.async_set(speaker, "paused", attrs)
    await hass.async_block_till_done()
    assert hass.states.is_state(PLAYER, "paused")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=12))
    await hass.async_block_till_done()
    assert hass.states.is_state(PLAYER, "off")
