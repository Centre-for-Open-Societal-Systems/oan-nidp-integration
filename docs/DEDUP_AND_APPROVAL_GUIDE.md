# Farmer Profile Dedup & Approval Service: Guide and Health Check

This guide explains what the `openg2p-farmer-profile-dedup` service does, how to run and
monitor it, and which problems to watch for. It is written for the people who operate the
service and review its results. Section 7 lists the issues found in a code review on
2026-10-23. Each one says what you would see in the data and how to fix it.

---

## 1. What the service does

One service runs two background workers. Both talk directly to the **farmer profile database**
(the Odoo/OpenG2P PostgreSQL database), not through Odoo.

```
                ┌──────────────────────────── farmer profile DB ────────────────────────────┐
                │  res_partner (farmers)    g2p_reg_id (UID / FAN / RID / FIN)    ir_attachment│
                └───────▲───────────────────────────▲────────────────────────────────▲──────┘
                        │ 3. write names, gender,   │ 3. write ID status,            │ 3. write photo
                        │    birthdate, photo       │    new FAN                     │
 ┌──────────────────────┴───────────────────────────┴────────────────────────────────┴──────┐
 │ WORKER 1: National ID dedup                                                              │
 │   1. pick farmers that have no photo yet, take their UID/FAN/RID                         │
 │   2. send the IDs to NIDP (Fayda) getDataById, 10 IDs per call                           │
 │   3. write what NIDP returns back to the farmer                                          │
 │   4. log every ID to the service DB (farmer_dedup_item)                                  │
 └──────────────────────────────────────────────┬───────────────────────────────────────────┘
                                                │ farmer_dedup_item: fayda_processed = true,
                                                │ fayda_response_status = PROCESSED
 ┌──────────────────────────────────────────────▼───────────────────────────────────────────┐
 │ WORKER 2: Farmer approval                                                                │
 │   1. take farmers whose ID was successfully processed by worker 1                         │
 │   2. run the approval validations (identity, IDs, phone, location, household, land, ...) │
 │   3. if no critical failure: state = 'approved', farmer_id = 'FR-' + unique_id           │
 │   4. log every farmer to the service DB (farmer_approval_item)                           │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
```

Both workers run every `INTERVAL_SECONDS` (default 300 s). A PostgreSQL advisory lock makes
sure only one copy of each worker runs at a time, even with several pods.

---

## 2. Worker 1: National ID dedup, step by step

| Step | What happens | Where in the code |
|---|---|---|
| **1. Pick pending IDs** | Farmers that are `is_farmer='yes'`, registrants, not groups, active, and **have no `image_1920` attachment**. A farmer with no photo is treated as "not deduplicated yet". All their UID, FAN and RID values are taken, ordered by farmer id, up to `FETCH_LIMIT` (1000). | `repositories/farmer_id_repository.py` |
| **2. Call NIDP** | IDs are sent to `getDataById` in chunks of `CHUNK_LIMIT` (10). | `services/nidp_client.py` |
| **3a. NIDP says PROCESSED with data** | The farmer gets the NIDP values: English/Amharic names, gender, birthdate, birth place, photo, `registration_date = today`. The FAN from the response is saved as a registrant ID (valid if it has 16 digits). The ID that was sent is marked valid. | `services/response_transformer.py`, `repositories/farmer_update_repository.py` |
| **3b. NIDP says FAILED / REJECTED / no data** | Only the ID that was sent is marked `invalid`, with NIDP's message as the description. The farmer's details are not changed. | same |
| **4. Mark as done** | There is no "done" flag. A farmer stops being picked only once a **photo attachment exists**. | (see issue D1) |
| **5. Log** | One row per ID in `farmer_dedup_item`, with `fayda_processed`, `fayda_response_status`, `id_status` and `id_description`. | `repositories/log_repository.py` |

