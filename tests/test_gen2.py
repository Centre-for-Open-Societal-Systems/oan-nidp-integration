import unittest
from datetime import date

from openg2p_farmer_profile_dedup.gen2.candidates import (
    CANDIDATES_SQL,
    PENDING,
    REGISTERED,
    Candidate,
    Holder,
    checked_id,
)
from openg2p_farmer_profile_dedup.gen2.mapping import read_entry
from openg2p_farmer_profile_dedup.gen2.service import Gen2DedupService
from openg2p_farmer_profile_dedup.schemas import NidpChunkResult

FIN, FIN2 = "123456789012", "999999999999"
FAN, RID = "1234567890123456", "1" * 29
TODAY = date(2026, 12, 12)


def person(**changes):
    return {
        "fan": FAN,
        "fullName": [
            {"language": "eng", "value": "Abebe Kebede Alemu"},
            {"language": "amh", "value": "አበበ ከበደ አለሙ"},
        ],
        "gender": [{"language": "eng", "value": "Male"}],
        "dateOfBirth": "1990/01/02",
        "photo": "aGk=",
        **changes,
    }


def processed(value, **changes):
    return {"id": value, "status": "PROCESSED", "data": person(**changes),
            "message": "Registration has processed successfully."}


def rejected(value, message="ID not found"):
    return {"id": value, "status": "REJECTED", "data": None, "message": message}


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def execute(self, query, params=None):
        assert str(query) == "SET TRANSACTION READ ONLY"


class FakeRepository:
    def __init__(self, candidates, holders=()):
        self.candidates, self.holders = candidates, holders

    async def fetch(self, session, register_id, kind, limit, after=""):
        return [c for c in self.candidates if c.kind == kind and c.reference > after][:limit]

    async def fetch_holders(self, session, values):
        return [h for h in self.holders if h.id_value in values]


class FakeNidp:
    def __init__(self, entries=(), error=None):
        self.entries, self.error, self.sent = list(entries), error, []

    async def call_get_data_by_id(self, ids):
        self.sent += ids
        if self.error:
            return NidpChunkResult(requested_ids=ids, error=self.error)
        return NidpChunkResult(
            requested_ids=ids,
            response={"response": [e for e in self.entries if e["id"] in ids]},
        )


def candidate(value=FIN, reference="s1", language="", kind=PENDING, column=None):
    column = column or {16: "foundational_id", 12: "fin", 29: "rid"}.get(len(value), "foundational_id")
    return Candidate(kind, reference, "r-" + reference, column, value, language)


class CheckedIdTest(unittest.TestCase):
    def test_fan_then_fin_then_rid_spaces_removed(self):
        self.assertEqual(checked_id({"foundational_id": f" {FAN[:4]} {FAN[4:]}", "fin": FIN, "rid": RID}),
                         ("foundational_id", FAN))
        self.assertEqual(checked_id({"foundational_id": "", "fin": FIN, "rid": RID}), ("fin", FIN))
        self.assertEqual(checked_id({"foundational_id": None, "fin": " ", "rid": RID}), ("rid", RID))

    def test_id_type_by_shape(self):
        self.assertEqual([candidate(v).id_type for v in (FAN, FIN, RID, "12AB")],
                         ["FAN", "FIN", "RID", None])


class CandidateRuleTest(unittest.TestCase):
    def test_bad_format_is_retried_once_the_id_has_a_fayda_shape(self):
        # Checked against Postgres too: BAD_FORMAT with '12345' stays out, with a 12/16/29-digit
        # ID (spaces removed, FAN first) it is retried; ID_CHANGED (fayda_validated NULL) is in.
        for kind in (PENDING, REGISTERED):
            sql = CANDIDATES_SQL[kind]
            self.assertIn("f.fayda_validated IS NOT TRUE", sql)
            self.assertIn("<> 'BAD_FORMAT'", sql)
            self.assertIn(r"'^([0-9]{12}|[0-9]{16}|[0-9]{29})$'", sql)
            self.assertIn(r"regexp_replace(COALESCE(f.foundational_id, ''), '\s', '', 'g')", sql)


