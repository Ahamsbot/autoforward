"""Backup file format. Pure code (no Telegram, no database), so it can be tested alone.

File (optionally gzip): line 1 = JSON header, line 2 = JSON data. The header carries the SHA-256 of line 2.
Special values: {"$oid": hex}, {"$date": iso}, {"$b64": base64}.
"""
import base64
import copy
import gzip
import hashlib
import io
import json
from datetime import datetime, timezone

from bson import ObjectId

from backup import spec

MAX_UNPACKED = 600 * 1024 * 1024


class BackupError(Exception):
    pass


def _enc(v):
    if isinstance(v, ObjectId):
        return {"$oid": str(v)}
    if isinstance(v, datetime):
        return {"$date": (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat()}
    if isinstance(v, (bytes, bytearray)):
        return {"$b64": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, dict):
        return {k: _enc(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    return v


def _dec(v):
    if isinstance(v, dict):
        if len(v) == 1:
            (k, x), = v.items()
            if k == "$oid":
                return ObjectId(x)
            if k == "$date":
                return datetime.fromisoformat(x)
            if k == "$b64":
                return base64.b64decode(x)
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def clean_setting(doc: dict):
    """A settings document without secrets, or None if this setting is not saved at all."""
    if doc.get("key") not in spec.SETTING_KEYS:
        return None
    doc = copy.deepcopy(doc)
    value = doc.get("value")
    if isinstance(value, dict):
        for field in spec.SECRET_FIELDS.get(doc["key"], ()):
            value.pop(field, None)
    return doc


def drop_orphans(data: dict) -> int:
    """A dump is not atomic: remove rows whose organisation/destination vanished meanwhile."""
    orgs = {d["_id"] for d in data.get("organisations", [])}
    dropped = 0
    for name in spec.ORG_CHILDREN:
        rows = data.get(name, [])
        keep = [d for d in rows if d.get("org_id") in orgs]
        dropped += len(rows) - len(keep)
        data[name] = keep
    dests = {d["_id"] for d in data.get("destinations", [])}
    for name, (field, _) in spec.LINKS.items():
        rows = data.get(name, [])
        keep = [d for d in rows if d.get(field) in dests]
        dropped += len(rows) - len(keep)
        data[name] = keep
    return dropped


def counts_of(data: dict) -> dict:
    out = {k: len(v) for k, v in data.items()}
    orgs = data.get("organisations", [])
    out["advance"] = sum(o.get("kind") == "advance" for o in orgs)
    out["premium"] = sum(u.get("plan") == "premium" for u in data.get("users", []))
    out["pending"] = sum(q.get("status") == "pending" for q in data.get("queue", []))
    return out


def assert_clean(blob: bytes, secrets) -> None:
    """Last line of defence: refuse to write a file that contains any secret this bot knows."""
    for s in {x for x in secrets if x and len(x) >= 8}:
        if s.encode() in blob or json.dumps(s).strip('"').encode() in blob:
            raise BackupError("A secret value was found in the backup data. Backup aborted.")
    if b'"session_string"' in blob:
        raise BackupError("Session data was found in the backup data. Backup aborted.")


def build(data: dict, meta: dict, secrets=()) -> bytes:
    body = json.dumps({k: _enc(v) for k, v in data.items()}, ensure_ascii=False, separators=(",", ":")).encode()
    assert_clean(body, secrets)
    head = {**meta, "format": spec.FORMAT, "version": spec.VERSION, "data_sha256": hashlib.sha256(body).hexdigest(),
            "included": list(spec.INCLUDED), "not_included": list(spec.EXCLUDED)}
    raw = json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode() + b"\n" + body
    return gzip.compress(raw, 6)


def parse(blob: bytes):
    """(header, data) or BackupError with a clear reason."""
    try:
        if blob[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as f:
                blob = f.read(MAX_UNPACKED + 1)
            if len(blob) > MAX_UNPACKED:
                raise BackupError("The file is too large when unpacked.")
        head_raw, sep, body = blob.partition(b"\n")
        if not sep:
            raise BackupError("This is not a Forwarder backup file.")
        head = json.loads(head_raw)
    except BackupError:
        raise
    except Exception:
        raise BackupError("This is not a readable Forwarder backup file.") from None
    if not isinstance(head, dict) or head.get("format") != spec.FORMAT:
        raise BackupError("This is not a Forwarder backup file.")
    if head.get("version") != spec.VERSION:
        raise BackupError(f"Unsupported backup version {head.get('version')} (this bot reads {spec.VERSION}).")
    if hashlib.sha256(body).hexdigest() != head.get("data_sha256"):
        raise BackupError("The file is damaged or was edited (checksum mismatch).")
    try:
        data = {k: _dec(v) for k, v in json.loads(body).items()}
    except Exception:
        raise BackupError("The backup data cannot be read.") from None
    return head, data


def validate(data: dict) -> dict:
    """Raises BackupError on the first problem; returns the counts of a good file."""
    for name in data:
        if name in spec.FORBIDDEN:
            raise BackupError(f"The file contains '{name}', which a backup never holds. Refused.")
        if name not in spec.COLLECTIONS:
            raise BackupError(f"Unknown collection '{name}' in the file.")
    for name in spec.COLLECTIONS:
        rows = data.setdefault(name, [])
        if not isinstance(rows, list) or not all(isinstance(d, dict) and "_id" in d for d in rows):
            raise BackupError(f"Section '{name}' is malformed.")
        ids = [repr(d["_id"]) for d in rows]
        if len(ids) != len(set(ids)):
            raise BackupError(f"Section '{name}' has duplicate ids.")
    for d in data["settings"]:
        if d.get("key") not in spec.SETTING_KEYS:
            raise BackupError(f"Unexpected setting '{d.get('key')}' in the file.")
        value = d.get("value")
        if isinstance(value, dict) and any(f in value for f in spec.SECRET_FIELDS.get(d["key"], ())):
            raise BackupError("The file contains API keys, which a backup never holds. Refused.")
    orgs = {d["_id"] for d in data["organisations"]}
    for name in spec.ORG_CHILDREN:
        if any(d.get("org_id") not in orgs for d in data[name]):
            raise BackupError(f"Section '{name}' refers to an organisation that is not in the file.")
    dests = {d["_id"] for d in data["destinations"]}
    for name, (field, _) in spec.LINKS.items():
        if any(d.get(field) not in dests for d in data[name]):
            raise BackupError(f"Section '{name}' refers to a destination that is not in the file.")
    if any(not isinstance(u["_id"], int) for u in data["users"]):
        raise BackupError("Section 'users' is malformed.")
    return counts_of(data)
