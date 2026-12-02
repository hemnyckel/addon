# SPDX-License-Identifier: MIT
"""Keep a looked-at camera stream warm for a moment after the last look.

Opening the garage sheet asks Home Assistant to start a stream, and that
start-up is the seconds the sheet spends saying "Startar live…". A door is
opened twice in a row — look, press, look again — so the relay keeps the
session alive for a short while after the last request. The next look is then
immediate, and a camera nobody looked at for half a minute stops on its own.

The playlist alone is not enough: Home Assistant stops producing when nobody
asks for the pictures, and the session is dropped within about twenty seconds.
Polling the newest part as well keeps the same session — measured against a
live camera, a re-open after forty-five seconds still took under a second.
"""

from __future__ import annotations

import asyncio
import posixpath
import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .main import State

# How long a stream stays warm after the last request, how often it is nudged,
# and where the parts are named inside a playlist. The nudge never starts while
# someone is watching: a player that asks for a blocking reload must not have
# the relay fetching parts of the same session behind its back.
# Five minutes: a door is looked at in bursts — leave the house, come back,
# check again — and Home Assistant spends several seconds starting a stream of
# its own. Keeping the session warm costs a remux of a camera that is already
# recording, so the window is generous.
WARM_SECONDS = 300.0
WARM_INTERVAL = 0.5
WARM_IDLE = 2.5
_URI = re.compile(r'URI="([^"]+)"')


def newest_part(playlist: str, directory: str) -> str | None:
    """The path of the newest picture in a playlist, ready for `ha.hls`."""
    uris = _URI.findall(playlist)
    if uris:
        uri = uris[-1]
    else:
        lines = [line for line in playlist.splitlines()
                 if line and not line.startswith("#")]
        if not lines:
            return None
        uri = lines[-1]
    uri = uri.split("?")[0]
    if uri.startswith("./"):
        uri = uri[2:]
    if uri.startswith("/"):
        return None
    return posixpath.normpath(posixpath.join(directory, uri))


class StreamWarmer:
    def __init__(self, state: State, *,
                 keep: float = WARM_SECONDS, interval: float = WARM_INTERVAL,
                 idle: float = WARM_IDLE) -> None:
        self._state = state
        self._keep = keep
        self._interval = interval
        self._idle = idle
        # The variant playlist is the session; the master is a table of
        # contents and polls it to no effect.
        self._paths: dict[str, str] = {}
        self._until: dict[str, float] = {}
        self._last: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def touch(self, door_id: str, path: str) -> None:
        """Note that someone is watching; keep the stream warm a while longer."""
        if not path.endswith(".m3u8") or path.endswith("master_playlist.m3u8"):
            return
        self._paths[door_id] = path
        self._until[door_id] = time.monotonic() + self._keep
        self._last[door_id] = time.monotonic()
        task = self._tasks.get(door_id)
        if task is None or task.done():
            self._tasks[door_id] = asyncio.create_task(self._run(door_id))

    async def _run(self, door_id: str) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval)
                now = time.monotonic()
                if now >= self._until.get(door_id, 0.0):
                    return
                # Någon tittar: rör inte sessionen medan spelaren gör det.
                if now - self._last.get(door_id, 0.0) < self._idle:
                    continue
                path = self._paths.get(door_id)
                if not path:
                    return
                playlist = await self._state.ha.hls(path)
                if playlist is None:
                    return          # the stream is over; stop nudging it
                body = playlist[0].decode("utf-8", "replace")
                part = newest_part(body, posixpath.dirname(path))
                if part and await self._state.ha.hls(part) is None:
                    return
        finally:
            if self._tasks.get(door_id) is asyncio.current_task():
                self._tasks.pop(door_id, None)

    async def stop(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
