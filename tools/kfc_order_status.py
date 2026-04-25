#!/usr/bin/env python3
"""Check KFC H5 preorder status using saved login state.

This tool only queries order status. It never creates orders, initializes
cashier, opens payment URLs, or calls the final payment endpoint.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

from kfc_auth_state import DEFAULT_AUTH_FILE, load_auth_state
from kfc_cart_probe import apply_auth, auth_summary
from kfc_checkout_to_payment import (
    INIT_SESSION_API,
    PAYMENT_METHODS,
    USER_LOGIN_API,
    common_params_for,
    extract_current_ticket,
    response_summary,
    signed_post,
)
from kfc_purchase_history import DEFAULT_HISTORY_FILE, load_history
from kfc_safe_probe import KfcSafeProbe, compact_json


ORDER_STATUS_API = "/preorder-portal/api/v2/order/getOrderStatusById"
DEFAULT_STATUS_HISTORY_FILE = Path("state/kfc_order_status_history.jsonl")

STATUS_LABELS = {
    504: "cancelled",
}


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def latest_order_id(history_file: Path) -> str:
    records = load_history(history_file)
    for record in reversed(records):
        checkout = record.get("checkout") or {}
        cart = record.get("cart") or {}
        payment = record.get("payment") or {}
        order_id = str(cart.get("cartId") or "")
        if order_id and (
            checkout.get("realUnpaidOrderCreated")
            or checkout.get("paymentUrlProduced")
            or payment.get("status") in {"manual_handoff", "unpaid_order_created"}
        ):
            return order_id
    return ""


def detail_url(order_id: str) -> str:
    return (
        "https://order.kfc.com.cn/preorder-taro/order/kfcOrderDetails/detail/index"
        f"?orderId={order_id}&opener=settlement&type=1&paystatus=&isSettlePage=true"
    )


def query_order_status(auth_file: Path, order_id: str, payment_method_key: str = "alipay") -> dict[str, Any]:
    if not auth_file.exists():
        raise SystemExit(f"auth file not found: {auth_file}. Run tools/kfc_login_bootstrap.py first.")
    if payment_method_key not in PAYMENT_METHODS:
        raise SystemExit(f"unknown payment method {payment_method_key!r}; choose one of {sorted(PAYMENT_METHODS)}")

    auth = load_auth_state(auth_file)
    info = auth_summary(auth)
    if not (info.get("ticket") and info.get("userCode")):
        raise SystemExit(f"saved auth is missing ticket/userCode: {auth_file}. Rerun login bootstrap.")

    payment_method = PAYMENT_METHODS[payment_method_key]
    probe = KfcSafeProbe()
    apply_auth(probe, auth)
    h5_config = probe.fetch_h5_config()

    init_result = signed_post(
        probe,
        INIT_SESSION_API,
        {**common_params_for(probe, payment_method), "ticket": info.get("ticket") or ""},
        info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    init_response = init_result.get("response") or {}
    session_id = str(((init_response.get("data") or {}).get("sessionId")) or "")

    login_result = signed_post(
        probe,
        USER_LOGIN_API,
        {
            **common_params_for(probe, payment_method),
            "sessionId": session_id,
            "ticket": info.get("ticket") or "",
        },
        info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    ticket = extract_current_ticket(login_result, info.get("ticket") or "")

    status_result = signed_post(
        probe,
        ORDER_STATUS_API,
        {
            **common_params_for(probe, payment_method),
            "sessionId": session_id,
            "ticket": ticket,
            "orderId": order_id,
        },
        info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    response = status_result.get("response") or {}
    data = response.get("data") or {}
    status = data.get("status")
    try:
        status_key = int(status)
    except Exception:
        status_key = -1

    return {
        "checkedAt": now_iso(),
        "safeBoundary": "status query only; no cart, order submit, cashier, or payment calls",
        "orderId": order_id,
        "detailUrl": detail_url(order_id),
        "status": {
            "raw": status,
            "label": STATUS_LABELS.get(status_key, "unknown"),
            "note": "status=504 was observed as 订单已取消 on the H5 detail page in the real test run."
            if status_key == 504
            else "",
        },
        "h5Config": {
            "buildVersion": h5_config.build_version,
            "apiFVersion": h5_config.api_fversion,
            "appJsUrl": h5_config.app_js_url,
        },
        "initSession": response_summary(init_result),
        "login": response_summary(login_result),
        "statusApi": {
            **response_summary(status_result),
            "data": data,
        },
    }


def append_status_history(history_file: Path, output: dict[str, Any]) -> None:
    history_file.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "createdAt": now_iso(),
        "source": "kfc_order_status",
        "orderId": output.get("orderId"),
        "status": output.get("status"),
        "statusApi": output.get("statusApi"),
        "detailUrl": output.get("detailUrl"),
    }
    with history_file.open("a", encoding="utf-8") as handle:
        handle.write(compact_json(record) + "\n")
    os.chmod(history_file, 0o600)


def main() -> int:
    parser = argparse.ArgumentParser(description="Query KFC H5 preorder status by orderId")
    parser.add_argument("--auth-file", default=str(DEFAULT_AUTH_FILE))
    parser.add_argument("--history-file", default=str(DEFAULT_HISTORY_FILE))
    parser.add_argument("--status-history-file", default=str(DEFAULT_STATUS_HISTORY_FILE))
    parser.add_argument("--order-id", default="")
    parser.add_argument("--latest", action="store_true", help="use the latest real order id from purchase history")
    parser.add_argument("--payment-method", choices=sorted(PAYMENT_METHODS), default="alipay")
    parser.add_argument("--append-history", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    order_id = args.order_id or (latest_order_id(Path(args.history_file)) if args.latest else "")
    if not order_id:
        raise SystemExit("order id is required. Pass --order-id or --latest.")

    output = query_order_status(Path(args.auth_file), order_id, args.payment_method)
    if args.append_history:
        append_status_history(Path(args.status_history_file), output)

    if args.json:
        print(compact_json(output))
    else:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted")
        raise SystemExit(130)
