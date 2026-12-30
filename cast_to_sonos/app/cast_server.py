"""Asyncio TLS CastV2 receiver server forwarding media playback to Home Assistant/Sonos."""

from __future__ import annotations

import asyncio
import collections
import datetime
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .cast_proto import (
    APP_ID_DEFAULT_MEDIA_RECEIVER,
    NS_CONNECTION,
    NS_DEVICE_AUTH,
    NS_HEARTBEAT,
    NS_MEDIA,
    NS_RECEIVER,
    AuthError,
    AuthErrorType,
    CastMessage,
    DeviceAuthMessage,
    read_cast_message,
    write_cast_message,
)
from .ha_sonos import HomeAssistantSonosBridge, SpeakerInfo
from .tls_auth import CastCredentials

LOGGER = logging.getLogger(__name__)

RECEIVER_ID = "receiver-0"
SUPPORTED_APP_IDS = {APP_ID_DEFAULT_MEDIA_RECEIVER}


@dataclass
class CastSession:
    app_id: str
    display_name: str
    session_id: str
    transport_id: str
    media_session_id: int = 1
    current_content_id: str | None = None
    current_content_type: str | None = None
    current_title: str | None = None
    current_thumb: str | None = None
    player_state: str = "IDLE"


@dataclass
class ClientConnection:
    peer: str
    writer: asyncio.StreamWriter
    connected_destinations: set[str] = field(default_factory=set)
    sender_id: str = "sender-0"


def _map_ha_state_to_cast(ha_state: str | None, fallback: str) -> str:
    if not ha_state:
        return fallback
    st = ha_state.lower()
    if st == "playing":
        return "PLAYING"
    if st == "paused":
        return "PAUSED"
    if st == "buffering":
        return "BUFFERING"
    if st in ("idle", "off", "standby"):
        return "IDLE"
    return fallback


