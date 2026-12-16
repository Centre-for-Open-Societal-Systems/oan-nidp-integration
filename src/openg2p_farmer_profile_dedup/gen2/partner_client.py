"""Asks the Gen 2 registry for a change request to an approved farmer, through the partner API.

The message is signed the way the registry checks ODK, Pula and NRLAIS messages
(farmer extension, odk/signature.py): an RS256 token over the sender, the message
id and the message's SHA-256, valid for a few minutes. The registry turns it into
a change request and starts its approval workflow, like nrlais_ingest.py. The
contract is in docs/GEN2_PARTNER_API_CONTRACT.md.
"""

import hashlib
import json
import time
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import jwt

from ..config import get_settings
from .candidates import Candidate

SIGNATURE_SECONDS = 120


class PartnerApiUnavailable(Exception):
    """The API cannot be used at all (down, not found, not authorized)."""


class RegistryRejected(Exception):
    """The registry refused this one change."""


def message_sha256(message: dict) -> str:
    # Must match the registry byte for byte.
    encoded = json.dumps(message, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _json_values(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value.isoformat() if isinstance(value, date) else value
            for key, value in values.items()}


def _correlation_id(body: Any) -> str:
    """The change request ids the registry answers with (comma separated, "" when none was
    needed), wherever its envelope puts them; the Partner API uses response_body.response_payload."""
    if not isinstance(body, dict):
        return ""
    response_body = body.get("response_body") if isinstance(body.get("response_body"), dict) else {}
    for holder in (response_body.get("response_payload"), body, body.get("message"), body.get("response")):
        if isinstance(holder, dict) and holder.get("correlation_id"):
            return str(holder["correlation_id"])
    return ""


class PartnerApiClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        settings = get_settings()
        missing = [
            "FARMER_DEDUP_" + name.upper()
            for name in ("gen2_partner_api_url", "gen2_partner_id",
                         "gen2_signing_key_id", "gen2_signing_key_file")
            if not getattr(settings, name)
        ]
        if missing:
            raise PartnerApiUnavailable("not configured: set " + ", ".join(missing))
        try:
            self.key = Path(settings.gen2_signing_key_file).read_text()
        except OSError as error:
            raise PartnerApiUnavailable(f"signing key cannot be read: {error.strerror}") from None
        self.settings = settings
        self.transport = transport
        self.url = settings.gen2_partner_api_url.rstrip("/") + settings.gen2_write_path

    def build_envelope(self, message: dict) -> dict:
        message_id = str(uuid.uuid4())
        now = int(time.time())
        signature = jwt.encode(
            {
                "iss": self.settings.gen2_partner_id,
                "iat": now,
                "exp": now + SIGNATURE_SECONDS,
                "message_id": message_id,
                "body_sha256": message_sha256(message),
            },
            self.key,
            algorithm="RS256",
            headers={"kid": self.settings.gen2_signing_key_id},
        )
        return {
            "header": {
                "sender_id": self.settings.gen2_partner_id,
                "message_id": message_id,
                "signature": signature,
                "signature_algorithm": "RS256",
            },
            "message": message,
        }

    async def send_change_request(
        self, *, candidate: Candidate, verdict: str, values: dict[str, Any],
        photo: dict[str, str] | None,
    ) -> str:
        """The new change request's id ("" when the registry did not say)."""
        message = {
            "payload": {
                "internal_record_id": candidate.internal_record_id,
                # What was checked: the registry refuses the change if it changed since.
                "checked_id": candidate.id_value,
                "checked_id_column": candidate.id_column,
                "verdict": verdict,
                "values": _json_values(values),
                "photo": photo,
            }
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.gen2_timeout_seconds, transport=self.transport
            ) as client:
                response = await client.post(
                    self.url, params={"data_model": self.settings.gen2_data_model},
                    json=self.build_envelope(message))
        except httpx.HTTPError as error:
            raise PartnerApiUnavailable(f"{type(error).__name__} calling {self.url}") from None
        return self._check(response)

    def _check(self, response: httpx.Response) -> str:
        status = response.status_code
        # A missing route, a refused signature or a broken server fails every farmer.
        if status in (401, 403, 404, 405) or status >= 500 or 300 <= status < 400:
            raise PartnerApiUnavailable(f"HTTP {status} from {self.url}")
        try:
            body = response.json()
            header = body["response_header"]
            result = str(header["response_status"]).upper()
        except (ValueError, KeyError, TypeError):
            raise RegistryRejected(f"HTTP {status} with an unexpected body") from None
        # The registry reports errors with HTTP 200, so the body decides.
        if status >= 400 or result != "SUCCESS":
            raise RegistryRejected(
                f"{header.get('response_error_code') or status}: "
                f"{header.get('response_error_message') or 'no message'}"
            )
        return _correlation_id(body)
