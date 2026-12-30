"""aiohttp Ingress web UI and REST API for Cast-to-Sonos Sink."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from .cast_server import CastV2Server
from .config import AddonConfig, PersistentState
from .ha_sonos import HomeAssistantSonosBridge
from .mdns import CastMdnsAdvertiser
from .tls_auth import CastCredentials

LOGGER = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).parent / "templates" / "index.html"


def create_web_app(
    config: AddonConfig,
    state: PersistentState,
    credentials: CastCredentials,
    ha_bridge: HomeAssistantSonosBridge,
    cast_server: CastV2Server,
    mdns: CastMdnsAdvertiser | None = None,
) -> web.Application:
    """Create the aiohttp Application serving the Ingress UI and JSON API."""
    app = web.Application()

    async def handle_index(_request: web.Request) -> web.Response:
        html = TEMPLATE_PATH.read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html")

    async def handle_status(_request: web.Request) -> web.Response:
        target_id = state.target_entity_id
        target_state: dict[str, Any] | None = None
        ha_error: str | None = None
        if target_id and ha_bridge.configured:
            try:
                info = await ha_bridge.get_speaker_state(target_id)
                if info is not None:
                    target_state = info.to_dict()
            except Exception as exc:
                ha_error = str(exc)

        return web.json_response(
            {
                "device_name": config.device_name,
                "model_name": config.model_name,
                "device_id": state.device_id,
                "cast_port": cast_server.bound_port,
                "cast_running": cast_server.running,
                "active_clients": cast_server.active_clients,
                "active_session": cast_server.active_session,
                "mdns_running": bool(mdns and mdns.running),
                "mdns_ip": mdns.advertised_ip if mdns else None,
                "ha_configured": ha_bridge.configured,
                "ha_error": ha_error,
                "target_entity_id": target_id,
                "target_state": target_state,
                "cert": {
                    "mode": credentials.mode,
                    "common_name": credentials.common_name,
                    "issuer": credentials.issuer,
                    "not_after": credentials.not_after,
                    "intermediates": len(credentials.intermediate_ders),
                },
                "events": cast_server.get_events(),
            }
        )

    async def handle_speakers(_request: web.Request) -> web.Response:
        if not ha_bridge.configured:
            return web.json_response(
                {
                    "speakers": [],
                    "target_entity_id": state.target_entity_id,
                    "error": "SUPERVISOR_TOKEN is not configured; cannot query Home Assistant speakers.",
                }
            )
        try:
            speakers = await ha_bridge.list_speakers()
            return web.json_response(
                {
                    "speakers": [s.to_dict() for s in speakers],
                    "target_entity_id": state.target_entity_id,
                }
            )
        except Exception as exc:
            LOGGER.warning("Failed listing Home Assistant speakers: %s", exc)
            return web.json_response(
                {
                    "speakers": [],
                    "target_entity_id": state.target_entity_id,
                    "error": str(exc),
                },
                status=502,
            )

    async def handle_set_target(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        entity_id = str(body.get("entity_id") or "").strip()
        if entity_id and not entity_id.startswith("media_player."):
            return web.json_response(
                {"error": "entity_id must start with 'media_player.'"},
                status=400,
            )

        state.target_entity_id = entity_id
        cast_server.record_event(
            "info",
            f"Target speaker set to {entity_id or '(none)'}",
        )
        return web.json_response({"target_entity_id": state.target_entity_id})

    async def handle_test_stream(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        url = str(body.get("url") or "").strip()
        title = str(body.get("title") or "Test Stream").strip()
        entity_id = str(body.get("entity_id") or state.target_entity_id).strip()

        if not url.startswith(("http://", "https://")):
            return web.json_response({"error": "Stream URL must start with http:// or https://"}, status=400)
        if not entity_id:
            return web.json_response({"error": "No target speaker selected"}, status=400)
        if not ha_bridge.configured:
            return web.json_response({"error": "SUPERVISOR_TOKEN is not configured"}, status=503)

        try:
            await ha_bridge.play_media(
                entity_id=entity_id,
                content_id=url,
                content_type="audio/mpeg",
                title=title,
            )
            cast_server.record_event("info", f"Test stream sent to {entity_id}: {url}")
            return web.json_response({"ok": True, "entity_id": entity_id, "url": url})
        except Exception as exc:
            cast_server.record_event("error", f"Test stream failed on {entity_id}: {exc}")
            return web.json_response({"error": str(exc)}, status=502)

    async def handle_stop(request: web.Request) -> web.Response:
        entity_id = state.target_entity_id
        if not entity_id:
            return web.json_response({"error": "No target speaker selected"}, status=400)
        if not ha_bridge.configured:
            return web.json_response({"error": "SUPERVISOR_TOKEN is not configured"}, status=503)
        try:
            await ha_bridge.media_stop(entity_id)
            cast_server.record_event("info", f"Manual STOP -> {entity_id}")
            return web.json_response({"ok": True, "entity_id": entity_id})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=502)

    app.add_routes(
        [
            web.get("/", handle_index),
            web.get("/api/status", handle_status),
            web.get("/api/speakers", handle_speakers),
            web.post("/api/target", handle_set_target),
            web.post("/api/test-stream", handle_test_stream),
            web.post("/api/stop", handle_stop),
        ]
    )
    return app
