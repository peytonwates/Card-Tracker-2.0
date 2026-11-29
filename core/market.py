from __future__ import annotations

import re
import time
from urllib.parse import urlparse, urlunparse

import pandas as pd
import requests
from bs4 import BeautifulSoup
import streamlit as st

from .cleaning import clean_text, now_iso, to_money
from .config import GRADING_COLUMNS, INVENTORY_COLUMNS, STATUS_ACTIVE, STATUS_GRADING
from .sheets import get_ws_name, update_rows_by_key


def canonicalize_reference_link(url: str) -> str:
    url = clean_text(url)
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        p = urlparse(url)
        netloc = p.netloc.lower()
        if "sportscardspro.com" in netloc:
            netloc = "www.sportscardspro.com"
        return urlunparse(("https", netloc, (p.path or "").rstrip("/"), "", "", ""))
    except Exception:
        return url


@st.cache_resource
def http_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return s


def _parse_money(text: str) -> float:
    m = re.search(r"\$\s*([0-9][0-9,]*\.?[0-9]{0,2})", text or "")
    if not m:
        return 0.0
    return to_money(m.group(1))


def _label_matches(key: str, label: str) -> bool:
    if key == label:
        return True
    if label not in key:
        return False
    rest = key[key.find(label) + len(label):]
    return not rest[:1].isdigit() and not rest.startswith(".")


def _pick(price_map: dict[str, float], labels: list[str]) -> float:
    lower = {k.lower(): v for k, v in price_map.items()}
    for lab in labels:
        if lab.lower() in lower:
            return float(lower[lab.lower()] or 0.0)
    for lab in labels:
        for key, value in lower.items():
            if _label_matches(key, lab.lower()):
                return float(value or 0.0)
    return 0.0


def _is_grade_label(text: str) -> bool:
    label = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if label in {"ungraded", "raw", "loose", "new", "cib"}:
        return True
    return bool(re.fullmatch(r"(psa|bgs|cgc|sgc|grade)\s*\d+(?:\.\d+)?", label))


def parse_price_map(html: str) -> dict[str, float]:
    """Read PriceCharting / SportsCardsPro prices from either table layout.

    The current price guide is one row of grade labels and the next row of
    prices (`Ungraded | Grade 9 | PSA 10` over `$62.82 -$0.19 | ...`). Older
    pages use one grade per row (`PSA 9 | $11.50`).
    """
    soup = BeautifulSoup(html or "", "lxml")
    price_map: dict[str, float] = {}

    def remember(label: str, price: float) -> None:
        if price > 0 and label and label not in price_map:
            price_map[label] = price

    for table in soup.find_all("table"):
        rows: list[list[str]] = []
        for tr in table.find_all("tr"):
            cells = [
                re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
                for cell in tr.find_all(["td", "th"])
            ]
            if any(cells):
                rows.append(cells)

        for index, cells in enumerate(rows):
            nonempty = [cell for cell in cells if cell]
            grade_labels = [cell for cell in cells if _is_grade_label(cell)]
            aligned = (
                len(grade_labels) >= 2
                and len(grade_labels) >= max(1, len(nonempty) - 1)
            )
            if aligned and index + 1 < len(rows):
                prices = rows[index + 1]
                for col_index, label in enumerate(cells):
                    if not _is_grade_label(label):
                        continue
                    price_text = prices[col_index] if col_index < len(prices) else ""
                    remember(label, _parse_money(price_text))

            if len(cells) >= 2 and _is_grade_label(cells[0]):
                price = 0.0
                for cell in cells[1:]:
                    price = _parse_money(cell)
                    if price > 0:
                        break
                remember(cells[0], price)

    return price_map


@st.cache_data(ttl=60 * 60 * 12, show_spinner=False)
def fetch_market_prices(reference_link: str) -> dict:
    out = {"raw": 0.0, "psa9": 0.0, "psa10": 0.0, "image_url": "", "debug": ""}
    url = canonicalize_reference_link(reference_link)
    if not url:
        out["debug"] = "no_link"
        return out
    if "pricecharting.com" not in url.lower() and "sportscardspro.com" not in url.lower():
        out["debug"] = "unsupported_domain"
        return out
    try:
        resp = http_session().get(url, timeout=18)
        if resp.status_code != 200:
            out["debug"] = f"http_{resp.status_code}"
            return out
        txt = resp.text or ""
        if any(x in txt.lower()[:5000] for x in ["captcha", "access denied", "verify you are a human", "cloudflare"]):
            out["debug"] = "blocked_or_captcha"
            return out
        soup = BeautifulSoup(txt, "lxml")
        img = soup.select_one("meta[property='og:image']")
        if img and img.get("content"):
            out["image_url"] = img.get("content", "")
        price_map = parse_price_map(txt)
        out["raw"] = _pick(price_map, ["Ungraded", "Raw", "Loose"])
        out["psa9"] = _pick(price_map, ["PSA 9", "Grade 9"])
        out["psa10"] = _pick(price_map, ["PSA 10", "Grade 10"])
        if max(out["raw"], out["psa9"], out["psa10"]) > 0:
            out["debug"] = "success"
        else:
            out["debug"] = "prices_not_found"
        return out
    except Exception as exc:
        out["debug"] = f"error: {str(exc)[:80]}"
        return out


