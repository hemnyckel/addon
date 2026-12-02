# SPDX-License-Identifier: MIT
"""A real HLS window in front of go2rtc.

go2rtc keeps exactly two segments in its playlist — half a second each — and
only produces more while somebody is fetching pictures. A browser's hls.js
starts on the first fragment, but AVPlayer refuses to begin a live stream that
thin: it wants a few seconds in hand. The result is a player that never renders
a frame while the stream is perfectly healthy.

So the relay keeps the window itself: it follows go2rtc's rolling playlist,
remembers the last few segments, and serves a playlist that is deep enough for
a careful player. Segment requests are passed on by number, which is exactly
what go2rtc needs to keep producing.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

_LOGGER = logging.getLogger(__name__)

_MAP = re.compile(r'#EXT-X-MAP:URI="([^"]+)"')
_EXTINF = re.compile(r"#EXTINF:([0-9.]+),")
_SESSION_ID = re.compile(r"id=([A-Za-z0-9_-]+)")


@dataclass
class _Segment:
    n: int
    duration: float


@dataclass
class _Session:
    base: str
    sid: str
    segments: list[_Segment] = field(default_factory=list)
    init_uri: str = ""
    last_seen: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None


class HlsWindow:
    """The last few seconds of a go2rtc stream, kept for the player."""

    CAPACITY = 8
    POLL_SECONDS = 0.4
    IDLE_SECONDS = 30.0

    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}

    async def open(self, base: str, name: str) -> str | None:
        """Start (or join) a stream and return the session id to play."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as http:
                master = await http.get(f"{base}/api/stream.m3u8?src={name}&mp4")
        except httpx.HTTPError as err:
            _LOGGER.warning("go2rtc master for %s failed: %s", name, err)
            return None
        if master.status_code != 200:
            return None
        variant = next((line for line in master.text.splitlines()
                        if line and not line.startswith("#")), "")
        found = _SESSION_ID.search(variant)
        if not found:
            return None
        sid = found.group(1)
        session = self._sessions.get(sid)
        if session is None:
            session = _Session(base=base, sid=sid)
            self._sessions[sid] = session
            session.task = asyncio.create_task(self._follow(session))
            # go2rtc behåller flera sekunder bakåt även om spellistan bara
            # visar två. Fyll fönstret på en gång så spelaren slipper vänta.
            await self._prime(session)
        session.last_seen = time.monotonic()
        return sid

    async def _prime(self, session: _Session) -> None:
        """Collect the segments go2rtc still has, oldest first, up to a window."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as http:
                playlist = await http.get(
                    f"{session.base}/api/hls/playlist.m3u8?id={session.sid}")
                if playlist.status_code != 200:
                    return
                self._merge(session, playlist.text)
                if not session.segments:
                    return
                first = min(segment.n for segment in session.segments)
                for n in range(first - 1, first - self.CAPACITY, -1):
                    if n < 0:
                        break
                    answer = await http.get(
                        f"{session.base}/api/hls/segment.m4s?id={session.sid}&n={n}")
                    if answer.status_code != 200:
                        break
                    session.segments.insert(0, _Segment(n=n, duration=0.5))
                del session.segments[:-self.CAPACITY]
        except httpx.HTTPError:
            return

    def playlist(self, sid: str, token: str) -> str | None:
        """The window, as a playlist a careful player can start from."""
        session = self._sessions.get(sid)
        if session is None or not session.segments:
            return None
        session.last_seen = time.monotonic()
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            "#EXT-X-TARGETDURATION:1",
            f"#EXT-X-MEDIA-SEQUENCE:{session.segments[0].n}",
        ]
        if session.init_uri:
            lines.append(f'#EXT-X-MAP:URI="{session.init_uri}?id={sid}&token={token}"')
        for segment in session.segments:
            lines.append(f"#EXTINF:{segment.duration:.3f},")
            lines.append(f"segment.m4s?id={sid}&n={segment.n}&token={token}")
        return "\n".join(lines) + "\n"

    def touch(self, sid: str) -> bool:
        session = self._sessions.get(sid)
        if session is None:
            return False
        session.last_seen = time.monotonic()
        return True

    async def stop(self) -> None:
        for session in list(self._sessions.values()):
            if session.task is not None:
                session.task.cancel()
        self._sessions.clear()

    async def _follow(self, session: _Session) -> None:
        """Read go2rtc's rolling playlist often enough to collect its window."""
        async with httpx.AsyncClient(timeout=10.0) as http:
            try:
                while True:
                    await asyncio.sleep(self.POLL_SECONDS)
                    if time.monotonic() - session.last_seen > self.IDLE_SECONDS:
                        return
                    response = await http.get(
                        f"{session.base}/api/hls/playlist.m3u8?id={session.sid}")
                    if response.status_code != 200:
                        return
                    self._merge(session, response.text)
            except (asyncio.CancelledError, httpx.HTTPError):
                return
            finally:
                if self._sessions.get(session.sid) is session:
                    self._sessions.pop(session.sid, None)

    def _merge(self, session: _Session, playlist: str) -> None:
        mapped = _MAP.search(playlist)
        if mapped:
            uri = mapped.group(1).split("?")[0]
            if uri and not session.init_uri:
                session.init_uri = uri
        duration = 0.0
        for line in playlist.splitlines():
            ext = _EXTINF.match(line)
            if ext:
                duration = float(ext.group(1))
                continue
            if not line or line.startswith("#"):
                continue
            found = re.search(r"[?&]n=(\d+)", line)
            if not found:
                continue
            number = int(found.group(1))
            if any(segment.n == number for segment in session.segments):
                continue
            session.segments.append(_Segment(n=number, duration=duration))
            session.segments.sort(key=lambda segment: segment.n)
            del session.segments[:-self.CAPACITY]
