# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Fairly Reservation Sync

Automated pipeline that pulls upcoming reservations from Fairly for the owner's homes, normalizes them into one record shape, and delivers them to:

1. **Owner's API / database**: the system of record for all upcoming reservations.
2. **RemoteLock CSV (Big Sky only)**: Big Sky has no Fairly-managed lock code, so guest access is provisioned in RemoteLock from a CSV upload (manual today).

Runtime: a **Claude cloud routine** (6 AM Phoenix time) that fetches from Fairly through the MCP connector, then runs `run_sync.sh`. An Azure Function is only a possible future alternative.

## Status

Live and running daily: Fairly fetch, transform, RemoteLock CSV, exports branch, owner and cleaning emails. Not started: owner reservations API (blocked on open question 1), monitoring beyond the routine's own failure status.

## Code layout

| File | Purpose |
|---|---|
| `config.json` | Homes in scope, owner ID, email settings |
| `sync.py` | Raw Fairly JSON (`raw/`) → CSVs + `summary.json` (`output/`). All business rules live here. |
| `reminders.py` | Ready-to-send guest messages for homes with a `parking` config (Big Sky): rotating gate code + snow-plow reminders. Included in `summary.json` and the email. |
| `notify.py` | Emails `summary.json` and the RemoteLock rows through the messaging API |
| `cleaning.py` | Lists or changes each home's cleaning-email switch and recipient in `config.json` |
| `run_sync.sh` | Cloud entry point: exports branch worktree → `sync.py` → commit/push `exports` → `notify.py` |
| `tests/` | One `test_*.py` per module, all with made-up data |

**Data flow:** `sync.main` loads `raw/` → `build_records` (filter + normalize) → `find_warnings` → `reminders.build_reminders` → `diff` against `--previous` → `write_outputs` (CSVs + `summary.json`/`summary.md`). `notify.py` reads only `output/`, never `raw/`. Change detection today compares against the previous run's CSVs (the `exports` branch worktree in the cloud), not the owner DB. The code is stdlib only (`urllib` for HTTP); `requirements.txt` only adds `tzdata` on Windows.

**Commands** (Windows `py`; the cloud routine uses `python3`):
- Install: `py -m pip install -r requirements.txt`
- All tests: `py -m unittest discover -s tests -v`
- One file or test: `py -m unittest discover -s tests -p test_sync.py -k test_fields`
- Transform: put the raw Fairly JSON in `raw/` (`<ID>.json`, `<ID>.finances.json`, `<ID>.conversations.json`; see Data source), then `py sync.py --raw raw --out output`. Add `--previous <dir>` to diff against an earlier output, and `--today YYYY-MM-DD` to pin the date (needed for reproducible reminder and in-progress checks).
- Email: `py notify.py --out output --dry-run`, or against the local server with `--api-url https://localhost:7075/api/email/sendemailform --insecure --force`.

**Gotchas:**
- **Don't run `run_sync.sh` locally.** It pushes to `exports` and sends real email. Use `sync.py` and `notify.py --dry-run`.
- **`notify.py` sends real email unless `--dry-run`.** During the `scheduled_hour` a local run counts as scheduled and can email the cleaners; `--force` then emails them even with no changes.
- **Two change lists in `sync.py`:** `TRACKED_FIELDS` drives the owner's email, `CLEANING_FIELDS` the cleaner's. A guest-count-only change emails the cleaner but not the owner. The RemoteLock PIN is in neither, so a late door code isn't reported as a change.
- **IDs, not names:** reservations are matched by `Reservation ID` and homes by `Home ID`. Never match on `Property`: the names in `config.json` get renamed (on Nov 24, 2026 a rename made the cleaning reports list every stay as "New"). `slug` must stay stable too: it names the CSV files and links each cleaning report to its recipient.
- **First run (no `--previous`):** the owner's summary lists every stay as new; cleaning reports list no changes.
- **`sync.py` loads everything in `raw/`.** Clear it before a local pull, or stale files bring cancelled stays back. The cloud starts from a fresh clone.
- **`cleaning.py` rewrites all of `config.json`** (formatting included), and `--push` commits any other edits in that file straight to `main`.

**Exports branch:** `exports` is an orphan branch holding only the latest CSVs and summary, one commit per run that changed something. It contains guest PII and must stay in a private repo.

