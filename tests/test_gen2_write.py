import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from PIL import Image

from openg2p_farmer_profile_dedup.gen2 import approver as approver_module
from openg2p_farmer_profile_dedup.gen2 import partner_client as module
from openg2p_farmer_profile_dedup.gen2.approver import (
    ApprovalFailed,
    ApprovalUnavailable,
    ChangeRequestApprover,
)
from openg2p_farmer_profile_dedup.gen2.attempts import DueStatus, key_of
from openg2p_farmer_profile_dedup.gen2.candidates import PENDING, REGISTERED
from openg2p_farmer_profile_dedup.gen2.partner_client import (
    PartnerApiClient,
    PartnerApiUnavailable,
    RegistryRejected,
)
from openg2p_farmer_profile_dedup.gen2.pending_writer import (
    LOCK_FARMER_SQL,
    LOCK_SUBMISSION_SQL,
    OTHER_HOLDER_SQL,
    PendingWriter,
    PendingWriteRefused,
)
from openg2p_farmer_profile_dedup.gen2.photo import MAX_BYTES, PhotoError, prepare_photo
from openg2p_farmer_profile_dedup.gen2.service import Gen2DedupService
from tests.test_gen2 import (
    FAN,
    FIN,
    FIN2,
    TODAY,
    FakeNidp,
    FakeRepository,
    FakeSession,
    candidate,
    processed,
    rejected,
)

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OK = {"response_header": {"response_status": "SUCCESS"}, "message": {"correlation_id": "cr-1"}}


def image(width=1200, height=1600, mode="RGB", noise=False):
    picture = Image.effect_noise((width, height), 200).convert(mode) if noise else Image.new(mode, (width, height))
    buffer = io.BytesIO()
    picture.save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode()


class ClientTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False)
        handle.write(KEY.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        self.settings = module.get_settings().model_copy(update={
            "gen2_partner_api_url": "http://registry/", "gen2_partner_id": "fayda-dedup",
            "gen2_signing_key_id": "k1", "gen2_signing_key_file": handle.name})
        patcher = patch.object(module, "get_settings", lambda: self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def send(self, status=200, body=OK, error=None):
        self.requests = []

        def handler(request):
            self.requests.append(request)
            if error:
                raise error
            return httpx.Response(status, json=body)

        return await PartnerApiClient(httpx.MockTransport(handler)).send_change_request(
            candidate=candidate(kind=REGISTERED, reference="r1"), verdict="verified",
            values={"first_name_amharic": "አበበ", "birth_date": date(1990, 1, 2)},
            photo={"name": "p.jpg", "type": "image/jpeg", "data": "aGk="})

    async def test_signed_change_request(self):
        self.assertEqual(await self.send(), "cr-1")
        [request] = self.requests
        self.assertEqual(str(request.url), "http://registry/partner/ingest_data?data_model=NIDP_FAYDA_UPDATE")
        sent = json.loads(request.content)
        header, message = sent["header"], sent["message"]
        claims = jwt.decode(header["signature"], KEY.public_key(), algorithms=["RS256"],
                            issuer="fayda-dedup")
        self.assertEqual(jwt.get_unverified_header(header["signature"])["kid"], "k1")
        self.assertEqual(claims["message_id"], header["message_id"])
        self.assertLessEqual(claims["exp"] - claims["iat"], 300)
        # Recomputed the way the registry does, from the received JSON.
        self.assertEqual(claims["body_sha256"], hashlib.sha256(json.dumps(
            message, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest())
        payload = message["payload"]
        self.assertEqual(payload["values"], {"first_name_amharic": "አበበ", "birth_date": "1990-01-02"})
        self.assertEqual((payload["internal_record_id"], payload["checked_id"],
                          payload["checked_id_column"]), ("r-r1", FIN, "fin"))

    async def test_change_request_id_wherever_the_envelope_puts_it(self):
        for body in ({**OK, "message": None, "correlation_id": "cr-2"},
                     {**OK, "message": None, "response": {"correlation_id": "cr-2"}}):
            self.assertEqual(await self.send(body=body), "cr-2")
        self.assertEqual(await self.send(body={"response_header": {"response_status": "SUCCESS"}}), "")
        # Where the Partner API puts it, with one id per section.
        body = {"response_header": {"response_status": "SUCCESS"},
                "response_body": {"response_payload": {"correlation_id": "cr-3,cr-4"}}}
        self.assertEqual(await self.send(body=body), "cr-3,cr-4")

    async def test_error_reported_with_http_200_is_a_rejection(self):
        body = {"response_header": {"response_status": "ERROR", "response_error_code": "E1",
                                    "response_error_message": "pending change request exists"}}
        with self.assertRaisesRegex(RegistryRejected, "E1: pending change request exists"):
            await self.send(body=body)
        with self.assertRaises(RegistryRejected):
            await self.send(status=422, body={"detail": "bad"})
        with self.assertRaises(RegistryRejected):
            await self.send(body=["unexpected"])

    async def test_problems_that_hit_every_farmer_stop_the_run(self):
        for status in (401, 403, 404, 500, 302):
            with self.subTest(status), self.assertRaises(PartnerApiUnavailable):
                await self.send(status=status)
        with self.assertRaises(PartnerApiUnavailable):
            await self.send(error=httpx.ConnectTimeout("slow"))

    def test_missing_configuration_is_named(self):
        self.settings = self.settings.model_copy(update={"gen2_partner_id": ""})
        with self.assertRaisesRegex(PartnerApiUnavailable, "FARMER_DEDUP_GEN2_PARTNER_ID"):
            PartnerApiClient()


class PhotoTest(unittest.TestCase):
    def test_fits_the_registry_limits(self):
        for encoded in (image(), image(noise=True), image(mode="RGBA")):
            data = base64.b64decode(prepare_photo(encoded)["data"])
            self.assertLessEqual(len(data), MAX_BYTES)
            with Image.open(io.BytesIO(data)) as picture:
                self.assertEqual((picture.format, picture.mode), ("JPEG", "RGB"))
                self.assertLessEqual(max(picture.size), 750)
                self.assertAlmostEqual(picture.width / picture.height, 0.75, places=1)

    def test_unreadable(self):
        for encoded in ("aGk=", "***"):
            with self.assertRaises(PhotoError):
                prepare_photo(encoded)


class FakeAwe:
    """The token endpoint and the staff API's task calls."""

    def __init__(self, stages=2, open_after=0, decision_error=None, token_status=200):
        self.stages, self.open_after = stages, open_after
        self.decision_error, self.token_status = decision_error, token_status
        self.decided, self.claimed, self.lists = [], [], 0

    def __call__(self, request):
        path = request.url.path
        if path == "/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "secret-in-body"})
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        assert request.headers["Authorization"] == "Bearer t"
        assert request.headers["X-CSRF-Token"] in request.headers["Cookie"]
        body = json.loads(request.content)
        if path == "/awe/list_my_tasks":
            self.lists += 1
            stage = len(self.decided) + 1
            items = [] if self.lists <= self.open_after or stage > self.stages else [
                {"id": "other", "artifact_id": "cr-9", "stage_order": stage},
                {"id": f"t{stage}", "artifact_id": "cr-1", "stage_order": stage}]
            return httpx.Response(200, json={"response_header": {"response_status": "SUCCESS"},
                                             "data": {"items": items}})
        if path == "/awe/claim_task":
            self.claimed.append(body["task_id"])
        elif path == "/awe/submit_task_decision":
            if self.decision_error:
                return httpx.Response(200, json={"response_header": {
                    "response_status": "ERROR", "response_error_code": "AWE",
                    "response_error_message": self.decision_error}})
            self.decided.append((body["task_id"], body["action"], body["current_stage"],
                                 body["artifact_type"]))
        return httpx.Response(200, json={"response_header": {"response_status": "SUCCESS"}})


class ApproverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = approver_module.get_settings().model_copy(update={
            "gen2_staff_api_url": "http://staff/", "gen2_awe_token_url": "http://staff/token",
            "gen2_awe_client_id": "dedup", "gen2_awe_client_secret": "s",
            "gen2_approval_wait_seconds": 0.05})
        patcher = patch.object(approver_module, "get_settings", lambda: self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def approve(self, awe, change_request_id="cr-1"):
        async def no_wait(_):
            pass
        await ChangeRequestApprover(httpx.MockTransport(awe), sleep=no_wait).approve(change_request_id)

    async def test_claims_and_approves_every_stage_of_its_own_task(self):
        awe = FakeAwe(open_after=2)
        await self.approve(awe)
        self.assertEqual(awe.claimed, ["t1", "t2"])
        self.assertEqual(awe.decided, [("t1", "approve", 1, "registry.change_request"),
                                       ("t2", "approve", 2, "registry.change_request")])

    async def test_failures(self):
        with self.assertRaisesRegex(ApprovalFailed, "no stage 2 task"):
            await self.approve(FakeAwe(stages=1))
        with self.assertRaisesRegex(ApprovalFailed, "AWE: refused"):
            await self.approve(FakeAwe(decision_error="refused"))
        with self.assertRaisesRegex(ApprovalFailed, "no change request id"):
            await self.approve(FakeAwe(), change_request_id="")

    async def test_no_token_stops_without_quoting_the_answer(self):
        with self.assertRaises(ApprovalUnavailable) as caught:
            await self.approve(FakeAwe(token_status=401))
        self.assertNotIn("secret", str(caught.exception))

    def test_missing_configuration_is_named(self):
        self.settings = self.settings.model_copy(update={"gen2_awe_client_secret": ""})
        with self.assertRaisesRegex(ApprovalUnavailable, "FARMER_DEDUP_GEN2_AWE_CLIENT_SECRET"):
            ChangeRequestApprover()


class Result:
    def __init__(self, row=None, scalars=()):
        self.row, self._scalars = row, list(scalars)

    def first(self):
        return SimpleNamespace(**self.row) if self.row else None

    def mappings(self):
        return SimpleNamespace(first=lambda: self.row)

    def scalar(self):
        return self.row

    def scalars(self):
        return SimpleNamespace(all=lambda: self._scalars)


class RegistryDb:
    """Answers the pending writer's statements; records the UPDATE."""

    COLUMNS = ["foundational_id", "fin", "rid", "fayda_validated", "fayda_response", "fin_status",
               "fin_description", "enrichment_status", "enrichment_remark", "first_name",
               "birth_date", "birth_date_ec", "estimated_age"]

    def __init__(self, status=("FINAL", "PENDING"), farmer=None, holder=None, columns=COLUMNS):
        self.status, self.holder, self.columns = status, holder, columns
        self.farmer = farmer if farmer is not None else {"foundational_id": "", "fin": FIN, "rid": ""}
        self.updates = []

    async def execute(self, query, params=None):
        sql = str(query)
        if "information_schema" in sql:
            return Result(scalars=self.columns)
        if sql == LOCK_SUBMISSION_SQL:
            return Result(dict(zip(("draft_status", "approval_status"), self.status))
                          if self.status else None)
        if sql == LOCK_FARMER_SQL:
            return Result(self.farmer or None)
        if sql == OTHER_HOLDER_SQL:
            return Result(self.holder)
        assert sql.startswith("UPDATE g2p_intake_form_farmers SET"), sql
        self.updates.append((sql, params))
        return Result()


class PendingWriterTest(unittest.IsolatedAsyncioTestCase):
    async def write(self, db, values):
        await PendingWriter().write(db, candidate(), values)

    async def test_sets_the_columns_and_clears_the_typed_age(self):
        db = RegistryDb()
        await self.write(db, {"fayda_validated": True, "first_name": "Abebe",
                              "birth_date": date(1990, 1, 2)})
        [(sql, params)] = db.updates
        self.assertIn("birth_date = :v_birth_date", sql)
        self.assertIn("birth_date_ec = NULL", sql)
        self.assertIn("estimated_age = NULL", sql)
        self.assertEqual((params["submission_id"], params["internal_record_id"]), ("s1", "r-s1"))
        self.assertEqual(params["v_first_name"], "Abebe")

    async def test_refusals(self):
        cases = {
            "no longer pending": RegistryDb(status=("FINAL", "APPROVED")),
            "no longer pending ": RegistryDb(status=None),
            "no longer on the intake": RegistryDb(farmer={}),
            "ID changed": RegistryDb(farmer={"foundational_id": "", "fin": FIN2, "rid": ""}),
            # A FAN typed since: the FIN is no longer the ID to check.
            "ID changed ": RegistryDb(farmer={"foundational_id": FAN, "fin": FIN, "rid": ""}),
            "already held by pending:s9": RegistryDb(holder="pending:s9"),
            "has no column foundational_id": RegistryDb(
                columns=[c for c in RegistryDb.COLUMNS if c != "foundational_id"]),
        }
        for reason, db in cases.items():
            with self.subTest(reason), self.assertRaisesRegex(PendingWriteRefused, reason.strip()):
                await self.write(db, {"foundational_id": FAN, "fayda_validated": True})
            self.assertEqual(db.updates, [])

    async def test_unknown_column_is_a_bug_not_a_refusal(self):
        with self.assertRaises(ValueError):
            await self.write(RegistryDb(), {"functional_record_id": "x"})


class Attempts:
    def __init__(self, not_due=(), exhausted=()):
        self.status, self.recorded = DueStatus(set(not_due), set(exhausted)), []

    async def due_status(self, session, candidates):
        return self.status

    async def record(self, session, outcome):
        self.recorded.append(outcome)


class ServiceSession(FakeSession):
    async def commit(self):
        pass


class WriteSession(FakeSession):
    def begin(self):
        return self


class Writer:
    def __init__(self, *errors):
        self.errors, self.written = list(errors), []

    async def write(self, session, candidate, values):
        error = self.errors.pop(0) if self.errors else None
        if error:
            raise error
        self.written.append((candidate.reference, values))


class Client:
    def __init__(self, *errors, answer=None):
        self.errors, self.sent, self.answer = list(errors), [], answer

    async def send_change_request(self, **kwargs):
        error = self.errors.pop(0) if self.errors else None
        if error:
            raise error
        self.sent.append(kwargs)
        return f"cr-{len(self.sent)}" if self.answer is None else self.answer


class Approver:
    def __init__(self, error=None):
        self.error, self.approved = error, []

    async def approve(self, change_request_id):
        if self.error:
            raise self.error
        self.approved.append(change_request_id)


class RunTest(unittest.IsolatedAsyncioTestCase):
    def service(self, candidates, entries, client=None, writer=None, approver=None, **attempts):
        self.attempts, self.nidp = Attempts(**attempts), FakeNidp(entries)
        self.client, self.writer = client or Client(), writer or Writer()
        return Gen2DedupService(WriteSession, FakeRepository(candidates), self.nidp, ServiceSession,
                                self.attempts, self.client, self.writer, approver, today=TODAY)

    def verified(self, value, fan):
        return processed(value, fan=fan, photo=image(300, 400))

    async def test_pending_farmer_is_written_directly_and_its_photo_owed(self):
        await self.service([candidate()], [self.verified(FIN, FAN)]).run(10)
        [(reference, values)] = self.writer.written
        self.assertEqual((reference, values["foundational_id"], values["fin"]), ("s1", FAN, FIN))
        self.assertEqual(values["enrichment_status"], "COMPLETED")
        self.assertEqual(self.client.sent, [])
        [outcome] = self.attempts.recorded
        self.assertEqual((outcome.written, outcome.photo_owed, outcome.error), (True, True, ""))

    async def test_registered_farmer_gets_a_change_request_with_the_photo(self):
        approver = Approver()
        await self.service([candidate(kind=REGISTERED, reference="r1")],
                           [self.verified(FIN, FAN)], approver=approver).run(10)
        [sent] = self.client.sent
        self.assertEqual((sent["verdict"], sent["photo"]["type"]), ("verified", "image/jpeg"))
        self.assertEqual(self.writer.written, [])
        self.assertEqual(approver.approved, ["cr-1"])
        [outcome] = self.attempts.recorded
        self.assertEqual((outcome.change_request_id, outcome.approved), ("cr-1", True))

    async def test_every_section_change_request_is_approved_and_none_for_status_only(self):
        approver = Approver()
        await self.service([candidate(kind=REGISTERED, reference="r1")], [self.verified(FIN, FAN)],
                           client=Client(answer="cr-a,cr-b"), approver=approver).run(10)
        self.assertEqual(approver.approved, ["cr-a", "cr-b"])
        approver = Approver()
        await self.service([candidate(FIN2, "r2", kind=REGISTERED)], [rejected(FIN2)],
                           client=Client(answer=""), approver=approver).run(10)
        [outcome] = self.attempts.recorded
        self.assertEqual((approver.approved, outcome.written, outcome.error), ([], True, ""))

    async def test_without_auto_approve_the_change_request_waits(self):
        await self.service([candidate(kind=REGISTERED, reference="r1")],
                           [self.verified(FIN, FAN)]).run(10)
        [outcome] = self.attempts.recorded
        self.assertEqual((outcome.written, outcome.approved), (True, False))

    async def test_failed_approval_keeps_the_change_request(self):
        await self.service([candidate(kind=REGISTERED, reference="r1")], [self.verified(FIN, FAN)],
                           approver=Approver(ApprovalFailed("no stage 1 task"))).run(10)
        [outcome] = self.attempts.recorded
        self.assertEqual((outcome.written, outcome.change_request_id, outcome.error),
                         (True, "cr-1", "approval: no stage 1 task"))

    async def test_status_only_results_are_written_too(self):
        await self.service([candidate(FIN, "s1"), candidate(FIN2, "r2", kind=REGISTERED)],
                           [rejected(FIN), rejected(FIN2)]).run(10)
        [(_, values)] = self.writer.written
        self.assertEqual((values["fin_status"], values["fayda_validated"]), ("invalid", False))
        [sent] = self.client.sent
        self.assertEqual((sent["verdict"], sent["photo"]), ("invalid", None))

    async def test_nidp_down_writes_nothing_but_records_the_attempt(self):
        self.service([candidate()], [])
        self.nidp.error = "timeout"
        service = Gen2DedupService(WriteSession, FakeRepository([candidate()]), self.nidp,
                                   ServiceSession, self.attempts, self.client, self.writer)
        await service.run(10)
        self.assertEqual((self.writer.written, self.client.sent), ([], []))
        self.assertEqual(self.attempts.recorded[0].verdict, "nidp_error")

    async def test_refusals_do_not_stop_the_others(self):
        writer = Writer(PendingWriteRefused("the intake is no longer pending"))
        client = Client(RegistryRejected("E1: pending change request exists"))
        await self.service(
            [candidate(FIN, "s1"), candidate(FIN2, "s2"),
             candidate(FIN, "r1", kind=REGISTERED), candidate(FIN2, "r2", kind=REGISTERED)],
            [rejected(FIN), rejected(FIN2)], client, writer).run(10)
        self.assertEqual([(o.written, o.error) for o in self.attempts.recorded], [
            (False, "the intake is no longer pending"), (True, ""),
            (False, "E1: pending change request exists"), (True, "")])

    async def test_unavailable_stops_and_keeps_what_was_done(self):
        service = self.service(
            [candidate(FIN, "r1", kind=REGISTERED), candidate(FIN2, "r2", kind=REGISTERED)],
            [rejected(FIN), rejected(FIN2)], Client(None, PartnerApiUnavailable("down")))
        with self.assertRaises(PartnerApiUnavailable):
            await service.run(10)
        self.assertEqual([o.candidate.reference for o in self.attempts.recorded], ["r1"])

    async def test_bad_photo_is_not_half_written(self):
        await self.service([candidate(kind=REGISTERED, reference="r1")], [processed(FIN)]).run(10)
        self.assertEqual(self.client.sent, [])
        self.assertTrue(self.attempts.recorded[0].error.startswith("photo:"))

    async def test_farmers_not_due_or_exhausted_are_not_sent_to_fayda(self):
        waiting, spent = candidate(FIN, "s1"), candidate(FIN2, "s2")
        fresh = candidate("1" * 29, "s3")
        service = self.service([waiting, spent, fresh], [],
                               not_due=[key_of(waiting), key_of(spent)], exhausted=[key_of(spent)])
        await service.run(10)
        self.assertEqual(self.nidp.sent, ["1" * 29])
        self.assertEqual(service.exhausted, 1)

    async def test_limit_counts_pending_before_registered(self):
        await self.service([candidate(FIN, "r1", kind=REGISTERED), candidate(FIN2, "s1")], []).run(1)
        self.assertEqual([o.candidate.kind for o in self.attempts.recorded], [PENDING])


if __name__ == "__main__":
    unittest.main()
