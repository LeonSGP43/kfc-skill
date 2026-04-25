# KFC H5 Order Capability

## Target

Provide a reusable local capability for this workflow:

1. Load a previously captured KFC H5 login state.
2. Resolve the target city, store, preorder session, menu item, product variant,
   and condiment choice.
3. Call `cart/update` with the selected item.
4. Choose payment method. The default path is Alipay H5 browser handoff.
5. Skip the Yum China balance gate for Alipay; keep balance checks only for the
   legacy balance-payment path.
6. Continue to unpaid order/cashier only with explicit operator authorization.

## Capability stages

| Stage | Meaning | Real-order risk |
| --- | --- | --- |
| `safe_probe` | Store/menu/session/product lookup only | None |
| `auth_check` | Load saved login cookies/ticket/userCode and prove local readiness | None |
| `cart_update` | Submit item to KFC H5 cart via `cart/update` | Adds item to cart, no order |
| `balance_check` | For Alipay, record `BALANCE_SKIPPED`; for balance pay, compare cart amount with a manual/provider balance | None |
| `checkout_to_payment` | Confirm cart, submit order, and initialize Alipay or balance cashier with explicit flags | Creates a real unpaid order |

The safe unattended maximum stage is `balance_check`. `checkout_to_payment` is
a manual, explicitly authorized test stage.

## State Machine

The preferred entrypoint is `tools/kfc_order_state_machine.py`.

```text
INIT -> AUTH_OK -> STORE_OK -> PRODUCT_OK -> CART_OK
  -> BALANCE_SKIPPED for Alipay handoff
  -> BALANCE_OK for legacy balance payment
  -> ORDER_OK -> PAYMENT_READY -> ALIPAY_HANDOFF_READY
  -> PAYMENT_ACCOUNT_REQUIRED when the Yum China payment account does not exist
  -> PAYMENT_SETUP_REQUIRED when password/quick-pay setup is incomplete
  -> PAYMENT_PASSWORD_REQUIRED when cashier requires manual balance password input
  -> RECHARGE_REQUIRED when balance is insufficient
  -> BALANCE_UNKNOWN when no stable balance provider is wired
```

Current Alipay behavior:

- Configured by `"paymentMethod": "alipay"` or `--payment-method alipay`.
- The H5 preorder/order chain stays on normal Mobile Web parameters.
- The cashier `payDetail` uses `channel=ALIPAY` and `productCode=ALI_WAP2`.
- A successful run stops at `ALIPAY_HANDOFF_READY` and exposes the Alipay H5 URL
  for manual browser completion.

Legacy balance behavior:

- `--balance-fen 1700` supplies an operator-confirmed available balance.
- `--assume-balance-sufficient` is for test runs only.
- Without a balance value, the state machine stops at `BALANCE_UNKNOWN`.
- With a lower balance, it stops at `RECHARGE_REQUIRED` and reports the
  shortfall.

The real Yum China/KFC balance query is intentionally a replaceable provider
node because a stable endpoint has not been confirmed yet. It is not required
for the Alipay handoff path.

Cashier account behavior:

- `PAYMENT_ACCOUNT_REQUIRED` means the Yum China/KFC balance payment account must
  be opened or activated before this automation can pay.
- `PAYMENT_SETUP_REQUIRED` means payment password or quick-pay signing is not
  ready.
- `PAYMENT_PASSWORD_REQUIRED` means the account reached the cashier page, but
  payment still needs manual password/quick-pay confirmation.
- The tools still do not submit `paymentPwd` or call the final card cashier
  payment endpoint.

## Explicit boundary

The capability runner must not call these APIs:

- `/preorder-portal/api/v2/cart/confirm`
- `/preorder-portal/api/v2/order/submit`
- `/cashier/unifiedOrderPay`
- `/card-pay/servlet/cashier`

The first three APIs may be used only by `tools/kfc_checkout_to_payment.py`
with explicit flags for a real unpaid-order test. Payment password capture or
submission is always out of scope, and `/card-pay/servlet/cashier` must not be
posted by these tools.

## Daily automation shape

The daily automation should run this capability shortly before the desired
pickup time with a config file such as `configs/daily_latte.example.json`.
Scheduling can be done later through cron or a managed automation runner. The
default checkout target for this project is now Alipay handoff:

```bash
python3 tools/kfc_order_state_machine.py \
  --config configs/daily_latte.example.json \
  --target-stage checkout_to_payment \
  --payment-method alipay \
  --allow-real-order \
  --allow-cashier-init
```

The automation opens or reports the Alipay URL and then waits for the operator.
