#!/usr/bin/env python3
"""Guided KFC H5 preorder flow with manual login and Alipay handoff.

This runner is intentionally human-in-the-loop:
- It captures and saves browser login state when no usable auth state exists.
- It asks for location, restaurant, product, and final order confirmation.
- It may create a real unpaid order only after confirmation.
- It opens the Alipay H5 payment page for the user and never completes payment.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from kfc_auth_state import (
    DEFAULT_AUTH_FILE,
    DEFAULT_CHROME,
    DEFAULT_PROFILE_DIR,
    HOME_URL,
    abs_path,
    capture_auth_state,
    launch_or_reuse_chrome,
    load_auth_state,
)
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
from kfc_checkout_to_payment import PAYMENT_METHODS, run_checkout
from kfc_purchase_history import DEFAULT_HISTORY_FILE, append_history
from kfc_safe_probe import (
    KfcSafeProbe,
    collect_menu_items,
    compact_json,
    next_booking_ms,
    summarize_detail_variants,
    summarize_item,
)


DEFAULT_ARTIFACT_DIR = Path("runs")


def redact(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:4] + "..." + value[-4:]


def prompt_text(label: str, default: str = "", *, assume_yes: bool = False) -> str:
    if assume_yes:
        return default
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


def prompt_bool(label: str, *, default: bool = False, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    suffix = "Y/n" if default else "y/N"
    value = input(f"{label} ({suffix}): ").strip().lower()
    if not value:
        return default
    return value in ("y", "yes", "是", "确认", "ok", "1")


def choose_index(label: str, count: int, *, default: int = 1, assume_yes: bool = False) -> int:
    if count < 1:
        raise SystemExit(f"{label}: no choices")
    if assume_yes:
        return min(max(default, 1), count)
    while True:
        raw = input(f"{label} [1-{count}, default {default}]: ").strip()
        if not raw:
            return min(max(default, 1), count)
        try:
            value = int(raw)
        except ValueError:
            print("请输入数字序号。")
            continue
        if 1 <= value <= count:
            return value
        print(f"序号必须在 1 到 {count} 之间。")


def auth_is_usable(auth_file: Path) -> tuple[bool, dict[str, Any]]:
    if not auth_file.exists():
        return False, {}
    auth = load_auth_state(auth_file)
    info = auth_summary(auth)
    return bool(info.get("ticket") and info.get("userCode")), auth


def ensure_auth(args: argparse.Namespace) -> dict[str, Any]:
    auth_file = abs_path(Path(args.auth_file))
    profile_dir = abs_path(Path(args.profile_dir))
    usable, auth = auth_is_usable(auth_file)
    if usable and not args.force_login:
        info = auth_summary(auth)
        print(f"已加载登录态: {auth_file}")
        print(f"用户: phone={redact(info.get('phone') or '')} userCode={redact(info.get('userCode') or '')}")
        return auth

    chrome = Path(args.chrome)
    if not chrome.exists():
        raise SystemExit(f"Chrome not found: {chrome}")
    print("未发现可用登录态，需要先登录肯德基 H5。")
    print("即将打开或复用一个可调试 Chrome 页面。如果已经有 KFC 登录页，会直接切到新页面。")
    print(f"登录完成后回到终端按 Enter，脚本会保存 token/cookie/localStorage: {auth_file}")
    port = launch_or_reuse_chrome(chrome, profile_dir, args.port or 0, args.login_url)
    print(f"Chrome DevTools 已就绪: http://127.0.0.1:{port}")
    input("请在打开的页面完成手机号/验证码登录；确认页面已登录后按 Enter...")
    auth = capture_auth_state(profile_dir, auth_file, port)
    info = auth_summary(auth)
    if not (info.get("ticket") and info.get("userCode")):
        raise SystemExit("没有捕获到可用 ticket/userCode。请确认 H5 页面已经登录成功后重新运行。")
    print(f"登录态已保存: {auth_file}")
    print(f"用户: phone={redact(info.get('phone') or '')} userCode={redact(info.get('userCode') or '')}")
    return auth


def print_store_choices(stores: list[dict[str, Any]]) -> None:
    for index, store in enumerate(stores, start=1):
        name = store.get("storename") or ""
        address = store.get("address") or ""
        status = store.get("status") or ""
        start = store.get("starttime") or ""
        end = store.get("endtime") or ""
        print(f"{index}. {name} | {address} | status={status} | {start}-{end}")


def print_product_choices(items: list[dict[str, Any]]) -> None:
    for index, item in enumerate(items, start=1):
        summary = summarize_item(item)
        price = summary.get("price") or ""
        disabled = summary.get("disabledStatus") or ""
        print(f"{index}. {summary.get('name')} | {summary.get('section')} | price={price} | disabled={disabled}")


def print_variant_choices(variants: list[dict[str, Any]]) -> None:
    for index, item in enumerate(variants, start=1):
        name = item.get("showName") or item.get("name") or ""
        price = item.get("price") or ""
        disabled = item.get("disabledStatus") or ""
        print(f"{index}. {name} | price={price} | disabled={disabled}")


def condiment_options(variant: dict[str, Any]) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    for round_data in variant.get("condimentRoundList") or []:
        for item in round_data.get("condimentItemList") or []:
            selected = dict(item)
            selected["_roundId"] = str(round_data.get("round") or round_data.get("roundId") or "")
            selected["_roundName"] = round_data.get("roundNameCn") or ""
            options.append(selected)
    return options


def choose_condiment(variant: dict[str, Any], args: argparse.Namespace) -> dict[str, Any] | None:
    if args.condiment_link_id:
        return select_condiment_by_link_id(variant, args.condiment_link_id)
    if args.sugar:
        return select_condiment(variant, args.sugar)
    options = condiment_options(variant)
    if not options:
        return None
    default_index = 1
    for index, item in enumerate(options, start=1):
        if item.get("defaultSelected") in ("1", 1, True):
            default_index = index
            break
    print("可选口味/糖度:")
    for index, item in enumerate(options, start=1):
        print(f"{index}. {item.get('nameCn') or item.get('showNameCn')} | {item.get('_roundName')} | price={item.get('price') or ''}")
    choice = choose_index("请选择口味/糖度", len(options), default=default_index, assume_yes=args.yes)
    return options[choice - 1]


def write_artifact(output: dict[str, Any], artifact_dir: Path | None) -> str:
    if not artifact_dir:
        return ""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = artifact_dir / f"kfc-guided-order-{stamp}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def open_payment_url(url: str) -> None:
    if not url:
        return
    subprocess.run(["open", url], check=False)


def build_guided_config(args: argparse.Namespace, store: dict[str, Any], parent: dict[str, Any], variant: dict[str, Any], condiment: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "profile": "guided-order",
        "storeKeyword": args.store_keyword,
        "storeCode": store.get("storecode") or store.get("storeCode") or "",
        "gbCityCode": args.gb_city_code,
        "productQuery": parent.get("linkId") or args.product_query,
        "parentLinkId": parent.get("linkId"),
        "variantLinkId": variant.get("linkId"),
        "condimentLinkId": condiment.get("linkId") if condiment else "",
        "temperature": args.temperature,
        "size": args.size,
        "sugar": args.sugar,
        "date": args.date,
        "time": args.time,
        "timezone": args.timezone,
        "authFile": args.auth_file,
        "paymentMethod": args.payment_method,
    }


def run_guided(args: argparse.Namespace) -> dict[str, Any]:
    auth = ensure_auth(args)
    auth_info = auth_summary(auth)

    if not args.gb_city_code:
        args.gb_city_code = prompt_text("请输入城市 gbCityCode，比如上海 310100", "310100", assume_yes=args.yes)
    if not args.store_keyword:
        args.store_keyword = prompt_text("请输入门店/地址关键词，比如 人民广场", "人民广场", assume_yes=args.yes)
    if not args.product_query:
        args.product_query = prompt_text("请输入想点的商品关键词，比如 拿铁", "拿铁", assume_yes=args.yes)

    probe = KfcSafeProbe()
    apply_auth(probe, auth)
    h5_config = probe.fetch_h5_config()
    booking_ms = next_booking_ms(args.date or None, args.time, args.timezone)

    stores = probe.search_stores(args.store_keyword, args.gb_city_code)
    if not stores:
        raise SystemExit(f"没有搜到门店: keyword={args.store_keyword} gbCityCode={args.gb_city_code}")
    print(f"搜到 {len(stores)} 家门店，显示前 10 家:")
    store_choices = stores[:10]
    print_store_choices(store_choices)
    store = store_choices[choose_index("请选择门店", len(store_choices), assume_yes=args.yes) - 1]
    store_code = store.get("storecode") or store.get("storeCode")

    session_id = probe.init_preorder(str(store_code), booking_ms)
    menu_data = probe.menu_list(session_id, store, booking_ms)
    items = collect_menu_items(menu_data)
    product_matches = [item for item in items if args.product_query.lower() in compact_json(item).lower()]
    if not product_matches:
        raise SystemExit(f"门店菜单里没有搜到商品: {args.product_query}")
    product_choices = product_matches[:20]
    print(f"搜到 {len(product_matches)} 个商品候选，显示前 {len(product_choices)} 个:")
    print_product_choices(product_choices)
    default_product_index = 1
    for index, item in enumerate(product_choices, start=1):
        item_name = str(item.get("nameCn") or item.get("showNameCn") or "")
        if item_name == args.product_query:
            default_product_index = index
            break
    parent = product_choices[
        choose_index("请选择商品", len(product_choices), default=default_product_index, assume_yes=args.yes) - 1
    ]
    if args.parent_link_id:
        parent = find_parent(items, args.parent_link_id)

    detail = probe.menu_detail(session_id, parent["linkId"])
    if args.variant_link_id:
        variant = select_variant_by_link_id(detail, args.variant_link_id)
    elif args.temperature and args.size:
        variant = select_variant(detail, args.temperature, args.size)
    else:
        variants = summarize_detail_variants(detail)
        if not variants:
            raise SystemExit("商品没有可选规格。")
        print("可选规格:")
        print_variant_choices(variants)
        variant_summary = variants[choose_index("请选择规格", len(variants), assume_yes=args.yes) - 1]
        variant = select_variant_by_link_id(detail, str(variant_summary["linkId"]))

    condiment = choose_condiment(variant, args)
    cart_candidates = build_cart_items(parent, variant, condiment)
    cart_probe_result: dict[str, Any] = {}
    for index, cart_item in enumerate(cart_candidates, start=1):
        result = post_cart_update(
            probe,
            {
                **probe.common_params(),
                "sessionId": session_id,
                "ticket": auth_info.get("ticket") or "",
                "selectProductId": "",
                "items": [cart_item],
                "scenceType": "",
            },
            auth_info.get("userCode") or "",
        )
        response = result.get("response") or {}
        data = response.get("data") or {}
        amount = data.get("cartAmount") or {}
        cart = data.get("cart") or {}
        cart_probe_result = {
            "variantIndex": index,
            "code": response.get("code"),
            "msg": response.get("msg"),
            "cartId": cart.get("id"),
            "payAmount": amount.get("payAmount"),
            "traceId": response.get("traceId"),
        }
        if response.get("code") == 0:
            break

    if cart_probe_result.get("code") != 0:
        raise SystemExit(f"加购能力校验失败: {cart_probe_result}")

    config = build_guided_config(args, store, parent, variant, condiment)
    product_name = variant.get("showNameCn") or variant.get("nameCn")
    condiment_name = (condiment.get("showNameCn") or condiment.get("nameCn")) if condiment else ""
    pay_amount = int(cart_probe_result.get("payAmount") or variant.get("price") or 0)
    print("订单确认:")
    print(f"门店: {store.get('storename')} | {store.get('address')}")
    print(f"时间: {args.date or 'next available day'} {args.time} {args.timezone}")
    print(f"商品: {product_name} {condiment_name}".strip())
    print(f"预计金额: {pay_amount / 100:.2f} 元")
    print("下一步会创建真实未支付订单，并打开支付宝 H5 页面；付款需要你在浏览器里手动完成。")

    output: dict[str, Any] = {
        "stageReached": "cart_checked",
        "paymentMethod": args.payment_method,
        "finalPaymentApiCalled": False,
        "paymentCompleted": False,
        "authLoaded": {
            "authFile": args.auth_file,
            "hasTicketOrToken": bool(auth_info.get("ticket")),
            "hasUserCode": bool(auth_info.get("userCode")),
            "hasPhone": bool(auth_info.get("phone")),
        },
        "h5Config": {
            "buildVersion": h5_config.build_version,
            "apiFVersion": h5_config.api_fversion,
            "appJsUrl": h5_config.app_js_url,
        },
        "selectedStore": {
            "storecode": store_code,
            "storename": store.get("storename"),
            "address": store.get("address"),
        },
        "selectedProduct": {
            "parentLinkId": parent.get("linkId"),
            "parentName": parent.get("showNameCn") or parent.get("nameCn"),
            "variantLinkId": variant.get("linkId"),
            "variantName": product_name,
            "condimentLinkId": condiment.get("linkId") if condiment else "",
            "condimentName": condiment_name,
            "payAmount": pay_amount,
        },
        "cartCheck": cart_probe_result,
        "checkoutConfig": config,
    }
    if args.stop_before_checkout:
        output["nextAction"] = "rerun without --stop-before-checkout to create the unpaid order and open Alipay"
        return output

    if not prompt_bool("确认创建真实未支付订单并打开支付宝页面吗", default=False, assume_yes=args.yes):
        output["stageReached"] = "user_cancelled_before_real_order"
        return output

    checkout = run_checkout(
        config,
        allow_real_order=True,
        allow_cashier_init=True,
        payment_method_key=args.payment_method,
    )
    output["stageReached"] = checkout.get("stageReached")
    output["checkout"] = checkout
    payment_url = str(((checkout.get("cashierPage") or {}).get("finalUrl")) or ((checkout.get("cashierInit") or {}).get("paymentUrl")) or "")
    output["paymentUrlOpened"] = bool(payment_url and not args.no_open)
    if payment_url and not args.no_open:
        open_payment_url(payment_url)
        print("已打开支付宝 H5 支付页。正常情况下你只需要在弹出页面中登录/确认支付宝，约 10 秒可完成；脚本不会代输密码或完成支付。")
    elif payment_url:
        print(f"支付页面已生成: {payment_url}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Guided KFC H5 preorder flow with saved auth and Alipay handoff")
    parser.add_argument("--auth-file", default=str(DEFAULT_AUTH_FILE))
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR))
    parser.add_argument("--chrome", default=str(DEFAULT_CHROME))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--login-url", default=HOME_URL)
    parser.add_argument("--force-login", action="store_true")
    parser.add_argument("--gb-city-code", default="")
    parser.add_argument("--store-keyword", default="")
    parser.add_argument("--product-query", default="")
    parser.add_argument("--parent-link-id", default="")
    parser.add_argument("--variant-link-id", default="")
    parser.add_argument("--condiment-link-id", default="")
    parser.add_argument("--temperature", choices=["hot", "ice", ""], default="")
    parser.add_argument("--size", choices=["medium", "large", ""], default="")
    parser.add_argument("--sugar", default="")
    parser.add_argument("--date", default="")
    parser.add_argument("--time", default="10:30")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--payment-method", choices=sorted(PAYMENT_METHODS), default="alipay")
    parser.add_argument("--stop-before-checkout", action="store_true", help="stop after cart/update check; does not create an order")
    parser.add_argument("--no-open", action="store_true", help="do not open the generated payment URL")
    parser.add_argument("--yes", action="store_true", help="accept defaults and final real-order confirmation")
    parser.add_argument("--artifact-dir", default=str(DEFAULT_ARTIFACT_DIR))
    parser.add_argument("--history-file", default=str(DEFAULT_HISTORY_FILE))
    parser.add_argument("--no-history", action="store_true", help="do not append state/kfc_purchase_history.jsonl")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    output = run_guided(args)
    artifact = write_artifact(output, Path(args.artifact_dir) if args.artifact_dir else None)
    if artifact:
        output["artifact"] = artifact
    if not args.no_history:
        history_record = append_history(Path(args.history_file), output, artifact)
        output["history"] = {
            "historyFile": args.history_file,
            "appended": True,
            "duplicateKey": history_record.get("duplicateKey"),
            "paymentStatus": (history_record.get("payment") or {}).get("status"),
        }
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
