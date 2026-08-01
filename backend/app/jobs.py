"""Unattended maintenance.

Escalation, retention and message delivery were all things a human had to
remember to trigger — the SLA ladder only moved when an officer happened to
click "Run SLA escalation", which is precisely the officer with the least
reason to click it on their own overdue files. These run on a schedule instead.

Two entry points, same work:
  * `python -m app.jobs` — for cron, systemd timers, a Render cron job, or a
    Kubernetes CronJob;
  * `POST /api/v1/system/jobs` with the SYSTEM_TOKEN header, for platforms that
    can only make an HTTP call.

Every job is idempotent and safe to run more often than needed.
"""
from __future__ import annotations
import json
import logging

from .db import SessionLocal, init_db
from . import config, governance as gov, intake, notify

log = logging.getLogger("nagar_kuraiteer.jobs")


def run_all(db=None, *, purge: bool = True) -> dict:
    """Run every scheduled job once and return a report.

    `purge` is separated out because erasing citizen identifiers is the one
    irreversible action here; a scheduler enables it deliberately.
    """
    own = db is None
    db = db or SessionLocal()
    try:
        report = {
            "escalated": gov.escalate_overdue(db),
            "notifications": notify.flush(db),
            "sessions_swept": intake.sweep_sessions(),
            "audit_chain_breaks": gov.verify_all_chains(db),
            "purged": gov.purge_pii(db) if purge else [],
            "retention_days": config.PII_RETENTION_DAYS,
        }
        if report["audit_chain_breaks"]:
            # This should be impossible without direct database access. If it
            # ever fires, it is a vigilance matter, not a bug report.
            log.error("AUDIT CHAIN BROKEN for %s", report["audit_chain_breaks"])
        return report
    finally:
        if own:
            db.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    init_db()
    report = run_all()
    print(json.dumps(report, indent=2))
    return 1 if report["audit_chain_breaks"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
