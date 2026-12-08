import base64
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings

logger = logging.getLogger(__name__)

POLICY_PARAM = "Policy"
SIGNATURE_PARAM = "Signature"
KEY_PAIR_PARAM = "Key-Pair-Id"
EXPIRES_PARAM = "Expires"

AUTH_PARAMS = (POLICY_PARAM, SIGNATURE_PARAM, KEY_PAIR_PARAM, EXPIRES_PARAM)


class CloudFrontError(Exception):
    """Playback cannot be signed: the distribution or its signing key is not configured."""


@dataclass(frozen=True)
class SignedAuth:
    policy: str
    signature: str
    key_pair_id: str

    def as_params(self) -> dict[str, str]:
        return {
            POLICY_PARAM: self.policy,
            SIGNATURE_PARAM: self.signature,
            KEY_PAIR_PARAM: self.key_pair_id,
        }


def is_configured() -> bool:
    return bool(settings.CLOUDFRONT_DOMAIN and settings.CLOUDFRONT_KEY_PAIR_ID and settings.CLOUDFRONT_PRIVATE_KEY)


def url_for(key: str) -> str:
    if not settings.CLOUDFRONT_DOMAIN:
        raise CloudFrontError("No CloudFront distribution is configured.")
    return f"https://{settings.CLOUDFRONT_DOMAIN}/{key.lstrip('/')}"


def signed_auth(*, key_prefix: str, expires_at: int) -> SignedAuth:
    resource = url_for(f"{key_prefix.rstrip('/')}/*")
    policy = _policy(resource=resource, expires_at=expires_at)
    return SignedAuth(
        policy=_encode(policy),
        signature=_encode(_sign(policy)),
        key_pair_id=_key_pair_id(),
    )


def authorize(url: str, auth: SignedAuth) -> str:
    parts = urlsplit(url)
    kept = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if name not in AUTH_PARAMS]
    query = urlencode([*kept, *auth.as_params().items()])
    return urlunsplit(parts._replace(query=query))


def signed_url(*, key: str, expires_at: int) -> str:
    url = url_for(key)
    policy = _policy(resource=url, expires_at=expires_at)
    parts = urlsplit(url)
    kept = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if name not in AUTH_PARAMS]
    query = urlencode(
        [
            *kept,
            (EXPIRES_PARAM, str(expires_at)),
            (SIGNATURE_PARAM, _encode(_sign(policy))),
            (KEY_PAIR_PARAM, _key_pair_id()),
        ]
    )
    return urlunsplit(parts._replace(query=query))


def _key_pair_id() -> str:
    if not settings.CLOUDFRONT_KEY_PAIR_ID:
        raise CloudFrontError("No CloudFront key pair is configured.")
    return settings.CLOUDFRONT_KEY_PAIR_ID


def _policy(*, resource: str, expires_at: int) -> bytes:
    return json.dumps(
        {"Statement": [{"Resource": resource, "Condition": {"DateLessThan": {"AWS:EpochTime": expires_at}}}]},
        separators=(",", ":"),
    ).encode()


def _sign(message: bytes) -> bytes:
    # CloudFront verifies RSA-SHA1 and nothing else.
    return _private_key().sign(message, padding.PKCS1v15(), hashes.SHA1())  # noqa: S303


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode().translate(str.maketrans("+=/", "-_~"))


def _private_key() -> rsa.RSAPrivateKey:
    pem = settings.CLOUDFRONT_PRIVATE_KEY
    if not pem:
        raise CloudFrontError("No CloudFront signing key is configured.")
    return _load_private_key(pem)


@lru_cache(maxsize=2)
def _load_private_key(pem: str) -> rsa.RSAPrivateKey:
    text = pem.replace("\\n", "\n").strip()
    try:
        key = serialization.load_pem_private_key(text.encode(), password=None)
    except (ValueError, TypeError) as error:
        logger.error("The CloudFront signing key could not be read: %s", error)
        raise CloudFrontError("The CloudFront signing key could not be read.") from error

    if not isinstance(key, rsa.RSAPrivateKey):
        raise CloudFrontError("The CloudFront signing key must be an RSA private key.")
    return key
