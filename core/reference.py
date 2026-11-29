from __future__ import annotations

import re
from urllib.parse import unquote, urljoin, urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup

from .cleaning import clean_text


SPORT_TOKENS = {
    "baseball": "Baseball",
    "basketball": "Basketball",
    "football": "Football",
    "hockey": "Hockey",
    "soccer": "Soccer",
    "golf": "Golf",
    "ufc": "UFC",
    "wrestling": "Wrestling",
}

SEALED_TYPE_KEYWORDS = {
    "elite-trainer-box": "Elite Trainer Box",
    "etb": "Elite Trainer Box",
    "booster-box": "Booster Box",
    "booster-display": "Booster Box",
    "booster-bundle": "Booster Bundle",
    "blister": "Blister Pack",
    "tech-sticker-collection": "Tech Sticker Collection",
    "collection-box": "Collection Box",
    "premium-collection": "Premium Collection Box",
}


_SLUG_ACRONYMS = {
    "wnba": "WNBA",
    "nba": "NBA",
    "nfl": "NFL",
    "mlb": "MLB",
    "nhl": "NHL",
    "ufc": "UFC",
    "wwe": "WWE",
    "tcg": "TCG",
    "gx": "GX",
    "ex": "ex",
    "vmax": "VMAX",
    "vstar": "VSTAR",
}


def _title_case_from_slug(slug: str) -> str:
    slug = unquote(str(slug or ""))
    slug = slug.replace("&", " & ")
    words = []
    for word in slug.replace("-", " ").replace("_", " ").split():
        if not word:
            continue
        words.append(_SLUG_ACRONYMS.get(word.lower(), word.title()))
    return " ".join(words)


def _find_best_title(soup) -> str:
    if soup is None:
        return ""
    for meta in [
        soup.find("meta", property="og:title"),
        soup.find("meta", attrs={"name": "twitter:title"}),
    ]:
        if meta and meta.get("content"):
            return meta["content"].strip()
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(" ", strip=True)
    if soup.title and soup.title.string:
        return soup.title.string.strip()
    return ""


def _find_best_image(soup, base_url: str) -> str:
    if soup is None:
        return ""
    candidates = []
    for meta in [
        soup.find("meta", property="og:image"),
        soup.find("meta", attrs={"name": "twitter:image"}),
    ]:
        if meta and meta.get("content"):
            candidates.append(meta["content"].strip())
    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if "storage.googleapis.com/images.pricecharting.com" in href:
            candidates.append(href)
    for img in soup.find_all("img", src=True):
        src = (img.get("src") or "").strip()
        if "storage.googleapis.com/images.pricecharting.com" in src:
            candidates.append(src)
    for img in soup.find_all("img", src=True):
        src = (img.get("src") or "").strip()
        if src and "/images/pokemon-sets/" not in src:
            candidates.append(src)
    for url in candidates:
        if not url:
            continue
        if url.startswith("//"):
            return "https:" + url
        return urljoin(base_url, url)
    return ""


def _parse_set_slug(set_slug: str) -> dict:
    tokens = [token for token in str(set_slug or "").split("-") if token]
    year = ""
    for token in tokens:
        if re.fullmatch(r"(19|20)\d{2}", token):
            year = token
            break
    if tokens and tokens[0].lower() == "pokemon":
        remaining = tokens[1:]
        return {
            "card_type": "Pokemon",
            "brand_or_league": "Pokemon TCG",
            "set_name": _title_case_from_slug("-".join(remaining)),
            "year": year,
        }
    sport_token = tokens[0].lower() if tokens else ""
    if sport_token in SPORT_TOKENS:
        remaining = tokens[1:]
        if remaining and remaining[0].lower() == "cards":
            remaining = remaining[1:]
        remaining_no_year = [token for token in remaining if token != year]
        return {
            "card_type": "Sports",
            "brand_or_league": SPORT_TOKENS[sport_token],
            "set_name": _title_case_from_slug("-".join(remaining_no_year)),
            "year": year,
        }
    return {
        "card_type": "",
        "brand_or_league": "",
        "set_name": _title_case_from_slug(set_slug),
        "year": year,
    }


def _looks_like_single_card_slug(card_slug: str) -> bool:
    return bool(re.search(r"-(\d+[A-Za-z0-9]*)$", str(card_slug or "")))


def _infer_sealed_type(slug: str, title: str) -> str:
    combined = f"{slug or ''} {title or ''}".lower()
    for key, value in SEALED_TYPE_KEYWORDS.items():
        if key in combined:
            return value
    if "elite trainer box" in combined:
        return "Elite Trainer Box"
    if "booster box" in combined:
        return "Booster Box"
    if "booster bundle" in combined:
        return "Booster Bundle"
    if "tech sticker collection" in combined:
        return "Tech Sticker Collection"
    if "premium collection" in combined:
        return "Premium Collection Box"
    if "collection box" in combined:
        return "Collection Box"
    if "blister" in combined:
        return "Blister Pack"
    return ""


