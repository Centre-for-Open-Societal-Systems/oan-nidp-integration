"""Approves the service's own change requests, stage by stage, when
FARMER_DEDUP_GEN2_AUTO_APPROVE is on.

It acts as the registry's service-account approver, the way
service-account-nrlais-approver is named on the farmer change request policy
(awe_meta_data/61_nrlais_approver.sql): an approver rule for this service's
account must be added to every stage on the registry. It signs in with client
credentials and decides its tasks through the staff API, like the db-seed sample
loader does for people.
"""

import asyncio
import time
import uuid

import httpx

from ..config import get_settings

ARTIFACT = "registry.change_request"
PAGE_SIZE = 100
MAX_PAGES = 20
COMMENT = "Fayda result from the national ID dedup service"


class ApprovalUnavailable(Exception):
    """Auto-approval cannot work at all (not configured, no token, staff API down)."""


class ApprovalFailed(Exception):
    """This change request was not approved."""


class ChangeRequestApprover:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep):
        settings = get_settings()
        missing = [
            "FARMER_DEDUP_" + name.upper()
            for name in ("gen2_staff_api_url", "gen2_awe_token_url",
                         "gen2_awe_client_id", "gen2_awe_client_secret")
            if not getattr(settings, name)
        ]
        if missing:
            raise ApprovalUnavailable("auto-approval is on but not configured: set "
                                      + ", ".join(missing))
        self.settings = settings
        self.transport = transport
        self.sleep = sleep
        self.api_url = settings.gen2_staff_api_url.rstrip("/")
        self._token: tuple[str, float] | None = None

    async def approve(self, change_request_id: str) -> None:
        if not change_request_id:
            raise ApprovalFailed("the registry gave no change request id")
        async with httpx.AsyncClient(timeout=self.settings.gen2_timeout_seconds,
                                     transport=self.transport) as client:
            for stage in range(1, self.settings.gen2_approval_stages + 1):
                task = await self._wait_for_task(client, change_request_id, stage)
                await self._post(client, "/awe/claim_task", {"task_id": task["id"]})
                await self._post(client, "/awe/submit_task_decision", {
                    "task_id": task["id"], "action": "approve", "comment": COMMENT,
                    "artifact_id": change_request_id, "artifact_type": ARTIFACT,
                    "current_stage": stage,
                })

    async def _wait_for_task(self, client, change_request_id: str, stage: int) -> dict:
        deadline = time.monotonic() + self.settings.gen2_approval_wait_seconds
        while True:
            task = await self._find_task(client, change_request_id, stage)
            if task:
                return task
            if time.monotonic() >= deadline:
                raise ApprovalFailed(f"no stage {stage} task for this service within "
                                     f"{self.settings.gen2_approval_wait_seconds:g}s")
            await self.sleep(2)

    async def _find_task(self, client, change_request_id: str, stage: int) -> dict | None:
        for page in range(1, MAX_PAGES + 1):
            data = await self._post(client, "/awe/list_my_tasks", {
                "status": "open", "artifact_type": ARTIFACT, "page": page, "page_size": PAGE_SIZE,
            })
            items = (data.get("data") or {}).get("items") or []
            for task in items:
                if (str(task.get("artifact_id")) == change_request_id
                        and int(task.get("stage_order") or 0) == stage):
                    return task
            if len(items) < PAGE_SIZE:
                return None
        return None

    async def _post(self, client, path: str, body: dict) -> dict:
        csrf = uuid.uuid4().hex
        headers = {"Authorization": f"Bearer {await self._bearer(client)}",
                   "X-CSRF-Token": csrf, "Cookie": f"X-CSRF-Token={csrf}"}
        try:
            response = await client.post(self.api_url + path, json=body, headers=headers)
        except httpx.HTTPError as error:
            raise ApprovalUnavailable(f"{type(error).__name__} calling the staff API") from None
        if response.status_code in (401, 403, 404, 405) or response.status_code >= 500:
            raise ApprovalUnavailable(f"HTTP {response.status_code} from {path}")
        try:
            reply = response.json()
        except ValueError:
            raise ApprovalFailed(f"{path}: HTTP {response.status_code} with an unexpected body") from None
        header = reply.get("response_header") or {}
        if response.status_code >= 400 or str(header.get("response_status", "SUCCESS")).upper() != "SUCCESS":
            raise ApprovalFailed(f"{path}: {header.get('response_error_code') or response.status_code}: "
                                 f"{header.get('response_error_message') or 'no message'}")
        return reply

    async def _bearer(self, client) -> str:
        if self._token and self._token[1] > time.monotonic() + 30:
            return self._token[0]
        try:
            response = await client.post(self.settings.gen2_awe_token_url, data={
                "grant_type": "client_credentials",
                "client_id": self.settings.gen2_awe_client_id,
                "client_secret": self.settings.gen2_awe_client_secret,
            })
            response.raise_for_status()
            body = response.json()
            token, lifetime = body["access_token"], float(body.get("expires_in", 60))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            # Responses and exceptions can carry the secret; give a fixed reason.
            raise ApprovalUnavailable("no token from FARMER_DEDUP_GEN2_AWE_TOKEN_URL") from None
        self._token = (token, time.monotonic() + lifetime)
        return token
