# 肯德基 Skill

![肯德基 Skill](assets/kfc-skill-hero.png)

这是一个面向中国肯德基 H5 预点的本地自动化 skill。它的目标不是“无人值守扣款”，而是把每天重复的查店、找商品、加购、提交未支付订单自动化，然后把最后一步交给用户在弹出的支付宝页面里手动完成。

当前真实链路已经验证到：登录态保存、门店搜索、菜单查询、商品规格选择、`cart/update` 加购、`cart/confirm`、`order/submit`、`cashier/unifiedOrderPay`、支付宝 H5 handoff、订单状态查询。脚本不会提交支付密码，也不会调用最终付款接口 `/card-pay/servlet/cashier`。

## 一句话流程

首次运行会弹出 Chrome 让用户登录肯德基 H5 一次，脚本保存 `state/kfc_auth_state.json`。后续运行会复用登录态，询问城市/门店/商品，确认后创建真实未支付订单并打开支付宝 H5 页面。用户只需要在弹出的页面里自行登录或确认支付宝，正常情况下约 10 秒完成付款。

## 快速开始

安装依赖后在仓库根目录运行：

```bash
python3 tools/kfc_guided_order.py
```

如果没有登录态，脚本会自动打开或复用一个可调试 Chrome 页面。你在页面里完成手机号/验证码登录后，回到终端按 Enter，脚本会把 token、cookie、localStorage 保存到本地。登录态文件被 `.gitignore` 排除，不要提交。

只做加购能力测试，不创建真实订单：

```bash
python3 tools/kfc_guided_order.py \
  --gb-city-code 310100 \
  --store-keyword 人民广场 \
  --product-query 美式 \
  --time 10:30 \
  --stop-before-checkout
```

真实测试到支付宝 handoff：

```bash
python3 tools/kfc_guided_order.py \
  --gb-city-code 310100 \
  --store-keyword 人民广场 \
  --product-query 美式 \
  --time 10:30
```

这一步会先展示订单确认信息，再询问是否创建真实未支付订单。确认后会打开支付宝页面，付款需要用户在浏览器中手动完成。

## 订单状态

查看本地购买/订单流水：

```bash
python3 tools/kfc_purchase_history.py --today
```

查询最近一笔真实订单的 KFC H5 状态：

```bash
python3 tools/kfc_order_status.py --latest --append-history
```

查询指定订单：

```bash
python3 tools/kfc_order_status.py --order-id <订单号> --json
```

状态查询只调用 `getOrderStatusById`。在真实测试中，H5 订单详情页显示“订单已取消”时，状态接口返回过 `status=504`。

## 能力边界

已打通：

- `safe_probe`：H5 配置、门店搜索、预点 session、菜单列表、菜单详情。
- `auth_check`：保存并复用 H5 登录态。
- `cart_update`：按门店、商品、规格、糖度加购。
- `checkout_to_payment`：在用户明确确认后创建真实未支付订单并初始化 cashier。
- `alipay_handoff`：打开支付宝 H5 页面，由用户手动付款。
- `purchase_history`：本地 JSONL 订单流水，不保存支付链接、支付密码或完整 token。
- `order_status`：按订单号查询 KFC H5 订单状态，并可追加本地状态流水。

明确不做：

- 自动输入支付密码。
- 自动点击最终付款。
- 调用 `/card-pay/servlet/cashier`。
- 保存支付宝账号、支付密码、完整 token 或支付 URL。

## 推荐 Skill 跑法

门店和商品未知时，先安全查菜单：

```bash
python3 tools/kfc_safe_probe.py \
  --store-keyword 人民广场 \
  --gb-city-code 310100 \
  --product-query 咖啡 \
  --time 10:30
```

已知道商品规格后，先停在加购：

```bash
python3 tools/kfc_guided_order.py \
  --gb-city-code 310100 \
  --store-keyword 人民广场 \
  --product-query 美式 \
  --parent-link-id <商品父级 linkId> \
  --variant-link-id <规格 linkId> \
  --condiment-link-id <口味 linkId> \
  --time 10:30 \
  --stop-before-checkout
```

确认要真实下单时，去掉 `--stop-before-checkout`。脚本会再次要求确认，然后只推进到支付宝手动支付页面。

## 文件说明

- `tools/kfc_guided_order.py`：主入口，负责登录、选店、选餐、加购、真实订单确认和支付宝 handoff。
- `tools/kfc_login_bootstrap.py`：单独初始化/刷新登录态。
- `tools/kfc_safe_probe.py`：只查门店和菜单，不触碰购物车或订单。
- `tools/kfc_order_status.py`：查询订单状态。
- `tools/kfc_purchase_history.py`：查看本地订单流水。
- `state/kfc_auth_state.json`：本地登录态，敏感文件，已忽略。
- `state/kfc_purchase_history.jsonl`：本地订单流水，敏感文件，已忽略。
- `runs/`：本地运行证据，默认忽略。

## 真实运行注意

如果第一次没有弹出登录页，通常是已有 Chrome 调试端口还开着。现在脚本会优先复用已打开的可调试 Chrome，并主动打开 KFC H5 登录页，避免“页面登录了但脚本没拿到 token”的问题。

如果支付宝页面打开后用户取消订单，状态查询仍然可以查到真实订单记录。取消后页面可能显示“订单已取消”，已支付金额按 KFC/支付宝实际规则退款。

## Versioning

This repository uses SemVer. The current version is recorded in `VERSION`, and release notes are maintained in `CHANGELOG.md`.
