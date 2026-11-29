"""Turn an eBay listing title into a reviewable PriceCharting or SportsCardsPro draft.

The search is a suggestion. Confidence says how much of the title (name, card
number, set, year, parallel) the guide hit actually shares, and a conflict
caps the score so a close-but-wrong card is not treated as certain.
"""

from __future__ import annotations

import re
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from .cleaning import clean_text, to_money
from .market import _pick, canonicalize_reference_link, parse_price_map
from .reference import parse_reference_url


SERIAL_DENOMINATORS = {
    5, 10, 15, 25, 49, 50, 75, 99, 100, 149, 150, 175, 199, 250, 299, 399, 499, 500, 999,
}

SET_PHRASES = [
    "scarlet and violet 151",
    "paldean fates",
    "obsidian flames",
    "paradox rift",
    "temporal forces",
    "twilight masquerade",
    "shrouded fable",
    "stellar crown",
    "surging sparks",
    "prismatic evolutions",
    "destined rivals",
    "journey together",
    "black bolt",
    "white flare",
    "evolving skies",
    "brilliant stars",
    "fusion strike",
    "chilling reign",
    "astral radiance",
    "lost origin",
    "silver tempest",
    "crown zenith",
    "hidden fates",
    "shining fates",
    "vivid voltage",
    "darkness ablaze",
    "rebel clash",
    "battle styles",
    "paldea evolved",
    "pokemon go",
    "scarlet and violet",
    "sword and shield",
    "base set",
    "celebrations",
    "topps chrome",
    "bowman chrome",
    "bowmans best",
    "topps update",
    "topps heritage",
    "topps finest",
    "panini prizm",
    "upper deck",
    "national treasures",
    "donruss optic",
    "bowman",
    "topps",
    "prizm",
    "optic",
    "select",
    "mosaic",
    "donruss",
    "panini",
    "151",
]

VARIANT_PHRASES = [
    "special illustration rare",
    "illustration rare",
    "alt art",
    "full art",
    "reverse holo",
    "cracked ice",
    "pink refractor",
    "gold refractor",
    "silver prizm",
    "refractor",
    "silver",
    "gold",
    "holofoil",
    "holo",
    "autograph",
    "auto",
    "rookie",
    "parallel",
    "wave",
    "mojo",
    "sapphire",
    "patch",
]

SHORT_VARIANTS = {"ex", "gx", "vmax", "vstar", "v", "sir", "ir", "rc", "sp", "ssp"}

NOISE_TOKENS = {
    "nm", "mint", "gem", "raw", "psa", "bgs", "cgc", "sgc", "near", "lp", "mp", "hp",
    "ungraded", "graded", "authentic", "real", "official", "potential", "candidate",
    "investment", "hot", "wow", "free", "shipping", "ship", "card", "cards", "pokemon",
    "pokémon", "tcg", "trading", "the", "and", "of", "for", "with", "from", "lot",
    "pull", "pulled", "pack", "fresh", "look", "see", "read", "description", "slab",
    "ready", "to", "grade", "grading", "pc", "centering", "nice", "clean", "sharp",
    "must", "banger", "chase", "hit", "new", "sealed", "nmmt", "mt", "nr", "a",
    "an", "on", "in", "your", "this", "that", "w", "plus", "buy", "now", "obo",
    "or", "best", "offer", "fast", "case", "single",
}

SUPPLY_PHRASES = (
    "penny sleeve",
    "card sleeve",
    "sleeves",
    "toploader",
    "top loader",
    "top-loader",
    "one touch",
    "card saver",
    "team bag",
    "magnetic holder",
    "lot of",
    "card lot",
    "bulk lot",
    "mystery pack",
    "repack",
)

POKEMON_WORDS = {
    "pokemon", "pokémon", "tcg", "pikachu", "charizard", "mew", "mewtwo", "eevee",
    "scarlet", "violet", "paldean", "obsidian", "paradox", "temporal", "surging",
    "prismatic", "evolving", "fusion", "chilling", "astral", "crown", "zenith",
}

SPORTS_WORDS = {
    "topps", "bowman", "panini", "prizm", "optic", "donruss", "mosaic", "select",
    "baseball", "basketball", "football", "hockey", "soccer", "ufc", "mlb", "nba",
    "nfl", "nhl", "refractor", "rookie",
}

