#!/usr/bin/env python3
"""Logged-in KFC H5 cart-update probe.

This script intentionally stops at cart/update. It must not call cart/confirm,
order/submit, cashier, or payment endpoints.
"""

from __future__ import annotations

import argparse
import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from kfc_auth_state import DEFAULT_AUTH_FILE, load_auth_state
from kfc_safe_probe import BASE_URL, KfcSafeProbe, collect_menu_items, compact_json, next_booking_ms


CART_UPDATE_API = "/preorder-portal/api/v2/cart/update"
FORBIDDEN_APIS = (
    "/preorder-portal/api/v2/cart/confirm",
    "/preorder-portal/api/v2/order/submit",
    "/cashier/unifiedOrderPay",
    "/card-pay/servlet/cashier",
)


def first_text(value: Any) -> str:
    return str(value) if value not in (None, "") else ""


def auth_summary(auth: dict[str, Any]) -> dict[str, str]:
    summary = auth.get("summary") or {}
    return {
        "ticket": first_text(summary.get("ticket")),
        "userCode": first_text(summary.get("userCode")),
        "payUserId": first_text(summary.get("payUserId")),
        "phone": first_text(summary.get("phone")),
    }


def apply_auth(probe: KfcSafeProbe, auth: dict[str, Any]) -> None:
    for cookie in auth.get("cookies") or []:
        domain = cookie.get("domain") or "order.kfc.com.cn"
        if "kfc.com.cn" not in domain and "yumchina.com" not in domain:
            continue
        probe.session.cookies.set(
            cookie.get("name"),
            cookie.get("value"),
            domain=domain,
            path=cookie.get("path") or "/",
        )


def find_parent(items: list[dict[str, Any]], product_query: str) -> dict[str, Any]:
    for item in items:
        if str(item.get("linkId") or "") == product_query:
            return item
    exact = [
        item
        for item in items
        if (item.get("nameCn") or item.get("showNameCn") or "") == product_query
        and item.get("menuFlag") == "G"
    ]
    if exact:
        return exact[0]
    fuzzy = [item for item in items if product_query in compact_json(item)]
    if not fuzzy:
        raise SystemExit(f"product not found in menu: {product_query}")
    return fuzzy[0]


def select_variant_by_link_id(detail: dict[str, Any], link_id: str) -> dict[str, Any]:
    for group in detail.get("groupRoundList") or []:
        for item in group.get("groupItemList") or []:
            if str(item.get("linkId") or "") == str(link_id):
                return item
    raise SystemExit(f"variant not found by linkId: {link_id}")


def select_variant(detail: dict[str, Any], temperature: str, size: str) -> dict[str, Any]:
    temp_words = {
        "hot": ("热",),
        "ice": ("冰", "冷"),
    }[temperature]
    size_words = {
        "medium": ("中",),
        "large": ("大",),
    }[size]
    candidates: list[dict[str, Any]] = []
    for group in detail.get("groupRoundList") or []:
        for item in group.get("groupItemList") or []:
            text = compact_json(item)
            if any(word in text for word in temp_words) and any(word in text for word in size_words):
                candidates.append(item)
    if not candidates:
        raise SystemExit(f"variant not found: temperature={temperature}, size={size}")
    return candidates[0]


def select_condiment_by_link_id(variant: dict[str, Any], link_id: str) -> dict[str, Any] | None:
    if not link_id:
        return None
    for round_data in variant.get("condimentRoundList") or []:
        for item in round_data.get("condimentItemList") or []:
            if str(item.get("linkId") or "") == str(link_id):
                selected = dict(item)
                selected["_roundId"] = str(round_data.get("round") or round_data.get("roundId") or "")
                return selected
    raise SystemExit(f"condiment not found by linkId: {link_id}")


def select_condiment(variant: dict[str, Any], sugar: str) -> dict[str, Any] | None:
    for round_data in variant.get("condimentRoundList") or []:
        for item in round_data.get("condimentItemList") or []:
            if sugar in compact_json(item):
                selected = dict(item)
                selected["_roundId"] = str(round_data.get("round") or round_data.get("roundId") or "")
                return selected
        for item in round_data.get("condimentItemList") or []:
            if item.get("defaultSelected") in ("1", 1, True):
                selected = dict(item)
                selected["_roundId"] = str(round_data.get("round") or round_data.get("roundId") or "")
                return selected
    return None


def format_condiment_item(condiment: dict[str, Any]) -> dict[str, Any]:
    return {
        "linkId": condiment.get("linkId"),
        "itemType": 11,
        "showNameCn": condiment.get("showNameCn") or condiment.get("nameCn"),
        "quantity": int(condiment.get("quantity") or 1),
        "mealdealId": condiment.get("_roundId") or condiment.get("mealdealId"),
        "menuFlag": condiment.get("menuFlag") or "P",
        "menuFlagType": condiment.get("menuFlagType"),
    }


