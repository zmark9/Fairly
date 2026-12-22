#!/usr/bin/env python3
"""
notify.py - email the sync summary through the zmark messaging API.

Reads output/summary.json (written by sync.py) and the RemoteLock CSVs, and
POSTs an EmailToSend as multipart/form-data to <api_url> (the API's
`sendemailform` action, which binds [FromForm] and fixes applicationId = 1,
so the sender address comes from the API, not from here).

The API rejects common script User-Agents (python-urllib, curl/, ...), so we
send our own User-Agent.

Usage:
    python notify.py --out output                 # send using config.json settings
    python notify.py --out output --dry-run       # print the request, send nothing
    python notify.py --failure "what went wrong"  # the sync could not run: alert the owner only
    python notify.py --out output --api-url https://localhost:7075/api/email/sendemailform --insecure --force

--insecure skips TLS certificate checks and is only allowed for localhost
(the local dev server uses a self-signed certificate).
"""

import argparse
import csv
import html
import http.client
import json
import re
import ssl
import sys
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def load_remotelock_tables(out_dir):
    """{filename: [rows]} for every remotelock_*.csv in the output folder."""
    tables = {}
    for path in sorted(Path(out_dir).glob("remotelock_*.csv")):
        with path.open(newline="", encoding="utf-8") as handle:
            tables[path.name] = list(csv.DictReader(handle))
    return tables


def is_manual_run(now_local, scheduled_hour):
    """The routine fires in the `scheduled_hour` (local time). A run at any other
    hour must have been started by hand (Run now), so it always sends an email."""
    if scheduled_hour is None:
        return False
    return now_local.hour != int(scheduled_hour)


def find_attachments(out_dir, cfg):
    """Files to attach, from config email.attachments (file names or glob patterns)."""
    patterns = cfg.get("attachments") or ["remotelock_*.csv"]
    found = []
    for pattern in patterns:
        for path in sorted(Path(out_dir).glob(pattern)):
            if path not in found:
                found.append(path)
    return found


def build_subject(summary):
    parts = [f"{len(summary['added'])} new", f"{len(summary['changed'])} changed",
             f"{len(summary['cancelled'])} cancelled"]
    if summary["warnings"]:
        parts.append(f"{len(summary['warnings'])} warnings")
    if summary.get("reminders"):
        parts.insert(0, f"{len(summary['reminders'])} guest messages to send")
    return f"Fairly sync {summary['run_date']}: " + ", ".join(parts)


def build_reminders_html(reminders):
    """'Messages to send today': each message ready to copy, with a thread link."""
    esc = html.escape
    out = ["<h3>Messages to send today</h3>",
           "<p>Copy each message and paste it into the guest's Fairly message thread.</p>"]
    for rem in reminders:
        link = (f'<a href="{esc(rem["thread_link"])}">Open message thread</a>' if rem["thread_link"]
                else "No Fairly thread (owner booking): text the guest directly.")
        out.append(
            f"<p><strong>{esc(rem['type'])}</strong>: {esc(rem['guest'])}, {esc(rem['property'])} "
            f"({esc(rem['check_in'])} to {esc(rem['check_out'])}). {link}</p>"
            f'<pre style="white-space:pre-wrap;background:#f4f4f4;padding:8px;border-radius:4px">'
            f"{esc(rem['message'])}</pre>")
    return "\n".join(out)