SPECIFIC_PARALLEL = {
    "pink", "gold", "green", "blue", "purple", "orange", "red", "black", "speckle",
    "wave", "mojo", "disco", "lava", "camo", "ruby", "sapphire", "emerald", "aqua",
    "neon", "tiger", "printing", "plate", "super", "mini", "diamond", "shimmer",
    "scope", "cracked", "ice", "choice", "rainbow", "atomic", "sepia", "negative",
    "logofractor", "superfractor", "xfractor", "prism",
}

SET_NOISE = {
    "pokemon", "cards", "card", "baseball", "basketball", "football", "hockey",
    "soccer", "golf", "ufc", "wrestling", "racing", "tennis", "boxing", "the",
    "and", "of",
}

LANGUAGE_WORDS = {
    "japanese": "japanese",
    "japan": "japanese",
    "jpn": "japanese",
    "jp": "japanese",
    "korean": "korean",
    "korea": "korean",
    "chinese": "chinese",
    "china": "chinese",
}

ADD_CONFIDENCE = 78

_FETCH_CACHE: dict[str, tuple[int, str, str]] = {}


def _normalize_spaces(text: str) -> str:
    text = clean_text(text).replace("&", " and ")
    text = text.replace("’", "'").replace("'", "")
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _normalize_spaces(text).lower())


def numbers_equal(left: str, right: str) -> bool:
    left_norm = clean_text(left).lower().lstrip("0")
    right_norm = clean_text(right).lower().lstrip("0")
    return bool(left_norm) and left_norm == right_norm


def _replace_phrase(text: str, phrase: str) -> str:
    pattern = r"\b" + r"\s+".join(re.escape(part) for part in phrase.split()) + r"\b"
    return re.sub(pattern, " ", text, flags=re.IGNORECASE)


def _find_phrases(text: str, phrases: list[str] | tuple[str, ...]) -> tuple[str, list[str]]:
    found: list[str] = []
    remaining = text
    for phrase in sorted(phrases, key=len, reverse=True):
        if re.search(r"\b" + r"\s+".join(re.escape(part) for part in phrase.split()) + r"\b", remaining, flags=re.IGNORECASE):
            found.append(phrase)
            remaining = _replace_phrase(remaining, phrase)
    return re.sub(r"\s+", " ", remaining).strip(), found


def _title_case_name(text: str) -> str:
    parts = []
    for token in text.split():
        if token.lower() in {"ex", "gx", "v", "vmax", "vstar"}:
            parts.append(token.lower() if token.lower() != "gx" else "GX")
        elif token.isupper() and len(token) <= 4:
            parts.append(token.upper())
        else:
            parts.append(token.capitalize())
    return " ".join(parts)