A response counts as a **complete valid update** only when all of these fields are filled in:
`name, given_name, family_name, gender, birthdate, image_1920, first_name_amh, family_name_amh,
gf_name_amh, gf_name_eng` (`REQUIRED_UPDATE_FIELDS`). Only complete updates set
`fayda_processed = true`, and only those farmers are passed to the approval worker.

## 3. Worker 2: Farmer approval, step by step

| Step | What happens |
|---|---|
| **1. Pick candidates** | From the service log: only `farmer_dedup_item` rows that were written to the farmer DB (`update_status = 'updated'`; dry-run and NIDP-error rows are ignored). For each farmer and ID type in `APPROVAL_VALID_ID_TYPES` (UID, FIN, FAN, RID) the latest such row is taken, and the farmer is a candidate if at least one of those latest rows has `fayda_processed = true` and `fayda_response_status = 'PROCESSED'`. Ordered by farmer id, up to `APPROVAL_FETCH_LIMIT` (1000). |
| **2. Validate** | The same rules as the offline script `approve_farmer_records_validation_db.py`: names and age, national IDs (including duplicates across farmers), phones, location hierarchy, household, socio-economic, farming, land (ID, area, certificate, kebele) and enumerator. |
| **3. Approve** | Farmers with no critical failure get `state = 'approved'` and `farmer_id = 'FR-' + unique_id`. The update only applies if the farmer is still `draft`. |
| **4. Log** | One row per farmer in `farmer_approval_item`: `ready`, `approved`, `issue_codes`, `warnings`. |

---

## 4. Configuration you will actually touch

All settings are environment variables with the prefix `FARMER_DEDUP_`, set in `.env` or in the
deployment.

| Setting | Default | What it controls |
|---|---|---|
| `DB_HOSTNAME`, `DB_PORT`, `DB_NAME`, `DB_USERNAME`, `DB_PASSWORD` | – | Farmer profile database |
| `SERVICE_DB_*` | falls back to the farmer DB | Where the service keeps its own log tables |
| `NIDP_GET_DATA_BY_ID_URL` | – | Fayda `getDataById` endpoint |
| `NIDP_TIMEOUT_SECONDS` | 1000 | How long to wait for NIDP per chunk |
| `ODOO_FILESTORE_DIR` | empty | **Must point at Odoo's filestore**, otherwise photos are never saved (see D1) |
| `BACKGROUND_ENABLED` / `APPROVAL_BACKGROUND_ENABLED` | false | Turn each worker on |
| `DRY_RUN` / `APPROVAL_DRY_RUN` | true | `true` = only log, never write to the farmer DB |
| `FETCH_LIMIT` / `APPROVAL_FETCH_LIMIT` | 1000 | Records per cycle |
| `CHUNK_LIMIT` | 10 | IDs per NIDP call |
| `INTERVAL_SECONDS` / `APPROVAL_INTERVAL_SECONDS` | 300 | Pause between cycles |
| `INCLUDE_ID_TYPES` | `UID,FAN,RID` | Which IDs are sent to NIDP |
| `RERUN_INVALID_RECORDS` | true | Re-send IDs that NIDP already rejected |
| `REQUIRED_UPDATE_FIELDS` | 10 fields (above) | What counts as a complete NIDP update |
| `APPROVAL_REQUIRE_FAN`, `APPROVAL_REQUIRE_VALID_FAN` | false | Extra approval rules |
| `APPROVAL_WRITE_UID` | empty | Odoo user stamped as `write_uid` on approval |
| `PARTNER_UNIQUE_ID_PREFIX` | empty | Testing only: limit both workers to farmers whose unique_id starts with this |

---

## 5. Running and monitoring

### Start and stop
```bash
docker compose up -d                              # start
docker compose logs -f farmer-profile-dedup       # follow logs
docker compose down                               # stop
```

### Is it alive, and what did the last cycle do?
```bash
curl http://<host>:8001/health
curl http://<host>:8001/national-id-dedup/status
curl http://<host>:8001/farmer-approval/status
```