def build_body(summary, remotelock_tables, exports_url, note=""):
    """Simple HTML email: changes, warnings, then the RemoteLock rows as a table."""
    esc = html.escape
    out = [f"<h2>Fairly reservation sync - {esc(summary['run_date'])}</h2>"]
    if note:
        out.append(f'<p style="color:#b00020"><strong>{esc(note)}</strong></p>')
    if summary.get("reminders"):
        out.append(build_reminders_html(summary["reminders"]))
    per_home = ", ".join(f"{esc(home)}: {count}" for home, count in summary["per_home"].items())
    out.append(f"<p>{summary['total']} upcoming reservations ({per_home}).</p>")

    for title, key in [("New", "added"), ("Changed", "changed"),
                       ("Cancelled / removed - update RemoteLock if needed", "cancelled"),
                       ("Warnings", "warnings")]:
        if summary[key]:
            out.append(f"<h3>{esc(title)}</h3><ul>")
            out += [f"<li>{esc(item)}</li>" for item in summary[key]]
            out.append("</ul>")
    if not summary["has_changes"]:
        out.append("<p>No changes since the last run.</p>")

    for name, rows in remotelock_tables.items():
        out.append(f"<h3>{esc(name)}</h3>")
        if not rows:
            out.append("<p>No reservations.</p>")
            continue
        columns = list(rows[0].keys())
        out.append('<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse">')
        out.append("<tr>" + "".join(f"<th>{esc(c)}</th>" for c in columns) + "</tr>")
        for row in rows:
            out.append("<tr>" + "".join(f"<td>{esc(row[c])}</td>" for c in columns) + "</tr>")
        out.append("</table>")

    if exports_url:
        out.append(f'<p>All files: <a href="{esc(exports_url)}">{esc(exports_url)}</a></p>')
    return "\n".join(out)


ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def us_date(text):
    """Every YYYY-MM-DD in text -> m/d/yy without leading zeros ('2027-03-07' -> '3/7/27')."""
    return ISO_DATE.sub(lambda m: f"{int(m[2])}/{int(m[3])}/{m[1][2:]}", str(text))


def build_cleaning_subject(report, run_date):
    counts = {k: sum(c["kind"] == k for c in report["changes"]) for k in ("New", "Changed", "Cancelled")}
    parts = [f"{n} {k.lower()}" for k, n in counts.items() if n] or ["no changes"]
    return f"{report['property']} reservations {us_date(run_date)}: " + ", ".join(parts)


def build_cleaning_body(report, run_date):
    """Short email for a cleaning manager: changes first, then the full upcoming schedule.
    Only name, dates and guest counts: no phones, payouts or links. Dates as m/d/yy."""
    esc = html.escape
    table = '<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse">'

    def row(cells, tag="td"):
        return "<tr>" + "".join(f"<{tag}>{esc(us_date(c))}</{tag}>" for c in cells) + "</tr>"

    out = [f"<h2>{esc(report['property'])}</h2>", f"<p>Reservation update, {esc(us_date(run_date))}.</p>"]
    if report["changes"]:
        out += ["<h3>What changed</h3>", table,
                row(["", "Guest", "Check-in", "Check-out", "Guests", "Before"], "th")]
        out += [row([c["kind"], c["guest"], c["check_in"], c["check_out"], c["guests"] or "-",
                     c.get("was", "")]) for c in report["changes"]]
        out.append("</table>")
    else:
        out.append("<p>No changes since the last update.</p>")
    out += ["<h3>All upcoming stays</h3>"]
    if report["upcoming"]:
        out += [table, row(["Guest", "Check-in", "Check-out", "Guests"], "th")]
        out += [row([u["guest"], u["check_in"], u["check_out"], u["guests"] or "-"]) for u in report["upcoming"]]
        out.append("</table>")
    else:
        out.append("<p>None.</p>")
    out.append("<p>Check-in is 4:00 PM and check-out is 10:00 AM unless noted.</p>")
    return "\n".join(out)


def build_failure_email(reason, run_date, unsent=()):
    """(subject, body) of the owner's alert that the sync, or some of its emails, failed.

    `unsent` is [(label, fields, error)]. Each unsent email is included in full, because the
    exports have already moved on: the next run won't report the same changes again."""
    esc = html.escape
    subject = f"FAILED: Fairly sync {run_date}: " + (
        f"{len(unsent)} email(s) not sent" if unsent else "no reservation emails sent")
    out = [f"<h2>Fairly sync problem - {esc(run_date)}</h2>",
           f'<p style="color:#b00020"><strong>{esc(reason)}</strong></p>']
    if unsent:
        out.append("<p>The next run will not repeat these changes. Forward each email below yourself.</p>")
    else:
        out.append("<p>New, changed or cancelled stays may be missing from your emails and the cleaners' "
                   "until this is fixed.</p>")
    for label, fields, error in unsent:
        out.append(f"<hr><p><strong>{esc(label)}</strong><br>To: {esc(fields['ToEmail'])}<br>"
                   f"Subject: {esc(fields['Subject'])}<br>Error: {esc(error)}</p>{fields['EmailBody']}")
    return subject, "\n".join(out)


