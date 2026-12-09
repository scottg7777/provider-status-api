# Provider Status API

A FastAPI service and CLI that answers: *what is this provider's status with a particular payer?* It combines four sources:

1. **CMS NPPES NPI Registry** — name, enumeration type (NPI-1 individual vs NPI-2 organization), active status, primary taxonomy, practice addresses.
2. **CMS Medicare PECOS public enrollment** — whether the NPI appears in the current Medicare Fee-For-Service Public Provider Enrollment dataset (actively approved to bill Medicare FFS, or completed an 855O, at the PECOS extract).
3. **Public HL7 Da Vinci PDEX Plan-Net FHIR directories** — in-network presence, networks/plans, active status, and practice locations for payers whose **live, unauthenticated** endpoints were verified.
4. **Stedi EDI Transaction Enrollment API** (optional) — per-transaction-type enrollment status (`LIVE`, `PROVISIONING`, `PROVIDER_ACTION_REQUIRED`, `STEDI_ACTION_REQUIRED`, `REJECTED`, etc.) and open manual tasks, when `STEDI_API_KEY` is set.

Stedi is not required. If the key is missing, the Stedi section returns `"configured": false` and all public CMS / FHIR results are still returned.

## Setup

```bash
cd /workspace/provider-status-api
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Reading scanned claim forms (OCR)** also needs two system tools (CSV/XLSX and text-layer PDFs work without them):

| OS | Install |
| --- | --- |
| macOS | `brew install tesseract poppler` (`start-mac.command` offers to do this for you) |
| Ubuntu/Debian | `sudo apt install tesseract-ocr poppler-utils` |
| Windows | Tesseract (`winget install UB-Mannheim.TesseractOCR`) and [Poppler for Windows](https://github.com/oschwartz10612/poppler-windows), both on PATH |
| Docker | already in the Dockerfile |

To enable Stedi EDI enrollment lookups, export a key from the Stedi dashboard (Developer → API keys). The key is read **only** from the environment and is never written to logs or response bodies:

```bash
export STEDI_API_KEY="your-stedi-api-key"
```

## Web UI

The same process also serves a browser interface at `GET /` (`/workspace/provider-status-api/static/`). Open http://127.0.0.1:8080/ after starting uvicorn. Existing JSON endpoints and `/docs` are unchanged.

## Run the API

```bash
source .venv/bin/activate
cd /workspace/provider-status-api
uvicorn app:app --host 127.0.0.1 --port 8080
```

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Liveness plus whether Stedi is configured |
| `GET` | `/payers` | Live FHIR payers, CMS sources, Stedi URLs, and the `unsupported_or_auth_required` list |
| `GET` | `/provider-status?npi=&payer=&tin=` | Combined lookup. `payer` and `tin` are optional. |
| `POST` | `/provider-status/batch` | Up to 50 `{npi, payer?, tin?}` items, run with bounded concurrency |
| `GET` | `/search/name?q=&state=&city=&kind=auto\|organization\|individual&limit=25` | Friendly name → ranked probable NPI matches from the NPPES NPI Registry |
| `GET` | `/search/affiliated?npi=` | Individuals likely affiliated with an organization NPI, tiered Strong / Possible (same suite or phone, authorized official, same building + specialty, second-site phone matches) |
| `GET` | `/readiness-report?npi=` | Readiness-to-bill report: overall verdict + per-payer table from every public source and Stedi |
| `POST` | `/eligibility-readiness` | Eligibility Readiness Check: one Stedi real-time 270/271 under the NPI, classified as RECOGNIZED / PROVIDER_NOT_RECOGNIZED / PATIENT_ISSUE / PAYER_UNAVAILABLE / INCONCLUSIVE |
| `GET` | `/payers/search?q=` | Stedi Payer Network search (payer typeahead) with eligibility / claims / ERA support |
| `GET` | `/payer-profile?name=&state=&live=false` | Payer profile: payer vs line of business, Stedi IDs/aliases/other names, operating states, coverage types, transaction support, and BH / PT / dental carve-outs |
| `GET` | `/payer-profile/carve-out-table` | The curated, sourced carve-out reference table |
| `GET` | `/eligibility-readiness/prefill?npi=` | Provider name from NPPES (org vs. first/last) to prefill the check |
| `GET` | `/eligibility-readiness/mock-requests` | Stedi-documented PHI-free mock requests (Stedi **test** API key only) |

Example:

```bash
curl -sS "http://127.0.0.1:8080/health"
curl -sS "http://127.0.0.1:8080/payers"
curl -sS "http://127.0.0.1:8080/provider-status?npi=1003000126"
curl -sS "http://127.0.0.1:8080/provider-status?npi=1003000126&payer=cigna"
```

`payer` accepts names or aliases such as `cigna`, `humana`, `uhc`, `unitedhealthcare`, `centene`, `molina`, `bcbsri`, `medicare` / `pecos`, or a major payer that is documented as auth-required (for example `aetna`). For `medicare`, only NPPES + PECOS + Stedi run. For `aetna`, public CMS results still return and the FHIR section explains that OAuth / registration is required.

## Find Provider → Readiness Report (default tab)

1. **Find provider.** Type a practice or person ("Aeterna Aesthetics", "Dr. Christine Snoke", "Snoke, Christine"), optionally a state and city, and pick Auto / Organization / Individual. `GET /search/name` normalizes the text (punctuation, titles and credentials like Dr/MD/NP/FNP-C, entity suffixes like LLC/PLLC/PC/Inc), builds NPPES query variants (exact org name, `name*` wildcard with the NPPES 2-character minimum, first word*, first+last, both name orders, `first*`/`last*`), runs them concurrently, merges by NPI, and ranks by name similarity (organization name plus NPPES other/DBA names), state/city match, active status, and type. Each result has NPI, type, name, credential, primary taxonomy, practice address and phone, enumeration/last-updated dates, authorized official (orgs), and a match score with reasons.
2. **Select the NPI.** For organizations, **Show affiliated providers** searches every org address (practice, mailing and NPPES secondary locations) by 9-digit ZIP, same-specialty individuals in the org's cities, and the authorized official. **Strong** = same suite, same phone, or authorized official. **Possible** = same building and same specialty, or an address shared with a phone-matched provider. A second hop searches other sites where a strong match uses the org's phone (e.g. a second clinic not on the org NPI). Unrelated tenants of a shared building are counted, not listed. Selecting an individual from this list passes `group_npi`, so the report checks the individual reassigns Medicare benefits to that group.
3. **Readiness report.** `GET /readiness-report` runs in parallel: NPPES, Medicare PECOS, all live Plan-Net FHIR directories, Stedi enrollments, Stedi payer transaction support, OIG LEIE, CMS opt-out, Order & Referring, Medicare reassignment (individual → groups, or group PAC ID → members), and revalidation due dates. It returns an overall verdict and a per-payer table (Medicare, each FHIR payer, each Stedi-enrolled payer) with **Ready / Likely ready / Not ready / Unknown**, reasons, and sources. Each row has an **Eligibility check** button that opens the Eligibility Readiness tab prefilled with the NPI and payer.

Verdict rules (summary):
- Blockers → overall Not ready: NPI not in NPPES or deactivated; NPI on OIG LEIE.
- Medicare: active opt-out → Not ready; in PECOS → Ready (reassignment groups listed); a revalidation due date that has passed on the CMS list → Likely ready plus a warning; due within 120 days → warning; not in PECOS → Not ready (the public extract lags).
- `GET /readiness-report?npi=&group_npi=` (optional): warns when the individual has no Medicare reassignment to that group, naming the groups they reassign to instead.
- Order & Referring warnings are skipped for provider types that can't order/refer (SLP, PT, OT, counselors, social workers). State-only payer directories (BCBSRI) are hidden for providers in other states and noted under skipped sources.
- Other payers: Stedi enrollment LIVE + listed in the payer's directory → Ready; one of the two → Likely ready; enrollment pending or rejected → Not ready; nothing found → Unknown (absence from a directory isn't proof).

Public sources used (all free, no key): NPPES API; data.cms.gov Medicare FFS Public Provider Enrollment, Opt Out Affidavits (`9887a515-…`), Order and Referring (`c99b5865-…`), Revalidation Reassignment List (`20f51cff-…`), Revalidation Due Date List (`3746498e-…`); HHS-OIG LEIE `UPDATED.csv` (downloaded on first use, cached in memory, refreshed every 24 h; DOBs never stored or returned). Skipped: SAM.gov (needs an API key), state Medicaid lists (no common free API), OAuth-only payer directories.

Deep links: `/?tab=find&q=Aeterna%20Aesthetics&state=OH` runs the search; `/?npi=1699443499` opens the readiness report. (Single Lookup moved to `/?tab=lookup&npi=…`.) Browser history for reports stores only NPI, provider name, verdict, and time.

## Eligibility Readiness Check

Goal: tell whether a payer recognizes a provider NPI (a proxy for "ready to submit claims") before any claim exists. The app sends one Stedi real-time eligibility check (270/271) under the provider's NPI for one real member on that payer's plan and classifies the 271:

| Classification | Meaning |
| --- | --- |
| `RECOGNIZED` | Active coverage returned, no provider-related AAA errors |
| `PROVIDER_NOT_RECOGNIZED` | Provider-related AAA: 41, 43, 44, 45, 46, 47, 49, 50, 51, 52, 53, 97, or 35 (Out of Network) |
| `PATIENT_ISSUE` | Member/patient AAA (58, 60, 61, 64–78, e.g. 72, 73, 75, 76) — inconclusive for the provider |
| `PAYER_UNAVAILABLE` | AAA 42 (retryable follow-up), 79, 80; HTTP 429/5xx; timeouts. Stedi documents 79 as a payer connectivity/routing problem, so it is not treated as a provider rejection |
| `INCONCLUSIVE` | Anything else (inactive coverage, 42 with "Please Correct and Resubmit", Stedi 400 validation errors, payer doesn't support real-time eligibility) |
| `PAYER_AMBIGUOUS` | The payer text matched several Stedi payers; the response lists `payer_matches` to pick from. No check is sent |

The response also includes the AAA codes with descriptions/level/follow-up, coverage active yes/no, plan status, payer name, in/out-of-network benefit-tier indicators (benefit-tier info, **not** proof of participation), and the Stedi transaction-enrollment status for that NPI + payer. A `RECOGNIZED` result is a strong signal, not proof of contracting or credentialing.

```bash
curl -sS -X POST http://127.0.0.1:8080/eligibility-readiness \
  -H 'Content-Type: application/json' \
  -d '{"npi":"1999999984","payer":"87726","provider_organization_name":"Provider Name",
       "member_id":"UHC123456","first_name":"Jane","last_name":"Doe","date_of_birth":"1971-01-01"}'
