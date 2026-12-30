"""TLS certificate loading, dev-cert generation, and CastV2 DeviceAuth signing."""

from __future__ import annotations

import datetime
import ipaddress
import logging
import ssl
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from .cast_proto import AuthChallenge, AuthResponse, HashAlgorithm, SignatureAlgorithm

LOGGER = logging.getLogger(__name__)


@dataclass
class CastCredentials:
    """Holds TLS + DeviceAuth credentials and metadata for UI display."""

    mode: str  # "byo" or "self-signed-dev"
    cert_path: Path
    key_path: Path
    ca_chain_path: Path | None
    cert_der: bytes
    intermediate_ders: list[bytes]
    private_key: rsa.RSAPrivateKey
    common_name: str
    issuer: str
    not_after: str

    def create_ssl_context(self) -> ssl.SSLContext:
        """Build a server SSLContext matching CastV2 TLS requirements."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        return ctx

    def sign_challenge(self, challenge: AuthChallenge) -> AuthResponse:
        """Sign a CastV2 AuthChallenge per Chromium's CastAuthUtil format.

        signature_input = (sender_nonce or b"") + tls_peer_cert_der
        """
        nonce = challenge.sender_nonce or b""
        signature_input = nonce + self.cert_der

        hash_alg_enum = challenge.hash_algorithm
        if hash_alg_enum == HashAlgorithm.SHA256:
            hash_obj: hashes.HashAlgorithm = hashes.SHA256()
        else:
            hash_alg_enum = HashAlgorithm.SHA1
            hash_obj = hashes.SHA1()

        signature = self.private_key.sign(
            signature_input,
            padding.PKCS1v15(),
            hash_obj,
        )

        return AuthResponse(
            signature=signature,
            client_auth_certificate=self.cert_der,
            intermediate_certificate=list(self.intermediate_ders),
            signature_algorithm=SignatureAlgorithm.RSASSA_PKCS1v15,
            sender_nonce=challenge.sender_nonce,
            hash_algorithm=hash_alg_enum,
        )


def _extract_pem_certs(pem_bytes: bytes) -> list[x509.Certificate]:
    return x509.load_pem_x509_certificates(pem_bytes)


def _cn_or_rfc4514(name: x509.Name) -> str:
    attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    if attrs:
        return str(attrs[0].value)
    return name.rfc4514_string()


def _generate_dev_certificate(cert_path: Path, key_path: Path, device_name: str) -> None:
    """Generate a local RSA-2048 self-signed cert for dev/custom-sender testing."""
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    now = datetime.datetime.now(datetime.timezone.utc)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"{device_name} (DEV SELF-SIGNED)"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Cast-to-Sonos Dev Sink"),
        ]
    )
    san = x509.SubjectAlternativeName(
        [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        ]
    )

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key=key, algorithm=hashes.SHA256())
    )

    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    key_path.write_bytes(key_pem)
    key_path.chmod(0o600)
    cert_path.write_bytes(cert_pem)


def load_credentials(
    cert_path_str: str,
    key_path_str: str,
    ca_chain_path_str: str,
    allow_self_signed_dev_cert: bool,
    data_dir: Path,
    device_name: str,
) -> CastCredentials:
    """Load BYO Google-signed Chromecast cert/key or generate a dev self-signed cert."""
    has_byo = bool(cert_path_str and key_path_str)

    if has_byo:
        cert_path = Path(cert_path_str)
        key_path = Path(key_path_str)
        ca_chain_path = Path(ca_chain_path_str) if ca_chain_path_str else None
        if not cert_path.is_file():
            raise FileNotFoundError(f"BYO certificate file not found: {cert_path}")
        if not key_path.is_file():
            raise FileNotFoundError(f"BYO private key file not found: {key_path}")
        mode = "byo"
    elif allow_self_signed_dev_cert:
        cert_path = data_dir / "dev_cert.pem"
        key_path = data_dir / "dev_key.pem"
        ca_chain_path = None
        if not cert_path.is_file() or not key_path.is_file():
            LOGGER.warning(
                "No BYO Chromecast cert/key configured; generating self-signed dev cert at %s. "
                "Stock Android apps will REJECT this certificate; use BYO cert/key for Android Cast.",
                cert_path,
            )
            _generate_dev_certificate(cert_path, key_path, device_name)
        else:
            LOGGER.warning(
                "Using self-signed dev cert (%s). Stock Android Cast apps require a Google-signed BYO cert/key.",
                cert_path,
            )
        mode = "self-signed-dev"
    else:
        raise ValueError(
            "cert_path and key_path must be configured when allow_self_signed_dev_cert is false."
        )

    certs = _extract_pem_certs(cert_path.read_bytes())
    if not certs:
        raise ValueError(f"No X.509 certificates found in {cert_path}")

    leaf = certs[0]
    intermediates = [c.public_bytes(serialization.Encoding.DER) for c in certs[1:]]

    if ca_chain_path is not None:
        if not ca_chain_path.is_file():
            raise FileNotFoundError(f"BYO CA chain file not found: {ca_chain_path}")
        extra_certs = _extract_pem_certs(ca_chain_path.read_bytes())
        intermediates.extend(c.public_bytes(serialization.Encoding.DER) for c in extra_certs)

    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise TypeError("CastV2 DeviceAuth requires an RSA private key")

    return CastCredentials(
        mode=mode,
        cert_path=cert_path,
        key_path=key_path,
        ca_chain_path=ca_chain_path,
        cert_der=leaf.public_bytes(serialization.Encoding.DER),
        intermediate_ders=intermediates,
        private_key=private_key,
        common_name=_cn_or_rfc4514(leaf.subject),
        issuer=_cn_or_rfc4514(leaf.issuer),
        not_after=leaf.not_valid_after_utc.isoformat(),
    )
