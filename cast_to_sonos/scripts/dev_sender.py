#!/usr/bin/env python3
"""Standalone CastV2 test sender to verify the sink without a Google-signed cert.

Example:
    python3 scripts/dev_sender.py --host <ha-ip> --port 8009 \
        --url "https://ice1.somafm.com/groovesalad-128-mp3" --title "SomaFM Groove Salad"
"""

from __future__ import annotations

import argparse
import asyncio
import os
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.cast_proto import (  # noqa: E402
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


async def send_stream(host: str, port: int, url: str, title: str, content_type: str) -> None:
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
    try:
        sender_id = "sender-dev"

        # 1. DeviceAuth challenge
        nonce = os.urandom(16)
        auth_req = DeviceAuthMessage(
            challenge=AuthChallenge(sender_nonce=nonce, hash_algorithm=HashAlgorithm.SHA256)
        ).encode()
        write_cast_message(writer, CastMessage.make_binary(sender_id, "receiver-0", NS_DEVICE_AUTH, auth_req))
        await writer.drain()
        auth_reply = await read_cast_message(reader)
        if auth_reply and auth_reply.payload_binary:
            decoded = DeviceAuthMessage.decode(auth_reply.payload_binary)
            if decoded.response:
                print(
                    f"[OK] DeviceAuth signed (sig={len(decoded.response.signature)}B, "
                    f"cert={len(decoded.response.client_auth_certificate)}B, "
                    f"nonce_echo_match={decoded.response.sender_nonce == nonce})"
                )
            elif decoded.error:
                print(f"[ERR] DeviceAuth error: {decoded.error.error_type.name}")
                return

        # 2. Virtual CONNECT + Heartbeat PING
        write_cast_message(
            writer,
            CastMessage.make_json(sender_id, "receiver-0", NS_CONNECTION, {"type": "CONNECT"}),
        )
        write_cast_message(
            writer,
            CastMessage.make_json(sender_id, "receiver-0", NS_HEARTBEAT, {"type": "PING"}),
        )
        await writer.drain()
        print("[OK] Heartbeat:", (await read_cast_message(reader)).parse_json())

        # 3. LAUNCH Default Media Receiver
        write_cast_message(
            writer,
            CastMessage.make_json(
                sender_id,
                "receiver-0",
                NS_RECEIVER,
                {"type": "LAUNCH", "requestId": 1, "appId": APP_ID_DEFAULT_MEDIA_RECEIVER},
            ),
        )
        await writer.drain()
        status_msg = (await read_cast_message(reader)).parse_json()
        apps = status_msg.get("status", {}).get("applications", [])
        if not apps:
            print(f"[ERR] LAUNCH failed: {status_msg}")
            return
        transport_id = apps[0]["transportId"]
        print(f"[OK] Launched session {transport_id}")

        # 4. Connect to session transport and LOAD stream URL
        write_cast_message(
            writer,
            CastMessage.make_json(sender_id, transport_id, NS_CONNECTION, {"type": "CONNECT"}),
        )
        write_cast_message(
            writer,
            CastMessage.make_json(
                sender_id,
                transport_id,
                NS_MEDIA,
                {
                    "type": "LOAD",
                    "requestId": 2,
                    "autoplay": True,
                    "media": {
                        "contentId": url,
                        "contentType": content_type,
                        "streamType": "BUFFERED",
                        "metadata": {"metadataType": 3, "title": title},
                    },
                },
            ),
        )
        await writer.drain()

        for _ in range(2):
            reply = await asyncio.wait_for(read_cast_message(reader), timeout=10)
            if reply:
                print(f"[REPLY {reply.namespace}] {reply.payload_utf8}")
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a test stream to Cast-to-Sonos Sink over CastV2.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8009)
    parser.add_argument("--url", required=True, help="HTTP(S) audio stream URL")
    parser.add_argument("--title", default="Dev Cast Test")
    parser.add_argument("--content-type", default="audio/mpeg")
    args = parser.parse_args()
    asyncio.run(send_stream(args.host, args.port, args.url, args.title, args.content_type))


if __name__ == "__main__":
    main()