def clean_payload(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            cleaned_item = clean_payload(item)
            if cleaned_item not in (None, "", []):
                cleaned[key] = cleaned_item
        return cleaned
    if isinstance(value, list):
        return [clean_payload(item) for item in value if clean_payload(item) not in (None, "", [])]
    return value


def build_cart_items(parent: dict[str, Any], variant: dict[str, Any], condiment: dict[str, Any] | None) -> list[dict[str, Any]]:
    condiment_items = [format_condiment_item(condiment)] if condiment else []
    base_item = {
        "linkId": variant.get("linkId"),
        "showNameCn": variant.get("showNameCn") or variant.get("nameCn"),
        "menuFlag": variant.get("menuFlag") or "C",
        "menuFlagType": variant.get("menuFlagType"),
        "appendRelationInfo": variant.get("appendRelationInfo"),
        "activityIds": variant.get("activityIds"),
        "appendId": variant.get("appendId"),
        "staticPrice": variant.get("staticPrice") or variant.get("price"),
        "card": False,
        "imageUrlNew": variant.get("imageUrlNew"),
        "promotionCode": variant.get("promotionCode"),
        "specialProductFlag": variant.get("specialProductFlag"),
        "price": variant.get("price"),
        "itemType": variant.get("itemType") or 2,
        "unavoidable": variant.get("unavoidable"),
        "originPrice": variant.get("originPrice") or variant.get("price"),
        "quantity": 1,
        "productGroupId": parent.get("linkId"),
        "condimentItems": condiment_items,
    }
    compact_item = clean_payload(base_item)
    simple_item = {
        "linkId": variant.get("linkId"),
        "quantity": 1,
        "card": False,
        "menuFlag": variant.get("menuFlag") or "C",
        "menuFlagType": variant.get("menuFlagType"),
        "itemType": variant.get("itemType") or 2,
        "productGroupId": parent.get("linkId"),
    }
    condiment_list_item = deepcopy(simple_item)
    if condiment:
        condiment_list_item["condimentItems"] = [format_condiment_item(condiment)]
    return [compact_item, clean_payload(simple_item), clean_payload(condiment_list_item)]


def post_cart_update(
    probe: KfcSafeProbe,
    body: dict[str, Any],
    user_code: str,
    route_channel: str = "Mobile Web",
) -> dict[str, Any]:
    raw = compact_json(body)
    headers = probe.headers(CART_UPDATE_API, raw, sign=True, route_channel=route_channel)
    if user_code:
        headers["x-yumc-route-usercode"] = user_code
    response = probe.session.post(
        urljoin(BASE_URL, CART_UPDATE_API),
        cookies=probe.session.cookies,
        headers=headers,
        data=raw.encode(),
        timeout=30,
    )
    try:
        payload = response.json()
    except Exception:
        payload = {"rawText": response.text[:1000]}
    return {"httpStatus": response.status_code, "response": payload}


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe KFC H5 cart/update with saved login state")
    parser.add_argument("--auth-file", default=str(DEFAULT_AUTH_FILE))
    parser.add_argument("--store-keyword", default="人民广场")
    parser.add_argument("--gb-city-code", default="310100")
    parser.add_argument("--product-query", default="拿铁")
    parser.add_argument("--temperature", choices=["hot", "ice"], default="hot")
    parser.add_argument("--size", choices=["medium", "large"], default="medium")
    parser.add_argument("--sugar", default="无糖")
    parser.add_argument("--date", default="")
    parser.add_argument("--time", default="10:30")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    args = parser.parse_args()

    for forbidden in FORBIDDEN_APIS:
        if forbidden == CART_UPDATE_API:
            raise AssertionError("cart/update must not be forbidden")

    auth_path = Path(args.auth_file)
    if not auth_path.exists():
        raise SystemExit(f"auth file not found: {auth_path}. Run tools/kfc_login_bootstrap.py first.")
    auth = load_auth_state(auth_path)
    auth_info = auth_summary(auth)
    probe = KfcSafeProbe()
    apply_auth(probe, auth)
    config = probe.fetch_h5_config()

    booking_ms = next_booking_ms(args.date or None, args.time, args.timezone)
    stores = probe.search_stores(args.store_keyword, args.gb_city_code)
    if not stores:
        raise SystemExit(f"store not found: {args.store_keyword}")
    store = stores[0]
    store_code = store.get("storecode") or store.get("storeCode")
    session_id = probe.init_preorder(store_code, booking_ms)
    menu_data = probe.menu_list(session_id, store, booking_ms)
    items = collect_menu_items(menu_data)
    parent = find_parent(items, args.product_query)
    detail = probe.menu_detail(session_id, parent["linkId"])
    variant = select_variant(detail, args.temperature, args.size)
    condiment = select_condiment(variant, args.sugar)
    cart_item_variants = build_cart_items(parent, variant, condiment)

    results = []
    for index, cart_item in enumerate(cart_item_variants, start=1):
        body = {
            **probe.common_params(),
            "sessionId": session_id,
            "ticket": auth_info.get("ticket") or "",
            "selectProductId": "",
            "items": [cart_item],
            "scenceType": "",
        }
        result = post_cart_update(probe, body, auth_info.get("userCode") or "")
        results.append(
            {
                "variantIndex": index,
                "cartItemShape": sorted(cart_item.keys()),
                **result,
            }
        )
        response = result.get("response") or {}
        if response.get("code") == 0:
            break

    output = {
        "safeBoundary": "cart/update only; no cart/confirm, no order/submit, no cashier, no payment",
        "calledForbiddenApis": [],
        "h5Config": {
            "buildVersion": config.build_version,
            "apiFVersion": config.api_fversion,
            "appJsUrl": config.app_js_url,
        },
        "authLoaded": {
            "authFile": str(auth_path),
            "hasTicketOrToken": bool(auth_info.get("ticket")),
            "hasUserCode": bool(auth_info.get("userCode")),
            "hasPhone": bool(auth_info.get("phone")),
            "cookies": len(auth.get("cookies") or []),
        },
        "store": {
            "storecode": store_code,
            "storename": store.get("storename"),
            "address": store.get("address"),
        },
        "bookingMs": booking_ms,
        "product": {
            "parentLinkId": parent.get("linkId"),
            "variantLinkId": variant.get("linkId"),
            "variantName": variant.get("showNameCn") or variant.get("nameCn"),
            "condimentLinkId": condiment.get("linkId") if condiment else "",
            "condimentName": (condiment.get("showNameCn") or condiment.get("nameCn")) if condiment else "",
        },
        "results": results,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        raise SystemExit(130)
