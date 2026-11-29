from __future__ import annotations

from .cleaning import canonical_header


_BLANK_TEXT = {"", "nan", "none", "null", "<na>"}


def cell_populated(value) -> bool:
    return str(value if value is not None else "").strip().lower() not in _BLANK_TEXT


def exact_duplicate_headers(sheet_headers: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    for header in sheet_headers:
        name = str(header or "").strip()
        if not name:
            continue
        counts[name] = counts.get(name, 0) + 1
    return sorted(name for name, count in counts.items() if count > 1)


def header_indexes(sheet_headers: list[str], field: str) -> list[int]:
    """Columns that can store `field`, exact names first, then aliases.

    Exact names come first. Alias columns are included so a populated
    "Inventory ID" column is updated even when an empty inventory_id
    column was added beside it. received_grade stays distinct from grade.
    """
    wanted = str(field or "").strip()
    if not wanted:
        return []

    exact: list[int] = []
    aliased: list[int] = []
    target = canonical_header(wanted)
    for index, header in enumerate(sheet_headers):
        raw = str(header or "").strip()
        if not raw:
            continue
        if raw == wanted or raw.lower() == wanted.lower():
            exact.append(index)
        elif canonical_header(raw) == target:
            aliased.append(index)
    return exact + [index for index in aliased if index not in exact]


def choose_write_index(sheet_headers: list[str], field: str, row_values: list) -> int | None:
    matches = header_indexes(sheet_headers, field)
    if not matches:
        return None
    for index in matches:
        if index < len(row_values) and cell_populated(row_values[index]):
            return index
    return matches[0]


def project_append_row(sheet_headers: list[str], row: dict) -> tuple[list, list[str]]:
    """Align a new row to the existing header. Does not invent columns."""
    values = [""] * len(sheet_headers)
    claimed: set[int] = set()
    skipped: list[str] = []

    for field, value in row.items():
        matches = [index for index in header_indexes(sheet_headers, field) if index not in claimed]
        if not matches:
            skipped.append(str(field))
            continue
        index = matches[0]
        claimed.add(index)
        values[index] = "" if value is None else value
    return values, skipped


def apply_row_update(sheet_headers: list[str], row_values: list, updates: dict) -> tuple[list, list[str]]:
    """Write fields into an existing row without changing its width."""
    row = list(row_values)
    if len(row) < len(sheet_headers):
        row.extend([""] * (len(sheet_headers) - len(row)))
    else:
        row = row[: len(sheet_headers)]

    skipped: list[str] = []
    for field, value in updates.items():
        index = choose_write_index(sheet_headers, str(field), row)
        if index is None:
            skipped.append(str(field))
            continue
        row[index] = "" if value is None else value
    return row, skipped