```

Inputs: `npi`, `payer` (Stedi payer ID, primary payer ID, alias, or name), optional `provider_organization_name` or `provider_first_name`/`provider_last_name` (NPPES is used when omitted), `member_id`, `first_name`, `last_name`, `date_of_birth`, optional `date_of_service`, `service_type_code` (default `30`), and optional `dependent_*` fields.

PHI handling: request/response bodies and member data are never logged or stored on the server; the response omits member name, DOB, and raw X12, and masks the member ID; validation errors don't echo submitted values; the browser history stores only NPI, payer, classification, and time.

The UI is the **Eligibility Readiness** tab. Deep link: `/?tab=eligibility&npi=1699443499&payer=cigna`. The values above are a Stedi mock request; mock requests only return mock data with a Stedi test API key (with a production key they'd go to the real payer).

Batch:

```bash
curl -sS -X POST http://127.0.0.1:8080/provider-status/batch \
  -H 'Content-Type: application/json' \
  -d '{"items":[{"npi":"1003000126","payer":"cigna"},{"npi":"1710975354","payer":"humana"}]}'
```

## Run the CLI

The CLI calls the same in-process clients (no server required):

```bash
source .venv/bin/activate
cd /workspace/provider-status-api

python cli.py 1003000126
python cli.py 1003000126 --payer cigna --json
python cli.py lookup 1710975354 --payer humana
python cli.py payers
python cli.py health
python cli.py batch examples.json
```

## Sources and live-test results

Live checks were run on 2026-11-19 (America/Los_Angeles) / 2026-11-20 UTC.

### CMS NPPES

- `GET https://npiregistry.cms.hhs.gov/api/?version=2.1&number=<npi>`
- Sample: NPI `1003000126` → Ardalan Enkeshafi, NPI-1, status A, primary taxonomy Hospitalist (`208M00000X`), practice location in Bethesda, MD.

