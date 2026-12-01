from __future__ import annotations

from app.hls import HlsWindow, _Session

ROLLING = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:6\n"
    "#EXT-X-TARGETDURATION:1\n"
    "#EXT-X-MEDIA-SEQUENCE:8\n"
    '#EXT-X-MAP:URI="init.mp4?id=SID"\n'
    "#EXTINF:0.500,\nsegment.m4s?id=SID&n=8\n"
    "#EXTINF:0.500,\nsegment.m4s?id=SID&n=9\n"
)


def session() -> _Session:
    return _Session(base="http://go2rtc", sid="SID")


# -- the window --------------------------------------------------------------

def test_the_window_remembers_segments_across_polls():
    window = HlsWindow()
    live = session()

    window._merge(live, ROLLING)
    assert [segment.n for segment in live.segments] == [8, 9]

    # nästa varv i go2rtc:s rullande lista
    window._merge(live, ROLLING.replace("n=8", "n=9").replace("n=9", "n=10"))
    assert [segment.n for segment in live.segments] == [8, 9, 10]


def test_the_window_is_deep_but_bounded():
    window = HlsWindow()
    live = session()

    for n in range(20):
        window._merge(live, ROLLING.replace("n=8", f"n={n}").replace("n=9", f"n={n + 1}"))

    assert len(live.segments) == HlsWindow.CAPACITY
    assert live.segments[-1].n == 20


def test_the_init_is_remembered_without_its_query():
    window = HlsWindow()
    live = session()

    window._merge(live, ROLLING)

    assert live.init_uri == "init.mp4"


# -- the playlist the player sees --------------------------------------------

def test_the_playlist_carries_the_media_sequence_and_the_token():
    window = HlsWindow()
    live = session()
    window._merge(live, ROLLING)
    window._sessions["SID"] = live

    playlist = window.playlist("SID", "tok")

    assert playlist is not None
    assert "#EXT-X-MEDIA-SEQUENCE:8" in playlist
    assert '#EXT-X-MAP:URI="init.mp4?id=SID&token=tok"' in playlist
    assert "segment.m4s?id=SID&n=9&token=tok" in playlist
    assert playlist.count("#EXTINF") == 2


def test_an_empty_window_has_nothing_to_play():
    window = HlsWindow()

    assert window.playlist("SID", "tok") is None
