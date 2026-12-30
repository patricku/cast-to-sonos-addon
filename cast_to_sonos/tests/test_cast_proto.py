"""Unit tests for CastV2 protobuf wire codec and framing."""

from __future__ import annotations

import struct
import unittest

from app.cast_proto import (
    NS_DEVICE_AUTH,
    NS_HEARTBEAT,
    AuthChallenge,
    AuthError,
    AuthErrorType,
    AuthResponse,
    CastMessage,
    DeviceAuthMessage,
    HashAlgorithm,
    PayloadType,
    SignatureAlgorithm,
)


class TestCastProto(unittest.TestCase):
    def test_json_message_round_trip(self) -> None:
        msg = CastMessage.make_json("sender-0", "receiver-0", NS_HEARTBEAT, {"type": "PING"})
        encoded = msg.encode()
        decoded = CastMessage.decode(encoded)

        self.assertEqual(decoded.source_id, "sender-0")
        self.assertEqual(decoded.destination_id, "receiver-0")
        self.assertEqual(decoded.namespace, NS_HEARTBEAT)
        self.assertEqual(decoded.payload_type, PayloadType.STRING)
        self.assertEqual(decoded.parse_json(), {"type": "PING"})

    def test_frame_length_prefix(self) -> None:
        msg = CastMessage.make_json("s", "d", NS_HEARTBEAT, {"type": "PONG"})
        frame = msg.encode_frame()
        (length,) = struct.unpack(">I", frame[:4])
        self.assertEqual(length, len(frame) - 4)
        self.assertEqual(CastMessage.decode(frame[4:]).parse_json(), {"type": "PONG"})

    def test_device_auth_challenge_round_trip(self) -> None:
        nonce = b"\x01\x02\x03\x04" * 4
        raw = DeviceAuthMessage(
            challenge=AuthChallenge(sender_nonce=nonce, hash_algorithm=HashAlgorithm.SHA256)
        ).encode()
        decoded = DeviceAuthMessage.decode(raw)
        assert decoded.challenge is not None
        self.assertEqual(decoded.challenge.sender_nonce, nonce)
        self.assertEqual(decoded.challenge.hash_algorithm, HashAlgorithm.SHA256)

    def test_device_auth_response_round_trip(self) -> None:
        resp = AuthResponse(
            signature=b"sig-bytes",
            client_auth_certificate=b"leaf-der",
            intermediate_certificate=[b"ica-1", b"ica-2"],
            signature_algorithm=SignatureAlgorithm.RSASSA_PKCS1v15,
            sender_nonce=b"1234567890abcdef",
            hash_algorithm=HashAlgorithm.SHA256,
        )
        msg = CastMessage.make_binary(
            "receiver-0",
            "sender-0",
            NS_DEVICE_AUTH,
            DeviceAuthMessage(response=resp).encode(),
        )
        decoded_outer = CastMessage.decode(msg.encode())
        self.assertEqual(decoded_outer.payload_type, PayloadType.BINARY)
        assert decoded_outer.payload_binary is not None
        decoded_auth = DeviceAuthMessage.decode(decoded_outer.payload_binary)
        assert decoded_auth.response is not None
        self.assertEqual(decoded_auth.response.signature, b"sig-bytes")
        self.assertEqual(decoded_auth.response.client_auth_certificate, b"leaf-der")
        self.assertEqual(decoded_auth.response.intermediate_certificate, [b"ica-1", b"ica-2"])
        self.assertEqual(decoded_auth.response.sender_nonce, b"1234567890abcdef")
        self.assertEqual(decoded_auth.response.hash_algorithm, HashAlgorithm.SHA256)

    def test_device_auth_error_round_trip(self) -> None:
        raw = DeviceAuthMessage(error=AuthError(error_type=AuthErrorType.NO_TLS)).encode()
        decoded = DeviceAuthMessage.decode(raw)
        assert decoded.error is not None
        self.assertEqual(decoded.error.error_type, AuthErrorType.NO_TLS)


if __name__ == "__main__":
    unittest.main()
