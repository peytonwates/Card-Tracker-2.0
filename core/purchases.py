from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

from .cleaning import clean_text, now_iso, to_money
from .config import EBAY_PURCHASE_COLUMNS, INVENTORY_COLUMNS, STATUS_INTAKE
from .sheets import append_rows, create_worksheet, get_ws_name, read_sheet, update_rows_by_key


TRADING_NS = "urn:ebay:apis:eBLBaseComponents"
PURCHASE_UPDATE_FIELDS = [
    "ebay_order_id",
    "ebay_item_id",
    "title",
    "seller",
    "purchase_date",
    "quantity",
    "item_price",
    "shipping",
    "tax",
    "total_paid",
    "currency",
    "order_status",
    "updated_at",
]


def trading_endpoint(environment: str) -> str:
    if clean_text(environment).lower() == "sandbox":
        return "https://api.sandbox.ebay.com/ws/api.dll"
    return "https://api.ebay.com/ws/api.dll"


def _strip_namespaces(root: ET.Element) -> ET.Element:
    for element in root.iter():
        if "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]
    return root


def _text(parent: ET.Element | None, path: str) -> str:
    if parent is None:
        return ""
    element = parent.find(path)
    if element is None or element.text is None:
        return ""
    return str(element.text).strip()


def _money(parent: ET.Element | None, path: str) -> float:
    if parent is None:
        return 0.0
    element = parent.find(path)
    if element is None or element.text is None:
        return 0.0
    return to_money(element.text)


def _currency(parent: ET.Element | None, path: str, default: str = "USD") -> str:
    if parent is None:
        return default
    element = parent.find(path)
    if element is None:
        return default
    return clean_text(element.get("currencyID")) or default


def _allocate(total: float, weights: list[float]) -> list[float]:
    count = len(weights)
    if count == 0:
        return []
    total = round(float(total or 0), 2)
    safe = [max(float(weight or 0), 0.0) for weight in weights]
    weight_sum = sum(safe)
    if weight_sum <= 0:
        base = round(total / count, 2)
        shares = [base] * count
    else:
        shares = [round(total * weight / weight_sum, 2) for weight in safe]
    shares[-1] = round(total - sum(shares[:-1]), 2)
    return shares


def _split_even(total: float, count: int) -> list[float]:
    count = max(int(count or 1), 1)
    return _allocate(total, [1.0] * count)


def _ebay_errors(root: ET.Element) -> list[str]:
    messages = []
    for error in root.findall("Errors"):
        parts = [
            _text(error, "SeverityCode"),
            _text(error, "ErrorCode"),
            _text(error, "ShortMessage"),
            _text(error, "LongMessage"),
        ]
        message = " | ".join(part for part in parts if part)
        if message:
            messages.append(message)
    return messages


def _line_identity(order_id: str, transaction: ET.Element, unit_index: int, unit_count: int) -> tuple[str, str]:
    item_id = _text(transaction, "Item/ItemID")
    transaction_id = _text(transaction, "TransactionID") or "0"
    line_id = _text(transaction, "OrderLineItemID") or f"{item_id}-{transaction_id}"
    if not line_id:
        line_id = f"{order_id}-{item_id}-{transaction_id}"
    if unit_count > 1:
        line_id = f"{line_id}#{unit_index}"
    return line_id, item_id


