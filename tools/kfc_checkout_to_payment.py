#!/usr/bin/env python3
"""KFC H5 checkout runner that stops before final payment.

This script may create a real unpaid order when --allow-real-order is passed.
It never submits a payment password and never posts to the final card cashier
payment endpoint.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from kfc_add_to_cart_capability import load_config, summarize_cart_result
from kfc_auth_state import DEFAULT_AUTH_FILE, load_auth_state
from kfc_cart_probe import (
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
from kfc_safe_probe import BASE_URL, KfcSafeProbe, collect_menu_items, compact_json, next_booking_ms, select_store


USER_LOGIN_API = "/preorder-portal/api/v2/user/login"
CART_CONFIRM_API = "/preorder-portal/api/v2/cart/confirm"
ORDER_SUBMIT_API = "/preorder-portal/api/v2/order/submit"
INIT_SESSION_API = "/preorder-portal/api/v2/init/initSession"
CASHIER_UNIFIED_ORDER_PAY_API = "/cashier/unifiedOrderPay"
FINAL_PAYMENT_API = "/card-pay/servlet/cashier"


@dataclass(frozen=True)
class PaymentMethod:
    key: str
    channel: str
    product_code: str
    channel_name: str
    channel_id: str
    portal_type: str = "WAP"
    route_channel: str = "Mobile Web"


PAYMENT_METHODS = {
    "balance": PaymentMethod(
        key="balance",
        channel="EKFCPAY",
        product_code="EKFC_H5",
        channel_name="Mobile Web",
        channel_id="13",
    ),
    "alipay": PaymentMethod(
        key="alipay",
        channel="ALIPAY",
        product_code="ALI_WAP2",
        channel_name="Mobile Web",
        channel_id="13",
    ),
}


def common_params_for(probe: KfcSafeProbe, payment_method: PaymentMethod | None = None) -> dict[str, Any]:
    if payment_method is None:
        return probe.common_params()
    return probe.common_params(
        channel_name=payment_method.channel_name,
        channel_id=payment_method.channel_id,
        portal_type=payment_method.portal_type,
    )


def signed_post(
    probe: KfcSafeProbe,
    api: str,
    body: dict[str, Any],
    user_code: str,
    *,
    route_channel: str = "Mobile Web",
) -> dict[str, Any]:
    raw = compact_json(body)
    headers = probe.headers(api, raw, sign=True, route_channel=route_channel)
    if user_code:
        headers["x-yumc-route-usercode"] = user_code
    response = probe.session.post(
        urljoin(BASE_URL, api),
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


def first_nested_string(value: Any, key_name: str) -> str:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() == key_name.lower() and isinstance(child, str) and child:
                return child
            found = first_nested_string(child, key_name)
            if found:
                return found
    if isinstance(value, list):
        for child in value:
            found = first_nested_string(child, key_name)
            if found:
                return found
    return ""


def extract_current_ticket(login_result: dict[str, Any], fallback: str) -> str:
    response = login_result.get("response") or {}
    data = response.get("data") or {}
    user = data.get("user") or {}
    ticket = user.get("ticket")
    if isinstance(ticket, dict):
        return str(ticket.get("0") or ticket.get(0) or fallback)
    if isinstance(ticket, str) and ticket:
        return ticket
    return first_nested_string(data, "ticket") or fallback


def response_summary(result: dict[str, Any]) -> dict[str, Any]:
    response = result.get("response") or {}
    return {
        "httpStatus": result.get("httpStatus"),
        "code": response.get("code"),
        "msg": response.get("msg"),
        "traceId": response.get("traceId"),
        "hasData": bool(response.get("data")),
    }


def format_order_send_time(booking_ms: int, timezone: str) -> str:
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(timezone)
    except Exception:
        tz = dt.datetime.now().astimezone().tzinfo
    return dt.datetime.fromtimestamp(booking_ms / 1000, tz).strftime("%Y%m%d%H%M%S")


def extract_payment_url(result: dict[str, Any]) -> str:
    response = result.get("response") or {}
    data = response.get("data") or {}
    return str(data.get("paymentUrl") or "")


def inspect_cashier_page(payment_url: str, payment_method: str = "balance") -> dict[str, Any]:
    if not payment_url:
        return {"classification": "PAYMENT_URL_MISSING", "ok": False}
    response = KfcSafeProbe().session.get(
        payment_url,
        headers={
            "user-agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
            )
        },
        timeout=20,
    )
    text = response.text
    stripped = re.sub(r"<[^>]+>", "\n", text)
    stripped = re.sub(r"\n+", "\n", stripped)
    final_url = response.url
    markers = {
        "alipayUrl": "alipay" in final_url.lower() or "alipay" in text.lower(),
        "alipayText": "支付宝" in text,
        "accountMissing": any(word in text for word in ("支付账户不存在", "账户不存在")),
        "balancePay": "余额支付" in text,
        "paymentPassword": "请输入余额支付密码" in text,
        "quickPay": "开启小额免密支付" in text or "开启快捷支付" in text,
        "setPassword": "设置密码" in text,
        "resetPassword": "重置密码" in text,
        "quickPayAgreementAbnormal": "检测异常，请重新签约快捷支付协议" in text,
        "recharge": "充值" in text,
    }
    classification = "PAYMENT_ACCOUNT_UNKNOWN"
    ok = False
    if payment_method == "alipay" and markers["alipayUrl"]:
        classification = "ALIPAY_HANDOFF_READY"
        ok = True
    elif payment_method == "alipay" and response.status_code in (200, 302, 303):
        classification = "ALIPAY_HANDOFF_UNKNOWN"
        ok = bool(payment_url)
    elif markers["accountMissing"]:
        classification = "PAYMENT_ACCOUNT_REQUIRED"
    elif markers["paymentPassword"]:
        classification = "PAYMENT_PASSWORD_REQUIRED"
        ok = True
    elif markers["setPassword"] or markers["quickPayAgreementAbnormal"]:
        classification = "PAYMENT_SETUP_REQUIRED"
    elif response.status_code == 200 and markers["balancePay"]:
        classification = "PAYMENT_ACCOUNT_PRESENT"
        ok = True
    return {
        "httpStatus": response.status_code,
        "finalUrl": final_url,
        "classification": classification,
        "ok": ok,
        "markers": markers,
        "textPreview": "\n".join(line.strip() for line in stripped.splitlines() if line.strip())[:1000],
    }


def run_checkout(
    config: dict[str, Any],
    allow_real_order: bool,
    allow_cashier_init: bool,
    payment_method_key: str | None = None,
) -> dict[str, Any]:
    if not allow_real_order:
        raise SystemExit("refusing to create a real unpaid order without --allow-real-order")

    auth_path = Path(str(config.get("authFile") or DEFAULT_AUTH_FILE))
    if not auth_path.exists():
        raise SystemExit(f"auth file not found: {auth_path}. Run tools/kfc_login_bootstrap.py first.")

    payment_method_key = payment_method_key or str(config.get("paymentMethod") or "balance")
    if payment_method_key not in PAYMENT_METHODS:
        raise SystemExit(f"unknown payment method {payment_method_key!r}; choose one of {sorted(PAYMENT_METHODS)}")
    payment_method = PAYMENT_METHODS[payment_method_key]

    auth = load_auth_state(auth_path)
    auth_info = auth_summary(auth)
    open_id = str((auth.get("summary") or {}).get("openid") or "")
    phone = auth_info.get("phone") or ""

    probe = KfcSafeProbe()
    apply_auth(probe, auth)
    h5_config = probe.fetch_h5_config()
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
    login_result = signed_post(
        probe,
        USER_LOGIN_API,
        {**common_params_for(probe, payment_method), "sessionId": session_id, "ticket": auth_info.get("ticket") or ""},
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    current_ticket = extract_current_ticket(login_result, auth_info.get("ticket") or "")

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

    cart_results: list[dict[str, Any]] = []
    cart_id = ""
    pay_amount = 0
    accepted_item: dict[str, Any] | None = None
    for index, cart_item in enumerate(build_cart_items(parent, variant, condiment), start=1):
        body = {
            **common_params_for(probe, payment_method),
            "sessionId": session_id,
            "ticket": current_ticket,
            "selectProductId": "",
            "items": [cart_item],
            "scenceType": "",
        }
        result = post_cart_update(probe, body, auth_info.get("userCode") or "", payment_method.route_channel)
        summary = summarize_cart_result(result)
        cart_results.append({"variantIndex": index, **summary})
        if summary.get("code") == 0:
            cart_id = str(summary.get("cartId") or "")
            pay_amount = int(summary.get("payAmount") or 0)
            accepted_item = cart_item
            break
    if not cart_id or accepted_item is None:
        raise SystemExit(f"cart/update did not return an accepted cart: {cart_results}")

    confirm_result = signed_post(
        probe,
        CART_CONFIRM_API,
        {**common_params_for(probe, payment_method), "sessionId": session_id, "ticket": current_ticket, "cartId": cart_id},
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    confirm_summary = response_summary(confirm_result)
    if confirm_summary.get("code") != 0:
        return {
            "stageReached": "cart_confirm_failed",
            "confirm": confirm_summary,
            "confirmRaw": confirm_result.get("response"),
        }

    submit_body = {
        **common_params_for(probe, payment_method),
        "sessionId": session_id,
        "ticket": current_ticket,
        "phone": phone,
        "packType": 1,
        "iremark": "",
        "orderId": cart_id,
        "queryThirdParam": "",
        "riskCtrlParam": {
            "channelName": payment_method.channel_name,
            "openId": open_id,
            "browserId": "bid_" + probe.device_id,
            "deviceId": probe.device_id,
            "td_id": "",
        },
    }
    submit_result = signed_post(
        probe,
        ORDER_SUBMIT_API,
        submit_body,
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    submit_summary = response_summary(submit_result)
    if submit_summary.get("code") != 0:
        return {
            "stageReached": "order_submit_failed",
            "confirm": confirm_summary,
            "submit": submit_summary,
            "submitRaw": submit_result.get("response"),
        }

    output: dict[str, Any] = {
        "stageReached": "order_submitted_unpaid",
        "paymentMethod": {
            "key": payment_method.key,
            "channel": payment_method.channel,
            "productCode": payment_method.product_code,
            "channelName": payment_method.channel_name,
            "channelId": payment_method.channel_id,
        },
        "paymentCompleted": False,
        "finalPaymentApiCalled": False,
        "finalPaymentApi": FINAL_PAYMENT_API,
        "h5Config": {
            "buildVersion": h5_config.build_version,
            "apiFVersion": h5_config.api_fversion,
            "appJsUrl": h5_config.app_js_url,
        },
        "authLoaded": {
            "authFile": str(auth_path),
            "createdAt": auth.get("createdAt"),
            "hasTicketOrToken": bool(auth_info.get("ticket")),
            "hasUserCode": bool(auth_info.get("userCode")),
            "hasPhone": bool(phone),
            "paymentPwdCaptured": bool(auth.get("paymentPwd")),
        },
        "selectedStore": {
            "storecode": store_code,
            "storename": store.get("storename"),
            "address": store.get("address"),
        },
        "bookingMs": booking_ms,
        "orderSendTime": format_order_send_time(booking_ms, str(config.get("timezone") or "Asia/Shanghai")),
        "product": {
            "parentLinkId": parent.get("linkId"),
            "variantLinkId": variant.get("linkId"),
            "variantName": variant.get("showNameCn") or variant.get("nameCn"),
            "condimentLinkId": condiment.get("linkId") if condiment else "",
            "condimentName": (condiment.get("showNameCn") or condiment.get("nameCn")) if condiment else "",
            "payAmount": pay_amount,
        },
        "cartUpdate": {
            "accepted": True,
            "cartId": cart_id,
            "results": cart_results,
        },
        "login": response_summary(login_result),
        "confirm": confirm_summary,
        "submit": submit_summary,
        "cashierInit": {
            "requested": allow_cashier_init,
            "called": False,
        },
    }

    if not allow_cashier_init:
        return output

    init_result = signed_post(
        probe,
        INIT_SESSION_API,
        {**common_params_for(probe, payment_method), "ticket": current_ticket},
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    init_response = init_result.get("response") or {}
    new_session_id = str(((init_response.get("data") or {}).get("sessionId")) or session_id)
    second_login = signed_post(
        probe,
        USER_LOGIN_API,
        {**common_params_for(probe, payment_method), "sessionId": new_session_id, "ticket": current_ticket},
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    pay_ticket = extract_current_ticket(second_login, current_ticket)
    payment_result = signed_post(
        probe,
        CASHIER_UNIFIED_ORDER_PAY_API,
        {
            "orderInfo": {
                "bookingDate": booking_ms,
                "donation": 0,
                "goodsDetail": [
                    {
                        "goodsId": accepted_item.get("linkId"),
                        "promotionFlag": "YES",
                        "financeDepartmentCode": "1",
                    }
                ],
                "isAnotherDay": "1",
                "orderAmount": pay_amount,
                "orderId": cart_id,
                "orderSendTime": output["orderSendTime"],
                "payDetail": [
                    {
                        "payAmount": pay_amount,
                        "channel": payment_method.channel,
                        "productCode": payment_method.product_code,
                        "payNo": 0,
                        "portalType": payment_method.portal_type,
                        "returnUrl": (
                            "https://order.kfc.com.cn/preorder-taro/order/kfcOrderDetails/detail/index"
                            f"?orderId={cart_id}&opener=settlement&type=1&paystatus=&isSettlePage=true"
                        ),
                    }
                ],
                "promotionFlag": "YES",
                "storeCode": store_code,
                "businessApp": "KFC_PRE",
            },
            "payNo": 0,
            "token": pay_ticket,
        },
        auth_info.get("userCode") or "",
        route_channel=payment_method.route_channel,
    )
    payment_url = extract_payment_url(payment_result)
    cashier_page = inspect_cashier_page(payment_url, payment_method.key)
    output["stageReached"] = "cashier_initialized_unpaid" if payment_url else "cashier_init_failed"
    output["cashierInit"] = {
        "requested": True,
        "called": True,
        **response_summary(payment_result),
        "paymentUrl": payment_url,
    }
    output["cashierInitRaw"] = payment_result.get("response")
    output["cashierPage"] = cashier_page
    output["initSession"] = response_summary(init_result)
    output["secondLogin"] = response_summary(second_login)
    return output


def write_artifact(output: dict[str, Any], artifact_dir: Path | None) -> str:
    if not artifact_dir:
        return ""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = artifact_dir / f"kfc-checkout-to-payment-{stamp}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an unpaid KFC H5 order and optionally initialize cashier")
    parser.add_argument("--config", default="configs/daily_latte.example.json")
    parser.add_argument("--allow-real-order", action="store_true")
    parser.add_argument("--allow-cashier-init", action="store_true")
    parser.add_argument("--payment-method", choices=sorted(PAYMENT_METHODS), default=None)
    parser.add_argument("--artifact-dir", default="runs")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    output = run_checkout(
        load_config(Path(args.config) if args.config else None),
        allow_real_order=args.allow_real_order,
        allow_cashier_init=args.allow_cashier_init,
        payment_method_key=args.payment_method,
    )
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