def parse_listing_title(title: str) -> dict:
    """Pull the identifying pieces out of an eBay title. No network."""
    original = clean_text(title)
    text = _normalize_spaces(original).lower()
    empty = {
        "name": "",
        "name_tokens": [],
        "number": "",
        "serial": "",
        "year": "",
        "variant": "",
        "set_phrase": "",
        "set_tokens": [],
        "category": "",
        "language": "english",
        "supply": False,
        "set_query": "",
    }
    if not text:
        return empty

    supply = any(phrase in text for phrase in SUPPLY_PHRASES)
    language = "english"
    for word, label in LANGUAGE_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", text):
            language = label
            break

    year = ""
    year_match = re.search(r"\b(19[8-9]\d|20[0-2]\d)\b", text)
    if year_match:
        year = year_match.group(1)
        text = text[: year_match.start()] + " " + text[year_match.end() :]

    number = ""
    serial = ""
    slash = re.search(r"(#)?\s*([a-z]{0,4}\d{1,4}[a-z]{0,3})\s*/\s*(\d{1,4})\b", text)
    if slash:
        hashed, left, right_text = slash.group(1), slash.group(2), slash.group(3)
        right = int(right_text)
        text = text[: slash.start()] + " " + text[slash.end() :]
        if right in SERIAL_DENOMINATORS and not re.search(r"[a-z]", left):
            serial = str(right)
            if hashed:
                number = left
        else:
            number = left
    if not number:
        hashed = re.search(r"#\s*([a-z]{0,4}\d{1,4}[a-z0-9]{0,3})\b", text)
        if hashed:
            number = hashed.group(1)
            text = text[: hashed.start()] + " " + text[hashed.end() :]
    if not number:
        promo = re.search(r"\b((?:svp|swsh|tg|gg|sv)\s?-?\s?\d{1,4}[a-z]?)\b", text)
        if promo:
            number = re.sub(r"[\s-]", "", promo.group(1))
            text = text[: promo.start()] + " " + text[promo.end() :]

    text, set_found = _find_phrases(text, SET_PHRASES)
    if not number:
        bare_numbers = list(re.finditer(r"\b(\d{2,4})\b", text))
        if bare_numbers:
            bare = bare_numbers[-1]
            number = bare.group(1)
            text = text[: bare.start()] + " " + text[bare.end() :]
    text, variant_found = _find_phrases(text, VARIANT_PHRASES)
    variant_tokens = []
    for phrase in variant_found:
        variant_tokens.extend(_tokens(phrase))
    kept = []
    for token in _tokens(text):
        if token in SHORT_VARIANTS and token not in {year, number}:
            variant_tokens.append(token)
            continue
        if token in NOISE_TOKENS or token in LANGUAGE_WORDS:
            continue
        if token == year or token == number or token == serial:
            continue
        kept.append(token)

    category = ""
    pokemon_hits = sum(1 for token in _tokens(original) if token in POKEMON_WORDS)
    sports_hits = sum(1 for token in _tokens(original) if token in SPORTS_WORDS)
    if any(phrase in {"151", "scarlet and violet", "scarlet and violet 151"} or "scarlet" in phrase for phrase in set_found):
        pokemon_hits += 2
    if any(phrase in {"topps", "topps chrome", "bowman", "bowman chrome", "panini", "panini prizm", "prizm"} for phrase in set_found):
        sports_hits += 2
    if pokemon_hits and pokemon_hits >= sports_hits:
        category = "pokemon"
    elif sports_hits:
        category = "sports"

    set_phrase = set_found[0] if set_found else ""
    set_query = set_phrase
    if re.search(r"\b151\b", set_phrase):
        set_query = "151"

    name = "" if supply else _title_case_name(" ".join(kept[:5]))
    variant = "" if supply else " ".join(dict.fromkeys(variant_tokens))
    return {
        "name": name,
        "name_tokens": kept[:5],
        "number": "" if supply else number,
        "serial": serial,
        "year": year,
        "variant": variant,
        "set_phrase": set_phrase,
        "set_tokens": [token for token in _tokens(set_phrase) if token not in SET_NOISE],
        "category": category,
        "language": language,
        "supply": supply,
        "set_query": set_query,
    }


def parse_guide_name(guide_name: str) -> dict:
    text = clean_text(guide_name)
    text = re.sub(r"\bPrices?\b", " ", text)
    brackets = re.findall(r"\[([^\]]+)\]", text)
    variant = brackets[0].strip() if brackets else ""
    text = re.sub(r"\[[^\]]+\]", " ", text)
    number = ""
    match = re.search(r"#\s*([A-Za-z0-9]+)", text)
    if match:
        number = match.group(1)
        text = text[: match.start()] + " " + text[match.end() :]
    tokens = [token for token in text.split() if token]
    if tokens and tokens[-1].lower() in {"ex", "gx", "v", "vmax", "vstar"}:
        if not variant:
            variant = tokens[-1]
        tokens = tokens[:-1]
    return {
        "card_name": _title_case_name(" ".join(tokens)),
        "card_number": number,
        "variant": variant,
    }


