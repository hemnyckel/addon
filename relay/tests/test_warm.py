from __future__ import annotations

import asyncio

from app.warm import StreamWarmer, newest_part

PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-MEDIA-SEQUENCE:3\n"
    '#EXT-X-MAP:URI="init.mp4"\n'
    '#EXT-X-PART:DURATION=0.9,URI="./segment/3.0.m4s"\n'
    "./segment/3.m4s\n"
    '#EXT-X-PART:DURATION=0.9,URI="./segment/4.0.m4s"\n'
    '#EXT-X-PRELOAD-HINT:TYPE=PART,URI="./segment/4.1.m4s"\n'
)


class RecordingHa:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.paths: list[str] = []

    async def hls(self, path: str, params: dict | None = None):
        self.paths.append(path)
        if not self.answer:
            return None
        if path.endswith(".m3u8"):
            return PLAYLIST.encode(), "application/vnd.apple.mpegurl"
        return b"\x00\x00\x00\x18ftypiso5", "video/iso.segment"


class FakeState:
    def __init__(self, ha: RecordingHa) -> None:
        self.ha = ha


# -- which URI is the newest picture -----------------------------------------

def test_the_newest_part_is_the_last_uri():
    assert newest_part(PLAYLIST, "abc") == "abc/segment/4.1.m4s"


def test_a_playlist_without_parts_falls_back_to_the_last_segment():
    assert newest_part('#EXTM3U\n./segment/0.m4s\n', "abc") == "abc/segment/0.m4s"


def test_an_empty_playlist_has_nothing_to_fetch():
    assert newest_part("#EXTM3U\n", "abc") is None


# -- the warming itself ------------------------------------------------------

async def test_the_stream_is_kept_alive_with_playlist_and_picture():
    ha = RecordingHa()
    warmer = StreamWarmer(FakeState(ha), keep=0.2, interval=0.02, idle=0.0)  # type: ignore[arg-type]

    warmer.touch("garage", "abc/playlist.m3u8")
    await asyncio.sleep(0.13)

    assert "abc/playlist.m3u8" in ha.paths
    assert "abc/segment/4.1.m4s" in ha.paths, "bilden också — annars slutar HA producera"
    await warmer.stop()


async def test_warming_stops_on_its_own():
    ha = RecordingHa()
    warmer = StreamWarmer(FakeState(ha), keep=0.08, interval=0.02, idle=0.0)  # type: ignore[arg-type]

    warmer.touch("garage", "abc/playlist.m3u8")
    await asyncio.sleep(0.2)
    count = len(ha.paths)
    await asyncio.sleep(0.1)

    assert count >= 2
    assert len(ha.paths) == count, "den ska sluta nudge:a av sig själv"
    await warmer.stop()


async def test_a_master_playlist_is_not_the_session():
    ha = RecordingHa()
    warmer = StreamWarmer(FakeState(ha), keep=0.2, interval=0.02, idle=0.0)  # type: ignore[arg-type]

    warmer.touch("garage", "abc/master_playlist.m3u8")
    await asyncio.sleep(0.1)

    assert ha.paths == []
    await warmer.stop()


async def test_touching_again_extends_the_warm_window():
    ha = RecordingHa()
    warmer = StreamWarmer(FakeState(ha), keep=0.12, interval=0.02, idle=0.0)  # type: ignore[arg-type]

    warmer.touch("garage", "abc/playlist.m3u8")
    await asyncio.sleep(0.08)
    warmer.touch("garage", "abc/playlist.m3u8")   # en blick till
    await asyncio.sleep(0.1)

    assert len(ha.paths) >= 6
    await warmer.stop()


async def test_a_stream_that_stopped_answering_is_left_alone():
    ha = RecordingHa(answer=False)
    warmer = StreamWarmer(FakeState(ha), keep=5.0, interval=0.02, idle=0.0)  # type: ignore[arg-type]

    warmer.touch("garage", "abc/playlist.m3u8")
    await asyncio.sleep(0.1)

    assert len(ha.paths) == 1, "ett nej räcker — ingen mening att tjata"
    await warmer.stop()

async def test_the_relay_keeps_out_of_the_way_while_someone_watches():
    ha = RecordingHa()
    warmer = StreamWarmer(FakeState(ha), keep=5.0, interval=0.01, idle=0.2)  # type: ignore[arg-type]

    # Spelaren frågar hela tiden — då ska värmaren inte röra sessionen.
    for _ in range(10):
        warmer.touch("garage", "abc/playlist.m3u8")
        await asyncio.sleep(0.02)

    assert ha.paths == [], "ingen pollning medan en spelare tittar"
    await warmer.stop()
