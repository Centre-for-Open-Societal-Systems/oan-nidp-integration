# Gen 2 partner API contract

What this service sends to the Gen 2 registry to request a change to an approved
farmer, and what it expects back. It is implemented in
`src/openg2p_farmer_profile_dedup/gen2/partner_client.py`.

## Request

```text
POST {FARMER_DEDUP_GEN2_PARTNER_API_URL}{FARMER_DEDUP_GEN2_WRITE_PATH}?data_model={FARMER_DEDUP_GEN2_DATA_MODEL}
```

The defaults are `/partner/ingest_data` and `NIDP_FAYDA_UPDATE`. The registry
accepts this data model only from the partner `nidp-dedup-partner`.

```json
{
  "header": {
    "sender_id": "<partner id>",
    "message_id": "<UUID, new for each request>",
    "signature": "<JWT>",
    "signature_algorithm": "RS256"
  },
  "message": {
    "payload": {
      "internal_record_id": "<registry record>",
      "checked_id": "<the ID sent to NIDP>",
      "checked_id_column": "foundational_id | fin | rid",
      "verdict": "<see below>",
      "values": { "fayda_validated": true, "fayda_response": "PROCESSED" },
      "photo": { "name": "fayda_photo.jpg", "type": "image/jpeg", "data": "<base64>" }
    }
  }
}
```

The registry refuses the change if the ID in `checked_id_column` is no longer
`checked_id`.

### Signature

An RS256 JWT, signed with this service's private key. Its `kid` header is
`FARMER_DEDUP_GEN2_SIGNING_KEY_ID`. The public key must be registered for the
partner in Partner Management.

| Claim | Value |
|---|---|
| `iss` | partner id |
| `iat` | time of signing |
| `exp` | `iat` + 120 seconds |
| `message_id` | same as `header.message_id` |
| `body_sha256` | SHA-256 (hex) of `message` as JSON with sorted keys and no spaces |

The JSON is produced by Python's `json.dumps(message, sort_keys=True,
separators=(",", ":"), allow_nan=False)`, so non-ASCII characters are escaped.
The registry must hash it byte for byte the same way.

### Verdicts and values

| Verdict | Meaning |
|---|---|
| `verified` | Fayda confirmed the ID and returned complete data |
| `invalid` | Rejected, failed, or an unusable answer |
| `incomplete` | Processed, but a name, gender, birth date or photo is missing |
| `pending` | NIDP has not finished with the ID |
| `duplicate` | The FAN is already held by another farmer |
| `bad_format` | Not a 12, 16 or 29 digit ID |

`values` holds registry column names. Every message includes `fayda_validated`,
`fayda_response`, `enrichment_status` and `enrichment_remark`. A `verified`
message adds names, gender, birth date and Fayda ID columns. Dates are
`YYYY-MM-DD`.

`photo` is `null` unless the verdict is `verified`. It is a JPEG of at most
750 x 750 pixels and 100 KB.

## Response

```json
{
  "response_header": { "response_status": "SUCCESS" },
  "response_body": { "response_payload": { "correlation_id": "<change request ids>" } }
}
```

`correlation_id` holds the change request ids, comma separated, one per section
changed. It is empty when no change request was needed. It is also accepted at
the top level of the body, or under `message` or `response`.

On an error the registry sets `response_status` to something other than
`SUCCESS`, with `response_error_code` and `response_error_message`, and may still
answer HTTP 200.

| Response | What the service does |
|---|---|
| Connection error, HTTP 3xx, 401, 403, 404, 405 or 5xx | Stops the run |
| Other HTTP 4xx, unexpected body, or a status other than `SUCCESS` | Records the error for that farmer and continues |