USER_AGENT = "FairlyReservationSync/1.0"


def email_fields(cfg, subject, body, bcc=""):
    """Form fields matching the API's EmailToSend model (From* is set by the API).
    Bcc is a separate form field; the API honours it only for addresses in its AllowedBcc list."""
    fields = {
        "ToEmail": cfg["to_email"],
        "ToName": cfg.get("to_name", ""),
        "Subject": subject,
        "EmailBody": body,
    }
    if bcc:
        fields["Bcc"] = bcc
    return fields


def multipart_request(url, fields, attachments):
    """Build a multipart/form-data POST: text fields plus CSV files as 'Attachments'."""
    boundary = uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                      .encode("utf-8"))
    for path in attachments:
        chunks.append(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="Attachments"; filename="{path.name}"\r\n'
             f"Content-Type: text/csv\r\n\r\n").encode("utf-8") + path.read_bytes() + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return urllib.request.Request(url, data=b"".join(chunks), method="POST",
                                  headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                           "User-Agent": USER_AGENT})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="output")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--api-url", help="override email.api_url from config.json")
    parser.add_argument("--insecure", action="store_true", help="skip TLS checks (localhost only)")
    parser.add_argument("--dry-run", action="store_true", help="print the request instead of sending")
    parser.add_argument("--force", action="store_true",
                        help="send the summary and every cleaning email even if nothing changed")
    parser.add_argument("--note", default="", help="highlighted message at the top (e.g. push failure); forces a send")
    parser.add_argument("--failure", default="", metavar="REASON",
                        help="only alert the owner that the sync failed; needs no output folder")
    args = parser.parse_args(argv)

    config = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))  # -sig: tolerate a BOM
    cfg = config["email"]

    if not cfg.get("enabled", True):
        print("Email disabled in config.json; skipping.")
        return 0

    api_url = args.api_url or cfg["api_url"]
    host = urllib.parse.urlparse(api_url).hostname
    if args.insecure and host not in ("localhost", "127.0.0.1"):
        sys.exit("--insecure is only allowed for localhost.")

    now_local = datetime.now(ZoneInfo(config.get("timezone", "America/Phoenix")))
    if args.failure:
        return send_failure(api_url, cfg, args, args.failure, f"{now_local:%Y-%m-%d}")

    summary = json.loads((Path(args.out) / "summary.json").read_text(encoding="utf-8"))
    unsent = []

    def deliver(fields, attachments, label):
        error = send(api_url, fields, attachments, args, label)
        if error:
            unsent.append((label, fields, error))

    manual = is_manual_run(now_local, cfg.get("scheduled_hour"))
    if manual:
        print(f"Manual run ({now_local:%H:%M} local is outside the scheduled hour); sending email.")
    if not summary["has_changes"] and not summary["warnings"] and not summary.get("reminders")             and not cfg.get("send_when_unchanged")             and not args.force and not args.note and not manual:
        print("No changes and no warnings; no summary email sent.")
    elif not cfg.get("to_email"):
        print("WARNING: email.to_email is empty in config.json; no email sent.", file=sys.stderr)
    else:
        fields = email_fields(cfg, build_subject(summary),
                              build_body(summary, load_remotelock_tables(args.out), cfg.get("exports_url"),
                                         args.note))
        attachments = find_attachments(args.out, cfg) if cfg.get("attach_files") else []
        deliver(fields, attachments, "Summary")

    # Cleaning-manager emails. Scheduled run: to the cleaner, only when that home has a new,
    # changed or cancelled stay, and only if cleaning_notify.active. Manual run ("Run now"): always,
    # but to the owner (email.to_email) instead of the cleaner, so tests never reach them.
    homes = {h["slug"]: h for h in config["homes"]}
    for report in summary.get("cleaning") or []:
        recipient = (homes.get(report["slug"]) or {}).get("cleaning_notify") or {}
        target = cleaning_target(recipient, cfg, manual, bool(report["changes"]), args.force)
        if target is None:
            print(f"{report['property']}: no cleaning email (no changes, or switched off).")
            continue
        to, prefix = target
        fields = email_fields(to, prefix + build_cleaning_subject(report, summary["run_date"]),
                              build_cleaning_body(report, summary["run_date"]), cleaning_bcc(to, cfg))
        deliver(fields, [], f"Cleaning ({report['property']})")

    if unsent:
        send_failure(api_url, cfg, args, "These emails could not be sent.", summary["run_date"], unsent)
        return 1   # still a failed run, even if the alert got through
    return 0