### CMS Medicare PECOS

- Current series (no auth): `GET https://data.cms.gov/data-api/v1/dataset/2457ea29-fc82-48b0-86ec-3b0755de7515/data?filter[NPI]=<npi>`
- Dataset: **Medicare Fee-For-Service Public Provider Enrollment**. `dataset-resources` reported the Q4 2026 extract at test time.
- Sample: NPI `1003000126` returned four PECOS enrollments (Internal Medicine in MD, VA, and PA; Hospitalist in DC), PAC ID `7517003643`. Presence in this file is treated as Medicare-enrolled.

### Live public Plan-Net FHIR payers (enabled)

These endpoints returned HTTP 200 **without authentication**, and a real NPI lookup succeeded:

| Payer | Base URL | Search used | Live sample |
| --- | --- | --- | --- |
| Cigna | `https://fhir.cigna.com/ProviderDirectory/v1` | Name (family/given) then client-side NPI match. `Practitioner.identifier` is **not** a supported search parameter. | NPI `1003000126` Ardalan Enkeshafi and NPI `1710975354` Nelayda Fonte found. Networks come from Plan-Net `network-reference` extensions. |
| UnitedHealthcare | `https://flex.optum.com/fhirpublic/R4` | `Practitioner?identifier=` (system\|NPI or bare NPI) | NPI `1437170412` Peter Lanza found, with included network/plan organizations such as National Options PPO 10. |
| Humana | `https://fhir.humana.com/api` | `Practitioner?identifier=` | NPI `1679052898` Juan Sanchez and NPI `1710975354` Nelayda Fonte found. |
| Centene | `https://iopc-pd.api.centene.com/iopc/pd/fhir/providerdirectory` | Name then NPI match (`identifier` is not searchable). Roles require `practitioner=Practitioner/{id}`. | NPI `1003000126` and `1710975354` found. |
| Molina Healthcare | `https://api.interop.molinahealthcare.com/providerdirectory` | Bare `Practitioner?identifier={npi}` only (`system\|npi` returns no matches). `_include` on roles returns HTTP 500, so network names are read from extensions or a follow-up Organization read. | NPI `1427458553` Mallory E Mowdy found in network **MHMS CHIP**. |
| BCBS Rhode Island | `https://transmitapi.goperspecta.com/v2/bcbsri` | Name then NPI match. `Practitioner.identifier` is ignored (returns an unfiltered list). | `family=SEIDLER` matched NPI `1013231570` Michael L Seidler. |

