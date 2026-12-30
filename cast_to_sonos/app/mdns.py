"""mDNS advertisement for _googlecast._tcp.local. using zeroconf."""

from __future__ import annotations

import logging
import re
import socket
from zeroconf import ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

LOGGER = logging.getLogger(__name__)


def _detect_local_ipv4() -> str:
    """Detect the primary LAN IPv4 address without sending network traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _sanitize_instance_name(model_name: str, device_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", model_name).strip("-") or "Cast-Audio-Sink"
    return f"{slug}-{device_id}"


class CastMdnsAdvertiser:
    """Publishes this Cast-to-Sonos sink as a Google Cast audio receiver over mDNS."""

    def __init__(
        self,
        device_id: str,
        device_name: str,
        model_name: str,
        port: int,
        bind_ip: str | None = None,
    ) -> None:
        self._device_id = device_id
        self._device_name = device_name
        self._model_name = model_name
        self._port = port
        self._ip = bind_ip or _detect_local_ipv4()
        self._aiozc: AsyncZeroconf | None = None
        self._info: ServiceInfo | None = None

    @property
    def advertised_ip(self) -> str:
        return self._ip

    @property
    def running(self) -> bool:
        return self._aiozc is not None and self._info is not None

    async def start(self) -> None:
        instance = _sanitize_instance_name(self._model_name, self._device_id)
        service_type = "_googlecast._tcp.local."
        service_name = f"{instance}.{service_type}"
        server_host = f"{self._device_id}.local."

        # ca=2052 flags an audio-capable Cast receiver (no video output)
        properties = {
            "id": self._device_id,
            "cd": self._device_id.upper(),
            "rm": "",
            "ve": "05",
            "md": self._model_name,
            "ic": "/setup/icon.png",
            "fn": self._device_name,
            "ca": "2052",
            "st": "0",
            "bs": "FA8FCA000000",
            "nf": "1",
            "rs": "",
        }

        self._info = ServiceInfo(
            type_=service_type,
            name=service_name,
            addresses=[socket.inet_aton(self._ip)],
            port=self._port,
            properties=properties,
            server=server_host,
        )
        self._aiozc = AsyncZeroconf()
        await self._aiozc.async_register_service(self._info)
        LOGGER.info(
            "mDNS advertising %s as '%s' on %s:%d",
            service_name,
            self._device_name,
            self._ip,
            self._port,
        )

    async def stop(self) -> None:
        if self._aiozc is not None and self._info is not None:
            try:
                await self._aiozc.async_unregister_service(self._info)
            except Exception:  # pragma: no cover - best-effort cleanup
                LOGGER.debug("Ignoring error during mDNS unregister", exc_info=True)
        if self._aiozc is not None:
            await self._aiozc.async_close()
        self._aiozc = None
        self._info = None
