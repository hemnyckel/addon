# SPDX-License-Identifier: MIT
"""Frigate, as a faster way to a live picture.

Frigate keeps every camera running all day — its go2rtc already holds the
stream — so it can hand out HLS the moment we ask, where Home Assistant needs
several seconds to start one of its own, and tears it down as soon as nobody is
watching.

The address cannot be guessed: port 5000/1984 is usually not published on the
host, only reachable from inside the add-on network. So this module probes the
likely places and reports what answered, and `probe` is what the app (and a
human with curl) can see before anything changes.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import Config, Door

# The go2rtc of the Frigate add-on listens on 1984; Frigate itself on 5000.
GO2RTC_PORT = 1984
FRIGATE_PORT = 5000

# Add-on host names seen in the wild. The supervisor's own list needs the
# hassio_api permission; these are the ones a Frigate install answers to.
DEFAULT_HOSTS = ("ccab4aaf-frigate-fa", "ccab4aaf-frigate", "frigate")


def hosts(cfg: Config) -> list[str]:
    """Where to look for Frigate, the configured address first."""
    found: list[str] = []
    configured = (cfg.frigate_url or "").strip().rstrip("/")
    if configured:
        found.append(configured)
    for host in DEFAULT_HOSTS:
        if host not in found:
            found.append(host)
    return found


def stream_names(door: Door) -> list[str]:
    """The go2rtc stream names a door might be called, most likely first."""
    names: list[str] = []
    if door.snapshot_entity:
        names.append(door.snapshot_entity.removeprefix("camera."))
    names.append(door.id)
    if door.name:
        names.append(door.name.lower().replace(" ", "-"))
    seen: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.append(name)
    return seen


def base_urls(cfg: Config) -> list[str]:
    """Every base URL worth trying, in order — a configured one may have a port."""
    urls: list[str] = []
    for host in hosts(cfg):
        if host.startswith("http://") or host.startswith("https://"):
            urls.append(host)
            continue
        urls.append(f"http://{host}:{GO2RTC_PORT}")
        urls.append(f"http://{host}:{FRIGATE_PORT}")
    return urls


async def probe(cfg: Config, door: Door, *, timeout: float = 3.0) -> dict[str, Any]:
    """Ask every candidate what it is, and whether it can play this door."""
    report: dict[str, Any] = {
        "door": door.id,
        "camera": door.snapshot_entity,
        "names": stream_names(door),
        "tried": [],
    }
    headers = {"Accept": "application/json"}
    async with httpx.AsyncClient(timeout=timeout, headers=headers) as http:
        for base in base_urls(cfg):
            answer = await _get(http, f"{base}/api/streams")
            if answer.get("status") == 200 and isinstance(answer.get("json"), dict):
                report["tried"].append({"url": f"{base}/api/streams",
                                        "status": 200,
                                        "streams": sorted(answer["json"].keys())})
                for name in stream_names(door):
                    playlist = await _get(
                        http, f"{base}/api/stream.m3u8?src={name}&mp4", text=True)
                    entry = {"url": f"{base}/api/stream.m3u8?src={name}&mp4",
                             "status": playlist.get("status")}
                    body = playlist.get("text") or ""
                    if body:
                        entry["playlist"] = body.splitlines()[:4]
                    report["tried"].append(entry)
                continue
            version = await _get(http, f"{base}/api/version", text=True)
            if version.get("status") == 200:
                report["tried"].append({"url": f"{base}/api/version",
                                        "status": 200,
                                        "body": (version.get("text") or "")[:60]})
            else:
                report["tried"].append({"url": base,
                                        "status": answer.get("status", -1)})
    return report


async def _get(http: httpx.AsyncClient, url: str, *, text: bool = False) -> dict[str, Any]:
    try:
        response = await http.get(url)
    except Exception as err:  # noqa: BLE001 - a port that is not there
        return {"status": -1, "error": type(err).__name__}
    result: dict[str, Any] = {"status": response.status_code}
    if text:
        result["text"] = response.text[:400]
    else:
        try:
            result["json"] = response.json()
        except ValueError:
            result["json"] = None
    return result