### Try one cycle by hand without writing anything
```bash
curl -X POST http://<host>:8001/national-id-dedup/run-once \
  -H 'Content-Type: application/json' -d '{"limit": 10, "dry_run": true}'

curl -X POST http://<host>:8001/farmer-approval/run-once \
  -H 'Content-Type: application/json' -d '{"limit": 10, "dry_run": true}'
```

### Going live: checklist
1. `ODOO_FILESTORE_DIR` points at the **same** filestore Odoo uses. In Docker/Kubernetes, mount
   the same volume into the service container.
2. Run once with `dry_run: true` and read `farmer_dedup_item` / `farmer_approval_item`.
3. Set `DRY_RUN=false` first (dedup only). Let it run a few cycles and check section 6.
4. Only then set `APPROVAL_DRY_RUN=false`.

---

## 6. Health checks (copy into DBeaver)

Queries marked **[service DB]** run on the service log database. That is the same as the farmer
DB if `SERVICE_DB_*` is not set. Queries marked **[farmer DB]** run on the farmer profile
database. All of them only read.

### 6.1 Last 10 cycles of each worker [service DB]
```sql
SELECT id, started_at, finished_at - started_at AS took, status, dry_run,
       fetched_count, sent_to_nidp_count, nidp_error_count,
       processed_count, failed_count, updated_count, error_message
FROM farmer_dedup_run ORDER BY id DESC LIMIT 10;

SELECT id, started_at, finished_at - started_at AS took, status, dry_run,
       fetched_count, ready_count, approved_count, blocked_count, error_count, error_message
FROM farmer_approval_run ORDER BY id DESC LIMIT 10;
```
**Healthy:** `status` is `db_update_complete`, `nidp_error_count` is 0 or close to it, and
`processed_count` / `approved_count` are above 0 in most cycles. **Warning sign:**
`fetched_count` is the same every cycle while `processed_count` and `approved_count` stay at 0.
That is the "stuck window" problem (D2 / A1).

### 6.2 Is the dedup backlog going down? [farmer DB]
```sql
SELECT COUNT(DISTINCT rp.id) AS farmers_waiting_for_dedup
FROM res_partner rp
JOIN g2p_reg_id gid ON gid.partner_id = rp.id
JOIN g2p_id_type t  ON t.id = gid.id_type
WHERE rp.is_farmer = 'yes' AND rp.is_registrant AND rp.is_group = FALSE AND rp.active
  AND t.name IN ('UID', 'FAN', 'RID')
  AND NULLIF(BTRIM(gid.value), '') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM ir_attachment a
                  WHERE a.res_model = 'res.partner' AND a.res_field = 'image_1920'
                    AND a.res_id = rp.id);
```
Run it daily. The number should go down.

### 6.3 Farmers sent to NIDP again and again [service DB]
```sql
SELECT partner_id, COUNT(*) AS times_sent, COUNT(DISTINCT run_id) AS runs,
       MIN(created_at) AS first_sent, MAX(created_at) AS last_sent,
       STRING_AGG(DISTINCT COALESCE(fayda_response_status, update_status), ', ') AS outcomes
FROM farmer_dedup_item
GROUP BY partner_id
HAVING COUNT(DISTINCT run_id) > 3
ORDER BY times_sent DESC
LIMIT 50;
```
Any farmer here is stuck in the loop described in D1 or D2.

### 6.4 What NIDP answers [service DB]
```sql
SELECT id_type, fayda_response_status, id_status, LEFT(id_description, 80) AS description,
       COUNT(*) AS items
FROM farmer_dedup_item
WHERE created_at > NOW() - INTERVAL '1 day'
GROUP BY 1, 2, 3, 4
ORDER BY items DESC;
```

