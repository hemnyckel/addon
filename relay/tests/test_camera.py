from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Config, Door
from app.main import _rewrite_playlist, create_app

CAMERA = "camera.garageport"
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=947886\nplaylist.m3u8\n"
VARIANT = (
    "#EXTM3U\n"
    "#EXT-X-MAP:URI=\"init.mp4\"\n"
    "#EXTINF:6.0,\n"
    "./segment/0.m4s\n"
    "#EXT-X-PART:DURATION=0.9,URI=\"./segment/1.0.m4s\"\n"
)
SEGMENT = b"\x00\x00\x00\x18ftypiso5"


@pytest.fixture
def cfg(apns_key, tmp_path) -> Config:
    path, _ = apns_key
    return Config(
        apns_key_path=path,
        apns_key_id="ABC123DEFG",
        apns_team_id="TEAM123456",
        data_dir=str(tmp_path / "data"),
        doors=[
            Door(id="garage", name="Garageport", kind="garage",
                 moving_sensor="binary_sensor.i_rorelse",
                 pulse_button="button.puls", snapshot_entity=CAMERA),
            Door(id="front", name="Ytterdörren", lock_entity="lock.front"),
        ],
    )


class FakeHa:
    def __init__(self, *, stream=True, playlists=None):
        self.stream = stream
        self.playlists = playlists or {}
        self.requested: list[str] = []

    async def run(self) -> None:  # pragma: no cover - parity with HaClient
        return

    async def camera_stream_url(self, entity_id: str) -> str | None:
        if not self.stream or entity_id != CAMERA:
            return None
        return "/api/hls/abc123/master_playlist.m3u8"

    async def hls(self, path: str, params: dict | None = None):
        self.requested.append(path)
        self.params = params
        if path.endswith("master_playlist.m3u8"):
            return MASTER.encode(), "application/vnd.apple.mpegurl"
        if path.endswith("playlist.m3u8"):
            return VARIANT.encode(), "application/vnd.apple.mpegurl"
        if path.endswith(".m4s"):
            return SEGMENT, "video/iso.segment"
        return None


def make(cfg, ha: FakeHa):
    app = create_app(cfg)
    app.state.hmk.ha = ha  # type: ignore[assignment]
    app.state.hmk.store.add_device("d1", "iPhone")
    return app


# -- the playlist rewrite ----------------------------------------------------

def test_every_uri_gets_the_token():
    rewritten = _rewrite_playlist(VARIANT, "tok")

    assert 'URI="init.mp4?token=tok"' in rewritten
    assert "./segment/0.m4s?token=tok" in rewritten
    assert 'URI="./segment/1.0.m4s?token=tok"' in rewritten
    assert rewritten.startswith("#EXTM3U")


def test_an_existing_query_is_kept():
    assert "playlist.m3u8?a=1&token=tok" in _rewrite_playlist("playlist.m3u8?a=1\n", "tok")


# -- the endpoints -----------------------------------------------------------

def test_the_stream_path_is_what_the_app_plays(cfg):
    app = make(cfg, FakeHa())

    with TestClient(app) as client:
        body = client.get("/api/camera/garage/stream?token=d1").json()

    assert body["path"] == "/api/camera/garage/hls/abc123/master_playlist.m3u8"


def test_the_stream_needs_a_device(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        assert client.get("/api/camera/garage/stream").status_code == 401
        assert client.get("/api/camera/garage/hls/abc123/master_playlist.m3u8").status_code == 401


def test_a_door_without_a_camera_has_no_stream(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        assert client.get("/api/camera/front/stream?token=d1").status_code == 404


def test_a_camera_that_will_not_stream_is_a_bad_gateway(cfg):
    app = make(cfg, FakeHa(stream=False))
    with TestClient(app) as client:
        assert client.get("/api/camera/garage/stream?token=d1").status_code == 502


def test_the_playlist_is_rewritten_on_the_way_through(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        response = client.get(
            "/api/camera/garage/hls/abc123/master_playlist.m3u8?token=d1")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert "playlist.m3u8?token=d1" in response.text


def test_a_segment_is_passed_through_untouched(cfg):
    ha = FakeHa()
    app = make(cfg, ha)
    with TestClient(app) as client:
        response = client.get("/api/camera/garage/hls/abc123/segment/0.m4s?token=d1")

    assert response.status_code == 200
    assert response.headers["content-type"] == "video/iso.segment"
    assert response.content == SEGMENT
    assert ha.requested == ["abc123/segment/0.m4s"]


def test_a_path_that_tries_to_escape_is_refused(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        # FastAPI normalises a literal ../ away, so the guard is proven directly.
        response = client.get("/api/camera/garage/hls/abc123/%2E%2E/secret?token=d1")

    assert response.status_code in (400, 404)

def test_the_players_hls_query_is_handed_on(cfg):
    ha = FakeHa()
    app = make(cfg, ha)
    with TestClient(app) as client:
        client.get("/api/camera/garage/hls/abc123/playlist.m3u8"
                   "?token=d1&_HLS_msn=12&_HLS_part=3")

    assert ha.params == {"_HLS_msn": "12", "_HLS_part": "3"}


def test_a_plain_segment_request_carries_no_hls_query(cfg):
    ha = FakeHa()
    app = make(cfg, ha)
    with TestClient(app) as client:
        client.get("/api/camera/garage/hls/abc123/segment/0.m4s?token=d1")

    assert ha.params is None

def test_a_playlist_request_warms_the_stream(cfg):
    ha = FakeHa()
    app = make(cfg, ha)
    with TestClient(app) as client:
        client.get("/api/camera/garage/hls/abc123/playlist.m3u8?token=d1")
        warmer = app.state.hmk.warmer

        assert warmer._paths.get("garage") == "abc123/playlist.m3u8"


def test_a_segment_alone_does_not_start_warming(cfg):
    ha = FakeHa()
    app = make(cfg, ha)
    with TestClient(app) as client:
        client.get("/api/camera/garage/hls/abc123/segment/0.m4s?token=d1")
        warmer = app.state.hmk.warmer

        assert "garage" not in warmer._paths

def test_the_probe_needs_a_device(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        assert client.get("/api/camera/garage/probe").status_code == 401


def test_a_door_without_a_camera_cannot_be_probed(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        assert client.get("/api/camera/front/probe?token=d1").status_code == 404


def test_the_probe_says_what_it_tried(cfg):
    app = make(cfg, FakeHa())
    with TestClient(app) as client:
        body = client.get("/api/camera/garage/probe?token=d1").json()

    assert body["door"] == "garage"
    assert body["names"][0] == "garageport"
    assert body["tried"], "den ska ha försökt något"
