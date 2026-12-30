"""End-to-end async TLS CastV2 server tests using a fake Home Assistant bridge."""

from __future__ import annotations

import asyncio
import ssl
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.cast_proto import (
    APP_ID_DEFAULT_MEDIA_RECEIVER,
    NS_CONNECTION,
    NS_DEVICE_AUTH,
    NS_HEARTBEAT,
    NS_MEDIA,
    NS_RECEIVER,
    AuthChallenge,
    CastMessage,
    DeviceAuthMessage,
    HashAlgorithm,
    read_cast_message,
    write_cast_message,
)
from app.cast_server import CastV2Server
from app.ha_sonos import SpeakerInfo
from app.tls_auth import load_credentials


class FakeHABridge:
    def __init__(self) -> None:
        self.configured = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.state = SpeakerInfo(
            entity_id="media_player.living_room",
            friendly_name="Living Room",
            state="idle",
            volume_level=0.4,
            is_volume_muted=False,
            source_hint="music_assistant",
        )

    async def get_speaker_state(self, entity_id: str) -> SpeakerInfo | None:
        return self.state if entity_id == self.state.entity_id else None

    async def play_media(
        self,
        entity_id: str,
        content_id: str,
        content_type: str | None = None,
        title: str | None = None,
        thumb: str | None = None,
    ) -> None:
        self.calls.append(
            ("play_media", {"entity_id": entity_id, "content_id": content_id, "title": title})
        )
        self.state.state = "playing"
        self.state.media_title = title
        self.state.media_content_id = content_id

    async def media_play(self, entity_id: str) -> None:
        self.calls.append(("media_play", {"entity_id": entity_id}))
        self.state.state = "playing"

    async def media_pause(self, entity_id: str) -> None:
        self.calls.append(("media_pause", {"entity_id": entity_id}))
        self.state.state = "paused"

    async def media_stop(self, entity_id: str) -> None:
        self.calls.append(("media_stop", {"entity_id": entity_id}))
        self.state.state = "idle"

    async def media_seek(self, entity_id: str, position: float) -> None:
        self.calls.append(("media_seek", {"entity_id": entity_id, "position": position}))
        self.state.media_position = position

    async def set_volume(self, entity_id: str, level: float) -> None:
        self.calls.append(("set_volume", {"entity_id": entity_id, "level": level}))
        self.state.volume_level = level

    async def set_mute(self, entity_id: str, muted: bool) -> None:
        self.calls.append(("set_mute", {"entity_id": entity_id, "muted": muted}))
        self.state.is_volume_muted = muted


class TestCastV2Server(unittest.IsolatedAsyncioTestCase):
    async def test_full_cast_session_forwards_to_sonos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = load_credentials("", "", "", True, Path(tmp), "Test Sink")
            ha = FakeHABridge()
            server = CastV2Server(
                credentials=creds,
                ha_bridge=ha,  # type: ignore[arg-type]
                get_target_entity=lambda: "media_player.living_room",
                port=0,
                host="127.0.0.1",
            )
            await server.start()
            try:
                client_ssl = ssl.create_default_context()
                client_ssl.check_hostname = False
                client_ssl.verify_mode = ssl.CERT_NONE
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", server.bound_port, ssl=client_ssl
                )

                # DeviceAuth
                nonce = b"abcdefghijklmnop"
                auth_req = DeviceAuthMessage(
                    challenge=AuthChallenge(sender_nonce=nonce, hash_algorithm=HashAlgorithm.SHA256)
                ).encode()
                write_cast_message(
                    writer, CastMessage.make_binary("sender-1", "receiver-0", NS_DEVICE_AUTH, auth_req)
                )
                await writer.drain()
                auth_reply = await read_cast_message(reader)
                assert auth_reply and auth_reply.payload_binary
                decoded = DeviceAuthMessage.decode(auth_reply.payload_binary)
                assert decoded.response is not None
                self.assertEqual(decoded.response.sender_nonce, nonce)

                # Connect + Heartbeat
                write_cast_message(
                    writer, CastMessage.make_json("sender-1", "receiver-0", NS_CONNECTION, {"type": "CONNECT"})
                )
                write_cast_message(
                    writer, CastMessage.make_json("sender-1", "receiver-0", NS_HEARTBEAT, {"type": "PING"})
                )
                await writer.drain()
                pong = await read_cast_message(reader)
                assert pong is not None
                self.assertEqual(pong.parse_json()["type"], "PONG")

                # Launch Default Media Receiver
                write_cast_message(
                    writer,
                    CastMessage.make_json(
                        "sender-1",
                        "receiver-0",
                        NS_RECEIVER,
                        {"type": "LAUNCH", "requestId": 1, "appId": APP_ID_DEFAULT_MEDIA_RECEIVER},
                    ),
                )
                await writer.drain()
                rec_status = await read_cast_message(reader)
                assert rec_status is not None
                transport_id = rec_status.parse_json()["status"]["applications"][0]["transportId"]

                # Connect to media transport + LOAD
                write_cast_message(
                    writer, CastMessage.make_json("sender-1", transport_id, NS_CONNECTION, {"type": "CONNECT"})
                )
                write_cast_message(
                    writer,
                    CastMessage.make_json(
                        "sender-1",
                        transport_id,
                        NS_MEDIA,
                        {
                            "type": "LOAD",
                            "requestId": 2,
                            "media": {
                                "contentId": "https://example.com/song.mp3",
                                "contentType": "audio/mpeg",
                                "metadata": {"title": "Unit Test Song"},
                            },
                        },
                    ),
                )
                await writer.drain()
                media_status = await read_cast_message(reader)
                assert media_status is not None
                self.assertEqual(media_status.parse_json()["status"][0]["playerState"], "PLAYING")
                # Consume receiver status broadcast after LOAD
                await read_cast_message(reader)

                # PAUSE & SET_VOLUME
                write_cast_message(
                    writer, CastMessage.make_json("sender-1", transport_id, NS_MEDIA, {"type": "PAUSE", "requestId": 3})
                )
                await writer.drain()
                paused = await read_cast_message(reader)
                assert paused is not None
                self.assertEqual(paused.parse_json()["status"][0]["playerState"], "PAUSED")

                write_cast_message(
                    writer,
                    CastMessage.make_json(
                        "sender-1",
                        "receiver-0",
                        NS_RECEIVER,
                        {"type": "SET_VOLUME", "requestId": 4, "volume": {"level": 0.75, "muted": True}},
                    ),
                )
                await writer.drain()
                vol_reply = await read_cast_message(reader)
                assert vol_reply is not None
                self.assertAlmostEqual(vol_reply.parse_json()["status"]["volume"]["level"], 0.75, places=2)
                self.assertTrue(vol_reply.parse_json()["status"]["volume"]["muted"])

                writer.close()
                await writer.wait_closed()

                call_names = [c[0] for c in ha.calls]
                self.assertEqual(call_names, ["play_media", "media_pause", "set_volume", "set_mute"])
            finally:
                await server.stop()


if __name__ == "__main__":
    unittest.main()
