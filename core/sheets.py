from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Iterable

import pandas as pd
import streamlit as st
import gspread
from gspread.exceptions import APIError, WorksheetNotFound, SpreadsheetNotFound
from google.oauth2.service_account import Credentials

from .headers import apply_row_update, exact_duplicate_headers, header_indexes, project_append_row


def _secret(*names: str, default=None):
    for name in names:
        if name in st.secrets:
            return st.secrets[name]
    return default


def extract_spreadsheet_id(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", raw)
    if m:
        return m.group(1)
    raw = raw.replace("https://docs.google.com/spreadsheets/d/", "")
    raw = raw.split("/edit")[0].split("?")[0].split("#")[0]
    return raw.strip()


def _normalize_sa_info(info: dict) -> dict:
    info = dict(info)
    if isinstance(info.get("private_key"), str):
        info["private_key"] = info["private_key"].replace("\\n", "\n")
    return info


def _is_retryable_gspread_error(exc: Exception) -> bool:
    try:
        if isinstance(exc, APIError):
            status = getattr(getattr(exc, "response", None), "status_code", None)
            return status in {429, 500, 502, 503, 504}
    except Exception:
        pass
    msg = str(exc)
    return any(x in msg for x in ["429", "500", "502", "503", "504", "Quota exceeded", "RESOURCE_EXHAUSTED"])


def with_backoff(fn, tries: int = 6, base_sleep: float = 0.75):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as exc:
            last = exc
            if _is_retryable_gspread_error(exc):
                time.sleep(min(base_sleep * (2 ** i), 16))
                continue
            raise
    raise last


def service_account_email() -> str:
    try:
        if "gcp_service_account" not in st.secrets:
            return ""
        sa = st.secrets["gcp_service_account"]
        if isinstance(sa, str):
            return str(json.loads(sa).get("client_email", "")).strip()
        return str(sa.get("client_email", "")).strip()
    except Exception:
        return ""


def stop_with_sheets_error(message: str, exc: Exception | None = None):
    st.error(message)
    with st.expander("Google Sheets troubleshooting", expanded=True):
        st.write("1. Share the Google Sheet with the service account as Editor.")
        st.write("2. Make sure `spreadsheet_id` is only the Sheet ID or a valid Google Sheets URL.")
        st.write("3. Make sure the worksheet tab names match your secrets.")
        email = service_account_email()
        if email:
            st.write("Service account email:")
            st.code(email)
        if exc is not None:
            st.write("Error detail:")
            st.code(str(exc)[:2000])
    st.stop()


@st.cache_resource
def get_gspread_client():
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]

    if "gcp_service_account" in st.secrets and not isinstance(st.secrets["gcp_service_account"], str):
        try:
            sa = st.secrets["gcp_service_account"]
            info = _normalize_sa_info({k: sa[k] for k in sa.keys()})
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            return gspread.authorize(creds)
        except Exception as exc:
            stop_with_sheets_error("Could not load Google service account from Streamlit secrets.", exc)

    if "gcp_service_account" in st.secrets and isinstance(st.secrets["gcp_service_account"], str):
        try:
            info = _normalize_sa_info(json.loads(st.secrets["gcp_service_account"]))
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            return gspread.authorize(creds)
        except Exception as exc:
            stop_with_sheets_error("Could not parse Google service account JSON from Streamlit secrets.", exc)

    if "service_account_json_path" in st.secrets:
        try:
            p = Path(st.secrets["service_account_json_path"])
            if not p.is_absolute():
                p = Path.cwd() / p
            info = _normalize_sa_info(json.loads(p.read_text(encoding="utf-8")))
            creds = Credentials.from_service_account_info(info, scopes=scopes)
            return gspread.authorize(creds)
        except Exception as exc:
            stop_with_sheets_error("Could not load local service account JSON.", exc)

    stop_with_sheets_error('Missing Google credentials. Add `gcp_service_account` or `service_account_json_path`.')