**Email API notes** (`POST https://messaging.zmark.net/api/email/sendemailform`, test server `https://localhost:7075/api/email/sendemailform`):
- `[FromForm] EmailToSend`, sent as multipart/form-data: `ToEmail`, `ToName`, `Subject`, `EmailBody` (HTML) and `Attachments`. The files are chosen by `email.attachments` in `config.json` (file names or globs; currently the combined `upcoming_reservations.csv` plus `remotelock_*.csv`).
- When an email is sent: always on a manual run (**Run now**); on the scheduled run only if something changed or there's a warning. A run counts as manual when it starts outside `email.scheduled_hour` (local time, currently `6` = the 6 AM routine). **If you change the routine's schedule, update `scheduled_hour` too.**
- **Failure alerts** go to the owner only, with a subject starting `FAILED:`:
  - An email isn't sent: `notify.py` sends an alert containing the full unsent email, because `exports` has already moved on and the next run won't report those changes again. It exits 1.
  - `run_sync.sh` fails before the email step: it calls `notify.py --failure "<reason>"`.
  - Fairly can't be fetched (expired sign-in; this silently stopped all emails Dec 12–21, 2026): `run_sync.sh` never starts, so the **routine's prompt** must call `notify.py --failure`. If the alert itself fails, the prompt falls back to a push notification.
  - The API returns `200` with the body `false` when its mail server refuses an email. Only `true` counts as sent.
- Cloud routine network: the environment's network access must allow `messaging.zmark.net`, otherwise you get `Tunnel connection failed: 403`. CORS is irrelevant for server-to-server calls.
- The application ID is fixed at 1 in the API (`EmailController.SendEmail` in `C:\Source\Active\Message\API-Messaging`; changed from 2 on Nov 21 2026), which also sets the From address (`GetAdminInfo`). Don't send From fields.
- A `checkUserAgent` filter blocks script User-Agents (`python-urllib`, `python-requests`, `curl/`, `Headless`, ...). `notify.py` sends `FairlyReservationSync/1.0`; keep it that way.
- Auth: none for now (shelved). It uses the `PublicForm` rate limit.
- **Bcc:** `sendemailform` takes an optional `Bcc` form field (not part of the shared `EmailToSend` model). The API uses it only if the address is in `AllowedBcc` in its `appsettings.json`, so the open endpoint can't add recipients; anything else is silently dropped. `notify.cleaning_bcc` sends the owner's address on every email that really goes to a cleaner (`email.bcc_cleaning`, default on). An API without this change ignores the field.
- The old `sendemail` ([FromBody]) action is still used elsewhere. Don't change it.

## Homes in scope

| Home (Fairly title) | Slug | Fairly home ID | Location / TZ | Lock / access | Outputs |
|---|---|---|---|---|---|
| Papago Park Condo w/ Pool & Hot Tub | `papago_park` | `m3C823iHokWV3CSBFjkFU` | Phoenix, AZ / America/Phoenix | Fairly-managed code | API |
| Big Sky Mountain Retreat \| Ski-In/Ski-Out | `big_sky` | `wDGU0odwZhMn_liZWCTHm` | Big Sky, MT / America/Denver | **None in Fairly → RemoteLock** | API + RemoteLock CSV |
| Palms of Destin Condo w/ Lagoon Pool | `destin` | `ZqH1txJqhcMDXvsIwmkrz` | Destin, FL / America/Chicago | Building staff (front desk) | API. Caretaker is Amber Greenwood, so "Caretaker Payout" here is her money, not the owner's. |
| Sedona View Retreat | n/a | `puCjP_PbkDflhxH-JmXLH` | Sedona, AZ | Not live | Out of scope |

Keep home IDs in configuration, not hard-coded, so homes can be added or removed. Output shows each home's `name` from `config.json`, which can differ from the Fairly title.

## Data source: Fairly

Accessed today through the **Fairly MCP server** (tools: `search_reservations`, `get_reservation_by_id`, `get_reservation_finances`, `get_conversations`, `search_homes`, `whoami`). Results are scoped to homes the authenticated user is on.

