from core.cleaning import canonical_header, ensure_columns
from core.config import GRADING_COLUMNS, INVENTORY_COLUMNS
from core.headers import apply_row_update, exact_duplicate_headers, project_append_row
from core.market import parse_price_map, _pick
from core.purchases import parse_buyer_orders_xml

import pandas as pd


PRICECHARTING_HTML = """
<table>
  <tr>
    <td>Ungraded</td><td>Grade 7</td><td>Grade 8</td><td>Grade 9</td><td>Grade 9.5</td><td>PSA 10</td>
  </tr>
  <tr>
    <td>$62.82 -$0.19</td><td>$54.13 +$10.13</td><td>$55.25 $0.00</td>
    <td>$69.00 -$2.38</td><td>$149.68 $0.00</td><td>$259.39 -$19.73</td>
  </tr>
</table>
"""

SPORTS_HTML = """
<table>
  <tr><td>Ungraded</td><td>$4.00</td></tr>
  <tr><td>PSA 9</td><td>$11.50</td></tr>
  <tr><td>PSA 10</td><td>$40.00 +$1.00</td></tr>
</table>
"""

ORDERS_XML = """
<GetOrdersResponse xmlns="urn:ebay:apis:eBLBaseComponents">
  <Ack>Success</Ack>
  <HasMoreOrders>false</HasMoreOrders>
  <PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>
  <OrderArray>
    <Order>
      <OrderID>12-34</OrderID>
      <OrderStatus>Completed</OrderStatus>
      <CreatedTime>2026-11-02T15:04:05.000Z</CreatedTime>
      <SellerUserID>card_seller</SellerUserID>
      <ShippingServiceSelected>
        <ShippingServiceCost currencyID="USD">6.00</ShippingServiceCost>
      </ShippingServiceSelected>
      <TransactionArray>
        <Transaction>
          <OrderLineItemID>111-0</OrderLineItemID>
          <QuantityPurchased>1</QuantityPurchased>
          <TransactionPrice currencyID="USD">10.00</TransactionPrice>
          <Item><ItemID>111</ItemID><Title>Card A</Title></Item>
        </Transaction>
        <Transaction>
          <OrderLineItemID>222-0</OrderLineItemID>
          <QuantityPurchased>2</QuantityPurchased>
          <TransactionPrice currencyID="USD">20.00</TransactionPrice>
          <Item><ItemID>222</ItemID><Title>Card B</Title></Item>
        </Transaction>
      </TransactionArray>
    </Order>
  </OrderArray>
</GetOrdersResponse>
"""


def test_pricecharting_column_guide_maps_grade_9_and_psa_10():
    price_map = parse_price_map(PRICECHARTING_HTML)
    assert _pick(price_map, ["Ungraded", "Raw"]) == 62.82
    assert _pick(price_map, ["PSA 9", "Grade 9"]) == 69.00
    assert _pick(price_map, ["PSA 10", "Grade 10"]) == 259.39


def test_sportscardspro_row_guide_maps_psa_prices():
    price_map = parse_price_map(SPORTS_HTML)
    assert _pick(price_map, ["Ungraded", "Raw"]) == 4.00
    assert _pick(price_map, ["PSA 9", "Grade 9"]) == 11.50
    assert _pick(price_map, ["PSA 10", "Grade 10"]) == 40.00


def test_grade_9_does_not_use_grade_9_5():
    price_map = {"Grade 9.5": 149.68, "PSA 10": 20}
    assert _pick(price_map, ["PSA 9", "Grade 9"]) == 0.0
    assert _pick(price_map, ["PSA 10", "Grade 10"]) == 20


def test_update_does_not_grow_headers_for_alias_or_duplicate_columns():
    headers = ["Inventory ID", "Card Name", "market_value", "market_value"]
    row = ["abc", "Pikachu", "", "10"]
    updated, skipped = apply_row_update(
        headers,
        row,
        {
            "inventory_id": "abc",
            "card_name": "Pikachu ex",
            "market_value": "12",
            "market_price_debug": "success",
        },
    )
    assert len(updated) == len(headers)
    assert updated[0] == "abc"
    assert updated[1] == "Pikachu ex"
    assert updated[2] == ""
    assert updated[3] == "12"
    assert skipped == ["market_price_debug"]
    assert exact_duplicate_headers(headers) == ["market_value"]


def test_append_projection_uses_existing_alias_column():
    headers = ["Inventory ID", "Card Name"]
    values, skipped = project_append_row(
        headers,
        {"inventory_id": "abc", "card_name": "Pika", "not_a_column": "x"},
    )
    assert values == ["abc", "Pika"]
    assert skipped == ["not_a_column"]


def test_populated_alias_wins_over_empty_exact_column():
    updated, skipped = apply_row_update(
        ["inventory_id", "Inventory ID"],
        ["", "abc"],
        {"inventory_id": "xyz"},
    )
    assert updated == ["", "xyz"]
    assert skipped == []


def test_received_grade_stays_on_grading_schema():
    frame = pd.DataFrame([{"received_grade": "10", "PSA 9": "80", "card_name": "Pika"}])
    cleaned = ensure_columns(frame, GRADING_COLUMNS)
    assert cleaned.loc[0, "received_grade"] == "10"
    assert float(cleaned.loc[0, "psa9_price"]) == 80.0
    assert canonical_header("received_grade", prefer=INVENTORY_COLUMNS) == "grade"
    assert canonical_header("received_grade") == "received_grade"


def test_buyer_orders_split_quantity_and_shipping():
    rows, errors, has_more, pages = parse_buyer_orders_xml(ORDERS_XML)
    assert errors == []
    assert has_more is False
    assert pages == 1
    assert [row["ebay_line_item_id"] for row in rows] == ["111-0", "222-0#1", "222-0#2"]
    assert rows[0]["shipping"] == 1.2
    assert rows[1]["shipping"] == 2.4
    assert rows[2]["shipping"] == 2.4
    assert rows[0]["total_paid"] == 11.2
    assert rows[1]["item_price"] == 20.0
    assert rows[0]["sync_status"] == "NEW"
    assert rows[0]["seller"] == "card_seller"
    assert rows[0]["purchase_date"] == "2026-11-02"
