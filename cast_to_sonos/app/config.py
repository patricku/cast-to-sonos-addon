"""Configuration loading and persistent state for Cast-to-Sonos Sink."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _read_supervisor_token() -> str:
    for env_name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN", "HA_TOKEN"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val
    for path_str in (
        "/run/s6/container_environment/SUPERVISOR_TOKEN",
        "/run/s6/container_environment/HASSIO_TOKEN",
    ):
        token_file = Path(path_str)
        if token_file.is_file():
            try:
                val = token_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
            except OSError:
                pass
    return ""


@dataclass
class AddonConfig:
    """Typed runtime configuration populated from HA options.json and env vars."""

    device_name: str = "Sonos Cast Sink"
    model_name: str = "Cast Audio Sink"
    default_entity_id: str = ""
    cast_port: int = 8009
    ingress_port: int = 8099
    cert_path: str = ""
    key_path: str = ""
    ca_chain_path: str = ""
    allow_self_signed_dev_cert: bool = True
    log_level: str = "info"
    supervisor_url: str = "http://supervisor/core/api"
    supervisor_token: str = ""
    data_dir: Path = field(default_factory=lambda: Path("/data"))

    @classmethod
    def load(
        cls,
        options_path: Path | None = None,
        data_dir: Path | None = None,
    ) -> "AddonConfig":
        """Load configuration from Home Assistant options JSON and environment."""
        resolved_data = data_dir or Path(os.getenv("CAST_SONOS_DATA_DIR", "/data"))
        resolved_options = options_path or (resolved_data / "options.json")

        raw: dict[str, Any] = {}
        if resolved_options.exists():
            raw = json.loads(resolved_options.read_text(encoding="utf-8"))

        return cls(
            device_name=str(raw.get("device_name") or os.getenv("CAST_DEVICE_NAME", "Sonos Cast Sink")).strip(),
            model_name=str(raw.get("model_name") or os.getenv("CAST_MODEL_NAME", "Cast Audio Sink")).strip(),
            default_entity_id=str(raw.get("default_entity_id") or os.getenv("HA_DEFAULT_ENTITY_ID", "")).strip(),
            cast_port=int(raw.get("cast_port") or os.getenv("CAST_PORT", "8009")),
            ingress_port=int(raw.get("ingress_port") or os.getenv("INGRESS_PORT", "8099")),
            cert_path=str(raw.get("cert_path") or os.getenv("CAST_CERT_PATH", "")).strip(),
            key_path=str(raw.get("key_path") or os.getenv("CAST_KEY_PATH", "")).strip(),
            ca_chain_path=str(raw.get("ca_chain_path") or os.getenv("CAST_CA_CHAIN_PATH", "")).strip(),
            allow_self_signed_dev_cert=bool(
                raw.get("allow_self_signed_dev_cert", os.getenv("ALLOW_SELF_SIGNED_DEV_CERT", "true").lower() == "true")
            ),
            log_level=str(raw.get("log_level") or os.getenv("LOG_LEVEL", "info")).strip().lower(),
            supervisor_url=os.getenv("HA_CORE_API_URL", "http://supervisor/core/api").rstrip("/"),
            supervisor_token=_read_supervisor_token(),
            data_dir=resolved_data,
        )


class PersistentState:
    """Stores the stable Cast device UUID and user-selected target Sonos entity."""

    def __init__(self, data_dir: Path, default_entity_id: str = "") -> None:
        self._path = data_dir / "state.json"
        self._data_dir = data_dir
        self._state: dict[str, Any] = {}
        self._load(default_entity_id)

    def _load(self, default_entity_id: str) -> None:
        if self._path.exists():
            try:
                loaded = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._state = loaded
            except (OSError, json.JSONDecodeError):
                self._state = {}

        changed = False
        if not self._state.get("device_id"):
            self._state["device_id"] = uuid.uuid4().hex
            changed = True
        if "target_entity_id" not in self._state:
            self._state["target_entity_id"] = default_entity_id
            changed = True
        if changed:
            self.save()

    @property
    def device_id(self) -> str:
        """32-hex-char stable Cast device ID used in mDNS TXT 'id'."""
        return str(self._state["device_id"])

    @property
    def target_entity_id(self) -> str:
        """Currently selected Home Assistant media_player entity ID."""
        return str(self._state.get("target_entity_id") or "")

    @target_entity_id.setter
    def target_entity_id(self, value: str) -> None:
        self._state["target_entity_id"] = value.strip()
        self.save()

    def save(self) -> None:
        """Persist state atomically when possible."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._path)
