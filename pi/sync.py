"""Push a batch of readings to the remote Supabase Postgres table. Rows are only marked
synced locally (db.mark_synced) after this confirms the batch landed.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from config import (
    REMOTE_COLUMNS,
    SUPABASE_KEY,
    SUPABASE_READINGS_TABLE,
    SUPABASE_URL,
    remote_record,
)

_client: Any | None = None
_omit_extra_fields: bool = False
_id_mode: str = "explicit"  # "explicit" | "auto" | "max_offset"


def get_client() -> Any:
    global _client
    if _client is None:
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise RuntimeError(
                "SUPABASE_URL/SUPABASE_KEY not set — copy .env.example to .env and fill them in"
            )
        from supabase import create_client

        _client = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _client


def _row_to_record(row: sqlite3.Row) -> dict | None:
    """One local cycle row becomes one remote row, keyed by the remote column names.

    Values that failed their validity checks are already NULL locally (or filled by
    fallback_data when FALLBACK_ON_MISSING is enabled), so known-bad hardware numbers
    never reach the dashboard. Returns None when the row has nothing to send.
    """
    record = remote_record(row)  # the same record BLE sends (see config.remote_record)
    if all(record[remote] is None for remote in REMOTE_COLUMNS.values()):
        return None
    return record


def _next_remote_id_base(client: Any) -> int:
    top = (
        client.table(SUPABASE_READINGS_TABLE)
        .select("id")
        .order("id", desc=True)
        .limit(1)
        .execute()
    )
    if top.data and top.data[0].get("id") is not None:
        return int(top.data[0]["id"])
    return 0


def _prepare_payload(
    base_records: list[dict],
    extra_fields: dict | None,
    use_extra: bool,
    id_mode: str,
    client: Any,
) -> list[dict]:
    merged: list[dict] = []
    id_base = _next_remote_id_base(client) if id_mode == "max_offset" else 0
    for idx, rec in enumerate(base_records):
        item = dict(rec)
        if id_mode == "auto":
            item.pop("id", None)
        elif id_mode == "max_offset":
            item["id"] = id_base + idx + 1
        if use_extra and extra_fields:
            # Attach camera CV metrics onto the newest row in the batch (and keep uniform keys
            # across all records in a multi-row batch so PostgREST bulk insert succeeds).
            if idx == len(base_records) - 1:
                item.update(extra_fields)
            else:
                for key in extra_fields:
                    item.setdefault(key, None)
        merged.append(item)
    return merged


def _is_missing_extra_column_error(exc: Exception, extra_fields: dict | None) -> bool:
    if not extra_fields:
        return False
    msg = str(exc).lower()
    if "pgrst204" in msg or "column" in msg or "schema cache" in msg:
        return any(key.lower() in msg for key in extra_fields)
    return False


def _is_pk_collision_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "23505" in msg or "duplicate key" in msg or "sensor_readings_pkey" in msg


def _is_not_null_id_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "23502" in msg or ("null value" in msg and '"id"' in msg)


def send_batch(readings: list[sqlite3.Row], extra_fields: dict | None = None) -> bool:
    """Return True once Supabase has acknowledged the insert.

    Every record carries every mapped column, plus optional `extra_fields` (such as camera
    CV metrics `canopy_cm2`, `green_pixels`, `green_percent`, `is_wilting`) when available.
    Automatically recovers if a fresh local `hydro.db` collides with existing remote `id`s
    or if the remote table does not include the optional CV columns.
    """
    global _omit_extra_fields, _id_mode

    records = [record for record in map(_row_to_record, readings) if record is not None]
    if not records:
        return True

    try:
        client = get_client()
    except Exception as exc:
        print(f"[sync] client unavailable: {exc}")
        return False

    use_extra = bool(extra_fields) and not _omit_extra_fields

    for _attempt in range(4):
        try:
            payload = _prepare_payload(records, extra_fields, use_extra, _id_mode, client)
            response = client.table(SUPABASE_READINGS_TABLE).insert(payload).execute()
            if len(response.data or []) == len(records):
                print(f"[sync] pushed {len(records)} row(s) to Supabase")
                return True
            print(f"[sync] unexpected insert count ({len(response.data or [])}/{len(records)})")
            return False
        except Exception as exc:
            if use_extra and _is_missing_extra_column_error(exc, extra_fields):
                print("[sync] remote table lacks camera CV columns; syncing sensor columns only")
                _omit_extra_fields = True
                use_extra = False
                continue
            if _id_mode == "explicit" and _is_pk_collision_error(exc):
                print("[sync] local SQLite id already exists in Supabase; switching to remote auto-id")
                _id_mode = "auto"
                continue
            if _id_mode == "auto" and _is_not_null_id_error(exc):
                print("[sync] remote id column has no default; switching to max(id)+1 allocation")
                _id_mode = "max_offset"
                continue
            if _id_mode == "max_offset" and _is_pk_collision_error(exc):
                # Concurrent insert advanced max(id); retry once with refreshed max(id).
                continue
            print(f"[sync] insert failed: {exc}")
            return False

    return False