def split_set_label(label: str) -> dict:
    text = clean_text(label)
    sport = ""
    match = re.search(
        r"\((Baseball|Basketball|Football|Hockey|Soccer|Golf|UFC|Wrestling|Racing|Tennis|Boxing)\)\s*$",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        sport = match.group(1).title()
        text = text[: match.start()].strip()
    parts = [part.strip() for part in text.split("|") if part.strip()]
    if parts:
        text = parts[0]
    year_match = re.search(r"\b((?:19|20)\d{2})\b", text)
    year = year_match.group(1) if year_match else ""
    text = re.sub(r"\s*\((?:Pokemon|Pokémon)\)\s*$", "", text, flags=re.IGNORECASE).strip()
    low = text.lower()
    language = "english"
    for word, label_name in (("japanese", "japanese"), ("korean", "korean"), ("chinese", "chinese")):
        if word in low:
            language = label_name
    card_type = ""
    brand = sport
    if "pokemon" in low or "pokémon" in low:
        card_type = "Pokemon"
        brand = "Pokemon TCG"
        text = re.sub(r"^Pokemon\s+", "", text, flags=re.IGNORECASE).strip()
    elif sport:
        card_type = "Sports"
    return {
        "set_name": text,
        "year": year,
        "language": language,
        "card_type": card_type,
        "brand_or_league": brand,
    }


def _search_queries(parsed: dict) -> list[str]:
    name = parsed.get("name") or ""
    number = parsed.get("number") or ""
    year = parsed.get("year") or ""
    set_query = parsed.get("set_query") or ""
    variant = parsed.get("variant") or ""
    short_variant = ""
    variant_tokens = set(_tokens(variant))
    for token in ("vmax", "vstar", "gx", "ex", "v"):
        if token in variant_tokens:
            short_variant = token
            break
    queries: list[str] = []

    def add(parts: list[str]) -> None:
        query = re.sub(r"\s+", " ", " ".join(part for part in parts if part)).strip()
        if query and query not in queries:
            queries.append(query)

    number_bit = f"#{number}" if number else ""
    year_bit = year if parsed.get("category") == "sports" else ""
    if name and number:
        add([name, short_variant, number_bit, set_query, year_bit])
        add([name, number_bit])
    if name and set_query:
        add([name, short_variant, set_query, year_bit])
    if name:
        add([name, year_bit])
    return queries[:3]


def _sites_for(parsed: dict) -> list[str]:
    if parsed.get("category") == "sports":
        return ["sportscardspro"]
    if parsed.get("category") == "pokemon":
        return ["pricecharting"]
    return ["pricecharting", "sportscardspro"]


def _search_url(site: str, query: str) -> str:
    quoted = quote_plus(query)
    if site == "sportscardspro":
        return f"https://www.sportscardspro.com/search-products?type=prices&q={quoted}"
    return (
        "https://www.pricecharting.com/search-products?type=prices"
        f"&broad-category=trading-cards&q={quoted}"
    )


def _is_blocked(status: int, html: str) -> bool:
    if status != 200:
        return True
    sample = (html or "")[:4000].lower()
    return any(marker in sample for marker in ("just a moment", "cf-browser-verification", "verify you are a human", "access denied"))


def fetch_html(url: str) -> tuple[int, str, str]:
    """GET a guide page. Successful responses are reused for the rest of the process."""
    cached = _FETCH_CACHE.get(url)
    if cached:
        return cached
    response = None
    try:
        from curl_cffi import requests as browser_requests

        response = browser_requests.get(url, impersonate="chrome", timeout=25, allow_redirects=True)
    except Exception:
        response = None
    if response is None:
        import requests

        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36"},
            timeout=25,
        )
    result = (int(response.status_code), response.text or "", str(response.url))
    if not _is_blocked(result[0], result[1]):
        _FETCH_CACHE[url] = result
    return result


def parse_guide_page(html: str, final_url: str) -> dict:
    if _is_blocked(200 if html else 0, html or ""):
        return {"kind": "blocked", "candidates": []}
    soup = BeautifulSoup(html or "", "lxml")
    host = urlparse(final_url).netloc or "www.pricecharting.com"
    candidates = []
    for rank, row in enumerate(soup.select("#games_table tbody tr")):
        link = row.select_one("td.title a")
        if link is None or not link.get("href"):
            continue
        href = urljoin(f"https://{host}", link["href"])
        href = href.split("?")[0]
        console = row.select_one("td.console")
        price = row.select_one("td.used_price .js-price")
        image = row.select_one("img")
        candidates.append({
            "guide_name": " ".join(link.get_text(" ", strip=True).split()),
            "set_label": " ".join(console.get_text(" ", strip=True).split()) if console else "",
            "url": href,
            "image_url": image.get("src", "") if image else "",
            "ungraded": _money(price.get_text(" ", strip=True) if price else ""),
            "rank": rank,
            "solo": False,
        })
    if candidates:
        return {"kind": "results", "candidates": candidates}

    path = urlparse(final_url).path or ""
    if "/game/" in path:
        title = ""
        if soup.title and soup.title.string:
            title = " ".join(soup.title.get_text(" ", strip=True).split())
        parts = [part.strip() for part in title.split("|")]
        guide_name = re.sub(r"\bPrices?\b", " ", parts[0]).strip() if parts else ""
        guide_name = re.sub(r"\s+", " ", guide_name)
        set_label = parts[1].strip() if len(parts) > 1 else ""
        if len(parts) > 2 and "card" in parts[2].lower():
            sport = re.sub(r"\bcards?\b", "", parts[2], flags=re.IGNORECASE).strip()
            if sport and sport.lower() not in {"pokemon", "pokémon"} and "(" not in set_label:
                set_label = f"{set_label} ({sport})"
        return {
            "kind": "product",
            "candidates": [{
                "guide_name": guide_name,
                "set_label": set_label,
                "url": final_url.split("?")[0],
                "image_url": "",
                "ungraded": 0.0,
                "rank": 0,
                "solo": True,
                "html": html,
            }],
        }
    return {"kind": "empty", "candidates": []}