def price_for_inventory_row(row: pd.Series, prices: dict) -> float:
    product_type = clean_text(row.get("product_type")).lower()
    grade = clean_text(row.get("grade"))
    company = clean_text(row.get("grading_company")).upper()
    if "graded" in product_type or company or grade:
        if grade == "10":
            return float(prices.get("psa10") or prices.get("raw") or 0.0)
        if grade == "9":
            return float(prices.get("psa9") or prices.get("raw") or 0.0)
    return float(prices.get("raw") or 0.0)


def refresh_market_prices(inventory: pd.DataFrame, limit: int | None = None, include_grading: bool = True) -> tuple[int, pd.DataFrame]:
    if inventory.empty:
        return 0, pd.DataFrame()
    statuses = [STATUS_ACTIVE, STATUS_GRADING] if include_grading else [STATUS_ACTIVE]
    work = inventory[inventory["inventory_status"].isin(statuses)].copy()
    work = work[work["reference_link"].astype(str).str.strip().ne("")].copy()
    if limit:
        work = work.head(int(limit)).copy()
    updates = {}
    audit_rows = []
    for _, r in work.iterrows():
        prices = fetch_market_prices(r.get("reference_link"))
        market = price_for_inventory_row(r, prices)
        inv_id = clean_text(r.get("inventory_id"))
        if inv_id and market > 0:
            updates[inv_id] = {
                "market_value": round(market, 2),
                "market_price_updated_at": now_iso(),
                "image_url": clean_text(r.get("image_url")) or prices.get("image_url", ""),
            }
        audit_rows.append({
            "inventory_id": inv_id,
            "card_name": r.get("card_name", ""),
            "market_price": market,
            "debug": prices.get("debug", ""),
        })
        time.sleep(0.25)
    changed = update_rows_by_key(get_ws_name("inventory_worksheet", "inventory"), INVENTORY_COLUMNS, "inventory_id", updates)
    return changed, pd.DataFrame(audit_rows)


def refresh_grading_psa_prices(grading: pd.DataFrame) -> tuple[int, pd.DataFrame]:
    """Fill PSA 9/10 prices on grading rows that have a link and a zero price."""
    if grading is None or grading.empty:
        return 0, pd.DataFrame()
    work = grading.copy()
    for column in ["grading_row_id", "reference_link", "card_name", "psa9_price", "psa10_price"]:
        if column not in work.columns:
            work[column] = ""
    work["reference_link"] = work["reference_link"].map(clean_text)
    work = work[work["reference_link"].ne("") & work["grading_row_id"].map(clean_text).ne("")].copy()
    if work.empty:
        return 0, pd.DataFrame()
    psa9 = work["psa9_price"].map(to_money)
    psa10 = work["psa10_price"].map(to_money)
    work = work[(psa9 <= 0) | (psa10 <= 0)].copy()
    if work.empty:
        return 0, pd.DataFrame()

    updates = {}
    audit_rows = []
    fetched: dict[str, dict] = {}
    for _, row in work.iterrows():
        link = clean_text(row.get("reference_link"))
        row_id = clean_text(row.get("grading_row_id"))
        if link not in fetched:
            fetched[link] = fetch_market_prices(link)
            time.sleep(0.2)
        prices = fetched[link]
        current9 = to_money(row.get("psa9_price"))
        current10 = to_money(row.get("psa10_price"))
        new9 = to_money(prices.get("psa9")) or current9
        new10 = to_money(prices.get("psa10")) or current10
        if row_id and (new9 != current9 or new10 != current10):
            updates[row_id] = {
                "psa9_price": round(new9, 2),
                "psa10_price": round(new10, 2),
                "updated_at": now_iso(),
            }
        audit_rows.append({
            "grading_row_id": row_id,
            "card_name": row.get("card_name", ""),
            "psa9_price": new9,
            "psa10_price": new10,
            "debug": prices.get("debug", ""),
        })
    changed = 0
    if updates:
        changed = update_rows_by_key(
            get_ws_name("grading_worksheet", "grading"),
            GRADING_COLUMNS,
            "grading_row_id",
            updates,
        )
    return changed, pd.DataFrame(audit_rows)
