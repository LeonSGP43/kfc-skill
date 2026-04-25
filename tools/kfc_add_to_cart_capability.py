#!/usr/bin/env python3
"""Reusable KFC H5 add-to-cart capability runner.

This runner is intentionally bounded at cart/update. It never calls cart
confirm, order submit, cashier, or payment endpoints.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from kfc_auth_state import DEFAULT_AUTH_FILE, load_auth_state
from kfc_cart_probe import (
    FORBIDDEN_APIS,
    apply_auth,
    auth_summary,
    build_cart_items,
    find_parent,
    post_cart_update,
    select_condiment,
    select_condiment_by_link_id,
    select_variant,
    select_variant_by_link_id,
)
from kfc_safe_probe import KfcSafeProbe, collect_menu_items, compact_json, next_booking_ms, select_store


STAGES = ("safe_probe", "auth_check", "cart_update")
DEFAULT_CONFIG = {
    "profile": "daily-latte-public-example",
    "storeKeyword": "人民广场",
    "gbCityCode": "310100",
    "productQuery": "拿铁",
    "temperature": "hot",
    "size": "medium",
    "sugar": "无糖",
    "date": "",
    "time": "10:30",
    "timezone": "Asia/Shanghai",
    "authFile": str(DEFAULT_AUTH_FILE),
    "maxStage": "cart_update",
}


def load_config(path: Path | None) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if path:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise SystemExit(f"config must be a JSON object: {path}")
        config.update(loaded)
    return config


def stage_index(stage: str) -> int:
    try:
        return STAGES.index(stage)
    except ValueError as exc:
        raise SystemExit(f"unknown stage {stage!r}; choose one of {', '.join(STAGES)}") from exc


def resolve_stage(config: dict[str, Any], requested_stage: str | None) -> str:
    stage = requested_stage or str(config.get("maxStage") or "cart_update")
    stage_index(stage)
    return stage


def artifact_path(artifact_dir: Path) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return artifact_dir / f"kfc-add-to-cart-{stamp}.json"


def write_artifact(payload: dict[str, Any], artifact_dir: Path | None) -> str:
    if not artifact_dir:
        return ""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_path(artifact_dir)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def summarize_auth(auth_path: Path, auth: dict[str, Any], info: dict[str, str]) -> dict[str, Any]:
    return {
        "authFile": str(auth_path),
        "createdAt": auth.get("createdAt"),
        "hasTicketOrToken": bool(info.get("ticket")),
        "hasUserCode": bool(info.get("userCode")),
        "hasPhone": bool(info.get("phone")),
        "cookies": len(auth.get("cookies") or []),
        "paymentPwdCaptured": bool(auth.get("paymentPwd")),
    }


def summarize_cart_result(result: dict[str, Any]) -> dict[str, Any]:
    response = result.get("response") or {}
    data = response.get("data") or {}
    cart = data.get("cart") or {}
    amount = data.get("cartAmount") or {}
    return {
        "httpStatus": result.get("httpStatus"),
        "code": response.get("code"),
        "msg": response.get("msg"),
        "traceId": response.get("traceId"),
        "cartId": cart.get("id"),
        "itemsCount": cart.get("itemsCount"),
        "payAmount": amount.get("payAmount"),
        "rawFlag": response.get("flag"),
    }


def run_capability(config: dict[str, Any], stage: str) -> dict[str, Any]:
    requested_index = stage_index(stage)
    output: dict[str, Any] = {
        "profile": config.get("profile"),
        "requestedStage": stage,
        "stageReached": "",
        "safeBoundary": "cart/update only; no cart/confirm, no order/submit, no cashier, no payment",
        "forbiddenApis": list(FORBIDDEN_APIS),
        "calledForbiddenApis": [],
        "config": {
            "storeKeyword": config.get("storeKeyword"),
            "gbCityCode": config.get("gbCityCode"),
            "productQuery": config.get("productQuery"),
            "temperature": config.get("temperature"),
            "size": config.get("size"),
            "sugar": config.get("sugar"),
            "date": config.get("date") or "",
            "time": config.get("time"),
            "timezone": config.get("timezone"),
        },
    }

    auth_info: dict[str, str] = {}
    probe = KfcSafeProbe()
    if requested_index >= stage_index("auth_check"):
        auth_path = Path(str(config.get("authFile") or DEFAULT_AUTH_FILE))
        if not auth_path.exists():
            raise SystemExit(f"auth file not found: {auth_path}. Run tools/kfc_login_bootstrap.py first.")
        auth = load_auth_state(auth_path)
        auth_info = auth_summary(auth)
        apply_auth(probe, auth)
        output["authLoaded"] = summarize_auth(auth_path, auth, auth_info)

    h5_config = probe.fetch_h5_config()
    output["h5Config"] = {
        "buildVersion": h5_config.build_version,
        "apiFVersion": h5_config.api_fversion,
        "appJsUrl": h5_config.app_js_url,
    }

    booking_ms = next_booking_ms(
        str(config.get("date") or "") or None,
        str(config.get("time") or "10:30"),
        str(config.get("timezone") or "Asia/Shanghai"),
    )
    stores = probe.search_stores(str(config.get("storeKeyword") or ""), str(config.get("gbCityCode") or ""))
    store_code_config = str(config.get("storeCode") or "")
    store = next(
        (item for item in stores if str(item.get("storecode") or item.get("storeCode") or "") == store_code_config),
        None,
    ) if store_code_config else None
    store = store or select_store(stores, str(config.get("storeKeyword") or ""))
    if not store:
        raise SystemExit(f"store not found: {config.get('storeKeyword')}")

    store_code = store.get("storecode") or store.get("storeCode")
    session_id = probe.init_preorder(store_code, booking_ms)
    menu_data = probe.menu_list(session_id, store, booking_ms)
    items = collect_menu_items(menu_data)
    parent = find_parent(items, str(config.get("productQuery") or "拿铁"))
    detail = probe.menu_detail(session_id, parent["linkId"])
    variant = (
        select_variant_by_link_id(detail, str(config.get("variantLinkId")))
        if config.get("variantLinkId")
        else select_variant(
            detail,
            str(config.get("temperature") or "hot"),
            str(config.get("size") or "medium"),
        )
    )
    condiment = (
        select_condiment_by_link_id(variant, str(config.get("condimentLinkId")))
        if config.get("condimentLinkId")
        else select_condiment(variant, str(config.get("sugar") or "无糖"))
    )

    output.update(
        {
            "stageReached": "safe_probe",
            "bookingMs": booking_ms,
            "storeSearch": {
                "count": len(stores),
                "firstStores": [
                    {
                        "storecode": item.get("storecode"),
                        "storename": item.get("storename"),
                        "address": item.get("address"),
                        "status": item.get("status"),
                    }
                    for item in stores[:5]
                ],
            },
            "selectedStore": {
                "storecode": store_code,
                "storename": store.get("storename"),
                "address": store.get("address"),
                "status": store.get("status"),
                "starttime": store.get("starttime"),
                "endtime": store.get("endtime"),
            },
            "product": {
                "parentLinkId": parent.get("linkId"),
                "parentName": parent.get("showNameCn") or parent.get("nameCn"),
                "variantLinkId": variant.get("linkId"),
                "variantName": variant.get("showNameCn") or variant.get("nameCn"),
                "variantPrice": variant.get("price"),
                "variantDisabledStatus": variant.get("disabledStatus"),
                "condimentLinkId": condiment.get("linkId") if condiment else "",
                "condimentName": (condiment.get("showNameCn") or condiment.get("nameCn")) if condiment else "",
            },
        }
    )

    if requested_index == stage_index("safe_probe"):
        return output

    output["stageReached"] = "auth_check"
    if not auth_info.get("ticket") and not auth_info.get("userCode"):
        output["authWarning"] = "saved auth has no ticket/userCode candidates"
    if requested_index == stage_index("auth_check"):
        return output

    cart_item_variants = build_cart_items(parent, variant, condiment)
    output["cartItemShapeCandidates"] = [sorted(item.keys()) for item in cart_item_variants]
    cart_results: list[dict[str, Any]] = []
    accepted = False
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
        summary = summarize_cart_result(result)
        cart_results.append(
            {
                "variantIndex": index,
                "cartItemShape": sorted(cart_item.keys()),
                "requestPreview": {
                    "sessionId": session_id,
                    "ticketPresent": bool(body.get("ticket")),
                    "itemLinkId": cart_item.get("linkId"),
                    "itemName": cart_item.get("showNameCn"),
                    "itemPreview": compact_json(cart_item)[:500],
                },
                **summary,
            }
        )
        if summary.get("code") == 0:
            accepted = True
            break

    output["stageReached"] = "cart_update"
    output["cartUpdate"] = {
        "accepted": accepted,
        "endpoint": "/preorder-portal/api/v2/cart/update",
        "results": cart_results,
    }
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the bounded KFC H5 add-to-cart capability")
    parser.add_argument("--config", default="", help="JSON config path")
    parser.add_argument("--stage", choices=STAGES, default="", help="stage to run; defaults to config maxStage")
    parser.add_argument("--artifact-dir", default="runs", help="directory for JSON run artifacts; empty disables writing")
    parser.add_argument("--json", action="store_true", help="print compact JSON")
    args = parser.parse_args()

    config = load_config(Path(args.config) if args.config else None)
    stage = resolve_stage(config, args.stage or None)
    output = run_capability(config, stage)
    artifact = write_artifact(output, Path(args.artifact_dir) if args.artifact_dir else None)
    if artifact:
        output["artifact"] = artifact
    if args.json:
        print(compact_json(output))
    else:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        raise SystemExit(130)
