"""Tests for the aiohttp Ingress web UI and REST API."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from app.cast_server import CastV2Server
from app.config import AddonConfig, PersistentState
from app.ha_sonos import SpeakerInfo
from app.tls_auth import load_credentials
from app.web_ui import create_web_app


class FakeHAForWeb:
    def __init__(self) -> None:
        self.configured = True
        self.last_play: tuple[str, str] | None = None
        self.speaker = SpeakerInfo(
            entity_id="media_player.living_room",
            friendly_name="Living Room",
            state="idle",
            volume_level=0.5,
            is_volume_muted=False,
            source_hint="music_assistant",
        )

    async def list_speakers(self) -> list[SpeakerInfo]:
        return [self.speaker]

    async def get_speaker_state(self, entity_id: str) -> SpeakerInfo | None:
        return self.speaker if entity_id == self.speaker.entity_id else None

    async def play_media(
        self,
        entity_id: str,
        content_id: str,
        content_type: str | None = None,
        title: str | None = None,
        thumb: str | None = None,
    ) -> None:
        self.last_play = (entity_id, content_id)

    async def media_stop(self, entity_id: str) -> None:
        self.speaker.state = "idle"


class TestWebUI(unittest.IsolatedAsyncioTestCase):
    async def test_speaker_selection_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = AddonConfig(data_dir=data_dir)
            state = PersistentState(data_dir)
            creds = load_credentials("", "", "", True, data_dir, cfg.device_name)
            ha = FakeHAForWeb()
            cast = CastV2Server(creds, ha, lambda: state.target_entity_id, port=0)  # type: ignore[arg-type]
            app = create_web_app(cfg, state, creds, ha, cast, mdns=None)  # type: ignore[arg-type]

            async with TestClient(TestServer(app)) as client:
                idx = await client.get("/")
                self.assertEqual(idx.status, 200)
                body = await idx.text()
                # Confirm Ingress-safe relative fetch URLs (no leading slash)
                self.assertIn('fetch("api/status")', body)
                self.assertIn('fetch("api/speakers")', body)

                sp = await client.get("/api/speakers")
                self.assertEqual(sp.status, 200)
                sp_json = await sp.json()
                self.assertEqual(len(sp_json["speakers"]), 1)

                bad = await client.post("/api/target", json={"entity_id": "light.kitchen"})
                self.assertEqual(bad.status, 400)

                ok = await client.post(
                    "/api/target",
                    json={"entity_id": "media_player.living_room"},
                )
                self.assertEqual(ok.status, 200)
                self.assertEqual(state.target_entity_id, "media_player.living_room")

                play = await client.post(
                    "/api/test-stream",
                    json={"url": "https://example.com/test.mp3", "title": "Test"},
                )
                self.assertEqual(play.status, 200)
                self.assertEqual(ha.last_play, ("media_player.living_room", "https://example.com/test.mp3"))

                # Confirm persistence across reload
                reloaded = PersistentState(data_dir)
                self.assertEqual(reloaded.target_entity_id, "media_player.living_room")


if __name__ == "__main__":
    unittest.main()
