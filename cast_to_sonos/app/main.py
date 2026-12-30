"""Application entrypoint for Cast-to-Sonos Home Assistant add-on."""

from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web

from .cast_server import CastV2Server
from .config import AddonConfig, PersistentState
from .ha_sonos import HomeAssistantSonosBridge
from .mdns import CastMdnsAdvertiser
from .tls_auth import load_credentials
from .web_ui import create_web_app

LOGGER = logging.getLogger("cast_to_sonos")


async def run() -> None:
    config = AddonConfig.load()
    level = getattr(logging, config.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    state = PersistentState(config.data_dir, default_entity_id=config.default_entity_id)
    credentials = load_credentials(
        cert_path_str=config.cert_path,
        key_path_str=config.key_path,
        ca_chain_path_str=config.ca_chain_path,
        allow_self_signed_dev_cert=config.allow_self_signed_dev_cert,
        data_dir=config.data_dir,
        device_name=config.device_name,
    )

    ha_bridge = HomeAssistantSonosBridge(config.supervisor_url, config.supervisor_token)
    await ha_bridge.start()

    if not ha_bridge.configured:
        LOGGER.warning("SUPERVISOR_TOKEN not set; Home Assistant speaker control is disabled.")

    cast_server = CastV2Server(
        credentials=credentials,
        ha_bridge=ha_bridge,
        get_target_entity=lambda: state.target_entity_id,
        port=config.cast_port,
    )
    await cast_server.start()

    mdns = CastMdnsAdvertiser(
        device_id=state.device_id,
        device_name=config.device_name,
        model_name=config.model_name,
        port=cast_server.bound_port,
    )
    try:
        await mdns.start()
    except Exception as exc:
        LOGGER.warning("mDNS advertisement failed (continuing without discovery): %s", exc)

    app = create_web_app(
        config=config,
        state=state,
        credentials=credentials,
        ha_bridge=ha_bridge,
        cast_server=cast_server,
        mdns=mdns,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=config.ingress_port)
    await site.start()
    LOGGER.info("Ingress web UI listening on 0.0.0.0:%d", config.ingress_port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        LOGGER.info("Shutting down Cast-to-Sonos Sink...")
        await runner.cleanup()
        await mdns.stop()
        await cast_server.stop()
        await ha_bridge.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
