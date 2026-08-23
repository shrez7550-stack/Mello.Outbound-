"""Data retention and deletion — what we promise a client about their list, kept honestly.

Two obligations, and they pull in opposite directions:

1. **Delete what we said we would.** A client hands over thousands of their customers' phone
   numbers on the understanding that we hold them for the trial and no longer. If they walk away
   after seven days, "we'll get round to it" is not an answer — they asked for a deletion timeline
   and written confirmation, so deletion produces a *receipt*.

2. **Never forget a "do not call me".** The one record that must SURVIVE deletion is the opt-out
   list. Wiping it would be the worst possible outcome: we would cheerfully ring the exact people
   who told us to stop, on the next import. So opt-outs are retained deliberately, and the receipt
   says so — that is a feature to explain to a client, not an oversight to hide.

Everything here is scoped to one tenant and reports counts, so it can be run on a timer or on
request and the client can be shown exactly what happened.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select

from app.db.models import CallAttempt, Campaign, OptOut, OutboundContact

# What we tell clients by default: the trial's data goes once the trial is over, not "eventually".
DEFAULT_RETENTION_DAYS = 30


@dataclass
class DeletionReceipt:
    """Written confirmation of what was deleted — the artefact a client can file."""

    client_id: int
    performed_at: dt.datetime
    scope: str                       # "expired" | "all"
    contacts_deleted: int = 0
    call_attempts_deleted: int = 0
    campaigns_cleared: int = 0
    opt_outs_retained: int = 0
    cutoff: dt.datetime | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "client_id": self.client_id,
            "performed_at": self.performed_at.isoformat(timespec="seconds"),
            "scope": self.scope,
            "cutoff": self.cutoff.isoformat(timespec="seconds") if self.cutoff else None,
            "contacts_deleted": self.contacts_deleted,
            "call_attempts_deleted": self.call_attempts_deleted,
            "campaigns_cleared": self.campaigns_cleared,
            "opt_outs_retained": self.opt_outs_retained,
            "notes": self.notes,
        }

    def as_text(self) -> str:
        """The same thing as a short statement a client can be sent verbatim."""
        when = self.performed_at.strftime("%d %b %Y %H:%M UTC")
        scope = "all campaign data" if self.scope == "all" else "data past its retention period"
        lines = [
            f"Deletion confirmation - client {self.client_id}",
            f"Performed: {when}",
            f"Scope: {scope}",
            f"Contacts deleted: {self.contacts_deleted}",
            f"Call records deleted: {self.call_attempts_deleted}",
            f"Do-not-call entries retained: {self.opt_outs_retained}",
        ]
        lines.extend(self.notes)
        return "\n".join(lines) + "\n"


def _count(session, model, *where) -> int:
    return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def purge_expired(
    session,
    client_id: int,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: dt.datetime | None = None,
    dry_run: bool = False,
) -> DeletionReceipt:
    """Delete call records (and the contacts behind them) older than the retention window."""
    now = now or dt.datetime.utcnow()
    cutoff = now - dt.timedelta(days=max(0, int(retention_days)))
    receipt = DeletionReceipt(client_id=client_id, performed_at=now, scope="expired", cutoff=cutoff)

    old_attempts = session.scalars(
        select(CallAttempt.id).where(
            CallAttempt.client_id == client_id, CallAttempt.placed_at < cutoff
        )
    ).all()
    receipt.call_attempts_deleted = len(old_attempts)

    # A contact is only removed once it has no call records left inside the window — otherwise the
    # report for a day still inside retention would lose the name behind its numbers.
    stale_contacts = session.scalars(
        select(OutboundContact.id)
        .where(OutboundContact.client_id == client_id)
        .where(
            ~select(CallAttempt.id)
            .where(CallAttempt.contact_id == OutboundContact.id, CallAttempt.placed_at >= cutoff)
            .exists()
        )
        .where(OutboundContact.created_at < cutoff)
    ).all()
    receipt.contacts_deleted = len(stale_contacts)
    receipt.opt_outs_retained = _count(session, OptOut, OptOut.client_id == client_id)

    if dry_run:
        receipt.notes.append("Dry run - nothing was deleted.")
        return receipt

    if old_attempts:
        session.execute(delete(CallAttempt).where(CallAttempt.id.in_(old_attempts)))
    if stale_contacts:
        session.execute(delete(OutboundContact).where(OutboundContact.id.in_(stale_contacts)))
    session.commit()
    receipt.notes.append("Do-not-call entries are retained deliberately, so suppressed numbers are "
                         "never called again.")
    return receipt


def delete_client_data(
    session,
    client_id: int,
    now: dt.datetime | None = None,
    dry_run: bool = False,
) -> DeletionReceipt:
    """Remove every contact and call record for a client — the "we did not proceed" path.

    Campaigns themselves are kept but emptied, so the client's configuration and the audit of what
    was run survive while the personal data does not.
    """
    now = now or dt.datetime.utcnow()
    receipt = DeletionReceipt(client_id=client_id, performed_at=now, scope="all")

    receipt.call_attempts_deleted = _count(session, CallAttempt, CallAttempt.client_id == client_id)
    receipt.contacts_deleted = _count(session, OutboundContact, OutboundContact.client_id == client_id)
    receipt.campaigns_cleared = _count(session, Campaign, Campaign.client_id == client_id)
    receipt.opt_outs_retained = _count(session, OptOut, OptOut.client_id == client_id)

    if dry_run:
        receipt.notes.append("Dry run - nothing was deleted.")
        return receipt

    session.execute(delete(CallAttempt).where(CallAttempt.client_id == client_id))
    session.execute(delete(OutboundContact).where(OutboundContact.client_id == client_id))
    session.commit()
    receipt.notes.append("Do-not-call entries are retained deliberately, so suppressed numbers are "
                         "never called again.")
    receipt.notes.append("Campaign settings are kept; all personal data within them has been removed.")
    return receipt