- `search_reservations(home_id, date_range_start=today)` returns every reservation whose stay overlaps today or later, newest check-in first, 50 per page (`nextCursor` for more).
- **Split since ~Nov 19–21, 2026.** Each reservation now takes three calls, saved to `raw/` and merged by `sync.load_details`:
  - `get_reservation_by_id(id)` → `raw/<ID>.json`: the reservation (plus snapshot and alterations). No money and no messages.
  - `get_reservation_finances(id)` → `raw/<ID>.finances.json`: `funds_distribution`, `line_items`, `payouts`. Only active distribution rows; `DELETED_AT` is no longer present.
  - `get_conversations(reservation_id)` → `raw/<ID>.conversations.json`: `conversation_messages`, oldest first (only the newest come back if `truncated`). `sync.py` uses these only as a fallback for the last initial.
  - A reservation with no finance file gets a "No finance data" warning instead of silently showing $0.
  - The scheduled routine's prompt must fetch the first two. The conversations call is optional while `GUEST_LAST_NAME` is filled in.

### Filtering rules

- Keep only `STATUS = CONFIRMED` and `MIDSTAY_CANCELLED`, until `EFFECTIVE_CHECK_OUT` (falling back to `CHECK_OUT`) has passed. The output still shows the scheduled `CHECK_OUT`.
- Drop `CANCELLED`, `PAYMENT_FAILED`, `VALIDATION_FAILED`, `PROPOSED_ALTERATION`, `INITIAL_SNAPSHOT`. Failed VRBO payment attempts show up as duplicate rows for the same dates.
- Include stays in progress (check-in before today, check-out on or after today) and flag them in Notes.
- Include owner (`OWNER`) and owner's-guest (`OWNER_GUEST`) stays. They need access too.

## Record schema

The unique key is the **Fairly reservation ID** (`ID`). Every write must be idempotent on this key.

| Field | Source | Notes |
|---|---|---|
| Reservation ID | `ID` | Primary key. |
| Property | `name` in `config.json` | Display only; never use it as a key. |
| Check-in | `CHECK_IN` | Date. Time comes from `CHECK_IN_AT` (home TZ, normally 4 PM). |
| Check-out | `CHECK_OUT` | Date. Time comes from `CHECK_OUT_AT` (normally 10 AM). |
| Nights | derived | `CHECK_OUT - CHECK_IN` |
| Guest First Name | `GUEST_FIRST_NAME` | |
| Guest Last Name | `GUEST_LAST_NAME` (whitespace collapsed) | **Owner's outputs only**: the reservation CSVs and the summary/email guest names (`sync.owner_name`). Not tracked as a change. |
| Last Initial | First letter of `GUEST_LAST_NAME` (last word if there are several; exposed by the MCP since Nov 2026). Fallbacks: the old "Reservation created" message text, then the `MESSAGE_AUTHOR` of a message the guest wrote. | RemoteLock names and cleaning emails use only this initial. The owner's own stays use the owner's initial from `config.json`. |
| Guest Type | `GUEST_TYPE` | Guest / Owner / Owner's guest |
| Phone | `GUEST_PHONE_NUMBERS[0]` | **Airbnb stopped sharing real guest phones in late Oct 2026** and now only gives a proxy number, so new Airbnb bookings arrive with no phone. Missing phones on Airbnb are expected (no warning); VRBO and direct bookings still have them. |
| Email | n/a | **Not available from Fairly.** Kept as an empty column for compatibility. |
| Channel | `CHANNEL_ID` | AIRBNB / VRBO / FAIRLY_DIRECT / FAIRLY_WEB (owner bookings) |
| Confirmation | `EXTERNAL_ID` | Channel confirmation code. Empty for owner bookings. |
| Adults / Children | `GUEST_NUMBER_ADULTS` / `_CHILDREN` | Null for owner bookings |
| Pets | `GUEST_NUMBER_PETS` | |
| Booked On | `BOOKED_AT` | UTC; convert to the home's TZ |
| Owner Payout | `get_reservation_finances` → `funds_distribution`: sum of `AMOUNT_DUE` for `ROLE = OWNER` rows without `DELETED_AT` (no filter on `USER_ID` or reason) | Expected net payout; Fairly recalculates it live until paid out (KB article 84). $0 for owner stays. Do **not** use `PRICES`, which is the gross advertised price. |
| Caretaker Payout | same table, `ROLE = CARETAKER` (cleaning + rent share) | The owner is also the caretaker on Papago and Big Sky, so this money goes to them too. |
| Cancellation Policy | `CANCELLATION_POLICY` | |
| Message Thread Link | `MESSAGE_THREAD_LINK` | Null for owner bookings |
| Status | `STATUS` | Not in the CSV; needed by the API. |
| Notes | `NOTES` + derived flags | e.g. "In progress" |
| Home ID | `HOME_ID` | Last CSV column; matches a previous export to its home. Exports before Nov 26, 2026 lack it and fall back to the name. |

