from __future__ import annotations

from app.config import Config, Door
from app.frigate import base_urls, hosts, stream_names


def door(**overrides) -> Door:
    values = {"id": "garage", "name": "Garageport", "kind": "garage",
              "snapshot_entity": "camera.garageport"}
    values.update(overrides)
    return Door(**values)


# -- where to look -----------------------------------------------------------

def test_a_configured_address_comes_first():
    cfg = Config(frigate_url="http://frigate.local:5000/")

    assert hosts(cfg)[0] == "http://frigate.local:5000"
    assert base_urls(cfg)[0] == "http://frigate.local:5000"


def test_without_a_configured_address_the_addon_names_are_tried():
    urls = base_urls(Config())

    assert "http://ccab4aaf-frigate-fa:1984" in urls
    assert "http://ccab4aaf-frigate-fa:5000" in urls


def test_a_bare_host_gets_both_ports():
    urls = base_urls(Config(frigate_url="frigate-box"))

    assert urls[0] == "http://frigate-box:1984"
    assert urls[1] == "http://frigate-box:5000"


# -- what the stream might be called -----------------------------------------

def test_the_camera_name_is_tried_first():
    assert stream_names(door())[0] == "garageport"


def test_the_door_id_and_the_door_name_are_also_tried():
    names = stream_names(door(name="Garage port"))

    assert names == ["garageport", "garage", "garage-port"]


def test_a_door_without_a_camera_still_has_names():
    assert stream_names(door(snapshot_entity=""))[0] == "garage"