def _money(text: str) -> float:
    match = re.search(r"\$\s*([0-9][0-9,]*\.?[0-9]{0,2})", text or "")
    if not match:
        return 0.0
    return round(to_money(match.group(1)), 2)


def prepare_candidate(raw: dict) -> dict:
    name_parts = parse_guide_name(raw.get("guide_name") or "")
    set_parts = split_set_label(raw.get("set_label") or "")
    prepared = dict(raw)
    prepared.update(name_parts)
    prepared.update(set_parts)
    if raw.get("ungraded"):
        prepared["ungraded"] = raw.get("ungraded") or 0.0
    return prepared


def _confidence_label(score: int) -> str:
    if score >= ADD_CONFIDENCE:
        return "High"
    if score >= 55:
        return "Review"
    return "Low"


def _variant_tokens(text: str) -> set[str]:
    return set(_tokens(text))


def score_candidate(parsed: dict, candidate: dict) -> dict:
    prepared = candidate if candidate.get("card_name") is not None and "set_name" in candidate else prepare_candidate(candidate)
    score = 0
    reasons: list[str] = []
    number_conflict = False
    year_conflict = False
    set_conflict = False
    not_a_card = False

    name_tokens = list(parsed.get("name_tokens") or [])
    candidate_name_tokens = _tokens(prepared.get("card_name") or "")
    if name_tokens:
        hits = [token for token in name_tokens if token in candidate_name_tokens]
        ratio = len(hits) / len(name_tokens)
        if ratio == 1:
            score += 34
            reasons.append("Name matches")
        elif ratio > 0:
            score += int(34 * ratio)
            reasons.append("Name partly matches")
        else:
            score -= 20
            reasons.append("Name does not match")
    if "/" in clean_text(prepared.get("guide_name")) and "/" not in clean_text(parsed.get("name")):
        score -= 16
        reasons.append("Guide hit is a multi-player card")

    title_number = clean_text(parsed.get("number"))
    guide_number = clean_text(prepared.get("card_number"))
    number_match = bool(title_number) and numbers_equal(title_number, guide_number)
    if title_number and guide_number:
        if number_match:
            score += 36
            reasons.append("Card number matches")
        else:
            score -= 30
            number_conflict = True
            reasons.append(f"Guide number is #{guide_number}")
    elif title_number and not guide_number:
        score -= 8
        reasons.append("Guide hit has no card number")

    title_set = set(parsed.get("set_tokens") or [])
    guide_set = {token for token in _tokens(prepared.get("set_name") or "") if token not in SET_NOISE}
    if title_set:
        overlap = title_set & guide_set
        if overlap:
            score += int(16 * len(overlap) / len(title_set))
            reasons.append("Set matches")
        else:
            score -= 8
            set_conflict = True
            reasons.append("Set does not match")

    title_year = clean_text(parsed.get("year"))
    guide_year = clean_text(prepared.get("year"))
    if title_year and guide_year:
        if title_year == guide_year:
            score += 12
            reasons.append("Year matches")
        else:
            score -= 12
            year_conflict = True
            reasons.append(f"Guide year is {guide_year}")

    title_variant = _variant_tokens(parsed.get("variant") or "")
    guide_variant = _variant_tokens(prepared.get("variant") or "")
    if not title_variant:
        extra = guide_variant & SPECIFIC_PARALLEL
        if extra:
            score -= 12
            reasons.append("Guide parallel is more specific than the title")
        else:
            score += 6
    else:
        overlap = title_variant & guide_variant
        if overlap:
            score += 8 + int(6 * len(overlap) / max(len(title_variant), 1))
            reasons.append("Parallel matches")
        else:
            score -= 8
            reasons.append("Parallel does not match")
        extra = (guide_variant - title_variant) & SPECIFIC_PARALLEL
        if extra:
            score -= 10
            reasons.append("Guide parallel adds " + ", ".join(sorted(extra)))

    guide_language = prepared.get("language") or "english"
    title_language = parsed.get("language") or "english"
    if guide_language != title_language:
        score -= 26
        reasons.append(f"Guide language is {guide_language}")
    elif title_language == "english":
        score += 4

    blob = f"{prepared.get('set_name', '')} {prepared.get('guide_name', '')} {prepared.get('set_label', '')}".lower()
    if any(marker in blob for marker in ("funko", "lego", "comic book", "video game")):
        score -= 45
        not_a_card = True
        reasons.append("Not a trading card")

    if prepared.get("solo") and number_match and name_tokens and all(token in candidate_name_tokens for token in name_tokens):
        score += 8
        reasons.append("Search opened this card directly")
    elif int(prepared.get("rank") or 0) == 0:
        score += 2

    raw_score = score
    if not_a_card:
        score = min(score, 10)
    elif number_conflict:
        score = min(score, 55)
    elif set_conflict:
        score = min(score, 68)
    elif year_conflict:
        score = min(score, 72)
    if name_tokens and not any(token in candidate_name_tokens for token in name_tokens):
        score = min(score, 20)

    score = max(0, min(int(score), 99))
    return {
        "confidence": score,
        "raw": raw_score,
        "reasons": reasons,
        "number_match": number_match,
        "candidate": prepared,
    }


