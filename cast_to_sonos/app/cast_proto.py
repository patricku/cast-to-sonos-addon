"""Zero-dependency protobuf codec and framing for Google CastV2 (cast_channel.proto)."""

from __future__ import annotations

import asyncio
import json
import struct
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

# Core CastV2 namespaces
NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_DEVICE_AUTH = "urn:x-cast:com.google.cast.tp.deviceauth"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"

# Standard Cast receiver application IDs
APP_ID_DEFAULT_MEDIA_RECEIVER = "CC1AD845"
APP_ID_BACKDROP = "E8C28D3C"

MAX_FRAME_SIZE = 1024 * 1024  # 1 MiB safety limit

WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_BYTES = 2
WIRE_32BIT = 5


class ProtocolVersion(IntEnum):
    CASTV2_1_0 = 0


class PayloadType(IntEnum):
    STRING = 0
    BINARY = 1


class SignatureAlgorithm(IntEnum):
    UNSPECIFIED = 0
    RSASSA_PKCS1v15 = 1
    RSASSA_PSS = 2


class HashAlgorithm(IntEnum):
    SHA1 = 0
    SHA256 = 1


class AuthErrorType(IntEnum):
    INTERNAL_ERROR = 0
    NO_TLS = 1
    SIGNATURE_EXPIRED = 2


# ---------------------------------------------------------------------------
# Low-level protobuf wire helpers
# ---------------------------------------------------------------------------

def _encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("Negative varint is not supported for unsigned CastV2 fields")
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _decode_varint(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Varint overflow in protobuf message")
    raise ValueError("Truncated varint in protobuf message")


def _encode_field_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | WIRE_VARINT) + _encode_varint(value)


def _encode_field_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | WIRE_BYTES) + _encode_varint(len(data)) + data


def _encode_field_str(field_num: int, text: str) -> bytes:
    return _encode_field_bytes(field_num, text.encode("utf-8"))


