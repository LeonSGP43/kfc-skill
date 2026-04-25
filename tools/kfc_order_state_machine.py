#!/usr/bin/env python3
"""Step-managed KFC H5 preorder workflow."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from kfc_add_to_cart_capability import load_config, run_capability
from kfc_checkout_to_payment import PAYMENT_METHODS, run_checkout
from kfc_safe_probe import compact_json


STATE_INIT = "INIT"
STATE_AUTH_OK = "AUTH_OK"
STATE_STORE_OK = "STORE_OK"
STATE_PRODUCT_OK = "PRODUCT_OK"
STATE_CART_OK = "CART_OK"
STATE_BALANCE_UNKNOWN = "BALANCE_UNKNOWN"
STATE_RECHARGE_REQUIRED = "RECHARGE_REQUIRED"
STATE_BALANCE_OK = "BALANCE_OK"
STATE_ORDER_OK = "ORDER_OK"
STATE_PAYMENT_READY = "PAYMENT_READY"
STATE_BALANCE_SKIPPED = "BALANCE_SKIPPED"
STATE_ALIPAY_HANDOFF_READY = "ALIPAY_HANDOFF_READY"
STATE_PAYMENT_ACCOUNT_REQUIRED = "PAYMENT_ACCOUNT_REQUIRED"
STATE_PAYMENT_SETUP_REQUIRED = "PAYMENT_SETUP_REQUIRED"
STATE_PAYMENT_PASSWORD_REQUIRED = "PAYMENT_PASSWORD_REQUIRED"

TARGET_STAGES = (
    "auth_check",
    "store_product_check",
    "cart_update",
    "balance_check",
    "checkout_to_payment",
)


def write_artifact(output: dict[str, Any], artifact_dir: Path | None) -> str:
    if not artifact_dir:
        return ""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = artifact_dir / f"kfc-order-state-machine-{stamp}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def append_step(steps: list[dict[str, Any]], state: str, ok: bool, detail: dict[str, Any] | None = None) -> None:
    steps.append({"state": state, "ok": ok, "detail": detail or {}})


def first_cart_success(cart_update: dict[str, Any]) -> dict[str, Any]:
    for result in cart_update.get("results") or []:
        if result.get("code") == 0:
            return result
    return {}


def resolve_available_balance(config: dict[str, Any], args: argparse.Namespace) -> tuple[str, int | None]:
    if args.assume_balance_sufficient:
        return "assumed_sufficient", None
    if args.balance_fen is not None:
        return "manual", args.balance_fen
    balance_config = config.get("balance") or {}
    if isinstance(balance_config, dict):
        mode = str(balance_config.get("mode") or "unknown")
        if mode == "manual" and balance_config.get("availableFen") is not None:
            return "manual", int(balance_config["availableFen"])
        if mode == "assume_sufficient":
            return "assumed_sufficient", None
    return "unknown", None


def check_balance(
    required_fen: int,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any]:
    mode, available_fen = resolve_available_balance(config, args)
    result: dict[str, Any] = {
        "provider": mode,
        "requiredFen": required_fen,
        "availableFen": available_fen,
        "ok": False,
        "state": STATE_BALANCE_UNKNOWN,
        "message": "balance provider is not wired yet; ask user to confirm/recharge before checkout",
    }
    if mode == "assumed_sufficient":
        result.update(
            {
                "ok": True,
                "state": STATE_BALANCE_OK,
                "message": "balance gate manually marked sufficient",
            }
        )
    elif available_fen is not None:
        enough = available_fen >= required_fen
        result.update(
            {
                "ok": enough,
                "state": STATE_BALANCE_OK if enough else STATE_RECHARGE_REQUIRED,
                "shortfallFen": max(required_fen - available_fen, 0),
                "message": "balance is sufficient" if enough else "balance is insufficient; recharge before checkout",
            }
        )
    return result


def skipped_balance_for_alipay(required_fen: int) -> dict[str, Any]:
    return {
        "provider": "skipped_for_alipay",
        "requiredFen": required_fen,
        "availableFen": None,
        "ok": True,
        "state": STATE_BALANCE_SKIPPED,
        "message": "balance gate skipped because payment method is alipay handoff",
    }


def stage_allowed(target_stage: str, stage: str) -> bool:
    return TARGET_STAGES.index(target_stage) >= TARGET_STAGES.index(stage)


def run_state_machine(config: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if args.target_stage not in TARGET_STAGES:
        raise SystemExit(f"unknown target stage {args.target_stage!r}")
    payment_method = args.payment_method or str(config.get("paymentMethod") or "balance")
    if payment_method not in PAYMENT_METHODS:
        raise SystemExit(f"unknown payment method {payment_method!r}; choose one of {sorted(PAYMENT_METHODS)}")

    steps: list[dict[str, Any]] = []
    append_step(steps, STATE_INIT, True, {"profile": config.get("profile")})

    probe_stage = "auth_check" if args.target_stage == "auth_check" else "cart_update"
    capability = run_capability(config, probe_stage)

    auth_loaded = capability.get("authLoaded") or {}
    append_step(
        steps,
        STATE_AUTH_OK,
        bool(auth_loaded.get("hasTicketOrToken") and auth_loaded.get("hasUserCode")),
        auth_loaded,
    )
    if args.target_stage == "auth_check":
        return {
            "stageReached": STATE_AUTH_OK,
            "steps": steps,
            "capability": capability,
        }

    store = capability.get("selectedStore") or {}
    append_step(
        steps,
        STATE_STORE_OK,
        bool(store.get("storecode")),
        {
            "storecode": store.get("storecode"),
            "storename": store.get("storename"),
            "address": store.get("address"),
            "status": store.get("status"),
        },
    )

    product = capability.get("product") or {}
    append_step(
        steps,
        STATE_PRODUCT_OK,
        bool(product.get("variantLinkId") and str(product.get("variantDisabledStatus")) != "1"),
        product,
    )
    if args.target_stage == "store_product_check":
        return {
            "stageReached": STATE_PRODUCT_OK,
            "steps": steps,
            "capability": capability,
        }

    cart_update = capability.get("cartUpdate") or {}
    cart_success = first_cart_success(cart_update)
    cart_ok = bool(cart_update.get("accepted") and cart_success.get("cartId"))
    append_step(
        steps,
        STATE_CART_OK,
        cart_ok,
        {
            "cartId": cart_success.get("cartId"),
            "payAmount": cart_success.get("payAmount"),
            "traceId": cart_success.get("traceId"),
        },
    )
    if not cart_ok or args.target_stage == "cart_update":
        return {
            "stageReached": STATE_CART_OK if cart_ok else "CART_FAILED",
            "steps": steps,
            "capability": capability,
        }

    required_fen = int(cart_success.get("payAmount") or product.get("variantPrice") or 0)
    balance = skipped_balance_for_alipay(required_fen) if payment_method == "alipay" else check_balance(required_fen, config, args)
    append_step(
        steps,
        str(balance["state"]),
        bool(balance["ok"]),
        {
            "provider": balance.get("provider"),
            "requiredFen": balance.get("requiredFen"),
            "availableFen": balance.get("availableFen"),
            "shortfallFen": balance.get("shortfallFen", 0),
            "message": balance.get("message"),
        },
    )
    if not balance.get("ok") or args.target_stage == "balance_check":
        return {
            "stageReached": balance["state"],
            "steps": steps,
            "balance": balance,
            "capability": capability,
            "nextAction": (
                "continue with --payment-method alipay for browser handoff"
                if payment_method == "alipay"
                else (
                    "recharge Yum China/KFC payment balance and rerun with --balance-fen, "
                    "or wire a real balance provider"
                )
            ),
        }

    if not stage_allowed(args.target_stage, "checkout_to_payment"):
        return {
            "stageReached": STATE_BALANCE_OK,
            "steps": steps,
            "balance": balance,
            "capability": capability,
        }
    if not args.allow_real_order:
        raise SystemExit("refusing checkout without --allow-real-order")

    checkout = run_checkout(
        config,
        allow_real_order=args.allow_real_order,
        allow_cashier_init=args.allow_cashier_init,
        payment_method_key=payment_method,
    )
    append_step(
        steps,
        STATE_ORDER_OK,
        checkout.get("stageReached") in ("order_submitted_unpaid", "cashier_initialized_unpaid"),
        {
            "stageReached": checkout.get("stageReached"),
            "cartId": ((checkout.get("cartUpdate") or {}).get("cartId")),
            "submit": checkout.get("submit"),
        },
    )
    append_step(
        steps,
        STATE_PAYMENT_READY,
        bool((checkout.get("cashierInit") or {}).get("paymentUrl")),
        {
            "cashierInit": checkout.get("cashierInit"),
            "paymentCompleted": checkout.get("paymentCompleted"),
            "finalPaymentApiCalled": checkout.get("finalPaymentApiCalled"),
        },
    )
    cashier_page = checkout.get("cashierPage") or {}
    classification = str(cashier_page.get("classification") or "PAYMENT_ACCOUNT_UNKNOWN")
    account_state = {
        "ALIPAY_HANDOFF_READY": STATE_ALIPAY_HANDOFF_READY,
        "PAYMENT_ACCOUNT_REQUIRED": STATE_PAYMENT_ACCOUNT_REQUIRED,
        "PAYMENT_SETUP_REQUIRED": STATE_PAYMENT_SETUP_REQUIRED,
        "PAYMENT_PASSWORD_REQUIRED": STATE_PAYMENT_PASSWORD_REQUIRED,
    }.get(classification, classification)
    append_step(
        steps,
        account_state,
        bool(cashier_page.get("ok")),
        {
            "classification": classification,
            "markers": cashier_page.get("markers"),
            "message": (
                "open the payment URL in a browser and let the user complete Alipay payment manually"
                if classification == "ALIPAY_HANDOFF_READY"
                else "open or activate the Yum China/KFC balance payment account"
                if classification == "PAYMENT_ACCOUNT_REQUIRED"
                else "set payment password or re-sign quick pay before automation"
                if classification == "PAYMENT_SETUP_REQUIRED"
                else "manual password/quick-pay confirmation is required"
                if classification == "PAYMENT_PASSWORD_REQUIRED"
                else "cashier account state is unknown"
            ),
        },
    )
    return {
        "stageReached": checkout.get("stageReached"),
        "steps": steps,
        "balance": balance,
        "capability": capability,
        "checkout": checkout,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the step-managed KFC H5 preorder state machine")
    parser.add_argument("--config", default="configs/daily_latte.example.json")
    parser.add_argument("--target-stage", choices=TARGET_STAGES, default="balance_check")
    parser.add_argument("--balance-fen", type=int, default=None, help="manual available balance in fen")
    parser.add_argument("--assume-balance-sufficient", action="store_true")
    parser.add_argument("--payment-method", choices=sorted(PAYMENT_METHODS), default=None)
    parser.add_argument("--allow-real-order", action="store_true")
    parser.add_argument("--allow-cashier-init", action="store_true")
    parser.add_argument("--artifact-dir", default="runs")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    config = load_config(Path(args.config) if args.config else None)
    output = run_state_machine(config, args)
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