def parse_buyer_orders_xml(xml_text: str) -> tuple[list[dict], list[str], bool, int]:
    """Flatten one GetOrders response into one purchase row per unit."""
    try:
        root = _strip_namespaces(ET.fromstring(xml_text))
    except ET.ParseError as exc:
        return [], [f"Could not parse eBay purchase XML: {exc}"], False, 1

    errors = _ebay_errors(root)
    ack = _text(root, "Ack")
    if ack == "Failure" and not root.find("OrderArray"):
        return [], errors or ["eBay GetOrders failed."], False, 1

    has_more = _text(root, "HasMoreOrders").lower() == "true"
    total_pages = int(to_money(_text(root, "PaginationResult/TotalNumberOfPages")) or 1)
    rows: list[dict] = []
    now = now_iso()

    for order in root.findall("OrderArray/Order"):
        order_id = _text(order, "OrderID")
        seller = _text(order, "SellerUserID") or _text(order, "Seller/UserID")
        created = _text(order, "CreatedTime")
        purchase_date = created[:10] if created else ""
        order_status = _text(order, "OrderStatus")
        transactions = order.findall("TransactionArray/Transaction")
        if not transactions:
            continue

        line_shipping = []
        line_tax = []
        line_weights = []
        for transaction in transactions:
            quantity = max(int(to_money(_text(transaction, "QuantityPurchased")) or 1), 1)
            item_price = _money(transaction, "TransactionPrice")
            shipping = _money(transaction, "ActualShippingCost") + _money(transaction, "ActualHandlingCost")
            tax = _money(transaction, "ShippingDetails/SalesTax/SalesTaxAmount")
            if tax <= 0:
                tax = _money(transaction, "Taxes/TotalTaxAmount")
            line_shipping.append(shipping)
            line_tax.append(tax)
            line_weights.append(item_price * quantity)

        if sum(line_shipping) <= 0:
            order_shipping = _money(order, "ShippingServiceSelected/ShippingServiceCost")
            line_shipping = _allocate(order_shipping, line_weights)
        if sum(line_tax) <= 0:
            order_tax = _money(order, "ShippingDetails/SalesTax/SalesTaxAmount")
            if order_tax <= 0:
                order_tax = _money(order, "MonetaryDetails/Taxes/TotalTaxAmount")
            line_tax = _allocate(order_tax, line_weights)

        for transaction, shipping, tax in zip(transactions, line_shipping, line_tax):
            quantity = max(int(to_money(_text(transaction, "QuantityPurchased")) or 1), 1)
            item_price = round(_money(transaction, "TransactionPrice"), 2)
            title = _text(transaction, "Item/Title")
            currency = _currency(transaction, "TransactionPrice")
            shipping_shares = _split_even(shipping, quantity)
            tax_shares = _split_even(tax, quantity)
            for unit_index in range(1, quantity + 1):
                line_id, item_id = _line_identity(order_id, transaction, unit_index, quantity)
                unit_shipping = shipping_shares[unit_index - 1]
                unit_tax = tax_shares[unit_index - 1]
                rows.append({
                    "ebay_order_id": order_id,
                    "ebay_line_item_id": line_id,
                    "ebay_item_id": item_id,
                    "title": title,
                    "seller": seller,
                    "purchase_date": purchase_date,
                    "quantity": 1,
                    "item_price": item_price,
                    "shipping": unit_shipping,
                    "tax": unit_tax,
                    "total_paid": round(item_price + unit_shipping + unit_tax, 2),
                    "currency": currency,
                    "order_status": order_status,
                    "inventory_id": "",
                    "sync_status": "NEW",
                    "inspection_result": "",
                    "created_at": now,
                    "updated_at": now,
                })

    return rows, errors, has_more, total_pages


def fetch_buyer_orders(access_token: str, *, days_back: int = 30, environment: str = "production") -> tuple[list[dict], list[str]]:
    """Pull buyer orders from Trading API GetOrders, paginated, up to 90 days."""
    days = max(1, min(int(days_back or 30), 90))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now - timedelta(days=days)
    rows: list[dict] = []
    errors: list[str] = []
    page = 1
    total_pages = 1
    while page <= 30:
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<GetOrdersRequest xmlns="{TRADING_NS}">
  <OrderRole>Buyer</OrderRole>
  <OrderStatus>Completed</OrderStatus>
  <CreateTimeFrom>{start.strftime("%Y-%m-%dT%H:%M:%S.000Z")}</CreateTimeFrom>
  <CreateTimeTo>{now.strftime("%Y-%m-%dT%H:%M:%S.000Z")}</CreateTimeTo>
  <Pagination>
    <EntriesPerPage>100</EntriesPerPage>
    <PageNumber>{page}</PageNumber>
  </Pagination>
