"""
Access control for the Shopify Audit Agent web UI.
--------------------------------------------------------------------
The dashboard is private. Nobody reaches it without a key.

Two kinds of key exist:

1. The OWNER key -- yours. Set it once, in the environment:
       export APP_ACCESS_KEY="something-long-and-random"
   Without it the server refuses to start, so the UI can never be
   accidentally exposed with no password.

2. ISSUED keys -- for anyone else you grant (or sell) access to. These
   live in access_keys.json and each one carries a label, a created
   date, an optional expiry, and a revoked flag:

       python3 access.py issue "customer@example.com"
       python3 access.py issue "trial user" --days 7
       python3 access.py list
       python3 access.py revoke sk-audit-...

Keys are stored as salted SHA-256 hashes, so the file on disk never
contains a usable key. The plaintext key is printed exactly once, when
it is issued.

WIRING UP PAYMENT: this module is the whole integration surface. In a
Stripe (or Paddle, or Gumroad) webhook handler for a completed checkout,
call:

    from access import issue_key
    key = issue_key(label=customer_email, days=30)

and email `key` to the buyer. Nothing else needs to change -- the UI
already validates against this store, and expiry is enforced on every
request. Payment processing itself is deliberately not implemented here.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

KEYS_FILE = os.environ.get("ACCESS_KEYS_FILE", "access_keys.json")
KEY_PREFIX = "sk-audit-"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_key(key: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()


def _load() -> dict:
    if not os.path.exists(KEYS_FILE):
        return {"keys": []}
    try:
        with open(KEYS_FILE, "r") as f:
            data = json.load(f)
        if not isinstance(data.get("keys"), list):
            return {"keys": []}
        return data
    except (json.JSONDecodeError, IOError):
        return {"keys": []}


def _save(data: dict):
    with open(KEYS_FILE, "w") as f:
        json.dump(data, f, indent=2)
    try:
        os.chmod(KEYS_FILE, 0o600)
    except OSError:
        pass


def owner_key() -> str | None:
    return os.environ.get("APP_ACCESS_KEY") or None


def issue_key(label: str, days: int | None = None) -> str:
    """
    Creates a new access key, stores its hash, and returns the plaintext
    key. This is the function a payment webhook should call.
    """
    data = _load()
    key = KEY_PREFIX + secrets.token_urlsafe(24)
    salt = secrets.token_hex(8)
    expires_at = None
    if days:
        expires_at = (_now() + timedelta(days=days)).isoformat()

    data["keys"].append({
        "label": label,
        "salt": salt,
        "hash": _hash_key(key, salt),
        "created_at": _now().isoformat(),
        "expires_at": expires_at,
        "revoked": False,
        "last_used_at": None,
    })
    _save(data)
    return key


def revoke_key(prefix: str) -> int:
    """
    Revokes every key whose plaintext starts with the given prefix.
    Since only hashes are stored, this matches on the full key -- pass
    the whole key you want to revoke, or use `list` and revoke by label.
    """
    data = _load()
    revoked = 0
    for record in data["keys"]:
        if hmac.compare_digest(record["hash"], _hash_key(prefix, record["salt"])):
            if not record["revoked"]:
                record["revoked"] = True
                revoked += 1
    _save(data)
    return revoked


def revoke_by_label(label: str) -> int:
    data = _load()
    revoked = 0
    for record in data["keys"]:
        if record["label"] == label and not record["revoked"]:
            record["revoked"] = True
            revoked += 1
    _save(data)
    return revoked


def verify_key(candidate: str) -> dict | None:
    """
    Returns an identity dict if the key is valid, else None.

    Uses constant-time comparison so a timing side channel cannot be
    used to guess a key.
    """
    if not candidate or not isinstance(candidate, str):
        return None
    candidate = candidate.strip()

    owner = owner_key()
    if owner and hmac.compare_digest(candidate, owner):
        return {"role": "owner", "label": "owner"}

    data = _load()
    changed = False
    for record in data["keys"]:
        if not hmac.compare_digest(record["hash"],
                                   _hash_key(candidate, record["salt"])):
            continue
        if record.get("revoked"):
            return None
        expires_at = record.get("expires_at")
        if expires_at:
            try:
                if _now() > datetime.fromisoformat(expires_at):
                    return None
            except ValueError:
                return None
        record["last_used_at"] = _now().isoformat()
        changed = True
        if changed:
            _save(data)
        return {"role": "member", "label": record["label"]}
    return None


def list_keys() -> list[dict]:
    """Metadata only -- the keys themselves are not recoverable."""
    return [
        {
            "label": r["label"],
            "created_at": r["created_at"],
            "expires_at": r.get("expires_at"),
            "revoked": r.get("revoked", False),
            "last_used_at": r.get("last_used_at"),
        }
        for r in _load()["keys"]
    ]


def _cli():
    parser = argparse.ArgumentParser(description="Manage dashboard access keys.")
    sub = parser.add_subparsers(dest="command", required=True)

    issue = sub.add_parser("issue", help="Issue a new access key")
    issue.add_argument("label", help="Who this key is for, e.g. an email")
    issue.add_argument("--days", type=int, default=None,
                       help="Expire the key after N days")

    sub.add_parser("list", help="List issued keys (metadata only)")

    revoke = sub.add_parser("revoke", help="Revoke a key")
    revoke.add_argument("value", help="The full key, or --by-label value")
    revoke.add_argument("--by-label", action="store_true",
                        help="Treat the value as a label instead of a key")

    args = parser.parse_args()

    if args.command == "issue":
        key = issue_key(args.label, args.days)
        print("Access key issued. It is shown ONCE -- copy it now:\n")
        print(f"  {key}\n")
        print(f"Label:   {args.label}")
        print(f"Expires: {f'in {args.days} days' if args.days else 'never'}")
    elif args.command == "list":
        keys = list_keys()
        if not keys:
            print("No issued keys yet. The owner key from APP_ACCESS_KEY "
                  "always works and is not listed here.")
            return
        for k in keys:
            state = "revoked" if k["revoked"] else "active"
            print(f"- {k['label']} [{state}] created {k['created_at'][:10]}"
                  f"{', expires ' + k['expires_at'][:10] if k['expires_at'] else ''}"
                  f"{', last used ' + k['last_used_at'][:10] if k['last_used_at'] else ', never used'}")
    elif args.command == "revoke":
        count = (revoke_by_label(args.value) if args.by_label
                 else revoke_key(args.value))
        print(f"Revoked {count} key(s).")


if __name__ == "__main__":
    _cli()