### Payers not queried live (OAuth, registration, or broken public host)

Documented in `GET /payers` → `unsupported_or_auth_required`:

- **Aetna (CVS Health)** — Provider Directory APIs require OAuth 2.0 client credentials and app registration at the Aetna developer portal.
- **Anthem / Elevance Health / Wellpoint** — `totalview.healthos.elevancehealth.com` Provider Directory metadata returns HTTP 401 without registered credentials. `fhir.anthem.com` failed TLS.
- **Kaiser Permanente** — Epic FHIR metadata is public, but `Practitioner` searches return HTTP 401. This is not a public Plan-Net directory.
- **Florida Blue, CareFirst, Highmark, BCBS South Carolina** — published or guessed hosts failed TLS or had no verified no-auth URL.
- **Independence Blue Cross** — `https://eapics.ibx.com/provider/v1/fhir/metadata` returned HTTP 400.
- **UHC `fhirpublic2025`** — `/fhirpublic2025/R4/metadata` returned HTTP 502; the working UHC directory is `/fhirpublic/R4`.

Stedi cannot automate CAQH credentialing, license primary-source verification, or payer contracting. It *can* report EDI transaction enrollment (837/835/270/276) once `STEDI_API_KEY` is set.

### Stedi endpoints used

- Enrollments: `GET https://enrollments.us.stedi.com/2024-09-01/enrollments?providerNpis=&providerTaxIds=&payerIds=`
- Payer search: `GET https://payers.us.stedi.com/2024-04-01/payers/search?query=`
- Real-time eligibility (270/271 JSON, legacy shape): `POST https://healthcare.us.stedi.com/2024-04-01/change/medicalnetwork/eligibility/v3`. Stedi now also offers a newer `POST https://healthcare.us.stedi.com/2026-06-01/eligibility-check` with a different request/response shape; the legacy v3 endpoint is still supported and is what this app uses.
- Auth: `Authorization: <STEDI_API_KEY>` (Stedi still accepts the legacy `Authorization: Key <api_key>` prefix).

## Tests

```bash
source .venv/bin/activate
cd /workspace/provider-status-api
pytest -q
```

This runs mocked unit tests for Stedi plus live smoke tests for NPPES, PECOS, and every enabled FHIR payer. Live tests need outbound HTTPS.

## Project layout