@st.cache_resource
def get_spreadsheet():
    spreadsheet_id = extract_spreadsheet_id(_secret("spreadsheet_id", "GOOGLE_SHEET_ID", "SPREADSHEET_ID", default=""))
    if not spreadsheet_id:
        stop_with_sheets_error('Missing `spreadsheet_id` in Streamlit secrets.')
    client = get_gspread_client()
    try:
        return with_backoff(lambda: client.open_by_key(spreadsheet_id))
    except SpreadsheetNotFound as exc:
        stop_with_sheets_error("Google Sheet not found or service account lacks access.", exc)
    except Exception as exc:
        stop_with_sheets_error("Unexpected error opening Google Sheet.", exc)


def get_ws_name(secret_name: str, default: str) -> str:
    return str(_secret(secret_name, default=default) or default).strip()


def open_worksheet(ws_name: str):
    """Return an existing worksheet. Never creates a tab or edits row 1."""
    sh = get_spreadsheet()
    try:
        return with_backoff(lambda: sh.worksheet(ws_name))
    except WorksheetNotFound:
        return None


def create_worksheet(ws_name: str, headers: list[str], rows: int = 1000, cols: int = 30):
    """Create a tab only when it is missing. An existing header row is left unchanged."""
    existing = open_worksheet(ws_name)
    if existing is not None:
        return existing
    sh = get_spreadsheet()
    ws = with_backoff(lambda: sh.add_worksheet(title=ws_name, rows=rows, cols=max(cols, len(headers or []) + 5)))
    if headers:
        with_backoff(lambda: ws.update(values=[headers], range_name="1:1", value_input_option="USER_ENTERED"))
    return ws


def get_or_create_ws(ws_name: str, headers: list[str] | None = None, rows: int = 1000, cols: int = 30):
    """Open a worksheet, creating it once when missing.

    Existing header rows are never extended. Callers that only need to read
    should use open_worksheet / read_sheet instead.
    """
    return create_worksheet(ws_name, list(headers or []), rows=rows, cols=cols)


def _dedupe_headers(headers: Iterable[str]) -> list[str]:
    counts = {}
    out = []
    for i, h in enumerate(headers, start=1):
        base = str(h or "").strip() or f"unnamed__col{i}"
        counts[base] = counts.get(base, 0) + 1
        out.append(base if counts[base] == 1 else f"{base}__dup{counts[base]}")
    return out


def _strip_dup_suffix(h: str) -> str:
    return re.sub(r"__dup\d+$", "", str(h or "").strip())


def ensure_headers(ws, needed_headers: list[str] | None = None) -> list[str]:
    """Return the live header row. This used to append missing names; it no longer does."""
    del needed_headers
    existing = with_backoff(lambda: ws.row_values(1))
    return [str(x or "").strip() for x in existing]


@st.cache_data(ttl=45, show_spinner=False)
def read_sheet(ws_name: str, headers: tuple[str, ...] | None = None) -> pd.DataFrame:
    ws = open_worksheet(ws_name)
    if ws is None:
        return pd.DataFrame(columns=list(headers or []))
    values = with_backoff(lambda: ws.get_all_values())
    if not values or not values[0]:
        return pd.DataFrame(columns=list(headers or []))
    raw_header = [str(x or "").strip() for x in values[0]]
    header = _dedupe_headers(raw_header)
    width = len(header)
    rows = []
    for r in values[1:]:
        r = list(r)
        if len(r) < width:
            r = r + [""] * (width - len(r))
        elif len(r) > width:
            r = r[:width]
        if any(str(x).strip() for x in r):
            rows.append(r)
    df = pd.DataFrame(rows, columns=header)
    df.attrs["duplicate_headers"] = exact_duplicate_headers(raw_header)
    df.attrs["worksheet_name"] = ws_name
    if headers:
        for h in headers:
            if h not in df.columns:
                df[h] = ""
    return df