def _match_label(candidate: dict) -> str:
    number = clean_text(candidate.get("card_number"))
    name = clean_text(candidate.get("card_name")) or clean_text(candidate.get("guide_name"))
    variant = clean_text(candidate.get("variant"))
    set_name = clean_text(candidate.get("set_name"))
    pieces = [name]
    if variant and variant.lower() not in name.lower():
        pieces.append(variant)
    if number:
        pieces.append(f"#{number}")
    label = " ".join(pieces)
    if set_name:
        label = f"{label} · {set_name}"
    return label


def choose_match(parsed: dict, candidates: list[dict]) -> dict | None:
    scored = [score_candidate(parsed, candidate) for candidate in candidates if candidate]
    scored = [row for row in scored if row.get("candidate")]
    if not scored:
        return None
    scored.sort(
        key=lambda row: (
            row["confidence"],
            row.get("raw") or 0,
            -int(row["candidate"].get("rank") or 0),
        ),
        reverse=True,
    )
    best = scored[0]
    if best["confidence"] < 25:
        nearest = _match_label(best["candidate"])
        return {
            "confidence": best["confidence"],
            "note": f"Low. No close guide hit. Nearest was {nearest}.",
            "candidate": None,
            "number_match": False,
        }
    note_reasons = best["reasons"][:4]
    confidence = best["confidence"]
    if len(scored) > 1 and confidence >= 50 and confidence - scored[1]["confidence"] <= 10:
        confidence = min(74, max(40, confidence - 12))
        note_reasons.append(f"Close alternative: {_match_label(scored[1]['candidate'])}")
    label = _confidence_label(confidence)
    return {
        "confidence": confidence,
        "note": f"{label}. " + ". ".join(note_reasons) + ".",
        "candidate": best["candidate"],
        "number_match": best["number_match"],
    }


def _empty_draft(parsed: dict, title: str) -> dict:
    category = parsed.get("category") or ""
    card_type = "Pokemon" if category == "pokemon" else "Sports" if category == "sports" else "Pokemon"
    brand = "Pokemon TCG" if card_type == "Pokemon" else ""
    set_phrase = parsed.get("set_phrase") or ""
    set_name = _title_case_name(set_phrase.replace(" and ", " & ")) if set_phrase and set_phrase != "151" else ""
    if set_phrase == "151":
        set_name = "151"
    if parsed.get("supply"):
        name = ""
    else:
        name = parsed.get("name") or clean_text(title)[:80]
    return {
        "action": "Skip" if parsed.get("supply") else "Leave",
        "confidence": 5 if parsed.get("supply") else 0,
        "card_name": name,
        "set_name": set_name,
        "year": parsed.get("year") or "",
        "card_number": parsed.get("number") or "",
        "variant": parsed.get("variant") or "",
        "card_type": card_type,
        "brand_or_league": brand,
        "reference_link": "",
        "image_url": "",
        "ungraded": 0.0,
        "psa9": 0.0,
        "psa10": 0.0,
        "guide": "",
        "note": (
            "Title looks like supplies or a lot, not a single card."
            if parsed.get("supply")
            else "Parsed from the eBay title. Find guide matches to pull a price guide card."
        ),
        "number_match": False,
    }