## Outputs

### 1. Owner API / DB

- Upsert by Fairly Reservation ID.
- When a previously synced reservation becomes cancelled or disappears, mark it cancelled. Don't delete it.
- API details: **TBD** (see open questions).

### 2. RemoteLock CSV (Big Sky only)

- One file per run containing Big Sky reservations only.
- Columns (RemoteLock import format): `name, email, department, start date, start time, end date, end time, pin`
  - `name` = `<First> <Last Initial>.` · `email` = empty (not available) · `department` = the home's `name` in `config.json`
  - `start date` / `start time` = check-in date, `16:00` · `end date` / `end time` = check-out date, `10:00` (formats `YYYY-MM-DD`, 24-hour `HH:mm`, confirmed OK)
  - `pin` = Airbnb's **`SUGGESTED_DOOR_CODE`** when present, otherwise the **last 4 digits of the guest's phone** (`sync.remotelock_pin`). If neither exists, leave it blank and flag it. Also flag two overlapping stays with the same PIN.
  - **Airbnb impact:** Airbnb no longer shares real guest phones, but it sends a suggested door code (last 4 of the real phone), which Fairly exposes as `SUGGESTED_DOOR_CODE`. The code wins over the phone because an Airbnb phone may be a proxy number. It's null for non-Airbnb channels and for bookings created before 2026-10-20, which fall back to the phone.
- Owner and owner's-guest stays are included.
- File name: `remotelock_big_sky.csv`
- **Import behavior:** RemoteLock ignores duplicate rows, so re-uploading the full list is safe. Not yet known: whether a changed row (new dates, or a name that gained a last initial) updates the existing guest or adds a second one, and how cancellations get removed. That probably has to be manual or done through the RemoteLock API.
- **Known issue:** RemoteLock has set schedules **1 day off** before. This is likely a time zone problem, where a date-only value is read as UTC midnight and then shifted to Mountain time. Check the time zone on the RemoteLock account and lock, and spot-check the first and last guest after each upload.
- Delivery: manual upload today. Later, the RemoteLock API could replace the CSV.
- Cancellations and date changes after upload must be applied to RemoteLock too. Output a delta (new / changed / cancelled) or a full snapshot, depending on how RemoteLock imports.

### 3. Guest parking messages (Big Sky)

The Fairly MCP is **read-only**: it can't edit home directions or check-in text, and it can't message guests. As a workaround, `reminders.py` writes ready-to-send messages into the daily email, each with a link to the guest's thread. You copy and paste them.

- **Schedule:** the gate code changes and the Huntley-Shoshone lot is plowed on the same Tuesday, every 14 days from `schedule_start` (2026-11-24). The code changes at `change_time` (9:00 AM); on plow days guests are told to move their car before `snow_removal.move_by` (6:00 AM). Plow (snow-removal) wording applies only between `snow_removal.season_start` and `season_end`.
- **Codes:** `parking.gate_codes` in `config.json`, `{"YYYY-MM-DD": "code"}` keyed by change date. A date with the value `""` means the code isn't known yet: messages say `[GATE CODE TBD]` and the email warns you, but only when a message needs that code.
  - **2026–27 season loaded:** codes for every other Tuesday from 2026-11-24 through 2027-03-30, from the HOA list.
  - **Plow-only days:** the plow schedule continues to 2027-04-13 and 2027-04-27 with no new code. Those dates are left **out** of `gate_codes` on purpose (not `""`), so `reminders.is_gate_change` treats them as plow-only: the message has snow-removal wording only and the last code stays in effect. The HOA may yet send April codes; if so, add them as normal entries.
  - Only add a date to `gate_codes` if the code actually changes that day.
- **Messages** (guests and owner's guests only, never the owner's own stays):
  - **Arrival:** the day before check-in. Includes the code at arrival, plus any code change or plow day during the stay.
  - **Change/plow:** the day before a change day, for every guest with `check_in < day <= check_out`. That includes a guest checking out that morning, whose car may still be in the lot.
