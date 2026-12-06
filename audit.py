"""Audit trail: who did what to a protocol's extraction, and when.

Every extraction, edit and review tick is appended as one JSON line to
cache/<protocol key>.audit.jsonl. Lines are only ever added, never changed, so the
file reads as a history. The app shows it on the Audit log tab and exports it as CSV.

Limits (say these out loud): the name is whatever the reviewer typed in the sidebar,
not a login, and on Streamlit Community Cloud the file lasts only until the app restarts.
A production version would sign users in and store the log in a database."""

import datetime as dt
import json
from pathlib import Path

import pandas as pd

COLUMNS = ["When (UTC)", "Who", "Action", "Item", "Before", "After", "Details"]


def _path(cache, key):
    return Path(cache) / f"{key}.audit.jsonl"


def log(cache, key, who, action, item="", before="", after="", **details):
    """Append one event. before/after are shortened so the log stays readable."""
    Path(cache).mkdir(exist_ok=True)
    event = {"when": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
             "who": (who or "").strip() or "(no name entered)", "action": action, "item": item,
             "before": _short(before), "after": _short(after), "details": details}
    with _path(cache, key).open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _short(value, limit=300):
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit] + "..."


def events(cache, key):
    """All events for one protocol, oldest first, as a table."""
    path = _path(cache, key)
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue  # a damaged line is skipped, not fatal
            rows.append([e.get("when", ""), e.get("who", ""), e.get("action", ""), e.get("item", ""),
                         e.get("before", ""), e.get("after", ""),
                         "; ".join(f"{k}: {v}" for k, v in (e.get("details") or {}).items())])
    return pd.DataFrame(rows, columns=COLUMNS)
