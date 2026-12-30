# Cast-to-Sonos Sink (Home Assistant App / Add-on)

A **Google CastV2 receiver sink** packaged as a Home Assistant OS App (Add-on) that advertises itself on the LAN via mDNS (`_googlecast._tcp.local.`), serves the CastV2 TLS control protocol on port `8009`, and forwards received HTTP(S) audio stream URLs to a **configurable Sonos / Music Assistant speaker** through the Home Assistant Core API.

> **Important limitation (Google Cast Device Auth):**
> Stock Android apps (Google Home, YouTube Music, etc.) validate the receiver's `DeviceAuthMessage` certificate chain against Google's private Cast root CA.
> - To be accepted by **stock Android apps**, you must supply your own Google-signed Chromecast device certificate and RSA private key (`cert_path`, `key_path`, and optional `ca_chain_path`). This repository **never** bundles or extracts any Google certificates or keys.
> - Without BYO credentials, the add-on auto-generates a local self-signed dev certificate (`allow_self_signed_dev_cert: true`) so you can test end-to-end with `scripts/dev_sender.py` or a custom CastV2 sender / Chrome developer flag.
> - Additionally, apps that launch proprietary DRM receiver app IDs (instead of the Default Media Receiver `CC1AD845`) or pass non-HTTP `contentId` values cannot be forwarded directly to Sonos and are logged clearly in the UI.

## What's included

- **CastV2 TLS Server (`app/cast_server.py`)** — Handles `connection`, `heartbeat` (`PING`/`PONG`), `deviceauth`, `receiver` (`GET_STATUS`, `GET_APP_AVAILABILITY`, `LAUNCH CC1AD845`, `STOP`, `SET_VOLUME`), and `media` (`LOAD`, `PLAY`, `PAUSE`, `STOP`, `SEEK`, `GET_STATUS`).
- **Zero-dependency CastV2 Protobuf Codec (`app/cast_proto.py`)** — Pure Python wire encoder/decoder for `CastMessage`, `DeviceAuthMessage`, `AuthChallenge`, `AuthResponse`, and `AuthError`, plus 4-byte big-endian length-prefixed framing.
- **TLS & DeviceAuth Signer (`app/tls_auth.py`)** — Loads BYO PEM certificate/key (+ optional intermediate chain) or generates a dev self-signed RSA-2048 cert; signs `(sender_nonce || tls_cert_der)` using `RSASSA-PKCS1v15` with `SHA1` or `SHA256`.
- **mDNS Advertiser (`app/mdns.py`)** — Publishes `_googlecast._tcp.local.` via `zeroconf` as an audio receiver (`ca=2052`).
- **Home Assistant / Sonos Bridge (`app/ha_sonos.py`)** — Uses the Supervisor Core API (`http://supervisor/core/api` + `SUPERVISOR_TOKEN`) to discover `media_player.*` entities (sorted with Music Assistant and Sonos first) and forward `play_media`, `media_play`, `media_pause`, `media_stop`, `media_seek`, `volume_set`, and `volume_mute`.
- **Ingress Web UI (`app/web_ui.py`, `app/templates/index.html`)** — Sidebar panel on port `8099` with relative URLs (`X-Forwarded-Prefix`-safe):
  - Dropdown to select & persist the target Sonos / Music Assistant speaker (`/data/state.json`)
  - Certificate mode badge (`BYO` vs `Dev Self-Signed`) and issuer/expiry details
  - Cast/mDNS listener status and active session/track view
  - **Test Stream** form and **Stop** button to verify Sonos playback directly
  - Live event log

## Installing in Home Assistant OS

### Option 1: Local Add-on folder
Copy `cast_to_sonos/` into your Home Assistant OS `/local_apps/` (legacy: `/addons/`) directory (e.g. via Samba/SSH), then:
1. Go to **Settings → Apps → App Store**.
2. Click **⋮ → Check for updates** (or refresh).
3. Install **Cast-to-Sonos Sink** under **Local apps**.
4. Click **Start** and toggle **Show in sidebar**.

### Option 2: Git repository
Add `https://github.com/patricku/cast-to-sonos-addon` under **Settings → Apps → App Store → ⋮ → Repositories**, click **Add**, refresh, and install **Cast-to-Sonos Sink**.

## Configuration (`config.yaml` options)

| Option | Default | Description |
| :--- | :--- | :--- |
| `device_name` | `"Sonos Cast Sink"` | Friendly name advertised via mDNS (`fn`). |
| `model_name` | `"Cast Audio Sink"` | Model name advertised via mDNS (`md`). |
| `default_entity_id` | `""` | Optional initial target speaker (overridable in the UI dropdown). |
| `cast_port` | `8009` | TCP port for the CastV2 TLS server. |
| `ingress_port` | `8099` | HTTP port for the Home Assistant Ingress web UI. |
| `cert_path` | `""` | Path to BYO PEM certificate file (e.g. `/ssl/cast_cert.pem` or `/config/cast_cert.pem` inside the add-on's `addon_config` folder). |
| `key_path` | `""` | Path to BYO PEM RSA private key (e.g. `/ssl/cast_key.pem`). |
| `ca_chain_path` | `""` | Optional PEM file with intermediate CA certificates. |
| `allow_self_signed_dev_cert` | `true` | Auto-generate a self-signed dev cert if `cert_path`/`key_path` are empty. |
| `log_level` | `"info"` | `debug`, `info`, `warning`, or `error`. |

## Testing without a Google-signed certificate

Once the add-on is running (and you have selected your target Sonos speaker in the **Cast-to-Sonos** sidebar panel), run the included test sender from any machine with Python 3.12+:

```bash
python3 cast_to_sonos/scripts/dev_sender.py \
  --host <ha-ip> \
  --port 8009 \
  --url "https://ice1.somafm.com/groovesalad-128-mp3" \
  --title "SomaFM Groove Salad"
```

## Running the unit tests

```bash
cd cast_to_sonos
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```