def _parse_card_from_slug(card_slug: str) -> dict:
    slug = unquote(str(card_slug or "").strip()).split("?")[0].strip("/")
    number = ""
    name_slug = slug
    match = re.search(r"-(\d+[A-Za-z0-9]*)$", slug)
    if match:
        number = match.group(1)
        name_slug = slug[: match.start()]
    tokens = [token for token in name_slug.split("-") if token]
    variant_tokens = []
    while tokens and tokens[-1].lower() in {
        "ex", "gx", "v", "vmax", "vstar", "holo", "reverse", "silver", "gold", "promo",
    }:
        variant_tokens.insert(0, tokens.pop())
    variant = " ".join(variant_tokens).upper() if variant_tokens else ""
    variant = variant.replace("EX", "ex").replace("GX", "GX").replace("VMAX", "VMAX").replace("VSTAR", "VSTAR")
    return {
        "card_name": _title_case_from_slug("-".join(tokens)),
        "card_number": number,
        "variant": variant,
    }


def _parse_card_from_title(title: str) -> dict:
    out = {"card_name": "", "card_number": "", "variant": ""}
    title = clean_text(title)
    if not title:
        return out
    title = re.sub(r"\s+Prices?\s*\|.*$", "", title, flags=re.IGNORECASE).strip()
    title = re.sub(r"\s+Pokemon Card Prices.*$", "", title, flags=re.IGNORECASE).strip()
    match = re.search(r"#\s*([A-Za-z0-9\-]+)", title)
    if match:
        out["card_number"] = match.group(1).strip()
        name_part = title[: match.start()].strip()
    else:
        name_part = title
    for sep in [" - ", " – ", " | "]:
        if sep in name_part:
            name_part = name_part.split(sep)[0].strip()
    tokens = name_part.split()
    if tokens and tokens[-1].lower() in {"ex", "gx", "v", "vmax", "vstar", "holo", "silver"}:
        out["variant"] = tokens[-1]
        name_part = " ".join(tokens[:-1]).strip()
    out["card_name"] = name_part.strip()
    return out


def parse_reference_url(reference_link: str) -> dict:
    """Read card identity from a PriceCharting or SportsCardsPro product URL. No network."""
    url = clean_text(reference_link)
    result = {
        "image_url": "",
        "product_type": "Card",
        "sealed_product_type": "",
        "card_type": "",
        "brand_or_league": "",
        "set_name": "",
        "year": "",
        "card_name": "",
        "card_number": "",
        "variant": "",
        "card_subtype": "",
        "reference_link": url,
    }
    if not url:
        return result

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path_parts = [part for part in (parsed.path or "").split("/") if part]
    if "pricecharting.com" not in host and "sportscardspro.com" not in host:
        return result

    if len(path_parts) >= 3 and path_parts[0].lower() == "game":
        set_slug = path_parts[1]
        card_slug = path_parts[2]
        result.update(_parse_set_slug(set_slug))
        title_card = _parse_card_from_slug(card_slug)
        result.update({key: value for key, value in title_card.items() if value})
        sealed_type = _infer_sealed_type(card_slug, "")
        if sealed_type or not _looks_like_single_card_slug(card_slug):
            result["product_type"] = "Sealed"
            result["sealed_product_type"] = sealed_type
            if not result["card_name"]:
                result["card_name"] = _title_case_from_slug(card_slug)
    if result.get("card_type") == "Pokemon" and not result.get("brand_or_league"):
        result["brand_or_league"] = "Pokemon TCG"
    return result


@st.cache_data(show_spinner=False, ttl=60 * 60 * 12)
def fetch_reference_details(reference_link: str) -> dict:
    result = parse_reference_url(reference_link)
    url = result.get("reference_link") or ""
    if not url:
        return result

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path_parts = [part for part in (parsed.path or "").split("/") if part]
    if "pricecharting.com" not in host and "sportscardspro.com" not in host:
        return result

    try:
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (CardTracker; Streamlit)"}, timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        page_title = _find_best_title(soup)
        image_url = _find_best_image(soup, url)
        if image_url:
            result["image_url"] = image_url
        title_details = _parse_card_from_title(page_title)
        for key in ["card_name", "card_number", "variant"]:
            if not result.get(key) and title_details.get(key):
                result[key] = title_details[key]
        sealed_type = _infer_sealed_type(path_parts[2] if len(path_parts) >= 3 else "", page_title)
        if sealed_type:
            result["product_type"] = "Sealed"
            result["sealed_product_type"] = sealed_type
            if not result["card_name"]:
                result["card_name"] = sealed_type
    except Exception:
        pass

    return result