def clear_read_cache():
    read_sheet.clear()


def _last_nonempty_row(values: list[list[str]]) -> int:
    """Return the 1-based last row containing any visible value.

    Google Sheets' values.append endpoint appends after the end of a detected
    logical table. That is unsafe for worksheets that can contain blank/gapped
    rows because the detected table can end before the actual last data row.
    We therefore calculate the physical last non-empty row ourselves and write
    new rows to an explicit range below it.
    """
    last_row = 0
    for row_num, row in enumerate(values, start=1):
        if any(str(cell or "").strip() for cell in row):
            last_row = row_num
    return last_row


def _warn_sheet(message: str) -> None:
    st.warning(message)


def call_sheet_write(action):
    """Run a sheet write. A schema or key error is shown instead of crashing the page."""
    try:
        return action()
    except ValueError as exc:
        st.error(str(exc))
        st.stop()


def append_rows(ws_name: str, headers: list[str], rows: list[dict]):
    """Safely insert new rows below the physical last non-empty worksheet row.

    IMPORTANT: do not replace this with gspread Worksheet.append_rows().
    Google Sheets append operations use logical-table detection. On a worksheet
    with gaps, that can select an insertion point before the actual last data row.
    insert_rows() is used here so existing rows are shifted rather than overwritten.

    `headers` is only a hint for the caller. This function does not add columns.
    """
    del headers
    if not rows:
        return

    ws = open_worksheet(ws_name)
    if ws is None:
        raise ValueError(
            f"Worksheet {ws_name!r} does not exist. Refusing to create it or add columns."
        )

    existing_values = with_backoff(lambda: ws.get_all_values())
    if not existing_values or not any(str(cell or "").strip() for cell in existing_values[0]):
        raise ValueError(f"Worksheet {ws_name!r} has no header row; refusing to add rows or columns.")

    sheet_headers = [str(h or "").strip() for h in existing_values[0]]
    duplicate_headers = exact_duplicate_headers(sheet_headers)
    if duplicate_headers:
        _warn_sheet(
            f"{ws_name} has duplicate columns ({', '.join(duplicate_headers)}). "
            "New rows were written to the first matching column. No columns were added or deleted."
        )

    skipped: set[str] = set()
    values_to_write = []
    for row in rows:
        projected, row_skipped = project_append_row(sheet_headers, row)
        values_to_write.append(projected)
        skipped.update(row_skipped)
    if skipped:
        _warn_sheet(
            f"Skipped fields with no matching column on {ws_name}: {', '.join(sorted(skipped))}. "
            "No columns were added."
        )

    last_used_row = _last_nonempty_row(existing_values)
    insert_at = max(2, last_used_row + 1)

    # insert_rows changes the grid itself instead of writing into an existing row.
    # If anything exists at/after insert_at, it is shifted down rather than replaced.
    with_backoff(
        lambda: ws.insert_rows(
            values_to_write,
            row=insert_at,
            value_input_option="USER_ENTERED",
            inherit_from_before=False,
        )
    )

    # Verify the exact inserted range now contains at least the expected row count.
    end_row = insert_at + len(values_to_write) - 1
    last_col = gspread.utils.rowcol_to_a1(1, len(sheet_headers)).rstrip("1")
    inserted = with_backoff(
        lambda: ws.get(f"A{insert_at}:{last_col}{end_row}")
    )
    if len(inserted or []) < len(values_to_write):
        raise RuntimeError(
            "Google Sheets did not return all newly inserted rows during verification. "
            "Check the worksheet before retrying."
        )

    clear_read_cache()


def _row_key(row: list, key_indexes: list[int]) -> str:
    for index in key_indexes:
        if index >= len(row):
            continue
        key = str(row[index] or "").strip()
        if key:
            return key
    return ""