class CastV2Server:
    """Implements CastV2 control, auth, heartbeat, and Default Media Receiver forwarding."""

    def __init__(
        self,
        credentials: CastCredentials,
        ha_bridge: HomeAssistantSonosBridge,
        get_target_entity: Callable[[], str],
        port: int = 8009,
        host: str = "0.0.0.0",
    ) -> None:
        self._credentials = credentials
        self._ha = ha_bridge
        self._get_target_entity = get_target_entity
        self._port = port
        self._host = host
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[ClientConnection] = set()
        self._active_session: CastSession | None = None
        self._events: collections.deque[dict[str, str]] = collections.deque(maxlen=150)
        self._next_media_session_id = 1
        self._bound_port = port

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def active_clients(self) -> int:
        return len(self._clients)

    @property
    def active_session(self) -> dict[str, Any] | None:
        s = self._active_session
        if s is None:
            return None
        return {
            "app_id": s.app_id,
            "display_name": s.display_name,
            "session_id": s.session_id,
            "transport_id": s.transport_id,
            "player_state": s.player_state,
            "current_content_id": s.current_content_id,
            "current_title": s.current_title,
            "current_thumb": s.current_thumb,
        }

    def get_events(self) -> list[dict[str, str]]:
        return list(self._events)

    def record_event(self, level: str, message: str) -> None:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
        self._events.append({"time": ts, "level": level, "message": message})
        log_fn = getattr(LOGGER, level, LOGGER.info)
        log_fn("%s", message)

    async def start(self) -> None:
        ssl_ctx = self._credentials.create_ssl_context()
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._host,
            port=self._port,
            ssl=ssl_ctx,
        )
        sockets = self._server.sockets or []
        if sockets:
            self._bound_port = sockets[0].getsockname()[1]
        self.record_event(
            "info",
            f"CastV2 TLS server listening on {self._host}:{self._bound_port} (cert mode: {self._credentials.mode})",
        )

    async def stop(self) -> None:
        for client in list(self._clients):
            client.writer.close()
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            self.record_event("info", "CastV2 server stopped")

    async def _send(self, client: ClientConnection, msg: CastMessage) -> None:
        if client.writer.is_closing():
            return
        write_cast_message(client.writer, msg)
        await client.writer.drain()

    async def _broadcast_receiver_status(self, request_id: int = 0) -> None:
        payload = await self._build_receiver_status(request_id)
        for client in list(self._clients):
            msg = CastMessage.make_json(RECEIVER_ID, client.sender_id, NS_RECEIVER, payload)
            try:
                await self._send(client, msg)
            except OSError:
                LOGGER.debug("Failed broadcasting RECEIVER_STATUS to %s", client.peer)

    async def _broadcast_media_status(self, request_id: int = 0) -> None:
        session = self._active_session
        if session is None:
            return
        payload = await self._build_media_status(session, request_id)
        for client in list(self._clients):
            if session.transport_id in client.connected_destinations or "*" in client.connected_destinations:
                msg = CastMessage.make_json(session.transport_id, client.sender_id, NS_MEDIA, payload)
                try:
                    await self._send(client, msg)
                except OSError:
                    LOGGER.debug("Failed broadcasting MEDIA_STATUS to %s", client.peer)

    async def _get_target_state(self) -> SpeakerInfo | None:
        entity_id = self._get_target_entity()
        if not entity_id or not self._ha.configured:
            return None
        try:
            return await self._ha.get_speaker_state(entity_id)
        except Exception as exc:
            LOGGER.warning("Could not fetch target speaker state (%s): %s", entity_id, exc)
            return None

    async def _build_receiver_status(self, request_id: int = 0) -> dict[str, Any]:
        speaker = await self._get_target_state()
        volume = {
            "level": round(speaker.volume_level, 3) if speaker else 0.5,
            "muted": speaker.is_volume_muted if speaker else False,
            "controlType": "attenuation",
            "stepInterval": 0.05,
        }
        status: dict[str, Any] = {
            "isActiveInput": True,
            "isStandBy": False,
            "volume": volume,
        }
        if self._active_session is not None:
            s = self._active_session
            status["applications"] = [
                {
                    "appId": s.app_id,
                    "displayName": s.display_name,
                    "isIdleScreen": False,
                    "launchedFromCloud": False,
                    "namespaces": [
                        {"name": NS_CONNECTION},
                        {"name": NS_MEDIA},
                    ],
                    "sessionId": s.session_id,
                    "statusText": s.current_title or "Ready to Cast",
                    "transportId": s.transport_id,
                }
            ]
        return {"requestId": request_id, "type": "RECEIVER_STATUS", "status": status}

    async def _build_media_status(self, session: CastSession, request_id: int = 0) -> dict[str, Any]:
        speaker = await self._get_target_state()
        player_state = _map_ha_state_to_cast(speaker.state if speaker else None, session.player_state)
        session.player_state = player_state

        item: dict[str, Any] = {
            "mediaSessionId": session.media_session_id,
            "playbackRate": 1,
            "playerState": player_state,
            "currentTime": float(speaker.media_position or 0.0) if speaker else 0.0,
            "supportedMediaCommands": 15,  # pause | seek | stream_volume | stream_mute
            "volume": {
                "level": round(speaker.volume_level, 3) if speaker else 0.5,
                "muted": speaker.is_volume_muted if speaker else False,
            },
        }
        if session.current_content_id:
            media_obj: dict[str, Any] = {
                "contentId": session.current_content_id,
                "contentType": session.current_content_type or "audio/mpeg",
                "streamType": "BUFFERED",
            }
            if session.current_title:
                media_obj["metadata"] = {
                    "metadataType": 3,
                    "title": session.current_title,
                }
                if session.current_thumb:
                    media_obj["metadata"]["images"] = [{"url": session.current_thumb}]
            if speaker and speaker.media_duration:
                media_obj["duration"] = speaker.media_duration
            item["media"] = media_obj

        status_list = [item] if session.current_content_id or player_state != "IDLE" else []
        return {"requestId": request_id, "type": "MEDIA_STATUS", "status": status_list}

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer_info = writer.get_extra_info("peername")
        peer = f"{peer_info[0]}:{peer_info[1]}" if peer_info else "unknown"
        client = ClientConnection(peer=peer, writer=writer)
        self._clients.add(client)
        self.record_event("info", f"Cast sender connected: {peer}")

        try:
            while True:
                msg = await read_cast_message(reader)
                if msg is None:
                    break
                if msg.source_id:
                    client.sender_id = msg.source_id
                await self._dispatch(client, msg)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            self.record_event("warning", f"Cast client {peer} error: {exc}")
        finally:
            self._clients.discard(client)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            self.record_event("info", f"Cast sender disconnected: {peer}")

    async def _dispatch(self, client: ClientConnection, msg: CastMessage) -> None:
        ns = msg.namespace
        if ns == NS_DEVICE_AUTH:
            await self._handle_device_auth(client, msg)
        elif ns == NS_HEARTBEAT:
            await self._handle_heartbeat(client, msg)
        elif ns == NS_CONNECTION:
            await self._handle_connection(client, msg)
        elif ns == NS_RECEIVER:
            await self._handle_receiver(client, msg)
        elif ns == NS_MEDIA:
            await self._handle_media(client, msg)
        else:
            LOGGER.debug("Ignoring unhandled namespace %s from %s", ns, client.peer)

    async def _handle_device_auth(self, client: ClientConnection, msg: CastMessage) -> None:
        try:
            if msg.payload_binary is None:
                raise ValueError("Missing binary payload in DeviceAuthMessage")
            auth_msg = DeviceAuthMessage.decode(msg.payload_binary)
            if auth_msg.challenge is None:
                raise ValueError("DeviceAuthMessage did not contain an AuthChallenge")
            response = self._credentials.sign_challenge(auth_msg.challenge)
            reply_proto = DeviceAuthMessage(response=response).encode()
            self.record_event(
                "info",
                f"DeviceAuth challenge signed for {client.peer} (mode={self._credentials.mode})",
            )
        except Exception as exc:
            self.record_event("error", f"DeviceAuth error for {client.peer}: {exc}")
            reply_proto = DeviceAuthMessage(
                error=AuthError(error_type=AuthErrorType.INTERNAL_ERROR)
            ).encode()

        reply = CastMessage.make_binary(msg.destination_id, msg.source_id, NS_DEVICE_AUTH, reply_proto)
        await self._send(client, reply)

    async def _handle_heartbeat(self, client: ClientConnection, msg: CastMessage) -> None:
        data = msg.parse_json()
        if data.get("type") == "PING":
            pong = CastMessage.make_json(msg.destination_id, msg.source_id, NS_HEARTBEAT, {"type": "PONG"})
            await self._send(client, pong)

    async def _handle_connection(self, client: ClientConnection, msg: CastMessage) -> None:
        data = msg.parse_json()
        msg_type = data.get("type")
        if msg_type == "CONNECT":
            client.connected_destinations.add(msg.destination_id)
        elif msg_type == "CLOSE":
            client.connected_destinations.discard(msg.destination_id)

    async def _handle_receiver(self, client: ClientConnection, msg: CastMessage) -> None:
        data = msg.parse_json()
        msg_type = data.get("type")
        request_id = int(data.get("requestId", 0))

        if msg_type == "GET_STATUS":
            status = await self._build_receiver_status(request_id)
            await self._send(client, CastMessage.make_json(RECEIVER_ID, msg.source_id, NS_RECEIVER, status))

        elif msg_type == "GET_APP_AVAILABILITY":
            app_ids = data.get("appId") or []
            availability = {
                aid: ("APP_AVAILABLE" if aid in SUPPORTED_APP_IDS else "APP_UNAVAILABLE")
                for aid in app_ids
            }
            reply = {
                "requestId": request_id,
                "responseType": "GET_APP_AVAILABILITY",
                "availability": availability,
            }
            await self._send(client, CastMessage.make_json(RECEIVER_ID, msg.source_id, NS_RECEIVER, reply))

        elif msg_type == "LAUNCH":
            app_id = str(data.get("appId") or "")
            if app_id not in SUPPORTED_APP_IDS:
                self.record_event(
                    "warning",
                    f"Unsupported Cast appId requested: {app_id} (only Default Media Receiver {APP_ID_DEFAULT_MEDIA_RECEIVER} forwards URLs to Sonos)",
                )
                reply = {
                    "requestId": request_id,
                    "type": "LAUNCH_ERROR",
                    "reason": "NOT_FOUND",
                }
                await self._send(client, CastMessage.make_json(RECEIVER_ID, msg.source_id, NS_RECEIVER, reply))
                return

            session_id = str(uuid.uuid4())
            self._next_media_session_id += 1
            self._active_session = CastSession(
                app_id=app_id,
                display_name="Cast-to-Sonos Receiver",
                session_id=session_id,
                transport_id=session_id,
                media_session_id=self._next_media_session_id,
            )
            self.record_event("info", f"Launched Default Media Receiver session {session_id[:8]}")
            await self._broadcast_receiver_status(request_id)

        elif msg_type == "STOP":
            entity_id = self._get_target_entity()
            if entity_id and self._ha.configured:
                try:
                    await self._ha.media_stop(entity_id)
                except Exception as exc:
                    self.record_event("error", f"Failed stopping {entity_id}: {exc}")
            self._active_session = None
            self.record_event("info", "Cast receiver session stopped")
            await self._broadcast_receiver_status(request_id)

        elif msg_type == "SET_VOLUME":
            entity_id = self._get_target_entity()
            volume = data.get("volume") or {}
            if not entity_id:
                self.record_event("warning", "SET_VOLUME ignored: no target speaker selected")
                return
            try:
                if "level" in volume and volume["level"] is not None:
                    await self._ha.set_volume(entity_id, float(volume["level"]))
                if "muted" in volume and volume["muted"] is not None:
                    await self._ha.set_mute(entity_id, bool(volume["muted"]))
            except Exception as exc:
                self.record_event("error", f"SET_VOLUME failed on {entity_id}: {exc}")
            await self._broadcast_receiver_status(request_id)

    async def _handle_media(self, client: ClientConnection, msg: CastMessage) -> None:
        data = msg.parse_json()
        msg_type = data.get("type")
        request_id = int(data.get("requestId", 0))
        session = self._active_session

        if session is None:
            session_id = msg.destination_id if msg.destination_id != RECEIVER_ID else str(uuid.uuid4())
            self._active_session = session = CastSession(
                app_id=APP_ID_DEFAULT_MEDIA_RECEIVER,
                display_name="Cast-to-Sonos Receiver",
                session_id=session_id,
                transport_id=session_id,
                media_session_id=self._next_media_session_id,
            )

        entity_id = self._get_target_entity()

        if msg_type == "GET_STATUS":
            status = await self._build_media_status(session, request_id)
            await self._send(client, CastMessage.make_json(msg.destination_id, msg.source_id, NS_MEDIA, status))
            return

        if msg_type == "LOAD":
            media = data.get("media") or {}
            content_id = str(media.get("contentId") or "").strip()
            content_type = media.get("contentType")
            metadata = media.get("metadata") or {}
            title = metadata.get("title")
            images = metadata.get("images") or []
            thumb = images[0].get("url") if images and isinstance(images[0], dict) else None

            if not content_id.startswith(("http://", "https://")):
                self.record_event(
                    "warning",
                    f"Cast LOAD ignored non-HTTP contentId={content_id!r} (DRM or proprietary payload cannot be forwarded to Sonos)",
                )
                reply = {
                    "requestId": request_id,
                    "type": "LOAD_FAILED",
                    "detailedErrorCode": 104,
                }
                await self._send(client, CastMessage.make_json(msg.destination_id, msg.source_id, NS_MEDIA, reply))
                return

            if not entity_id:
                self.record_event("error", "Cast LOAD failed: no target Sonos speaker selected in UI")
                reply = {"requestId": request_id, "type": "LOAD_FAILED"}
                await self._send(client, CastMessage.make_json(msg.destination_id, msg.source_id, NS_MEDIA, reply))
                return

            try:
                await self._ha.play_media(
                    entity_id=entity_id,
                    content_id=content_id,
                    content_type=content_type,
                    title=title,
                    thumb=thumb,
                )
                session.current_content_id = content_id
                session.current_content_type = content_type or "audio/mpeg"
                session.current_title = title or content_id
                session.current_thumb = thumb
                session.player_state = "PLAYING"
                self.record_event("info", f"Forwarded stream to {entity_id}: {session.current_title}")
            except Exception as exc:
                self.record_event("error", f"Failed forwarding stream to {entity_id}: {exc}")
                reply = {"requestId": request_id, "type": "LOAD_FAILED"}
                await self._send(client, CastMessage.make_json(msg.destination_id, msg.source_id, NS_MEDIA, reply))
                return

            await self._broadcast_media_status(request_id)
            await self._broadcast_receiver_status(0)
            return

        if not entity_id:
            self.record_event("warning", f"Media command {msg_type} ignored: no target speaker selected")
            return

        try:
            if msg_type == "PLAY":
                await self._ha.media_play(entity_id)
                session.player_state = "PLAYING"
                self.record_event("info", f"PLAY -> {entity_id}")
            elif msg_type == "PAUSE":
                await self._ha.media_pause(entity_id)
                session.player_state = "PAUSED"
                self.record_event("info", f"PAUSE -> {entity_id}")
            elif msg_type == "STOP":
                await self._ha.media_stop(entity_id)
                session.player_state = "IDLE"
                session.current_content_id = None
                self.record_event("info", f"STOP -> {entity_id}")
            elif msg_type == "SEEK":
                pos = float(data.get("currentTime", 0.0))
                await self._ha.media_seek(entity_id, pos)
                self.record_event("info", f"SEEK {pos:.1f}s -> {entity_id}")
        except Exception as exc:
            self.record_event("error", f"Media command {msg_type} failed on {entity_id}: {exc}")

        await self._broadcast_media_status(request_id)