def send_failure(url, cfg, args, reason, run_date, unsent=()):
    """Alert the owner only, never a cleaner. Returns 0 if the alert was sent, else 1."""
    if not cfg.get("to_email"):
        print("WARNING: email.to_email is empty in config.json; no failure alert sent.", file=sys.stderr)
        return 1
    subject, body = build_failure_email(reason, run_date, unsent)
    return 1 if send(url, email_fields(cfg, subject, body), [], args, "Failure alert") else 0


def cleaning_target(recipient, owner_cfg, manual, has_changes, force=False):
    """Who gets a home's cleaning email: (address cfg, subject prefix), or None to skip.

    cleaning_notify.active (default true) is the on/off switch for the cleaner.
    Manual runs go to the owner as a test copy, never to the cleaner, even when the
    home is switched off (so a new home can be previewed before going live)."""
    active = recipient.get("active", True) and bool(recipient.get("to_email"))
    if manual:
        if not owner_cfg.get("to_email"):
            return None
        if active:
            return owner_cfg, f"[Test copy, not sent to {recipient.get('to_name') or recipient['to_email']}] "
        return owner_cfg, "[Test copy, cleaning email is off] "
    if active and (has_changes or force):
        return recipient, ""
    return None


def cleaning_bcc(to, owner_cfg):
    """Blind-copy the owner on every email that really goes to a cleaner (email.bcc_cleaning,
    default on), so there is a record of exactly what they got. Test copies already go to the owner."""
    if not owner_cfg.get("bcc_cleaning", True) or to is owner_cfg:
        return ""
    owner = owner_cfg.get("to_email", "")
    return owner if owner and owner.lower() != to.get("to_email", "").lower() else ""


def send(url, fields, attachments, args, label):
    """POST one email (or print it with --dry-run). Returns "" on success, else the error.

    The API answers 200 even when its mail server refuses the email; the body is then `false`."""
    request = multipart_request(url, fields, attachments)
    if args.dry_run:
        print(f"[{label}] POST {url}\nUser-Agent: {request.get_header('User-agent')}")
        print(json.dumps({k: v for k, v in fields.items() if k != "EmailBody"}, indent=2))
        print(f"EmailBody ({len(fields['EmailBody'])} chars) not shown. "
              f"Attachments: {[p.name for p in attachments] or 'none'}\n")
        return ""
    context = ssl._create_unverified_context() if args.insecure else None
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            reply = response.read(500).decode("utf-8", "replace").strip()
            print(f"[{label}] Email API responded {response.status}: {reply}")
            error = "" if reply.lower() == "true" else f"Email API did not confirm the send (replied {reply!r})"
    except urllib.error.HTTPError as err:
        error = f"Email API error {err.code}: {err.read(500).decode('utf-8', 'replace')}"
    except (OSError, http.client.HTTPException) as err:   # URLError, timeouts, dropped connections
        error = f"Could not reach email API: {getattr(err, 'reason', None) or err!r}"
    if error:
        print(f"[{label}] {error}", file=sys.stderr)
    return error


if __name__ == "__main__":
    sys.exit(main())
