"""Reads one NIDP getDataById entry into Gen 2 farmer columns.

The rules are the registry's own (farmer extension, nidp_lookup.py `_read`), so a
farmer checked on arrival and a farmer retried here end up with the same columns:
the FAN goes in foundational_id, a typed FIN stays in fin, and the result of the
ID that was checked goes on <column>_status / <column>_description.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

# The column a Fayda ID belongs in, by length: foundational_id holds the FAN only.
ID_COLUMNS = {16: "foundational_id", 12: "fin", 29: "rid"}
GENDER_CODES = {"male": "Male", "female": "Female"}  # Master Data GENDER list
# fayda_response when NIDP gave no status of its own.
NIDP_ERROR, BAD_FORMAT = "NIDP_ERROR", "BAD_FORMAT"

VERIFIED = "verified"
INVALID = "invalid"
INCOMPLETE = "incomplete"  # PROCESSED, but a name, gender, birth date or photo is missing
PROCESSING = "pending"  # NIDP has not finished with the ID


@dataclass
class Reading:
    verdict: str
    values: dict[str, Any] = field(default_factory=dict)
    photo: str = ""  # base64, only when verified
    detail: str = ""


def compact(value: Any) -> str:
    return "".join(str(value or "").split())


def _localized(values: Any, language: str) -> str:
    for value in values if isinstance(values, list) else []:
        if isinstance(value, dict) and value.get("language") == language:
            return str(value.get("value") or "").strip()
    return ""


def _birth_date(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value or ""), "%Y/%m/%d").date()
    except ValueError:
        return None


def read_entry(entry: dict[str, Any], checked: str, language: str, today: date) -> Reading:
    """The verdict and the columns to write for NIDP's entry about `checked`."""
    status, data = entry.get("status"), entry.get("data")
    detail = str(entry.get("message") or "")[:500]
    column = ID_COLUMNS[len(checked)]
    values: dict[str, Any] = {"fayda_validated": False, "fayda_response": status or "NO_STATUS"}

    if status in ("REJECTED", "FAILED", None) or (status == "PROCESSED" and not isinstance(data, dict)):
        values.update({f"{column}_status": "invalid", f"{column}_description": detail})
        return Reading(INVALID, values, "", detail)
    if status != "PROCESSED":  # PROCESSING, or a status the registry does not know either
        return Reading(PROCESSING, values, "", detail)

    fan = compact(data.get("fan"))
    if not (fan.isdigit() and len(fan) == 16):
        detail = "FAN has invalid format - length"
        values.update({f"{column}_status": "invalid", f"{column}_description": detail})
        return Reading(INVALID, values, "", detail)

    english = (_localized(data.get("fullName"), "eng").split() + ["", "", ""])[:3]
    amharic = (_localized(data.get("fullName"), "amh").split() + ["", "", ""])[:3]
    gender = GENDER_CODES.get(_localized(data.get("gender"), "eng").casefold(), "")
    birth_date = _birth_date(data.get("dateOfBirth"))
    photo = str(data.get("photo") or "")
    missing = [name for name, present in (("English names", all(english)),
                                          ("Amharic names", all(amharic)),
                                          ("gender", gender), ("birth date", birth_date),
                                          ("photo", photo))
               if not present]
    if missing:
        return Reading(INCOMPLETE, values, "", "missing " + ", ".join(missing))

    values.update({
        "first_name": english[0], "middle_name": english[1], "last_name": english[2],
        "first_name_amharic": amharic[0], "father_name_amharic": amharic[1],
        "grandfather_name_amharic": amharic[2],
        "gender": gender, "birth_date": birth_date,
        "foundational_id": fan, "has_national_id": True,
        "foundational_id_status": "valid",
        # NIDP gives no expiry; Gen 1 and the registry put a year from the check.
        "foundational_id_expiry_date": today + timedelta(days=365),
        "fayda_validated": True,
        f"{column}_status": "valid",
    })
    if detail:
        values[f"{column}_description"] = detail
    if column == "fin":
        values["fin"] = checked  # the typed FIN stays the farmer's fin
    if language.strip().casefold() == "amharic":
        values.update({"first_name_local": amharic[0], "middle_name_local": amharic[1],
                       "last_name_local": amharic[2], "local_name_from_fayda": True})
    return Reading(VERIFIED, values, photo, "")