def _iter_fields(data: bytes) -> list[tuple[int, int, int | bytes]]:
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    end = len(data)
    while pos < end:
        tag, pos = _decode_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("Invalid protobuf field number 0")
        if wire_type == WIRE_VARINT:
            val, pos = _decode_varint(data, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == WIRE_BYTES:
            length, pos = _decode_varint(data, pos)
            if pos + length > end:
                raise ValueError("Truncated length-delimited field in protobuf message")
            fields.append((field_num, wire_type, data[pos : pos + length]))
            pos += length
        elif wire_type == WIRE_64BIT:
            if pos + 8 > end:
                raise ValueError("Truncated 64-bit field in protobuf message")
            pos += 8
        elif wire_type == WIRE_32BIT:
            if pos + 4 > end:
                raise ValueError("Truncated 32-bit field in protobuf message")
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")
    return fields


# ---------------------------------------------------------------------------
# DeviceAuthMessage and nested auth structures
# ---------------------------------------------------------------------------

@dataclass
class AuthChallenge:
    sender_nonce: bytes | None = None
    hash_algorithm: HashAlgorithm = HashAlgorithm.SHA1

    def encode(self) -> bytes:
        parts: list[bytes] = []
        if self.sender_nonce is not None:
            parts.append(_encode_field_bytes(1, self.sender_nonce))
        if self.hash_algorithm != HashAlgorithm.SHA1:
            parts.append(_encode_field_varint(2, int(self.hash_algorithm)))
        return b"".join(parts)

    @classmethod
    def decode(cls, data: bytes) -> "AuthChallenge":
        sender_nonce: bytes | None = None
        hash_alg = HashAlgorithm.SHA1
        for num, wire, val in _iter_fields(data):
            if num == 1 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                sender_nonce = val
            elif num == 2 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                hash_alg = HashAlgorithm(val)
        return cls(sender_nonce=sender_nonce, hash_algorithm=hash_alg)


@dataclass
class AuthResponse:
    signature: bytes
    client_auth_certificate: bytes
    intermediate_certificate: list[bytes] = field(default_factory=list)
    signature_algorithm: SignatureAlgorithm = SignatureAlgorithm.RSASSA_PKCS1v15
    sender_nonce: bytes | None = None
    hash_algorithm: HashAlgorithm = HashAlgorithm.SHA1
    crl: bytes | None = None

    def encode(self) -> bytes:
        parts = [
            _encode_field_bytes(1, self.signature),
            _encode_field_bytes(2, self.client_auth_certificate),
        ]
        for cert_der in self.intermediate_certificate:
            parts.append(_encode_field_bytes(3, cert_der))
        parts.append(_encode_field_varint(4, int(self.signature_algorithm)))
        if self.sender_nonce is not None:
            parts.append(_encode_field_bytes(5, self.sender_nonce))
        parts.append(_encode_field_varint(6, int(self.hash_algorithm)))
        if self.crl is not None:
            parts.append(_encode_field_bytes(7, self.crl))
        return b"".join(parts)

    @classmethod
    def decode(cls, data: bytes) -> "AuthResponse":
        signature: bytes | None = None
        cert: bytes | None = None
        intermediates: list[bytes] = []
        sig_alg = SignatureAlgorithm.RSASSA_PKCS1v15
        sender_nonce: bytes | None = None
        hash_alg = HashAlgorithm.SHA1
        crl: bytes | None = None

        for num, wire, val in _iter_fields(data):
            if num == 1 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                signature = val
            elif num == 2 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                cert = val
            elif num == 3 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                intermediates.append(val)
            elif num == 4 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                sig_alg = SignatureAlgorithm(val)
            elif num == 5 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                sender_nonce = val
            elif num == 6 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                hash_alg = HashAlgorithm(val)
            elif num == 7 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                crl = val

        if signature is None or cert is None:
            raise ValueError("AuthResponse missing required signature or certificate")
        return cls(
            signature=signature,
            client_auth_certificate=cert,
            intermediate_certificate=intermediates,
            signature_algorithm=sig_alg,
            sender_nonce=sender_nonce,
            hash_algorithm=hash_alg,
            crl=crl,
        )


@dataclass
class AuthError:
    error_type: AuthErrorType

    def encode(self) -> bytes:
        return _encode_field_varint(1, int(self.error_type))

    @classmethod
    def decode(cls, data: bytes) -> "AuthError":
        err = AuthErrorType.INTERNAL_ERROR
        for num, wire, val in _iter_fields(data):
            if num == 1 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                err = AuthErrorType(val)
        return cls(error_type=err)


@dataclass
class DeviceAuthMessage:
    challenge: AuthChallenge | None = None
    response: AuthResponse | None = None
    error: AuthError | None = None

    def encode(self) -> bytes:
        parts: list[bytes] = []
        if self.challenge is not None:
            parts.append(_encode_field_bytes(1, self.challenge.encode()))
        if self.response is not None:
            parts.append(_encode_field_bytes(2, self.response.encode()))
        if self.error is not None:
            parts.append(_encode_field_bytes(3, self.error.encode()))
        return b"".join(parts)

    @classmethod
    def decode(cls, data: bytes) -> "DeviceAuthMessage":
        challenge: AuthChallenge | None = None
        response: AuthResponse | None = None
        error: AuthError | None = None
        for num, wire, val in _iter_fields(data):
            if num == 1 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                challenge = AuthChallenge.decode(val)
            elif num == 2 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                response = AuthResponse.decode(val)
            elif num == 3 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                error = AuthError.decode(val)
        return cls(challenge=challenge, response=response, error=error)


# ---------------------------------------------------------------------------
# Outer CastMessage envelope + framing
# ---------------------------------------------------------------------------

@dataclass
class CastMessage:
    source_id: str
    destination_id: str
    namespace: str
    payload_type: PayloadType = PayloadType.STRING
    payload_utf8: str | None = None
    payload_binary: bytes | None = None
    protocol_version: ProtocolVersion = ProtocolVersion.CASTV2_1_0

    @classmethod
    def make_json(
        cls,
        source_id: str,
        destination_id: str,
        namespace: str,
        payload: dict[str, Any],
    ) -> "CastMessage":
        return cls(
            source_id=source_id,
            destination_id=destination_id,
            namespace=namespace,
            payload_type=PayloadType.STRING,
            payload_utf8=json.dumps(payload, separators=(",", ":")),
        )

    @classmethod
    def make_binary(
        cls,
        source_id: str,
        destination_id: str,
        namespace: str,
        payload: bytes,
    ) -> "CastMessage":
        return cls(
            source_id=source_id,
            destination_id=destination_id,
            namespace=namespace,
            payload_type=PayloadType.BINARY,
            payload_binary=payload,
        )

    def parse_json(self) -> dict[str, Any]:
        if self.payload_type != PayloadType.STRING or self.payload_utf8 is None:
            raise ValueError("CastMessage does not contain a UTF-8 JSON payload")
        parsed = json.loads(self.payload_utf8)
        if not isinstance(parsed, dict):
            raise ValueError("CastV2 JSON payload must be an object")
        return parsed

    def encode(self) -> bytes:
        parts = [
            _encode_field_varint(1, int(self.protocol_version)),
            _encode_field_str(2, self.source_id),
            _encode_field_str(3, self.destination_id),
            _encode_field_str(4, self.namespace),
            _encode_field_varint(5, int(self.payload_type)),
        ]
        if self.payload_type == PayloadType.STRING and self.payload_utf8 is not None:
            parts.append(_encode_field_str(6, self.payload_utf8))
        elif self.payload_type == PayloadType.BINARY and self.payload_binary is not None:
            parts.append(_encode_field_bytes(7, self.payload_binary))
        return b"".join(parts)

    def encode_frame(self) -> bytes:
        body = self.encode()
        return struct.pack(">I", len(body)) + body

    @classmethod
    def decode(cls, data: bytes) -> "CastMessage":
        protocol_version = ProtocolVersion.CASTV2_1_0
        source_id: str | None = None
        destination_id: str | None = None
        namespace: str | None = None
        payload_type: PayloadType | None = None
        payload_utf8: str | None = None
        payload_binary: bytes | None = None

        for num, wire, val in _iter_fields(data):
            if num == 1 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                protocol_version = ProtocolVersion(val)
            elif num == 2 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                source_id = val.decode("utf-8")
            elif num == 3 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                destination_id = val.decode("utf-8")
            elif num == 4 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                namespace = val.decode("utf-8")
            elif num == 5 and wire == WIRE_VARINT:
                assert isinstance(val, int)
                payload_type = PayloadType(val)
            elif num == 6 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                payload_utf8 = val.decode("utf-8")
            elif num == 7 and wire == WIRE_BYTES:
                assert isinstance(val, bytes)
                payload_binary = val

        if source_id is None or destination_id is None or namespace is None or payload_type is None:
            raise ValueError("CastMessage missing one or more required fields")
        return cls(
            source_id=source_id,
            destination_id=destination_id,
            namespace=namespace,
            payload_type=payload_type,
            payload_utf8=payload_utf8,
            payload_binary=payload_binary,
            protocol_version=protocol_version,
        )


async def read_cast_message(reader: asyncio.StreamReader) -> CastMessage | None:
    """Read one 4-byte length-prefixed CastMessage from an asyncio StreamReader."""
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError:
        return None
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > MAX_FRAME_SIZE:
        raise ValueError(f"Invalid CastV2 frame size: {length}")
    body = await reader.readexactly(length)
    return CastMessage.decode(body)


def write_cast_message(writer: asyncio.StreamWriter, msg: CastMessage) -> None:
    """Queue a framed CastMessage on an asyncio StreamWriter."""
    writer.write(msg.encode_frame())
