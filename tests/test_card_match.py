from core.card_match import (
    choose_match,
    draft_purchase,
    parse_guide_page,
    parse_listing_title,
    product_snapshot,
    review_record,
)

PRICE_TABLE = """
<table>
  <tr>
    <td>Ungraded</td><td>Grade 9</td><td>PSA 10</td>
  </tr>
  <tr>
    <td>$62.82 -$0.19</td><td>$69.00 -$2.38</td><td>$259.39 -$19.73</td>
  </tr>
</table>
"""

SEARCH_HTML = """
<table id="games_table">
  <tbody>
    <tr>
      <td class="title"><a href="https://www.pricecharting.com/game/pokemon-scarlet-violet-151/charizard-ex-199">Charizard ex #199</a></td>
      <td class="console">Pokemon Scarlet &amp; Violet 151</td>
      <td class="used_price"><span class="js-price">$10.00</span></td>
    </tr>
    <tr>
      <td class="title"><a href="https://www.pricecharting.com/game/pokemon-japanese-scarlet-violet-151/charizard-ex-201">Charizard EX #201</a></td>
      <td class="console">Pokemon Japanese Scarlet &amp; Violet 151</td>
    </tr>
  </tbody>
</table>
"""


def test_pokemon_title_parse_keeps_number_name_and_set():
    parsed = parse_listing_title("NM Pokemon Scarlet & Violet 151 Charizard ex 199/165 Holo")
    assert parsed["name"] == "Charizard"
    assert parsed["number"] == "199"
    assert parsed["year"] == ""
    assert "ex" in parsed["variant"]
    assert "holo" in parsed["variant"]
    assert "151" in parsed["set_tokens"]
    assert parsed["category"] == "pokemon"
    assert parsed["supply"] is False


def test_sports_title_parse_splits_serial_from_card_number():
    parsed = parse_listing_title("2024 Panini Prizm Caitlin Clark Silver #22 /150")
    assert parsed["name"] == "Caitlin Clark"
    assert parsed["number"] == "22"
    assert parsed["serial"] == "150"
    assert parsed["year"] == "2024"
    assert "silver" in parsed["variant"]
    assert parsed["category"] == "sports"


def test_refractor_title_parse():
    parsed = parse_listing_title("2023 Topps Chrome Shohei Ohtani Refractor #150")
    assert parsed["name"] == "Shohei Ohtani"
    assert parsed["number"] == "150"
    assert parsed["year"] == "2023"
    assert parsed["variant"] == "refractor"
    assert "chrome" in parsed["set_tokens"]


def test_supplies_are_not_searched():
    draft = draft_purchase("Ultra Pro penny sleeves 100 count")
    assert draft["action"] == "Skip"
    assert draft["card_name"] == ""
    assert draft["reference_link"] == ""
    assert "supplies" in draft["note"].lower() or "lot" in draft["note"].lower()


def test_bare_number_prefers_the_numbered_card_over_the_set_name():
    parsed = parse_listing_title("Mew ex 205 Paldean Fates")
    assert parsed["name"] == "Mew"
    assert parsed["number"] == "205"
    assert "ex" in parsed["variant"]
    chosen = choose_match(parsed, [
        {"guide_name": "Mew ex #232", "set_label": "Pokemon Paldean Fates", "url": "https://example.test/232", "rank": 0},
        {"guide_name": "Mew ex #205", "set_label": "Pokemon Scarlet & Violet 151", "url": "https://example.test/205", "rank": 1},
    ])
    assert chosen["candidate"]["card_number"] == "205"
    assert chosen["confidence"] < 78


def test_search_results_prefer_english_number_match():
    page = parse_guide_page(SEARCH_HTML, "https://www.pricecharting.com/search-products?q=charizard")
    assert page["kind"] == "results"
    assert len(page["candidates"]) == 2
    parsed = parse_listing_title("Pokemon Scarlet & Violet 151 Charizard ex #199")
    chosen = choose_match(parsed, page["candidates"])
    assert chosen["candidate"]["card_number"] == "199"
    assert "japanese" not in chosen["candidate"]["url"]
    assert chosen["confidence"] >= 78
    assert chosen["candidate"]["card_name"] == "Charizard"


def test_plain_refractor_beats_a_more_specific_parallel_and_stays_review_on_year_conflict():
    parsed = parse_listing_title("2023 Topps Chrome Shohei Ohtani Refractor #150")
    candidates = [
        {
            "guide_name": "Shohei Ohtani [Pink Refractor] #150",
            "set_label": "2018 Topps Chrome (Baseball)",
            "url": "https://www.sportscardspro.com/pink",
            "rank": 0,
        },
        {
            "guide_name": "Shohei Ohtani [Refractor] #150",
            "set_label": "2018 Topps Chrome (Baseball)",
            "url": "https://www.sportscardspro.com/refractor",
            "rank": 1,
        },
        {
            "guide_name": "Shohei Ohtani [Refractor] #17",
            "set_label": "2023 Topps Chrome (Baseball)",
            "url": "https://www.sportscardspro.com/seventeen",
            "rank": 2,
        },
    ]
    chosen = choose_match(parsed, candidates)
    assert chosen["candidate"]["url"].endswith("/refractor")
    assert chosen["confidence"] < 78
    assert "2018" in chosen["note"] or "year" in chosen["note"].lower()


def test_product_page_snapshot_reads_psa_prices():
    html = (
        "<html><head><title>Charizard ex #199 Prices | Pokemon Scarlet &amp; Violet 151 | Pokemon Cards</title></head><body>"
        + PRICE_TABLE
        + "</body></html>"
    )
    snapshot = product_snapshot(
        html,
        "https://www.pricecharting.com/game/pokemon-scarlet-violet-151/charizard-ex-199",
    )
    assert snapshot["card_name"] == "Charizard"
    assert snapshot["card_number"] == "199"
    assert snapshot["psa9"] == 69.00
    assert snapshot["psa10"] == 259.39
    assert snapshot["ungraded"] == 62.82
    assert snapshot["card_type"] == "Pokemon"


def test_review_record_keeps_purchase_cost_and_draft_identity():
    purchase = {
        "title": "Charizard",
        "purchase_date": "2026-11-01",
        "total_paid": 12.5,
        "ebay_line_item_id": "line-1",
    }
    draft = {
        "action": "Add",
        "confidence": 90,
        "card_name": "Charizard",
        "set_name": "151",
        "year": "2023",
        "card_number": "199",
        "variant": "ex",
        "card_type": "Pokemon",
        "brand_or_league": "Pokemon TCG",
        "reference_link": "https://www.pricecharting.com/game/example",
        "ungraded": 10,
        "psa9": 20,
        "psa10": 40,
        "guide": "Charizard ex #199",
        "note": "High. Name matches.",
    }
    row = review_record(purchase, draft)
    assert row["ebay_line_item_id"] == "line-1"
    assert row["total_paid"] == 12.5
    assert row["action"] == "Add"
    assert row["confidence"] == 90
    assert row["psa10"] == 40