</GetOrdersRequest>
"""
        response = requests.post(
            trading_endpoint(environment),
            data=body.encode("utf-8"),
            headers={
                "X-EBAY-API-CALL-NAME": "GetOrders",
                "X-EBAY-API-SITEID": "0",
                "X-EBAY-API-COMPATIBILITY-LEVEL": "1231",
                "X-EBAY-API-IAF-TOKEN": access_token,
                "Content-Type": "text/xml",
            },
            timeout=45,
        )
        if response.status_code != 200:
            errors.append(f"GetOrders HTTP {response.status_code}: {response.text[:300]}")
            break
        page_rows, page_errors, has_more, reported_pages = parse_buyer_orders_xml(response.text)
        errors.extend(page_errors)
        rows.extend(page_rows)
        total_pages = max(total_pages, reported_pages, 1)
        if not has_more and page >= total_pages:
            break
        page += 1
    return rows, errors


def purchase_worksheet_name() -> str:
    return get_ws_name("ebay_purchases_worksheet", "ebay_purchases")


def upsert_purchases(rows: list[dict]) -> tuple[int, int]:
    """Insert new purchase lines and refresh money on lines already stored.

    inventory_id, sync_status, and inspection_result are left as the user set them.
    """
    if not rows:
        return 0, 0
    ws_name = purchase_worksheet_name()
    create_worksheet(ws_name, EBAY_PURCHASE_COLUMNS, rows=2000, cols=len(EBAY_PURCHASE_COLUMNS) + 2)
    existing = read_sheet(ws_name, tuple(EBAY_PURCHASE_COLUMNS))
    existing_ids = set()
    if not existing.empty and "ebay_line_item_id" in existing.columns:
        existing_ids = set(existing["ebay_line_item_id"].fillna("").astype(str).str.strip())
        existing_ids.discard("")

    inserts = []
    updates: dict[str, dict] = {}
    seen: set[str] = set()
    for row in rows:
        line_id = clean_text(row.get("ebay_line_item_id"))
        if not line_id or line_id in seen:
            continue
        seen.add(line_id)
        if line_id in existing_ids:
            updates[line_id] = {field: row.get(field, "") for field in PURCHASE_UPDATE_FIELDS}
        else:
            inserts.append({column: row.get(column, "") for column in EBAY_PURCHASE_COLUMNS})

    inserted = 0
    updated = 0
    if inserts:
        append_rows(ws_name, EBAY_PURCHASE_COLUMNS, inserts)
        inserted = len(inserts)
    if updates:
        updated = update_rows_by_key(ws_name, EBAY_PURCHASE_COLUMNS, "ebay_line_item_id", updates)
    return inserted, updated


def build_intake_inventory_row(purchase: dict, identity: dict) -> dict:
    """One raw card waiting for inspection. Sale-side eBay columns stay blank."""
    item_price = round(to_money(purchase.get("item_price")), 2)
    shipping = round(to_money(purchase.get("shipping")), 2)
    tax = round(to_money(purchase.get("tax")), 2)
    total_price = round(item_price + shipping + tax, 2)
    row = {column: "" for column in INVENTORY_COLUMNS}
    row.update({
        "inventory_id": str(uuid.uuid4())[:8],
        "image_url": clean_text(identity.get("image_url")),
        "inventory_type": clean_text(identity.get("inventory_type")) or "Show Inventory",
        "product_type": clean_text(identity.get("product_type")) or "Card",
        "inventory_status": STATUS_INTAKE,
        "sealed_product_type": clean_text(identity.get("sealed_product_type")),
        "card_type": clean_text(identity.get("card_type")) or "Pokemon",
        "brand_or_league": clean_text(identity.get("brand_or_league")),
        "set_name": clean_text(identity.get("set_name")),
        "year": clean_text(identity.get("year")),
        "card_name": clean_text(identity.get("card_name")) or clean_text(purchase.get("title")),
        "card_number": clean_text(identity.get("card_number")),
        "variant": clean_text(identity.get("variant")),
        "card_subtype": clean_text(identity.get("card_subtype")),
        "reference_link": clean_text(identity.get("reference_link")),
        "purchase_date": clean_text(purchase.get("purchase_date")),
        "purchased_from": "eBay",
        "purchase_price": item_price,
        "shipping": shipping,
        "tax": tax,
        "total_price": total_price,
        "grading_fee": 0,
        "total_cost": total_price,
        "condition": clean_text(identity.get("condition")) or "Near Mint",
        "created_at": now_iso(),
        "market_value": round(to_money(identity.get("market_value")), 2),
        "market_price_updated_at": now_iso() if to_money(identity.get("market_value")) > 0 else "",
    })
    return row


def guess_from_ebay_title(title: str) -> dict:
    text = clean_text(title)
    number = ""
    hash_match = re.search(r"#\s*([A-Za-z0-9]+)", text)
    slash_match = re.search(r"\b(\d{1,4})\s*/\s*\d{1,4}\b", text)
    if hash_match:
        number = hash_match.group(1)
    elif slash_match:
        number = slash_match.group(1)
    year_match = re.search(r"\b((?:19|20)\d{2})\b", text)
    return {
        "card_name": text[:120],
        "card_number": number,
        "year": year_match.group(1) if year_match else "",
    }