### 6.5 Why farmers are not approved [service DB]
```sql
SELECT code, COUNT(*) AS farmers
FROM (
    SELECT DISTINCT ON (partner_id) partner_id, issue_codes
    FROM farmer_approval_item
    ORDER BY partner_id, id DESC
) latest,
LATERAL UNNEST(STRING_TO_ARRAY(latest.issue_codes, '; ')) AS code
WHERE NOT EXISTS (SELECT 1 FROM farmer_approval_item a2
                  WHERE a2.partner_id = latest.partner_id AND a2.approved)
  AND code <> ''
GROUP BY code
ORDER BY farmers DESC;
```

### 6.6 Approved farmers with a broken Farmer ID [farmer DB]
```sql
SELECT id, name, unique_id, farmer_id
FROM res_partner
WHERE is_farmer = 'yes' AND state = 'approved'
  AND (farmer_id IS NULL OR farmer_id = 'FR-' OR farmer_id <> 'FR-' || unique_id);
```
This should return no rows. See A2.

### 6.7 Gender values Odoo can't display [farmer DB]
```sql
SELECT gender, COUNT(*) FROM res_partner
WHERE is_farmer = 'yes' GROUP BY gender ORDER BY 2 DESC;
```
Odoo stores `male` / `female`. Any `Male` / `Female` rows were written by the dedup worker and
show as blank gender in Odoo. See D3.

---

## 7. Code review findings (2026-10-23)

Severity: **High** means it stops records from progressing or writes wrong data.
**Medium** means wrong or wasted work in some cases. **Low** means cosmetic or edge cases.

### Dedup worker

**D1 — High. "No photo" is the only "done" marker, so farmers without a saved photo loop forever.**
A farmer is picked again on every cycle until a photo attachment exists. This happens when:
NIDP returns no photo, NIDP rejects the ID, the photo is not valid base64, or
`ODOO_FILESTORE_DIR` is empty or points to the wrong place (the photo is then silently
skipped). The same farmer is sent to NIDP every 5 minutes, and each successful pass overwrites
`registration_date` with today's date.
*You'll see:* farmers in check 6.3, and `registration_date` moving forward on processed farmers.
*Fix:* mark completion explicitly, for example skip farmers whose latest `farmer_dedup_item` is
`fayda_processed = true`, or that were tried in the last N days. Set `registration_date` only
when it is empty.

**D2 — High. Stuck farmers block everyone behind them.**
Pending IDs are picked "lowest farmer id first, up to 1000". If 1000 or more farmers at the low
end are stuck (D1, or rejected IDs with `RERUN_INVALID_RECORDS=true`), every cycle fetches the
same 1000 and **nobody after them is ever processed**.
*You'll see:* in check 6.1, `fetched_count` is 1000 every cycle while `processed_count` stays
near 0, and check 6.2 doesn't go down.
*Fix:* together with D1, exclude IDs tried recently, or order by "last tried" instead of
farmer id.

**D3 — Medium. Gender is written as `Male` / `Female`.**
NIDP returns capitalised values and they are written as they are. Odoo's gender values are
lowercase (`male` / `female`), so those farmers show a blank gender. In the local copy, 382
farmers are affected.
*Fix:* lowercase the value in `map_partner_values`. Clean up the existing rows with
`UPDATE res_partner SET gender = LOWER(gender) WHERE gender IN ('Male', 'Female');`

**D4 — Medium. Duplicate ID values update the wrong farmer.**
When two farmers have the same UID/FAN/RID value, the NIDP result is applied to the farmer with
the lowest id (`ORDER BY rp.id LIMIT 1`), while the log may name the other one. The other farmer
never gets a photo and stays stuck (D1).
*Fix:* apply the update to the `partner_id` that was actually sent (it is already in the
pending row), not to a fresh lookup by value.

**D5 — Low. Rejected IDs are re-sent every cycle by default.**
`RERUN_INVALID_RECORDS=true` re-sends IDs that NIDP already rejected. That wastes NIDP calls and
feeds D2.
*Fix:* set it to `false` in production, or re-send rejected IDs only once a day.