- Any message triggers the email, even when no reservations changed.
- The Big Sky **house manual in Fairly still lists the March–April 2026 codes and plow dates**. Remove them by hand in Fairly (Listings → house manual) and say the code is sent by message.

### 4. Cleaning manager email

A separate email per home for that home's cleaning manager, configured by `cleaning_notify: {active, to_email, to_name}` on the home in `config.json`.

- **Changing it:** `py cleaning.py` lists every home; `py cleaning.py on|off <home> --push` switches one; `py cleaning.py set <home> "Name" email --push` changes the recipient (the switch stays as it was; a new home starts off). Homes can be named by any unique part of the slug. `--push` commits and pushes `config.json` so the next cloud run uses it. Editing `config.json` on GitHub works too.
- **On/off switch:** `active` (defaults to true if missing). Off means the cleaner never gets it; manual runs still send you a preview marked `[Test copy, cleaning email is off]`.
- All three homes are live; `py cleaning.py` shows the current recipients. Destin's recipient is the caretaker, who can allow early check-in or late check-out, but the email uses the same standard times.
- All homes use the same times (4 PM / 10 AM), so the times line in the email is shared.

- **Scheduled run:** sent to the cleaner only when that home has a New, Changed or Cancelled stay (or `notify.py --force`), with the owner blind-copied (see Bcc above).
- **Manual run (Run now):** always sent, but to the owner (`email.to_email`) instead of the cleaner, with the subject prefixed `[Test copy, not sent to <name>]`. Tests never reach the cleaner (`notify.cleaning_target`).
- "Changed" means a change in check-in, check-out, guest name, guest type, adults or children (`sync.CLEANING_FIELDS`). A last initial being filled in is ignored.
- Dates in this email are `m/d/yy` with no leading zeros (`3/7/27`), via `notify.us_date`; everything else stays `YYYY-MM-DD`.
- Content: a "What changed" table (with the old dates or guest count), then always the full list of upcoming stays at that home. Name, dates and guest count only. Owner stays are included, labelled "(Owner)" / "(Owner's guest)"; Fairly has no guest count for the owner's own stays. No phones, payouts, links or attachments.
- No changes are reported on a first run without a previous export, so the cleaner isn't sent every stay as "new".
- Built by `sync.cleaning_report` into `summary.json["cleaning"]`; sent by `notify.py`.

## Architecture

```
Claude routine (6 AM Phoenix) ─► Fairly MCP connector ─► raw/*.json
run_sync.sh ─► sync.py (diff against the exports branch) ─► output/
            ├─► commit + push to the exports branch
            └─► notify.py ─► messaging API ─► owner + cleaners
Planned: upsert changes ─► Owner API (which then becomes the source of truth for the diff)
```

- Claude only fetches and orchestrates; business rules live in code with tests.
- Fairly auth is the **custom connector** on claude.ai (`https://mcp.fairly.com/`), which holds the login. No Fairly password goes in the routine, prompt or repo.
- A failed push to `exports` doesn't block the email: it's noted in the email and the run exits non-zero.
- If this ever moves to an Azure Function (needs headless Fairly access, not available): secrets in Key Vault, CSVs in Blob Storage with short retention, and never log phone numbers or full guest records.

## Open questions

1. **Owner API**: base URL, auth method, endpoints and payload schema for upserting reservations. Is there an existing reservations table, or a new one? How are its secrets supplied to the routine?
2. **RemoteLock**: does re-importing a changed row update or duplicate the guest, and should the RemoteLock API replace the CSV?
3. **Payouts**: should the API also store the actual paid-out amount once the `payouts` rows exist (after check-in)?
4. **Retention**: how long to keep guest phone numbers in the DB and on the `exports` branch?

## Conventions

- Dates in CSVs: `YYYY-MM-DD`. Phone numbers: `(xxx) xxx-xxxx` in CSVs, E.164 (`+1...`) in the API.
- CSV encoding: UTF-8 without BOM, comma-delimited, quoted fields.
- Treat guest data as PII. Don't commit real exports. `.gitignore` excludes `*.csv`, `data/`, `raw/` and `output/`. Test fixtures must use made-up guest data.
