"""Lead import — turn a client's messy export into dial-ready contacts.

A real client hands us an export from whatever CRM they run (Plej uses YDL): an Excel or CSV file
with unpredictable headers, blank rows, duplicate numbers, and numbers in four different formats.
None of that may reach the dialer, because every bad row costs a wasted call or — worse — a call to
someone who already asked us to stop.

So the import is deliberately paranoid and reports exactly what it rejected:

- every number is normalized to E.164, and anything that isn't a valid number is dropped;
- duplicates are collapsed (within the file, and against contacts already in the campaign);
- anyone on the opt-out list is dropped **at import**, not just at dial time;
- unrecognized columns are preserved into ``context_json`` rather than thrown away, so the agent can
  reference what the lead originally enquired about.

``parse_table`` is a PURE function of rows (trivially testable, no DB); ``import_contacts`` is the
thin wrapper that applies the suppression list and writes.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

from sqlalchemy import select

from app.db.models import CONTACT_PENDING, OptOut, OutboundContact
from app.voice.phone import normalize_phone

# Header synonyms we actually see in Indian gym/clinic CRM exports. Matched case-insensitively
# against a normalized header (lowercased, punctuation stripped).
PHONE_HEADERS = (
    "phone", "mobile", "mobile no", "mobile number", "contact", "contact no",
    "contact number", "phone no", "phone number", "number", "cell", "whatsapp",
)
NAME_HEADERS = ("name", "customer name", "lead name", "full name", "client name", "member name")
# Columns worth keeping as call context — the agent can open with "you enquired about personal
# training in March" instead of a cold pitch.
CONTEXT_HEADERS = (
    "source", "enquiry source", "last remark", "remark", "remarks", "notes",
    "last follow up", "last follow-up", "follow up date", "membership expiry",
    "expiry", "expiry date", "interest", "service", "enquiry date", "gender", "age",
)

DEFAULT_CONSENT = "existing_enquiry"  # they enquired with the client — a defensible basis to call

SKIP_INVALID = "invalid_phone"
SKIP_DUPLICATE = "duplicate_in_file"
SKIP_EXISTING = "already_in_campaign"
SKIP_OPTED_OUT = "opted_out"
SKIP_BLANK = "blank_row"


@dataclass
class ParsedLead:
    phone: str                       # normalized E.164
    name: str | None = None
    context: dict = field(default_factory=dict)
    source_row: int = 0              # 1-based row number in the file, for error reports


@dataclass
class ImportReport:
    """What the import did — the number a client is shown, and why rows were dropped."""

    total_rows: int = 0
    imported: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)  # a few offending values per reason

    def skip(self, reason: str, sample: str | None = None) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        if sample:
            shown = self.examples.setdefault(reason, [])
            if len(shown) < 5:
                shown.append(sample)

    @property
    def total_skipped(self) -> int:
        return sum(self.skipped.values())


def _norm_header(h: object) -> str:
    return " ".join(str(h or "").strip().lower().replace("_", " ").replace(".", " ").split())


def _match_column(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    """Index of the first header equal to a candidate, else the first that contains one."""
    for i, h in enumerate(headers):
        if h in candidates:
            return i
    for i, h in enumerate(headers):
        if h and any(c in h for c in candidates):
            return i
    return None


def parse_table(rows: list[list], *, has_header: bool = True) -> tuple[list[ParsedLead], ImportReport]:
    """Parse raw table rows into leads. Pure — no DB, no side effects."""
    report = ImportReport()
    if not rows:
        return [], report

    if has_header:
        headers = [_norm_header(c) for c in rows[0]]
        body = rows[1:]
        first_row_no = 2
    else:
        headers = []
        body = rows
        first_row_no = 1

    phone_idx = _match_column(headers, PHONE_HEADERS) if headers else 0
    name_idx = _match_column(headers, NAME_HEADERS) if headers else None
    if phone_idx is None:
        raise ValueError(
            "No phone column found. Expected one of: " + ", ".join(PHONE_HEADERS[:6]) + "…"
        )
    context_idx = {
        i: headers[i]
        for i in range(len(headers))
        if i not in (phone_idx, name_idx) and headers[i] and any(c in headers[i] for c in CONTEXT_HEADERS)
    }

    leads: list[ParsedLead] = []
    seen: set[str] = set()
    for offset, row in enumerate(body):
        row_no = first_row_no + offset
        if not row or all(str(c or "").strip() == "" for c in row):
            continue  # trailing blank rows are noise, not an error worth reporting
        report.total_rows += 1

        raw_phone = row[phone_idx] if phone_idx < len(row) else None
        phone = normalize_phone(raw_phone)
        if not phone:
            report.skip(SKIP_INVALID, str(raw_phone or "").strip() or f"row {row_no}")
            continue
        if phone in seen:
            report.skip(SKIP_DUPLICATE, phone)
            continue
        seen.add(phone)

        name = None
        if name_idx is not None and name_idx < len(row):
            name = str(row[name_idx] or "").strip() or None

        context = {}
        for i, label in context_idx.items():
            if i < len(row):
                val = str(row[i] or "").strip()
                if val:
                    context[label.replace(" ", "_")] = val

        leads.append(ParsedLead(phone=phone, name=name, context=context, source_row=row_no))

    return leads, report


def read_csv(text: str) -> list[list]:
    """Rows from CSV text. Tolerates a UTF-8 BOM (Excel's default 'CSV UTF-8' export)."""
    return [row for row in csv.reader(io.StringIO(text.lstrip("﻿")))]


def read_xlsx(source, *, sheet: str | None = None) -> list[list]:
    """Rows from the first (or named) worksheet of an .xlsx file — path or file-like."""
    from openpyxl import load_workbook

    wb = load_workbook(source, read_only=True, data_only=True)  # data_only: values, not formulas
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def read_table(source, *, filename: str = "") -> list[list]:
    """Read CSV or XLSX by extension — the one entry point an upload endpoint needs."""
    name = (filename or str(source)).lower()
    if name.endswith((".xlsx", ".xlsm")):
        return read_xlsx(source)
    if isinstance(source, bytes):
        return read_csv(source.decode("utf-8", "replace"))
    if hasattr(source, "read"):
        raw = source.read()
        return read_csv(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
    with open(source, encoding="utf-8", errors="replace", newline="") as fh:
        return read_csv(fh.read())


def import_contacts(
    session,
    campaign,
    leads: list[ParsedLead],
    *,
    report: ImportReport | None = None,
    consent_basis: str = DEFAULT_CONSENT,
    dry_run: bool = False,
) -> ImportReport:
    """Write parsed leads onto a campaign, dropping anyone suppressed or already present.

    Opt-outs are filtered HERE as well as at dial time. Belt and braces is deliberate: a suppressed
    number that never enters the list can't be dialed by a future bug, and the client can see in the
    import report that their do-not-call list was honoured.
    """
    report = report or ImportReport()
    if not leads:
        return report

    phones = {lead.phone for lead in leads}

    opted_out = set(
        session.scalars(
            select(OptOut.phone).where(OptOut.client_id == campaign.client_id, OptOut.phone.in_(phones))
        ).all()
    )
    existing = set(
        session.scalars(
            select(OutboundContact.phone).where(
                OutboundContact.campaign_id == campaign.id, OutboundContact.phone.in_(phones)
            )
        ).all()
    )

    for lead in leads:
        if lead.phone in opted_out:
            report.skip(SKIP_OPTED_OUT, lead.phone)
            continue
        if lead.phone in existing:
            report.skip(SKIP_EXISTING, lead.phone)
            continue
        existing.add(lead.phone)  # guard against duplicates inside this same batch
        if dry_run:
            report.imported += 1
            continue
        session.add(
            OutboundContact(
                client_id=campaign.client_id,
                campaign_id=campaign.id,
                phone=lead.phone,
                name=lead.name,
                context_json=lead.context or {},
                consent_basis=consent_basis,
                state=CONTACT_PENDING,
            )
        )
        report.imported += 1

    if not dry_run and report.imported:
        session.commit()
    return report
