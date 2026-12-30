"""Home Assistant Core API bridge for controlling Sonos and Music Assistant players."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import aiohttp

LOGGER = logging.getLogger(__name__)


@dataclass
class SpeakerInfo:
    entity_id: str
    friendly_name: str
    state: str
    volume_level: float
    is_volume_muted: bool
    media_title: str | None = None
    media_artist: str | None = None
    media_content_id: str | None = None
    media_duration: float | None = None
    media_position: float | None = None
    source_hint: str = "other"  # "music_assistant", "sonos", or "other"

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "friendly_name": self.friendly_name,
            "state": self.state,
            "volume_level": self.volume_level,
            "is_volume_muted": self.is_volume_muted,
            "media_title": self.media_title,
            "media_artist": self.media_artist,
            "media_content_id": self.media_content_id,
            "media_duration": self.media_duration,
            "media_position": self.media_position,
            "source_hint": self.source_hint,
        }


def infer_media_content_type(content_type: str | None, content_id: str) -> str:
    """Map CastV2 MIME types to Home Assistant media_content_type values."""
    ct = (content_type or "").lower().strip()
    cid = content_id.lower()
    if ct.startswith("audio/") or cid.endswith((".mp3", ".flac", ".aac", ".m4a", ".ogg", ".wav")):
        return "music"
    if "mpegurl" in ct or cid.endswith((".m3u", ".m3u8", ".pls")):
        return "playlist"
    if ct.startswith("video/"):
        return "video"
    return ct if ct else "music"


def _guess_source_hint(entity_id: str, attrs: dict[str, Any]) -> str:
    """Best-effort grouping for the speaker dropdown without needing WS registry access."""
    if attrs.get("mass_player_type") or attrs.get("active_queue") is not None:
        return "music_assistant"
    if attrs.get("sonos_group") is not None or "sonos" in entity_id.lower():
        return "sonos"
    group_members = attrs.get("group_members")
    if isinstance(group_members, list) and attrs.get("device_class") == "speaker":
        return "sonos"
    return "other"


class HomeAssistantSonosBridge:
    """Async REST client for Home Assistant Core API via Supervisor proxy."""

    def __init__(self, base_url: str, token: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._session: aiohttp.ClientSession | None = None

    @property
    def configured(self) -> bool:
        return bool(self._token)

    async def start(self) -> None:
        if self._session is None:
            headers = {"Content-Type": "application/json"}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            timeout = aiohttp.ClientTimeout(total=10)
            self._session = aiohttp.ClientSession(headers=headers, timeout=timeout)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _require_session(self) -> aiohttp.ClientSession:
        if not self._token:
            raise RuntimeError("SUPERVISOR_TOKEN (or HA_TOKEN) is not configured")
        if self._session is None:
            raise RuntimeError("HomeAssistantSonosBridge not started")
        return self._session

    @staticmethod
    def _parse_speaker(raw: dict[str, Any]) -> SpeakerInfo:
        attrs = raw.get("attributes") or {}
        entity_id = str(raw.get("entity_id", ""))
        vol = attrs.get("volume_level")
        dur = attrs.get("media_duration")
        pos = attrs.get("media_position")
        return SpeakerInfo(
            entity_id=entity_id,
            friendly_name=str(attrs.get("friendly_name") or entity_id),
            state=str(raw.get("state") or "unknown"),
            volume_level=float(vol) if isinstance(vol, (int, float)) else 0.5,
            is_volume_muted=bool(attrs.get("is_volume_muted", False)),
            media_title=attrs.get("media_title"),
            media_artist=attrs.get("media_artist"),
            media_content_id=attrs.get("media_content_id"),
            media_duration=float(dur) if isinstance(dur, (int, float)) else None,
            media_position=float(pos) if isinstance(pos, (int, float)) else None,
            source_hint=_guess_source_hint(entity_id, attrs),
        )

    async def list_speakers(self) -> list[SpeakerInfo]:
        """List available media_player entities, prioritizing Music Assistant & Sonos."""
        session = self._require_session()
        async with session.get(f"{self._base_url}/states") as resp:
            resp.raise_for_status()
            states = await resp.json()

        speakers = [
            self._parse_speaker(item)
            for item in states
            if isinstance(item, dict) and str(item.get("entity_id", "")).startswith("media_player.")
        ]
        order = {"music_assistant": 0, "sonos": 1, "other": 2}
        speakers.sort(key=lambda s: (order.get(s.source_hint, 9), s.friendly_name.lower(), s.entity_id))
        return speakers

    async def get_speaker_state(self, entity_id: str) -> SpeakerInfo | None:
        """Fetch the current state of one media_player entity."""
        if not entity_id:
            return None
        session = self._require_session()
        async with session.get(f"{self._base_url}/states/{entity_id}") as resp:
            if resp.status == 404:
                return None
            resp.raise_for_status()
            data = await resp.json()
        return self._parse_speaker(data)

    async def call_service(self, domain: str, service: str, payload: dict[str, Any]) -> None:
        session = self._require_session()
        url = f"{self._base_url}/services/{domain}/{service}"
        LOGGER.debug("HA service call %s.%s: %s", domain, service, payload)
        async with session.post(url, json=payload) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise RuntimeError(f"HA service {domain}.{service} failed ({resp.status}): {body}")

    async def play_media(
        self,
        entity_id: str,
        content_id: str,
        content_type: str | None = None,
        title: str | None = None,
        thumb: str | None = None,
    ) -> None:
        ha_type = infer_media_content_type(content_type, content_id)
        payload: dict[str, Any] = {
            "entity_id": entity_id,
            "media_content_id": content_id,
            "media_content_type": ha_type,
        }
        extra: dict[str, str] = {}
        if title:
            extra["title"] = title
        if thumb:
            extra["thumb"] = thumb
        if extra:
            payload["extra"] = extra
        await self.call_service("media_player", "play_media", payload)

    async def media_play(self, entity_id: str) -> None:
        await self.call_service("media_player", "media_play", {"entity_id": entity_id})

    async def media_pause(self, entity_id: str) -> None:
        await self.call_service("media_player", "media_pause", {"entity_id": entity_id})

    async def media_stop(self, entity_id: str) -> None:
        await self.call_service("media_player", "media_stop", {"entity_id": entity_id})

    async def media_seek(self, entity_id: str, position: float) -> None:
        await self.call_service(
            "media_player",
            "media_seek",
            {"entity_id": entity_id, "seek_position": float(position)},
        )

    async def set_volume(self, entity_id: str, level: float) -> None:
        clamped = max(0.0, min(1.0, float(level)))
        await self.call_service(
            "media_player",
            "volume_set",
            {"entity_id": entity_id, "volume_level": clamped},
        )

    async def set_mute(self, entity_id: str, muted: bool) -> None:
        await self.call_service(
            "media_player",
            "volume_mute",
            {"entity_id": entity_id, "is_volume_muted": bool(muted)},
        )
