"""Re-encrypt every stored PACT partner secret under the primary key — step 2 of retiring
an encryption key.

    # 1. put the new key FIRST, keeping the old one after it
    PACT_OUTBOUND_SECRET_KEY="<new>,<old>"
    # 2. re-encrypt everything under <new>
    python -m scripts.rotate_pact_secrets
    # 3. only when this reports undecryptable_ids == [] and nothing changed meanwhile,
    #    drop <old> from the variable

Prints a one-line JSON summary. Exit status 1 when any secret does not decrypt under the
configured keys (that row's secret must be re-entered by a tenant admin, and the key it was
stored under must not be retired yet), 2 when no usable key is configured at all.
Plaintext secrets are never printed or logged.
"""
import json
import sys


def main(argv=None, *, session_factory=None) -> int:
    from app.services.pact_outbound import reencrypt_secrets
    from app.services.secret_box import SecretKeyUnavailable, key_configured

    if not key_configured():
        print(json.dumps({"error": "PACT_OUTBOUND_SECRET_KEY is not set or not usable"}))
        return 2
    if session_factory is None:
        from app.database import SessionLocal as session_factory
    db = session_factory()
    try:
        out = reencrypt_secrets(db)
    except SecretKeyUnavailable as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    finally:
        db.close()
    print(json.dumps(out, sort_keys=True))
    return 1 if out["undecryptable_ids"] else 0


if __name__ == "__main__":
    sys.exit(main())