**D6 — Low. The NIDP timeout is 1000 seconds.**
One slow chunk can hold a whole cycle for almost 17 minutes.
*Fix:* 30–60 seconds is plenty for 10 IDs.

### Approval worker

**A1 — High. The approval worker only ever looks at the first 1000 processed farmers.**
Candidates are "lowest farmer id first, up to 1000", and the query does not skip farmers that
are **already approved** or were **already checked and blocked**. Once the first 1000 have been
approved or blocked, every cycle re-checks the same 1000 and **no new farmer is ever approved**.
The `APPROVAL_STATE=draft` setting is logged but never used in the query.
*You'll see:* in check 6.1, approval `fetched_count` is 1000 every cycle and `approved_count`
is 0.
*Fix:* join to `res_partner` and keep only `state = 'draft'`, and skip farmers already checked
since their last dedup update.

**A2 — High. A farmer with no `unique_id` would be approved with `farmer_id = 'FR-'`.**
`farmer_id` is built as `'FR-' + unique_id` without checking that `unique_id` exists, and no
validation requires it. Many Pula farmers have no unique_id: it comes from a separate
ID-generation queue (`g2p_que_background_task`), which bulk-imported records skipped.
*You'll see:* rows in check 6.6.
*Fix:* add a critical validation `missing_unique_id`.

**A3 — Medium. The land-certificate check accepts any link, even to a missing or empty file.**
The service's validator passes a land record when `land_certificate` points at *any* file id.
The offline script `approve_farmer_records_validation_db.py` was updated on 2026-10-22 to
require the file to really exist (active, not deleted, size > 0). The two now disagree, so the
service can approve farmers that the offline check blocks.
*Fix:* apply the same rule in `farmer_approval_repository.load_related`.

**A4 — Medium. Total owned land is read from a stored total that bulk imports never filled in.**
`owned_land_area_missing_or_zero` reads `res_partner.total_land_owned_area`. Odoo calculates
that only when land is saved through Odoo, so for bulk-imported (Pula) farmers it is 0 even
though their land records have areas. On the Pula check this blocked 111,466 otherwise-OK
farmers.
*Fix:* sum `g2p_land_information.total_land_area` in the check, or recalculate the stored
totals once with SQL.

**A5 — Low. Ownership types `renting` / `rented` are not valid values.**
Pula land uses `renting` and `rented`, which Odoo does not allow (only `owner`, `tenant`,
`crop_share`, `family_gift`). The validator treats them as owned land, so it requires a
Land ID and skips the rented-area check.
*Fix:* map them to `tenant` in the data, or treat them as `tenant` in the validator.

### What was checked and how
- All service code under `src/openg2p_farmer_profile_dedup/` was read: the workers, NIDP client,
  response mapping, database writes, validator and log tables.
- D3 was confirmed in data: 353 `Male` + 29 `Female` farmers in the local copy.
- A3, A4 and A5 were confirmed in the Pula approval check of 2026-10-22.
- D1, D2, A1 and A2 come from reading the code. Confirm them on the server with checks 6.1,
  6.3 and 6.6.
- The unit tests in `tests/` were **not** run: `pytest` is not installed in the local
  environment.

---

## 8. Related offline tools (in `~/odoo-src/odoo`)

| Tool | Use |
|---|---|
| `run_approval_check_parallel.py` | Run the approval validation on a list of farmer IDs (from a DBeaver CSV export), in parallel. Report only unless `--approve`. Settings come from `.env.approve_farmer_records_validation_db`. |
| `summarize_farmer_approval_validation_report.py` | Turn a validation report into totals, reasons and an HTML report. |
| `match_pula_sent_records.py` | Match a Pula `SENT_RECORDS` file against a DBeaver export of Mavuno Farmer IDs. Writes found, not-found and profiles-not-in-Pula CSVs. |