class ReadEntryTest(unittest.TestCase):
    """The registry's own rules (nidp_lookup._read)."""

    def test_verified_fin(self):
        reading = read_entry(processed(FIN), FIN, "Amharic", TODAY)
        self.assertEqual(reading.verdict, "verified")
        self.assertEqual(reading.photo, "aGk=")
        values = reading.values
        self.assertEqual((values["foundational_id"], values["fin"]), (FAN, FIN))
        self.assertEqual((values["fin_status"], values["foundational_id_status"]), ("valid", "valid"))
        self.assertEqual(values["fin_description"], "Registration has processed successfully.")
        self.assertEqual((values["first_name"], values["middle_name"], values["last_name"]),
                         ("Abebe", "Kebede", "Alemu"))
        self.assertEqual(values["grandfather_name_amharic"], "አለሙ")
        self.assertEqual((values["first_name_local"], values["local_name_from_fayda"]), ("አበበ", True))
        self.assertEqual((values["gender"], values["birth_date"]), ("Male", date(1990, 1, 2)))
        self.assertEqual(values["foundational_id_expiry_date"], date(2027, 12, 12))
        self.assertIs(values["fayda_validated"], True)
        self.assertEqual(values["fayda_response"], "PROCESSED")

    def test_local_names_only_for_amharic_speakers(self):
        values = read_entry(processed(FIN), FIN, "Oromo", TODAY).values
        self.assertNotIn("first_name_local", values)
        self.assertNotIn("local_name_from_fayda", values)

    def test_rid_result_goes_on_rid_status_and_fin_is_untouched(self):
        values = read_entry(processed(RID), RID, "", TODAY).values
        self.assertEqual((values["rid_status"], values["foundational_id"]), ("valid", FAN))
        self.assertNotIn("fin", values)
        invalid = read_entry(rejected(RID), RID, "", TODAY)
        self.assertEqual(invalid.verdict, "invalid")
        self.assertEqual(invalid.values, {"fayda_validated": False, "fayda_response": "REJECTED",
                                          "rid_status": "invalid", "rid_description": "ID not found"})

    def test_rejected_fin(self):
        reading = read_entry(rejected(FIN), FIN, "", TODAY)
        self.assertEqual((reading.verdict, reading.values["fin_status"]), ("invalid", "invalid"))
        self.assertNotIn("foundational_id_status", reading.values)

    def test_processing_and_unknown_status_are_pending(self):
        for status in ("PROCESSING", "SOMETHING"):
            reading = read_entry({"id": FIN, "status": status}, FIN, "", TODAY)
            self.assertEqual(reading.verdict, "pending")
            self.assertEqual(reading.values, {"fayda_validated": False, "fayda_response": status})

    def test_bad_fan_is_invalid(self):
        reading = read_entry(processed(FIN, fan="123"), FIN, "", TODAY)
        self.assertEqual((reading.verdict, reading.detail),
                         ("invalid", "FAN has invalid format - length"))

    def test_missing_detail_is_incomplete_and_writes_no_profile(self):
        reading = read_entry(processed(FIN, photo=""), FIN, "", TODAY)
        self.assertEqual((reading.verdict, reading.detail), ("incomplete", "missing photo"))
        self.assertEqual(set(reading.values), {"fayda_validated", "fayda_response"})


class CheckTest(unittest.IsolatedAsyncioTestCase):
    async def check(self, candidates, entries=(), holders=(), error=None):
        self.nidp = FakeNidp(entries, error)
        service = Gen2DedupService(FakeSession, FakeRepository(candidates, holders), self.nidp,
                                   today=TODAY)
        return await service.dry_run(50)

    async def test_pending_first_then_registered(self):
        outcomes = await self.check(
            [candidate(FIN2, "r1", kind=REGISTERED), candidate(FIN, "s1")],
            [processed(FIN), processed(FIN2, fan="2" * 16)])
        self.assertEqual([(o.candidate.kind, o.verdict) for o in outcomes],
                         [(PENDING, "verified"), (REGISTERED, "verified")])
        self.assertEqual(outcomes[0].values["enrichment_status"], "COMPLETED")

    async def test_fan_held_by_another_farmer_is_a_duplicate(self):
        [outcome] = await self.check([candidate()], [processed(FIN)],
                                     [Holder(FAN, "registered", "other")])
        self.assertEqual(outcome.verdict, "duplicate")
        self.assertIn("registered:other", outcome.detail)
        self.assertEqual(outcome.photo, "")
        self.assertIs(outcome.values["fayda_validated"], False)
        self.assertNotIn("first_name", outcome.values)
        self.assertTrue(outcome.values["enrichment_remark"].startswith("Fayda: duplicate"))

    async def test_two_farmers_resolving_to_one_fan_are_duplicates(self):
        outcomes = await self.check([candidate(FIN, "s1"), candidate(FIN2, "s2")],
                                    [processed(FIN), processed(FIN2)])
        self.assertEqual([o.verdict for o in outcomes], ["duplicate", "duplicate"])

    async def test_own_record_is_not_a_duplicate(self):
        outcomes = await self.check(
            [candidate(FAN, "s1"), candidate(FAN, "r1", kind=REGISTERED)],
            [processed(FAN, fan=FAN)],
            [Holder(FAN, "pending", "s1"), Holder(FAN, "registered", "r1")])
        # Each holds it itself, but the two of them hold the same FAN.
        self.assertEqual([o.verdict for o in outcomes], ["duplicate", "duplicate"])
        [alone] = await self.check([candidate(FAN, "s1")], [processed(FAN, fan=FAN)],
                                   [Holder(FAN, "pending", "s1")])
        self.assertEqual(alone.verdict, "verified")

    async def test_malformed_id_is_never_sent_and_marked_bad_format(self):
        [outcome] = await self.check([candidate("12AB", column="foundational_id")])
        self.assertEqual(outcome.verdict, "bad_format")
        self.assertEqual(outcome.values["fayda_response"], "BAD_FORMAT")
        self.assertEqual(self.nidp.sent, [])

    async def test_nidp_error_and_missing_answer_write_nothing(self):
        [error] = await self.check([candidate()], error="timeout")
        [missing] = await self.check([candidate()])
        self.assertEqual((error.verdict, error.values), ("nidp_error", {}))
        self.assertEqual((missing.verdict, missing.values), ("no_answer", {}))

    async def test_same_id_asked_once(self):
        await self.check([candidate(FIN, "s1"), candidate(FIN, "r1", kind=REGISTERED)])
        self.assertEqual(self.nidp.sent, [FIN])


if __name__ == "__main__":
    unittest.main()
