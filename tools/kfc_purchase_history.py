#!/usr/bin/env python3
"""Append and inspect local KFC guided-order history.

The history file is a JSONL ledger. It stores order-flow metadata and local
artifact paths, but intentionally does not store payment URLs or credentials.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

from kfc_safe_probe import compact_json


DEFAULT_HISTORY_FILE = Path("state/kfc_purchase_history.jsonl")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def stable_text(value: Any) -> str:
    return str(value or "")


def extract_history_record(output: dict[str, Any], artifact: str = "") -> dict[str, Any]:
    selected_store = output.get("selectedStore") or {}
    selected_product = output.get("selectedProduct") or {}
    cart_check = output.get("cartCheck") or {}
    checkout = output.get("checkout") or {}
    checkout_cart = checkout.get("cartUpdate") or {}
    cashier_init = checkout.get("cashierInit") or {}
    checkout_config = output.get("checkoutConfig") or {}
    stage = stable_text(output.get("stageReached"))
    payment_url_produced = bool(cashier_init.get("paymentUrl") or (checkout.get("cashierPage") or {}).get("finalUrl"))
    real_order_stages = {
        "order_submitted_unpaid",
        "cashier_initialized_unpaid",
        "cashier_init_failed",
        "order_submit_failed",
        "cart_confirm_failed",
    }
    payment_status = "not_started"
    if payment_url_produced:
        payment_status = "manual_handoff"
    elif stage == "user_cancelled_before_real_order":
        payment_status = "cancelled_before_real_order"
    elif stage == "cart_checked":
        payment_status = "cart_checked_only"
    elif stage in real_order_stages:
        payment_status = "unpaid_order_created"

    cart_id = stable_text(checkout_cart.get("cartId") or cart_check.get("cartId"))
    store_code = stable_text(selected_store.get("storecode") or selected_store.get("storeCode"))
    variant_link_id = stable_text(selected_product.get("variantLinkId"))
    condiment_link_id = stable_text(selected_product.get("condimentLinkId"))
    booking_date = stable_text(checkout_config.get("date"))
    booking_time = stable_text(checkout_config.get("time"))
    duplicate_key = "|".join(
        [
            booking_date or "next",
            booking_time,
            store_code,
            variant_link_id,
            condiment_link_id,
            stable_text(output.get("paymentMethod")),
        ]
    )

    return {
        "createdAt": now_iso(),
        "source": "kfc_guided_order",
        "stage": stage,
        "artifact": artifact,
        "duplicateKey": duplicate_key,
        "auth": {
            "authFile": (output.get("authLoaded") or {}).get("authFile"),
            "hasTicketOrToken": bool((output.get("authLoaded") or {}).get("hasTicketOrToken")),
            "hasUserCode": bool((output.get("authLoaded") or {}).get("hasUserCode")),
            "hasPhone": bool((output.get("authLoaded") or {}).get("hasPhone")),
        },
        "booking": {
            "date": booking_date,
            "time": booking_time,
            "timezone": stable_text(checkout_config.get("timezone")),
        },
        "store": {
            "storeCode": store_code,
            "storeName": selected_store.get("storename"),
            "address": selected_store.get("address"),
            "gbCityCode": checkout_config.get("gbCityCode"),
        },
        "product": {
            "parentLinkId": selected_product.get("parentLinkId"),
            "parentName": selected_product.get("parentName"),
            "variantLinkId": variant_link_id,
            "variantName": selected_product.get("variantName"),
            "condimentLinkId": condiment_link_id,
            "condimentName": selected_product.get("condimentName"),
            "amountFen": selected_product.get("payAmount") or cart_check.get("payAmount"),
        },
        "cart": {
            "cartId": cart_id,
            "traceId": cart_check.get("traceId"),
            "code": cart_check.get("code"),
            "msg": cart_check.get("msg"),
        },
        "checkout": {
            "realUnpaidOrderCreated": stage in real_order_stages and stage not in {"cart_confirm_failed"},
            "checkoutStage": checkout.get("stageReached"),
            "confirm": checkout.get("confirm"),
            "submit": checkout.get("submit"),
            "cashierInitCalled": bool(cashier_init.get("called")),
            "paymentUrlProduced": payment_url_produced,
            "paymentUrlOpened": bool(output.get("paymentUrlOpened")),
        },
        "payment": {
            "method": output.get("paymentMethod"),
            "status": payment_status,
            "completed": bool(output.get("paymentCompleted")),
            "finalPaymentApiCalled": bool(output.get("finalPaymentApiCalled")),
        },
    }


def append_history(history_file: Path, output: dict[str, Any], artifact: str = "") -> dict[str, Any]:
    history_file.parent.mkdir(parents=True, exist_ok=True)
    record = extract_history_record(output, artifact)
    with history_file.open("a", encoding="utf-8") as handle:
        handle.write(compact_json(record) + "\n")
    os.chmod(history_file, 0o600)
    return record


def load_history(history_file: Path) -> list[dict[str, Any]]:
    if not history_file.exists():
        return []
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(history_file.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"invalid JSONL at {history_file}:{line_number}: {exc}") from exc
    return records


def today_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    today = dt.datetime.now().astimezone().date().isoformat()
    return [record for record in records if stable_text(record.get("createdAt")).startswith(today)]


def print_records(records: list[dict[str, Any]]) -> None:
    if not records:
        print("No purchase history records.")
        return
    for index, record in enumerate(records, start=1):
        store = record.get("store") or {}
        product = record.get("product") or {}
        payment = record.get("payment") or {}
        amount = product.get("amountFen")
        amount_text = f"{int(amount) / 100:.2f}元" if amount not in (None, "") else ""
        print(
            f"{index}. {record.get('createdAt')} | {record.get('stage')} | "
            f"{store.get('storeName')} | {product.get('variantName')} {product.get('condimentName') or ''} | "
            f"{amount_text} | {payment.get('method')}:{payment.get('status')}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect local KFC purchase/order history")
    parser.add_argument("--history-file", default=str(DEFAULT_HISTORY_FILE))
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--today", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    records = load_history(Path(args.history_file))
    if args.today:
        records = today_records(records)
    records = records[-args.limit :]
    if args.json:
        print(compact_json({"historyFile": args.history_file, "count": len(records), "records": records}))
    else:
        print_records(records)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        raise SystemExit(130)