def update_rows_by_key(ws_name: str, headers: list[str], key_col: str, updates_by_key: dict[str, dict]):
    """Update existing rows by a unique key.

    The header row is never extended. Fields that do not match an existing
    column are skipped. Duplicate header names are tolerated by writing the
    first populated match. Duplicate key values still fail closed.
    """
    del headers
    if not updates_by_key:
        return 0

    clean_updates = {str(k or "").strip(): v for k, v in updates_by_key.items()}
    if "" in clean_updates:
        raise ValueError(f"Blank {key_col} supplied to update_rows_by_key; refusing to update.")

    ws = open_worksheet(ws_name)
    if ws is None:
        raise ValueError(
            f"Worksheet {ws_name!r} does not exist. Refusing to create it or add columns."
        )

    values = with_backoff(lambda: ws.get_all_values())
    if not values or not values[0]:
        raise ValueError(f"Worksheet {ws_name!r} has no header row. No rows were updated and no columns were added.")

    header = [str(x or "").strip() for x in values[0]]
    duplicate_headers = exact_duplicate_headers(header)
    if duplicate_headers:
        _warn_sheet(
            f"{ws_name} has duplicate columns ({', '.join(duplicate_headers)}). "
            "Updates were written to the first populated matching column. No columns were added or deleted."
        )

    key_indexes = header_indexes(header, key_col)
    if not key_indexes:
        raise ValueError(
            f"Worksheet {ws_name!r} has no {key_col!r} column. No rows were updated and no columns were added."
        )

    key_to_rows: dict[str, list[int]] = {}
    for row_num, row in enumerate(values[1:], start=2):
        key = _row_key(row, key_indexes)
        if key:
            key_to_rows.setdefault(key, []).append(row_num)

    duplicate_keys = {k: nums for k, nums in key_to_rows.items() if len(nums) > 1}
    if duplicate_keys:
        sample = ", ".join(
            f"{key} (rows {'/'.join(map(str, nums[:5]))})"
            for key, nums in list(duplicate_keys.items())[:10]
        )
        raise ValueError(
            f"Duplicate nonblank {key_col} values exist in worksheet {ws_name!r}: {sample}. "
            "No rows were updated. Fix the duplicates first."
        )

    missing_keys = sorted(k for k in clean_updates if k not in key_to_rows)
    if missing_keys:
        raise ValueError(
            f"{len(missing_keys)} requested {key_col} value(s) are not present in the live worksheet: "
            + ", ".join(missing_keys[:20])
            + ("..." if len(missing_keys) > 20 else "")
            + ". No rows were updated."
        )

    last_col = gspread.utils.rowcol_to_a1(1, len(header)).rstrip("1")
    changed = 0
    skipped: set[str] = set()
    for key, update in clean_updates.items():
        row_num = key_to_rows[key][0]
        original = list(values[row_num - 1])
        new_row, row_skipped = apply_row_update(header, original, update)
        skipped.update(row_skipped)
        if new_row == (original + [""] * max(0, len(header) - len(original)))[: len(header)]:
            continue

        with_backoff(
            lambda rn=row_num, rw=new_row: ws.update(
                values=[rw],
                range_name=f"A{rn}:{last_col}{rn}",
                value_input_option="USER_ENTERED",
            )
        )
        changed += 1

    if skipped:
        _warn_sheet(
            f"Skipped fields with no matching column on {ws_name}: {', '.join(sorted(skipped))}. "
            "No columns were added."
        )

    if changed:
        clear_read_cache()
    return changed


def overwrite_sheet(ws_name: str, headers: list[str], df: pd.DataFrame):
    ws = get_or_create_ws(ws_name, headers)
    rows = [headers] + df.reindex(columns=headers).fillna("").astype(str).values.tolist()
    with_backoff(lambda: ws.clear())
    with_backoff(lambda: ws.update(values=rows, range_name="A1", value_input_option="USER_ENTERED"))
    clear_read_cache()
