# Changelog

## [Unreleased]

- No unreleased changes yet.

## [0.1.0] - 2026-04-25

### What changed

- Added a guided KFC H5 preorder skill flow for login bootstrap, store search, menu lookup, add-to-cart checks, explicit unpaid-order creation, Alipay handoff, local purchase history, and order-status lookup.
- Added public-safe README documentation, example configuration, documentation assets, and a repository hero image.
- Added ignore rules for local login state, run artifacts, temporary H5 assets, and accidental nested `tools/state` output.

### Why

- The project needed a reproducible skill-style workflow that can validate real KFC H5 preorder feasibility while keeping final payment under manual user control.
- Public examples needed to avoid exposing the operator's real store, order id, phone, login state, or local test artifacts.

### Impact

- Users can run safe menu/cart probes and explicitly authorized Alipay handoff tests from local scripts.
- Sensitive runtime state stays local and ignored by git.
- Final payment remains outside automation; the scripts do not submit payment passwords or call the final payment endpoint.

### Verification

- `python3 -m py_compile tools/kfc_auth_state.py tools/kfc_guided_order.py tools/kfc_order_status.py tools/kfc_purchase_history.py tools/kfc_safe_probe.py tools/kfc_checkout_to_payment.py tools/kfc_cart_probe.py`
- `python3 -m py_compile tools/kfc_add_to_cart_capability.py tools/kfc_guided_order.py tools/kfc_cart_probe.py tools/kfc_order_status.py`
- `xmllint --noout assets/kfc-skill-cover.svg`
- `sips -s format png assets/kfc-skill-cover.svg --out assets/kfc-skill-cover.png`
- Public-file privacy scan for real store, city code, order id, and phone strings.

### Files

- `.gitignore`
- `README.md`
- `VERSION`
- `CHANGELOG.md`
- `H5/requirements.txt`
- `assets/`
- `configs/`
- `docs/`
- `tools/`
