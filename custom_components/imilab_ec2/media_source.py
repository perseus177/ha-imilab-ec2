"""The SD cards of the gateways in the media browser.

camera > month > day > recording
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .card import SdCard
from .const import DOMAIN
from .go2rtc_manager import CardBusy, Go2rtcError

_LOGGER = logging.getLogger(__name__)

URL = f"/api/{DOMAIN}/card/{{slug}}/{{start}}.mp4"
MP4 = "video/mp4"


async def async_get_media_source(hass: HomeAssistant) -> Ec2MediaSource:
    return Ec2MediaSource(hass)


def _cards(hass: HomeAssistant) -> dict[str, tuple[str, SdCard]]:
    """The names and the cards by the slug of the camera."""
    found = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = getattr(entry, "runtime_data", None)
        if data is None:
            continue
        for slug, card in data.cards.items():
            # The gateway has the name people have given it in Mi Home.
            alone = len(data.cards) == 1
            name = entry.title if alone else data.coordinator.name_for(slug)
            found[slug] = (name, card)
    return found


def explain(err: Go2rtcError) -> str:
    """What to tell somebody who wants to see a recording."""
    if isinstance(err, CardBusy) and err.watched:
        return (
            "The camera is being watched live, and the gateway can't do both. "
            "Try again when that is over."
        )
    return f"The SD card could not be read: {err}"


def _local(start: int) -> datetime:
    return dt_util.as_local(datetime.fromtimestamp(start, tz=UTC))


class Ec2MediaSource(MediaSource):
    """Lists the recordings, and has them played."""

    name = "IMILAB EC2 SD card"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        slug, _, start = (item.identifier or "").partition("/")
        start = start.rpartition("/")[2]
        found = _cards(self.hass).get(slug)
        if found is None or not start.isdigit():
            raise Unresolvable(f"Unknown recording {item.identifier}")
        try:
            # Get it going here, where there is a way to say what is wrong.
            playback = await found[1].async_play(int(start))
            await playback.async_started()
        except Go2rtcError as err:
            raise Unresolvable(explain(err)) from err
        return PlayMedia(URL.format(slug=slug, start=start), MP4)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        cards = _cards(self.hass)
        if not item.identifier:
            return self._folder(
                None,
                self.name,
                [
                    self._folder(slug, name)
                    for slug, (name, _) in sorted(
                        cards.items(), key=lambda item: item[1][0]
                    )
                ],
            )

        slug, _, path = item.identifier.partition("/")
        if slug not in cards:
            raise BrowseError("Unknown camera")
        name, card = cards[slug]
        try:
            recordings = await card.async_list()
        except Go2rtcError as err:
            raise BrowseError(explain(err)) from err

        # `path` is empty, a month (2026-12) or a day (2026-12-30).
        newest_first = [(_local(start), start) for start in reversed(recordings)]
        if len(path) == len("2026-12-30"):
            children = [
                self._recording(f"{slug}/{path}/{start}", f"{moment:%H:%M:%S}")
                for moment, start in newest_first
                if f"{moment:%Y-%m-%d}" == path
            ]
        else:
            form = "%Y-%m-%d" if path else "%Y-%m"
            parts = dict.fromkeys(
                f"{moment:{form}}"
                for moment, _ in newest_first
                if f"{moment:%Y-%m}" == path or not path
            )
            children = [self._folder(f"{slug}/{part}", part) for part in parts]
        title = f"{name} {path}".strip()
        return self._folder(item.identifier, title, children)

    @staticmethod
    def _folder(
        identifier: str | None,
        title: str,
        children: list[BrowseMediaSource] | None = None,
    ) -> BrowseMediaSource:
        folder = BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=title,
            can_play=False,
            can_expand=True,
            children_media_class=MediaClass.DIRECTORY,
        )
        if children is not None:
            folder.children = children
            if children and children[0].can_play:
                folder.children_media_class = MediaClass.VIDEO
        return folder

    @staticmethod
    def _recording(identifier: str, title: str) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.VIDEO,
            media_content_type=MP4,
            title=title,
            can_play=True,
            can_expand=False,
        )


class CardView(HomeAssistantView):
    """Sends a recording while it is still coming from the card."""

    url = URL
    name = f"api:{DOMAIN}:card"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(
        self, request: web.Request, slug: str, start: str
    ) -> web.StreamResponse:
        found = _cards(self.hass).get(slug)
        if found is None or not start.isdigit():
            return web.Response(status=HTTPStatus.NOT_FOUND)
        try:
            playback = await found[1].async_play(int(start))
            await playback.async_started()
            if playback.done or _wants_part(request):
                # Apple's players insist on getting it in parts, and for that its
                # size has to be known.
                return _part(request, await playback.async_whole())
        except Go2rtcError as err:
            return web.Response(
                status=HTTPStatus.SERVICE_UNAVAILABLE, text=explain(err)
            )

        response = web.StreamResponse(
            headers={"Content-Type": MP4, "Cache-Control": "no-store"}
        )
        await response.prepare(request)
        try:
            async for chunk in playback.async_chunks():
                await response.write(chunk)
        except Go2rtcError as err:
            _LOGGER.debug("SD card: a recording was broken off: %s", err)
            if request.transport is not None:
                request.transport.close()  # so that it is not taken for the whole
            return response
        await response.write_eof()
        return response


def _wants_part(request: web.Request) -> bool:
    """Whether a player asks for a piece in the middle, or for a probe."""
    try:
        wanted = request.http_range
    except ValueError:
        return False
    return wanted.stop is not None or bool(wanted.start)


def _part(request: web.Request, data: bytes) -> web.Response:
    headers: dict[str, Any] = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    try:
        wanted = request.http_range
    except ValueError:
        wanted = slice(None)
    if wanted.start is None and wanted.stop is None:
        return web.Response(body=data, content_type=MP4, headers=headers)
    first, last, _ = wanted.indices(len(data))
    if first >= last:
        return web.Response(
            status=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{len(data)}"},
        )
    headers["Content-Range"] = f"bytes {first}-{last - 1}/{len(data)}"
    return web.Response(
        status=HTTPStatus.PARTIAL_CONTENT,
        body=data[first:last],
        content_type=MP4,
        headers=headers,
    )
