"""Unit tests for BYO / dev certificate loading and CastV2 RSA challenge signing."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from app.cast_proto import AuthChallenge, HashAlgorithm, SignatureAlgorithm
from app.tls_auth import load_credentials


class TestTlsAuth(unittest.TestCase):
    def test_dev_cert_generation_and_signature_sha256_and_sha1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            creds = load_credentials(
                cert_path_str="",
                key_path_str="",
                ca_chain_path_str="",
                allow_self_signed_dev_cert=True,
                data_dir=data_dir,
                device_name="Test Sink",
            )
            self.assertEqual(creds.mode, "self-signed-dev")
            self.assertTrue((data_dir / "dev_cert.pem").exists())
            self.assertTrue((data_dir / "dev_key.pem").exists())

            cert = x509.load_der_x509_certificate(creds.cert_der)
            pubkey = cert.public_key()
            nonce = os.urandom(16)

            for alg, hash_obj in (
                (HashAlgorithm.SHA256, hashes.SHA256()),
                (HashAlgorithm.SHA1, hashes.SHA1()),
            ):
                resp = creds.sign_challenge(AuthChallenge(sender_nonce=nonce, hash_algorithm=alg))
                self.assertEqual(resp.signature_algorithm, SignatureAlgorithm.RSASSA_PKCS1v15)
                self.assertEqual(resp.hash_algorithm, alg)
                self.assertEqual(resp.sender_nonce, nonce)
                pubkey.verify(resp.signature, nonce + creds.cert_der, padding.PKCS1v15(), hash_obj)

    def test_missing_byo_rejected_when_dev_cert_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                load_credentials(
                    cert_path_str="",
                    key_path_str="",
                    ca_chain_path_str="",
                    allow_self_signed_dev_cert=False,
                    data_dir=Path(tmp),
                    device_name="Test Sink",
                )

    def test_byo_cert_reuses_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            # First generate valid PEM cert/key via dev mode
            initial = load_credentials("", "", "", True, data_dir, "BYO Test")
            loaded = load_credentials(
                cert_path_str=str(initial.cert_path),
                key_path_str=str(initial.key_path),
                ca_chain_path_str="",
                allow_self_signed_dev_cert=False,
                data_dir=data_dir,
                device_name="BYO Test",
            )
            self.assertEqual(loaded.mode, "byo")
            self.assertEqual(loaded.cert_der, initial.cert_der)


if __name__ == "__main__":
    unittest.main()
