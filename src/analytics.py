"""Privacy-safe product analytics: structured JSON log lines, no third party.

Events never contain file names, file contents, or raw email addresses.
Accounts are identified by a truncated SHA-256 hash of the email so funnels
can be counted without storing personal data in logs. Disable with
ANALYTICS_ENABLED=0. Ship stdout to any log drain to aggregate.
"""
from __future__ import annotations

import hashlib
import json
import os
import time


def _enabled() -> bool:
    return os.environ.get("ANALYTICS_ENABLED", "1").strip() != "0"


def account_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:12]


def track(event: str, email: str | None = None, **fields) -> None:
    if not _enabled():
        return
    record = {"event": event, "ts": int(time.time())}
    if email:
        record["account"] = account_hash(email)
    record.update({k: v for k, v in fields.items() if v is not None})
    print(json.dumps(record, separators=(",", ":")), flush=True)
