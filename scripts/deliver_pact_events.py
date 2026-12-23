"""Deliver due PACT v3 outbound events. Meant for cron.

Each run attempts every outbox row that is due (at most --limit), records every attempt on
its row, and prints a one-line JSON summary. Overlapping runs are safe: a row is claimed
before it is attempted, so two runs never send it concurrently. A row its tenant deleted
during the attempt is counted `row_gone`, its attempt recorded nowhere, and the run goes on.

    # every minute, from the application directory, with the same environment as the API
    * * * * *  cd /app && python -m scripts.deliver_pact_events

The worker needs PACT_OUTBOUND_SECRET_KEY in ITS environment — the key the API used to
encrypt the partners' secrets. Without it nothing is sent unauthenticated: every due event
is recorded as undeliverable for configuration, visible at GET /pact/outbox?status=dead_letter.

Exit status: 0 when nothing entered a dead-letter state in this run, 1 when something did
(failed, dead or undeliverable), so cron's own failure mail is an alert worth reading.
"""
import argparse
import json
import sys
from datetime import datetime, timezone


def main(argv=None, *, session_factory=None, transport=None, resolver=None,
         now=None) -> int:
    from app.services.outbound_http import HttpsTransport
    from app.services.pact_delivery import deliver_due

    p = argparse.ArgumentParser(description="Deliver due PACT v3 outbound events.")
    p.add_argument("--limit", type=int, default=100,
                   help="the most rows to attempt in this run (default 100)")
    args = p.parse_args(argv)
    if args.limit < 1:
        p.error("--limit must be at least 1")

    if session_factory is None:
        from app.database import SessionLocal as session_factory
    db = session_factory()
    try:
        summary = deliver_due(db, now or datetime.now(timezone.utc),
                              transport or HttpsTransport(), resolver=resolver,
                              limit=args.limit)
    finally:
        db.close()
    print(json.dumps(summary, sort_keys=True))
    return 1 if (summary["failed"] or summary["dead"] or summary["undeliverable"]) else 0


if __name__ == "__main__":
    sys.exit(main())