def draft_from_title(title: str) -> dict:
    return _empty_draft(parse_listing_title(title), title)


def product_snapshot(html: str, url: str) -> dict:
    """Identity and PSA prices from one guide product page."""
    identity = parse_reference_url(url)
    soup = BeautifulSoup(html or "", "lxml")
    page_title = ""
    if soup.title and soup.title.string:
        page_title = " ".join(soup.title.get_text(" ", strip=True).split())
    parts = [part.strip() for part in page_title.split("|")]
    guide_name = re.sub(r"\s+", " ", re.sub(r"\bPrices?\b", " ", parts[0])).strip() if parts else ""
    parsed_name = parse_guide_name(guide_name)
    for key in ("card_name", "card_number", "variant"):
        if parsed_name.get(key):
            identity[key] = parsed_name[key]
    if len(parts) > 1 and not identity.get("set_name"):
        identity.update({key: value for key, value in split_set_label(parts[1]).items() if value})
    if len(parts) > 2 and not identity.get("brand_or_league") and "card" in parts[2].lower():
        sport = re.sub(r"\bcards?\b", "", parts[2], flags=re.IGNORECASE).strip()
        if sport and sport.lower() not in {"pokemon", "pokémon"}:
            identity["brand_or_league"] = sport.title()
            identity["card_type"] = identity.get("card_type") or "Sports"
    image = soup.select_one("meta[property='og:image']")
    if image and image.get("content"):
        identity["image_url"] = image["content"]
    prices = parse_price_map(html or "")
    identity["reference_link"] = canonicalize_reference_link(url)
    identity["ungraded"] = _pick(prices, ["Ungraded", "Raw", "Loose"])
    identity["psa9"] = _pick(prices, ["PSA 9", "Grade 9"])
    identity["psa10"] = _pick(prices, ["PSA 10", "Grade 10"])
    return identity


def _apply_candidate(draft: dict, chosen: dict) -> dict:
    candidate = chosen.get("candidate") or {}
    if not candidate:
        draft["confidence"] = chosen.get("confidence") or 0
        draft["note"] = chosen.get("note") or draft["note"]
        draft["action"] = "Leave"
        return draft
    draft.update({
        "confidence": chosen.get("confidence") or 0,
        "note": chosen.get("note") or "",
        "card_name": candidate.get("card_name") or draft["card_name"],
        "card_number": candidate.get("card_number") or draft["card_number"],
        "variant": candidate.get("variant") or draft["variant"],
        "set_name": candidate.get("set_name") or draft["set_name"],
        "year": candidate.get("year") or draft["year"],
        "card_type": candidate.get("card_type") or draft["card_type"],
        "brand_or_league": candidate.get("brand_or_league") or draft["brand_or_league"],
        "reference_link": canonicalize_reference_link(candidate.get("url") or ""),
        "image_url": candidate.get("image_url") or "",
        "ungraded": float(candidate.get("ungraded") or 0),
        "guide": _match_label(candidate),
        "number_match": bool(chosen.get("number_match")),
    })
    draft["action"] = "Add" if draft["confidence"] >= ADD_CONFIDENCE else "Leave"
    return draft


def _pull_prices(draft: dict, html: str, url: str) -> dict:
    if not html or not url:
        return draft
    snapshot = product_snapshot(html, url)
    for key in ("card_name", "card_number", "variant", "set_name", "year", "card_type", "brand_or_league", "image_url", "reference_link"):
        if snapshot.get(key):
            draft[key] = snapshot[key]
    draft["ungraded"] = float(snapshot.get("ungraded") or draft.get("ungraded") or 0)
    draft["psa9"] = float(snapshot.get("psa9") or 0)
    draft["psa10"] = float(snapshot.get("psa10") or 0)
    draft["guide"] = _match_label(draft)
    if max(draft["ungraded"], draft["psa9"], draft["psa10"]) <= 0:
        draft["note"] = (draft.get("note") or "").rstrip(".") + ". Prices did not load."
    return draft


