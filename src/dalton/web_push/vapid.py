"""VAPID P-256 key pair management backed by ``deployment_settings``.

The private key is generated on first use and persisted via
``add_deployment_setting`` (``ON CONFLICT DO NOTHING``), then re-read by single
name from the database so racing processes always converge on the single stored
key. Once persisted the key never changes, so each worker caches it in memory.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src.dalton.research_source_access import read_encrypted_deployment_setting
from src.dalton.settings import get_dalton_public_app_url
from src.dalton.signed_ticket import b64url_decode, b64url_encode
from src.server.database.deployment_settings import add_deployment_setting

VAPID_PRIVATE_KEY_SETTING = "DALTON_WEB_PUSH_VAPID_PRIVATE_KEY"
FALLBACK_VAPID_SUBJECT = "mailto:notifications@example.invalid"

# Immutable once persisted in Postgres, so process-local cache avoids decrypting on every call.
_cached_private_key: str | None = None


@dataclass(frozen=True)
class VapidCredentials:
    private_key: str  # Unpadded base64url 32-byte raw P-256 private scalar
    public_key: str  # Unpadded base64url 65-byte uncompressed P-256 public point
    subject: str


def generate_vapid_private_key() -> str:
    """Generate a P-256 VAPID private key encoded as unpadded base64url (32 bytes)."""
    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    return b64url_encode(raw)


def derive_vapid_public_key(private_key_b64: str) -> str:
    """Derive the uncompressed 65-byte P-256 public key (base64url) from the private scalar."""
    raw = b64url_decode(private_key_b64.strip())
    if len(raw) != 32:
        raise ValueError("VAPID private key must decode to 32 bytes")
    priv = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return b64url_encode(pub_bytes)


def get_vapid_subject() -> str:
    """Return the deployment's HTTPS public URL as VAPID ``sub``, or a generic mailto placeholder."""
    candidate = (get_dalton_public_app_url() or "").strip().rstrip("/")
    if candidate:
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not any(ch.isspace() for ch in candidate)
        ):
            return candidate
    return FALLBACK_VAPID_SUBJECT


async def read_vapid_private_key_setting() -> str | None:
    """The stored key, or None when there is none; raises when it cannot be decrypted."""
    _, value, _ = await read_encrypted_deployment_setting(
        VAPID_PRIVATE_KEY_SETTING, raise_on_decrypt_error=True
    )
    return (value or "").strip() or None


async def get_or_create_vapid_private_key() -> str:
    """Load the persisted VAPID private key, generating once across concurrent workers."""
    global _cached_private_key
    if _cached_private_key:
        return _cached_private_key

    existing = await read_vapid_private_key_setting()
    if existing:
        _cached_private_key = existing
        return existing

    candidate = generate_vapid_private_key()
    await add_deployment_setting(VAPID_PRIVATE_KEY_SETTING, candidate)
    # Re-read so every racing process uses the row Postgres actually kept.
    stored = await read_vapid_private_key_setting()
    if not stored:
        raise RuntimeError(
            "VAPID private key could not be read back from deployment_settings "
            "(ensure BYOK_ENCRYPTION_KEY is configured)"
        )
    _cached_private_key = stored
    return stored


async def get_vapid_credentials() -> VapidCredentials:
    """Return the deployment's VAPID private key, derived public key, and ``sub`` claim."""
    private_key = await get_or_create_vapid_private_key()
    return VapidCredentials(
        private_key=private_key,
        public_key=derive_vapid_public_key(private_key),
        subject=get_vapid_subject(),
    )
