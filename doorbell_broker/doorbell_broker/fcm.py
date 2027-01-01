"""Firebase Cloud Messaging HTTP v1 client using service-account RS256 OAuth2."""

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_FCM_ENDPOINT = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
TIMEOUT = aiohttp.ClientTimeout(total=10)


def _b64url(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")


def _redact_token(token):
    if not token:
        return "<empty>"
    return f"…{token[-6:]}" if len(token) > 6 else "…"


def _default_rs256_signer(private_key_pem, signing_input):
    # Imported lazily so unit tests with a stub signer run without cryptography installed.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    return key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())


@dataclass
class FcmConfig:
    project_id: str
    client_email: str
    private_key: str
    token_uri: str = DEFAULT_TOKEN_URI

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Firebase service account JSON must be an object")
        project_id = str(data.get("project_id", "")).strip()
        client_email = str(data.get("client_email", "")).strip()
        private_key = str(data.get("private_key", "")).strip()
        token_uri = str(data.get("token_uri") or DEFAULT_TOKEN_URI).strip()
        missing = [
            name
            for name, value in (
                ("project_id", project_id),
                ("client_email", client_email),
                ("private_key", private_key),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Firebase credentials missing required fields: {', '.join(missing)}")
        return cls(
            project_id=project_id,
            client_email=client_email,
            private_key=private_key,
            token_uri=token_uri,
        )

    @classmethod
    def from_file(cls, path):
        raw = Path(path).read_text(encoding="utf-8")
        return cls.from_dict(json.loads(raw))


@dataclass
class FcmResult:
    ok: bool
    status: int
    error: str = ""
    invalid_token: bool = False


class FcmClient:
    def __init__(self, config, session=None, signer=None, fcm_endpoint_template=None):
        self.config = config
        self._external_session = session
        self._owned_session = None
        self._signer = signer or _default_rs256_signer
        self._endpoint = (fcm_endpoint_template or DEFAULT_FCM_ENDPOINT).format(
            project_id=config.project_id
        )
        self._access_token = None
        self._access_token_exp = 0

    async def _session(self):
        if self._external_session is not None:
            return self._external_session
        if self._owned_session is None or self._owned_session.closed:
            self._owned_session = aiohttp.ClientSession(timeout=TIMEOUT)
        return self._owned_session

    async def close(self):
        if self._owned_session is not None and not self._owned_session.closed:
            await self._owned_session.close()
        self._owned_session = None

    def _build_jwt(self, now=None):
        iat = int(time.time() if now is None else now)
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {
            "iss": self.config.client_email,
            "scope": FCM_SCOPE,
            "aud": self.config.token_uri,
            "iat": iat,
            "exp": iat + 3600,
        }
        signing_input = (
            f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
            f"{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
        ).encode("ascii")
        signature = self._signer(self.config.private_key, signing_input)
        return f"{signing_input.decode('ascii')}.{_b64url(signature)}"

    async def _get_access_token(self, force_refresh=False):
        now = time.time()
        if not force_refresh and self._access_token and now < self._access_token_exp - 120:
            return self._access_token
        assertion = self._build_jwt(now)
        session = await self._session()
        async with session.post(
            self.config.token_uri,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        ) as resp:
            body_text = await resp.text(errors="replace")
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"OAuth2 token request failed (HTTP {resp.status}): {body_text[:200]}")
            data = json.loads(body_text)
        token = data.get("access_token")
        if not token:
            raise RuntimeError("OAuth2 token response missing access_token")
        expires_in = int(data.get("expires_in", 3600))
        self._access_token = token
        self._access_token_exp = now + expires_in
        return token

    async def send_data(self, fcm_token, data, ttl_seconds=45):
        if not fcm_token:
            return FcmResult(ok=False, status=0, error="missing FCM token", invalid_token=True)
        payload = {
            "message": {
                "token": fcm_token,
                "data": {str(k): str(v) for k, v in data.items()},
                "android": {
                    "priority": "HIGH",
                    "ttl": f"{max(0, int(ttl_seconds))}s",
                },
            }
        }
        try:
            for attempt in range(2):
                access_token = await self._get_access_token(force_refresh=(attempt == 1))
                session = await self._session()
                async with session.post(
                    self._endpoint,
                    json=payload,
                    headers={"Authorization": f"Bearer {access_token}"},
                ) as resp:
                    text = await resp.text(errors="replace")
                    if resp.status == 401 and attempt == 0:
                        self._access_token = None
                        continue
                    if 200 <= resp.status < 300:
                        return FcmResult(ok=True, status=resp.status)
                    invalid = _is_invalid_token_error(text)
                    summary = _extract_error(text, fcm_token) or f"HTTP {resp.status}"
                    return FcmResult(
                        ok=False,
                        status=resp.status,
                        error=summary,
                        invalid_token=invalid,
                    )
        except (aiohttp.ClientError, RuntimeError, ValueError) as exc:
            return FcmResult(
                ok=False,
                status=0,
                error=str(exc).replace(fcm_token, _redact_token(fcm_token))[:200],
            )
        return FcmResult(ok=False, status=401, error="FCM rejected OAuth token after refresh")


def _is_invalid_token_error(body_text):
    upper = (body_text or "").upper()
    return "UNREGISTERED" in upper or "INVALID_ARGUMENT" in upper


def _extract_error(body_text, fcm_token):
    try:
        parsed = json.loads(body_text)
        err = parsed.get("error", {})
        code = err.get("status", "")
        message = err.get("message", "")
        combined = f"{code}: {message}".strip(": ")
    except ValueError:
        combined = (body_text or "").strip()[:200]
    if fcm_token:
        combined = combined.replace(fcm_token, _redact_token(fcm_token))
    return combined[:200]