def draft_purchase(title: str) -> dict:
    """Search the price guide and return the best card for a person to review."""
    parsed = parse_listing_title(title)
    draft = _empty_draft(parsed, title)
    if parsed.get("supply"):
        return draft

    best: dict | None = None
    best_html = ""
    blocked_sites: list[str] = []
    for site in _sites_for(parsed):
        site_blocked = False
        for query in _search_queries(parsed)[:2]:
            status, html, final_url = fetch_html(_search_url(site, query))
            if _is_blocked(status, html):
                site_blocked = True
                break
            page = parse_guide_page(html, final_url)
            if not page["candidates"]:
                continue
            chosen = choose_match(parsed, page["candidates"])
            if chosen is None:
                continue
            chosen_confidence = int(chosen.get("confidence") or 0)
            if best is None or chosen_confidence > int(best.get("confidence") or 0):
                best = chosen
                best_html = html if page["kind"] == "product" else ""
            if chosen.get("number_match") and chosen_confidence >= 70:
                break
            if not parsed.get("number") and chosen_confidence >= 75:
                break
            has_number = any(
                numbers_equal(parsed.get("number"), prepare_candidate(row).get("card_number"))
                for row in page["candidates"]
            ) if parsed.get("number") else True
            if parsed.get("number") and not has_number:
                continue
            if chosen_confidence >= 60:
                break
        if site_blocked:
            blocked_sites.append(site)
        if best and int(best.get("confidence") or 0) >= 75 and best.get("candidate"):
            break

    if best is None or not best.get("candidate"):
        if blocked_sites:
            draft["note"] = "Guide search was blocked. " + draft["note"]
        elif best and best.get("note"):
            draft["note"] = best["note"]
            draft["confidence"] = int(best.get("confidence") or 0)
        return draft

    draft = _apply_candidate(draft, best)
    candidate = best.get("candidate") or {}
    if int(draft["confidence"]) >= 35 and candidate.get("url"):
        html = best_html
        final_url = candidate.get("url") or ""
        if not html:
            status, html, final_url = fetch_html(candidate["url"])
            if _is_blocked(status, html):
                html = ""
        if html:
            draft = _pull_prices(draft, html, final_url or candidate["url"])
    if blocked_sites and int(draft["confidence"]) < ADD_CONFIDENCE:
        draft["note"] = (draft.get("note") or "").rstrip(".") + ". Another guide was blocked."
    return draft


def snapshot_reference_link(url: str) -> dict:
    """Re-read a link someone pasted or corrected in the review table."""
    status, html, final_url = fetch_html(url)
    if _is_blocked(status, html):
        return {"note": "That link could not be opened.", "reference_link": clean_text(url)}
    page = parse_guide_page(html, final_url)
    if page["kind"] == "results" and page["candidates"]:
        final_url = page["candidates"][0]["url"]
        status, html, final_url = fetch_html(final_url)
        if _is_blocked(status, html):
            return {"note": "That link could not be opened.", "reference_link": clean_text(url)}
    snapshot = product_snapshot(html, final_url or url)
    snapshot["note"] = "Pulled from the link in this row."
    snapshot["confidence"] = 90 if snapshot.get("card_name") else 40
    snapshot["guide"] = _match_label({
        "card_name": snapshot.get("card_name"),
        "card_number": snapshot.get("card_number"),
        "variant": snapshot.get("variant"),
        "set_name": snapshot.get("set_name"),
    })
    snapshot["action"] = "Add" if snapshot.get("card_name") else "Leave"
    return snapshot


def review_record(purchase: dict, draft: dict | None = None) -> dict:
    """One editable table row. Money stays on the purchase; identity comes from the draft."""
    source = draft or draft_from_title(purchase.get("title") or "")
    return {
        "action": source.get("action") or "Leave",
        "confidence": int(source.get("confidence") or 0),
        "purchase_date": clean_text(purchase.get("purchase_date")),
        "ebay_title": clean_text(purchase.get("title")),
        "total_paid": round(to_money(purchase.get("total_paid")), 2),
        "card_name": clean_text(source.get("card_name")),
        "set_name": clean_text(source.get("set_name")),
        "year": clean_text(source.get("year")),
        "card_number": clean_text(source.get("card_number")),
        "variant": clean_text(source.get("variant")),
        "ungraded": round(float(source.get("ungraded") or 0), 2),
        "psa9": round(float(source.get("psa9") or 0), 2),
        "psa10": round(float(source.get("psa10") or 0), 2),
        "reference_link": clean_text(source.get("reference_link")),
        "card_type": clean_text(source.get("card_type")) or "Pokemon",
        "brand_or_league": clean_text(source.get("brand_or_league")),
        "guide": clean_text(source.get("guide")),
        "note": clean_text(source.get("note")),
        "ebay_line_item_id": clean_text(purchase.get("ebay_line_item_id")),
    }