```
app.py              FastAPI routes
cli.py              Command-line entry point
service.py          Combined lookup orchestration
models.py           Request models
test_api.py         Unit + live smoke tests
test_eligibility.py Eligibility readiness unit tests (mocked Stedi, PHI-not-logged checks)
eligibility.py      Eligibility readiness request building + 271 classification
name_search.py      Friendly NPPES name search, ranking, affiliated providers
readiness.py        Readiness-to-bill report and verdict logic
claim_status*.py    Batch claim status (276/277), root cause rules, upload parsing, storage
claim_status_ocr.py CMS-1500 text-layer/OCR reader (zone OCR, validation, confidence)
synthetic_cms1500.py Fake CMS-1500 forms for tests and the mock-mode demo
clients/cms_extra.py  CMS opt-out, Order & Referring, reassignment, revalidation
clients/leie.py     HHS-OIG LEIE exclusion list (cached CSV)
test_find_report.py Name search / sources / verdict tests (+ live NPPES checks)
clients/nppes.py    CMS NPPES
clients/pecos.py    CMS PECOS public enrollment
clients/fhir.py     Plan-Net FHIR
clients/stedi.py    Stedi enrollments, payer search, real-time eligibility
clients/registry.py Live and unsupported payer lists
```


## Payer profile check

Answers the credentialing team's payer questions without any patient data:

1. **Real payer or a line of business?** The name is matched against Stedi's Payer Network. Results:
   `payer` (its own payer ID), `line_of_business` (its own Stedi payer ID but a product line of a parent, e.g. BlueCare Tennessee under BCBST),
   `other_name` (no payer ID of its own; Stedi lists it as another name of a payer, so transactions route there),
   `other_name_ambiguous` (listed under more than one payer), `closest_match` / `weak_match`, or `not_found`.
   Parents are found from a small sourced parent table and from Stedi data (subdomain of the parent's website, or same website and the parent's name contained in the product's name).
2. **States:** Stedi `operatingStates` (`NATIONAL` = all states) and whether the requested state is covered. If Stedi lists no states, the answer is "not confirmed", never "yes".
3. **Coverage:** Stedi coverage types (medical / dental / vision only) and programs (commercial, Medicare, Medicaid). Behavioral health and PT are not broken out by Stedi.
4. **Transactions:** what works with no enrollment, what needs enrollment, and what is not supported.
5. **Carve-outs:** behavioral health, PT/OT and dental from `carveouts.py`, a curated table where every row cites public sources and a last-verified date. Status is `yes` (carved out to a vendor), `partial` (vendor does utilization review only), `no` (in-house), or `unknown` (no source -- never a guess). Rows are state-scoped; a row for another state returns `unknown`.
6. **Live check (`live=true`, optional):** scans the payer's own website (homepage plus up to 2 provider / behavioral-health pages) for known vendor names. Findings are returned as low-confidence leads and never change a status.

**Source order:** Stedi Payer Network API when `STEDI_API_KEY` is set; otherwise (or if the API call fails) Stedi's public payer pages at `https://www.stedi.com/healthcare/network`. The `source` field says which was used. Public pages are fetched at most once per second with an identifying User-Agent and cached on disk in `payer_cache/` for 7 days (`PAYER_CACHE_TTL`, `PAYER_CACHE_DIR`).

```bash
curl -sS "http://127.0.0.1:8080/payer-profile?name=BlueCare%20Tennessee&state=TN"
python cli.py payer-profile "Cigna" --state TN
python cli.py payer-profile "Davis Vision" --state TN --live --json
```

The web UI has a **Payer Profile** tab (`/?tab=profile&name=Cigna&state=TN`).

To add or update a carve-out, edit `ENTRIES` / `S` in `carveouts.py`: cite at least one public URL, set the states it applies to, and bump `LAST_VERIFIED`. Self-funded employer plans can still use a different vendor, so always confirm on the member's ID card.


## Claim Status (batch 276/277 + root cause)

A **Claim Status** tab, matching API endpoints and a CLI command check a stack of claims
with Stedi's [Real-Time Claim Status API](https://www.stedi.com/docs/healthcare/api-reference/post-healthcare-claim-status)
(X12 276/277). Every claim with a problem gets a plain-English **root cause** and a **recommended
next step**.

### Use it

1. Start the app as usual (`start-mac.command` / `start-windows.bat`, or
   `uvicorn app:app --host 127.0.0.1 --port 8080`) with `STEDI_API_KEY` set, then open the **Claim Status** tab.
2. Download the template (**Template (XLSX)** or **Template (CSV)**), fill one row per claim, then upload it.
   You can also upload **CMS-1500 (02/12) forms as PDFs or images** (see *Scanned claim forms* below), and you can
   select or drop **several files at once** into one batch (PDF, PNG, JPG, TIFF, CSV, XLSX can be mixed).
3. Review the parsed rows. Errors are shown per row and you can fix cells in place. Click **Check status**.
4. Read the results: summary counts and dollars by bucket, filters (problems only, payer, bucket,
   category, search), and one row per claim. Click a row to see every next step, flags, search attempts,
   service lines and other matching claims.
5. **Export XLSX** (Summary, Problems, All claims, Service lines) or **Export CSV**. **Re-run unresolved**
   re-checks everything that isn't paid or finalized without problems. **Purge batch** deletes the batch's data.

CLI:

```bash
python cli.py claim-status batch.csv -o results.xlsx        # live (needs STEDI_API_KEY)
python cli.py claim-status batch.xlsx -o results.csv --concurrency 3
python cli.py claim-status batch.csv --dry-run              # parse + validate only
python cli.py claim-status demo.csv --mock -o demo.xlsx     # synthetic backend, never calls Stedi
```

The CLI prints counts, dollars and the problem list (row, account #, payer, status, root cause and next step).
It saves the batch to local history unless you pass `--no-save`.

### Template columns

| Column | Notes |
| --- | --- |
| Payer Name / Payer ID | One is required. Keep leading zeros in payer IDs. Names are resolved via Stedi's payer search (cached). |
| Billing NPI / Billing TIN / Billing ETIN | Billing NPI or TIN required. TIN is used for the third search attempt. |
| Rendering NPI | Optional (sent as ServiceProvider on attempt 2). |
| Member ID, Subscriber First/Last Name | Required, exactly as on the card. |
| Subscriber DOB / Gender | DOB is required when the patient is the subscriber. Gender is M/F/U. |
| Patient Is Subscriber | Y/Self/18 or N/Child/Spouse/Dependent. If N, fill Patient First/Last (and ideally DOB/Gender). |
| DOS From / DOS To | MM/DD/YYYY or YYYY-MM-DD. No future dates. |
| Billed Amount, Expected Amount | Billed is used for matching. Expected (optional) enables underpayment checks. |
| Patient Account #, Payer Claim #, CPT Codes | Optional. Used to pick the right claim when the payer returns several. |

Headers are matched loosely. For example, "Insured ID", "DOS", "Charges", "Relationship" and "ICN" all work.
Up to 500 claims per batch.

### How a claim is searched

Stedi warns that sending too much information hurts matching, so each claim uses up to three attempts
and records which one matched:

1. **Base**: billing NPI, subscriber (plus dependent when the patient isn't the subscriber), DOS ±7 days (clamped to today).
2. **Exact DOS + billed amount** (plus rendering NPI, and the payer claim # if the payer said "too many matches").
3. **Billing TIN instead of NPI** (only when a TIN is given).

Calls run with a concurrency limit (`CLAIM_STATUS_CONCURRENCY`, default 3). HTTP 429/5xx and timeouts are
retried with exponential backoff (honoring Retry-After). If the Payer Network says a payer doesn't
support claim status, the claim isn't sent.

### What the statuses mean

| Bucket | Category codes | Meaning |
| --- | --- | --- |
| Paid | F1, or F0/F3 with payment | Finalized with payment. Reconcile with the 835 ERA. |
| Partially paid / underpaid | F1 with denied or $0 lines, or paid below Expected | Some lines unpaid or short-paid. Pull the ERA CARC/RARC codes. |
| Denied / zero pay | F2, F4, F0 with $0 paid | Treated as a denial until the ERA says otherwise (CARC 1/2/3 means patient responsibility). |
| Pending | P0, P1, P2, P5 | In adjudication. Flagged as a problem once more than 45 days past DOS. |
| Info requested | P3, P4, R0–R17 | The payer is waiting on records or information. The status code says what. |
| Acknowledged | A0, A1, A2, A5 | Received or accepted, not yet adjudicated. |
| Rejected | A3, A6, A7, A8 | Never entered adjudication. Fix the field named by the status/entity code and submit as a new claim. |
| Not found | A4, D0, status 35 | Checklist: payer ID, DOS, member ID, subscriber vs dependent, and 277CA acceptance. |
| Multiple matches | more than one claim, or 485 | Picked by payer claim #, account # or amount when possible. |
| Error | E0–E4, 484/689, 494/667, HTTP errors | E1/E2/484/689 are temporary (re-run later). 494/667 mean the payer doesn't support real-time status. |

Cross-checks compare the payer's response with the claim and flag mismatches: subscriber/dependent
relationship (for example, the claim says Self but the payer has the patient as a dependent), name,
DOB, member ID, billed amount and payer claim #. "See remittance" (status 1) recommends pulling the 835.

The rules live in `claim_status_rules/`:
- `rules.json` holds the editable cause and fix guidance.
- `x12_category_codes.json` and `x12_status_codes.json` hold the official X12 code lists (ECL 507/508, retrieved 2026-12-08).
- `entity_codes.json` holds the entity codes.

A test checks that every code in `rules.json` exists in the official lists.

### PHI and storage

- Batches are stored only in `claim_status_data/` (or `CLAIM_STATUS_DATA_DIR`). The folder is mode 700, each file is mode 600, and the folder is gitignored.
- The API, UI and exports show patient initials and the last 4 digits of the member ID only. Names and DOBs stay in the local batch file, which is needed for re-runs. Purge a batch to delete it.
- Raw 277 responses and X12 are never stored. Payer error text is scrubbed of the row's member ID, names and DOBs.
- Logs contain only the batch ID, row number, payer ID, attempt number and status codes.

### Prioritized action list and automatic actions

Every checked claim gets a **priority**, a **next action** with numbered steps, and (where a data source can do the work) the
recommended action is **performed for you**. Results come back **most urgent first**, and the Claim Status tab shows an **Action list**
(one line per claim: priority, what to do, who/where, due-by date, dollars at risk) above the detailed table. "Problems only"
filters both. CSV/XLSX exports are sorted the same way, include priority / due-by / $ at risk / what to do / who-where / done-for-you /
numbered steps columns, and the XLSX adds an **Action list** sheet.

| Root cause | Done automatically | Manual steps it gives you |
| --- | --- | --- |
| Subscriber / relationship / name / DOB / member-ID mismatch, or claim not found | A Stedi **270/271 eligibility check** with the claim's own data (the payer's subscriber from the 277 + the patient as dependent). Shows what the payer has on file and the corrected values (CMS-1500 box, 837P loop) | Which boxes to change, replacement claim (frequency 7, original ref = payer claim #) vs new claim, deadline, what to ask Provider Services about a payment already made |
| See remittance, partial, underpaid, denied, $0 | The **835 ERA** from Stedi (poll transactions, then match on check/EFT #, payer claim # or account #): billed vs paid, contractual (CO) vs patient responsibility (PR), CARC/RARC codes and what each means | Post the ERA, bill the patient, fix-and-resubmit vs appeal per CARC, dispute an underpayment, where to find the ERA if Stedi doesn't have it |
| Not found / rejected | **NPPES** check of the billing NPI | Read the 277CA, resubmit as a new claim (frequency 1), who to call |
| Payer not identified | Stedi **payer list** search (candidates are listed) | Pick the payer ID and re-run |

Priority order: **P1** denials and rejections, and anything within 30 days of (or past) its timely-filing / appeal deadline;
**P2** claims that need a data fix or follow-up before they can pay; **P3** underpaid / partially paid / on-hold; **P4** pending or patient balance
only; **P5** paid in full. Inside a tier: soonest due-by first, then most dollars at risk. Dollars at risk = billed - paid - contractual
write-off - patient responsibility (from the ERA when found; otherwise billed - paid as an upper bound); for a data fix on a paid claim it is
the payment that could be recouped.

Deadlines are **assumed** (365 days from the date of service for timely filing, 180 days from the remit for appeals) because they differ by
contract. Override with `CLAIM_STATUS_TIMELY_FILING_DAYS` and `CLAIM_STATUS_APPEAL_DAYS`. If an automatic action fails (for example a rejected API key) the
claim says so plainly, still lists the manual steps, and is picked up by **Re-run unresolved**. Switches: `CLAIM_STATUS_AUTO_ELIGIBILITY=0`, `CLAIM_STATUS_AUTO_ERA=0`.

PHI: eligibility is sent only with the claim's own fields, never in mock mode against the real API, and nothing is logged. Stored results keep names, DOBs and
member IDs masked; the one exception is the **Corrections** table (the corrected subscriber / member ID / relationship the biller must key in), which
lives only in the owner-only batch file and the signed-in view. Exports mask it. Eligibility checks and ERA retrieval are Stedi transactions, so they count toward Stedi usage.

### Scanned claim forms (OCR)

Upload CMS-1500 (02/12) forms as PDF (one claim per page, any number of pages), PNG, JPG, TIFF, BMP or WebP.

- **Text-layer PDFs** (printed from a portal) are read from the text layer. Image-only PDFs, scans and photos use Tesseract OCR.
- The page is straightened (deskew), then registered to the form by finding about 30 printed label words (MEDICARE, RELATIONSHIP, TOTAL, ...)
  and fitting a scale/offset. Each CMS-1500 box is then read from its own zone, so printed labels and rules don't pollute the values.
  Values are read from red-dropout images, so the red form fades and the black print stays.
- Fields read: payer name (mapped to a payer ID with the same payer lookup used for checks), insured ID (1a), patient (2, 3) and insured (4, 11a)
  name/DOB/sex, relationship (6), billing NPI (33a), TIN (25), rendering NPI (24J), DOS from/to, CPT, charges (24F/28), account no. (26) and original ref. no. (22).
- Every field is validated (NPI Luhn checksum, real dates, CPT pattern, dollar amounts, total = sum of lines) and gets a **confidence score**.
  Low-confidence or failed fields are highlighted yellow (check) or red (very unsure) with the reason, and a payer name that is only a fuzzy match is flagged.
- **Nothing read from a scan is ever sent automatically.** Each scanned row needs an explicit **Confirm** (editing a cell resets it, and
  **Confirm all unflagged scanned rows** only confirms rows with no flagged fields). The server also rejects a batch that contains an unconfirmed scanned row.
- Temporary page renders live in `claim_status_data/ocr_*` (mode 700) and are deleted as soon as each file is parsed. Extracted text is never logged.
- Speed: roughly 2-5 seconds per page. Limits: 25 files per upload, 60 pages per file, 15 MB per file.
- In mock mode **Load synthetic scanned forms** loads a 3-page fake scan (clean, bad NPI + fuzzy payer, skewed/noisy dependent claim) to try the flow.

### Mock mode (demos, screenshots, training)

`CLAIM_STATUS_MOCK=1 uvicorn app:app --port 8091` routes claim status and payer search to a synthetic,
in-process backend, and **Load synthetic demo batch** fills one claim for every scenario. Stedi is never
called in mock mode. In live mode, the synthetic demo member IDs are refused so they can't reach Stedi.

### Limits

- The payer only returns claims it has **accepted** into adjudication. Rejected claims (check the 277CA) and test claims won't be found. New claims can take 3–10 days to appear.
- Payers vary: some don't return service lines, amounts or check numbers. Some return `E1` for bad requests, and some don't support real-time claim status at all (494/667).
- Paid and allowed amounts here aren't a remittance. Use the 835 ERA for CARC/RARC adjustment codes.
- Scanned-form reading targets the standard red CMS-1500 (02/12) layout. It does **not** read handwriting reliably, forms that are cut off, rotated more than a few degrees,
  badly faded/photocopied, or non-standard layouts (those usually fail the layout check and every field is flagged, or the page is skipped with a note). It reads service line 1's rendering NPI
  (24J), the first service line's DOS and the CPT codes of lines 1-6; a claim with several different DOS uses the first. Diagnosis codes, modifiers and units aren't sent to Stedi, so they aren't read.
  Always compare flagged cells with the form; a scan can still be misread with a high score, so confirm only after a glance at the key IDs.


## Hosted deployment (Render) and Google sign-in

Local use is unchanged: with `AUTH_REQUIRED` unset there is no login. For a hosted copy set `AUTH_REQUIRED=1`.
Every route then needs a session except `/login`, `/auth/callback`, `/logout`, `/healthz`.

| Variable | Purpose |
|---|---|
| `AUTH_REQUIRED=1` | turn the gate on (fails closed if Google credentials are missing: login-not-configured page, data routes return 503) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google Cloud OAuth 2.0 web client |
| `SESSION_SECRET` | random string that signs the session cookie (HttpOnly, SameSite=Lax, Secure, 12 h) |
| `PUBLIC_BASE_URL` | optional; defaults to Render's `RENDER_EXTERNAL_URL`. Redirect URI = base + `/auth/callback` |
| `ALLOWED_EMAILS` | optional comma list of extra verified addresses admitted besides drcred.com |
| `STEDI_API_KEY` | Stedi key |

A session is only issued when the Google id_token has `email_verified` true, an email ending in `@drcred.com` and `hd == drcred.com`
(the `hd` request parameter is only a hint; the server enforces it). Claim batches (PHI) are stored under `claim_status_data/`
(mode 700) on the container filesystem, which is ephemeral on Render without a disk.
