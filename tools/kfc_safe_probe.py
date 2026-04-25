#!/usr/bin/env python3
"""Safe KFC China H5 preorder probe.

This script only calls non-purchasing endpoints:
- H5 home/config assets
- store search
- preorder session initialization
- menu list
- menu detail

It deliberately does not call cart, order, cashier, or payment endpoints.
"""

from __future__ import annotations

import argparse
import ast
import base64
import datetime as dt
import hashlib
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import requests


BASE_URL = "https://order.kfc.com.cn"
HOME_PATH = "/preorder-taro/home"
SAFE_POST_APIS = {
    "/preorder-portal/api/v2/store/searchByCityCodeAndKeyword",
    "/preorder-portal/api/v2/init/combine/preorder",
    "/preorder-portal/api/v2/menu/list",
    "/preorder-portal/api/v2/menu/detail",
}
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
FALLBACK_KBS_KEY = "kbwapzJAAUs1g2od"
FALLBACK_KBS_SECRET = "fegFLVMJJ88If2hp"
FALLBACK_FVERSION = "251029"


class UnsafeEndpointError(ValueError):
    pass


@dataclass
class H5Config:
    build_version: str
    api_fversion: str
    kbs_key: str
    kbs_secret: str
    app_js_url: str


def compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def next_booking_ms(date_text: str | None, time_text: str, timezone: str) -> int:
    tz = dt.datetime.now(dt.timezone.utc).astimezone().tzinfo
    if timezone != "local":
        try:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(timezone)
        except Exception as exc:
            raise SystemExit(f"invalid timezone {timezone!r}: {exc}") from exc

    hour, minute = [int(part) for part in time_text.split(":", 1)]
    now = dt.datetime.now(tz)
    if date_text:
        year, month, day = [int(part) for part in date_text.split("-", 2)]
        target = dt.datetime(year, month, day, hour, minute, tzinfo=tz)
    else:
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += dt.timedelta(days=1)
    return int(target.timestamp() * 1000)


def extract_js_path(home_html: str) -> str:
    matches = re.findall(r'src="([^"]*/preorder-taro/js/app\.[^"]+\.js)"', home_html)
    if matches:
        return matches[-1]
    matches = re.findall(r'src="([^"]*js/app\.[^"]+\.js)"', home_html)
    if matches:
        return "/preorder-taro/" + matches[-1].lstrip("/")
    raise ValueError("app js path not found")


def extract_build_version(home_html: str) -> str:
    match = re.search(r'buildVersion:\s*"([^"]+)"', home_html)
    return match.group(1) if match else ""


def extract_json_array_literal(text: str, key: str) -> Any | None:
    marker = f'"{key}":['
    index = text.find(marker)
    if index < 0:
        return None
    start = index + len(f'"{key}":')
    depth = 0
    in_string = False
    escaped = False
    for pos in range(start, len(text)):
        char = text[pos]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    return ast.literal_eval(text[start : pos + 1])
    return None


def decode_obfuscated_config(text: str, key: str) -> Any | None:
    value = extract_json_array_literal(text, key)
    if value is None:
        return None
    if value and isinstance(value[0], str):
        payload = "".join(value).replace("$", "=")
        return json.loads(base64.b64decode(payload))
    return value


class KfcSafeProbe:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.user_agent = DEFAULT_USER_AGENT
        self.device_id = str(uuid.uuid4()).replace("-", "")
        self.config: H5Config | None = None

    def fetch_h5_config(self) -> H5Config:
        home = self.session.get(
            urljoin(BASE_URL, HOME_PATH),
            headers={"user-agent": self.user_agent},
            timeout=20,
        )
        home.raise_for_status()
        home_html = home.text
        app_path = extract_js_path(home_html)
        app_url = urljoin(BASE_URL, app_path)
        app = self.session.get(app_url, headers={"user-agent": self.user_agent}, timeout=30)
        app.raise_for_status()
        app_text = app.text

        kbs_key = FALLBACK_KBS_KEY
        kbs_secret = FALLBACK_KBS_SECRET
        kbs_info = decode_obfuscated_config(app_text, "kbsInfo")
        if isinstance(kbs_info, list):
            kbs_map = {name: value for name, value in kbs_info if isinstance(value, dict)}
            web_kbs = kbs_map.get("kfc.WEB") or {}
            kbs_key = web_kbs.get("client_key") or kbs_key
            kbs_secret = web_kbs.get("client_sec") or kbs_secret

        api_fversion = FALLBACK_FVERSION
        api_versions = decode_obfuscated_config(app_text, "apiFVersion")
        if isinstance(api_versions, list):
            version_map = dict(api_versions)
            api_fversion = version_map.get("kfc") or api_fversion

        self.config = H5Config(
            build_version=extract_build_version(home_html),
            api_fversion=api_fversion,
            kbs_key=kbs_key,
            kbs_secret=kbs_secret,
            app_js_url=app_url,
        )
        return self.config

    @property
    def route_cell(self) -> str:
        route_cells = [
            cookie.value
            for cookie in self.session.cookies
            if cookie.name == "route-cell"
            and ("kfc.com.cn" in (cookie.domain or "") or "yumchina.com" in (cookie.domain or ""))
        ]
        if route_cells:
            return route_cells[-1]
        for cookie in self.session.cookies:
            if cookie.name == "route-cell" and cookie.value:
                return cookie.value
        return "yumc4"

    def common_params(
        self,
        *,
        channel_name: str = "Mobile Web",
        channel_id: str = "13",
        portal_type: str = "WAP",
    ) -> dict[str, Any]:
        config = self.config or self.fetch_h5_config()
        return {
            "portalType": portal_type,
            "channelName": channel_name,
            "channelId": channel_id,
            "brand": "KFC_PRE",
            "business": "preorder",
            "deviceId": self.device_id,
            "clientVersion": config.build_version or "20260128_152",
            "fversion": config.api_fversion,
            "versionNum": "5",
            "env": "qcpil",
        }

    def headers(
        self,
        api: str,
        raw_body: str,
        sign: bool = True,
        *,
        route_channel: str = "Mobile Web",
    ) -> dict[str, str]:
        headers = {
            "user-agent": self.user_agent,
            "accept": "*/*",
            "content-type": "application/json",
            "origin": BASE_URL,
            "referer": urljoin(BASE_URL, HOME_PATH),
            "x-yumc-client-deviceid": self.device_id,
            "x-yumc-route-cell": self.route_cell,
            "x-yumc-route-channel": route_channel,
            "x-yumc-route-usercode": "",
            "sysbrand": "kfc",
            "syschannel": "preorder",
        }
        if sign:
            config = self.config or self.fetch_h5_config()
            now = str(int(time.time() * 1000))
            sig_src = f"{config.kbs_key}\t{config.kbs_secret}\t{now}\t{api}\t\t{raw_body}"
            signature = hashlib.md5(sig_src.encode()).hexdigest()
            headers.update(
                {
                    "kbck": config.kbs_key,
                    "kbcts": now,
                    "kbsv": signature,
                    "rcsav": "",
                    "rcsbcid": "unique-test-" + self.device_id[:16],
                    "rcsdcid": "unique-test-" + self.device_id[:16],
                }
            )
        return headers

    def post(self, api: str, body: dict[str, Any], sign: bool = True) -> dict[str, Any]:
        if api not in SAFE_POST_APIS:
            raise UnsafeEndpointError(f"refusing unsafe endpoint: {api}")
        payload = {**self.common_params(), **body}
        raw = compact_json(payload)
        response = self.session.post(
            urljoin(BASE_URL, api),
            cookies=self.session.cookies,
            headers=self.headers(api, raw, sign=sign),
            data=raw.encode(),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def search_stores(self, keyword: str, gb_city_code: str) -> list[dict[str, Any]]:
        result = self.post(
            "/preorder-portal/api/v2/store/searchByCityCodeAndKeyword",
            {
                "keyword": keyword,
                "gbCityCode": gb_city_code,
                "pageNum": 1,
                "pageSize": 20,
                "mylat": "",
                "mylng": "",
                "mylatPhone": "",
                "mylngPhone": "",
            },
        )
        return result.get("data", {}).get("stores") or []

    def init_preorder(self, store_code: str, booking_ms: int) -> str:
        result = self.post(
            "/preorder-portal/api/v2/init/combine/preorder",
            {
                "body": {"geoLocation": {}},
                "storeCodeParent": store_code,
                "storeCodeCurrent": store_code,
                "bookingDate": booking_ms,
            },
            sign=False,
        )
        return result["data"]["sessionId"]

    def menu_list(self, session_id: str, store: dict[str, Any], booking_ms: int) -> dict[str, Any]:
        result = self.post(
            "/preorder-portal/api/v2/menu/list",
            {
                "sessionId": session_id,
                "store": store,
                "timeA": booking_ms,
                "callScene": "parallel",
                "curTime": int(time.time() * 1000),
            },
        )
        return result.get("data") or {}

    def menu_detail(self, session_id: str, link_id: str) -> dict[str, Any]:
        result = self.post(
            "/preorder-portal/api/v2/menu/detail",
            {"sessionId": session_id, "linkId": link_id, "descNeed": True},
        )
        return result.get("data") or {}


def collect_menu_items(menu_data: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    def walk(value: Any, section: str = "") -> None:
        if isinstance(value, dict):
            current_section = value.get("classNameCn") or section
            name = value.get("nameCn") or value.get("showNameCn") or value.get("abbrDesc")
            if value.get("linkId") and name:
                item = dict(value)
                item["_section"] = current_section
                items.append(item)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    walk(child, current_section)
        elif isinstance(value, list):
            for child in value:
                walk(child, section)

    walk(menu_data)
    return items


def summarize_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "section": item.get("_section"),
        "name": item.get("nameCn") or item.get("showNameCn") or item.get("abbrDesc"),
        "showName": item.get("showNameCn"),
        "linkId": item.get("linkId"),
        "menuFlag": item.get("menuFlag"),
        "price": item.get("apiPrice") or item.get("price"),
        "disabledStatus": item.get("disabledStatus"),
        "minQty": item.get("minQty"),
        "maxQty": item.get("maxQty"),
        "desc": (item.get("descCn") or item.get("abbrDesc") or "")[:160],
    }


def summarize_detail_variants(detail: dict[str, Any]) -> list[dict[str, Any]]:
    variants: list[dict[str, Any]] = []
    for group in detail.get("groupRoundList") or []:
        for item in group.get("groupItemList") or []:
            variants.append(
                {
                    "name": item.get("nameCn"),
                    "showName": item.get("showNameCn"),
                    "linkId": item.get("linkId"),
                    "menuFlag": item.get("menuFlag"),
                    "price": item.get("price"),
                    "disabledStatus": item.get("disabledStatus"),
                    "base": (item.get("base") or {}).get("descCn"),
                    "defaultSelected": item.get("defaultSelected"),
                    "condiments": [
                        {
                            "roundName": round_data.get("roundNameCn"),
                            "minItemCount": round_data.get("minItemCount"),
                            "itemCount": round_data.get("itemCount"),
                            "items": [
                                {
                                    "name": condiment.get("nameCn"),
                                    "linkId": condiment.get("linkId"),
                                    "price": condiment.get("price"),
                                    "defaultSelected": condiment.get("defaultSelected"),
                                }
                                for condiment in round_data.get("condimentItemList") or []
                            ],
                        }
                        for round_data in item.get("condimentRoundList") or []
                    ],
                }
            )
    return variants


def select_store(stores: list[dict[str, Any]], keyword: str) -> dict[str, Any] | None:
    if not stores:
        return None
    normalized = keyword.replace("店", "").replace("餐厅", "")
    for store in stores:
        name = store.get("storename") or ""
        address = store.get("address") or ""
        if normalized and (normalized in name or normalized in address):
            return store
    return stores[0]


def main() -> int:
    parser = argparse.ArgumentParser(description="Safe KFC China H5 store/menu probe")
    parser.add_argument("--store-keyword", default="人民广场")
    parser.add_argument("--gb-city-code", default="310100")
    parser.add_argument("--store-code", default="")
    parser.add_argument("--product-query", default="拿铁")
    parser.add_argument("--date", default="")
    parser.add_argument("--time", default="10:30")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--json", action="store_true", help="emit compact JSON only")
    args = parser.parse_args()

    booking_ms = next_booking_ms(args.date or None, args.time, args.timezone)
    probe = KfcSafeProbe()
    config = probe.fetch_h5_config()

    stores = probe.search_stores(args.store_keyword, args.gb_city_code) if args.store_keyword else []
    store = select_store(stores, args.store_keyword)
    if args.store_code:
        candidates = [item for item in stores if item.get("storecode") == args.store_code]
        store = candidates[0] if candidates else {"storecode": args.store_code, "storeCode": args.store_code}
    if not store:
        raise SystemExit(f"no store found for keyword {args.store_keyword!r}")

    store_code = store.get("storecode") or store.get("storeCode")
    session_id = probe.init_preorder(store_code, booking_ms)
    menu_data = probe.menu_list(session_id, store, booking_ms)
    items = collect_menu_items(menu_data)
    matches = [
        summarize_item(item)
        for item in items
        if args.product_query.lower() in compact_json(item).lower()
    ]

    detail = {}
    variants: list[dict[str, Any]] = []
    if matches:
        parent = next((item for item in matches if item.get("name") == args.product_query), matches[0])
        detail = probe.menu_detail(session_id, parent["linkId"])
        variants = summarize_detail_variants(detail)

    output = {
        "safeMode": True,
        "calledOnlySafeEndpoints": sorted(SAFE_POST_APIS),
        "h5Config": {
            "buildVersion": config.build_version,
            "apiFVersion": config.api_fversion,
            "kbsKeyMatchesKnownProject": config.kbs_key == FALLBACK_KBS_KEY,
            "appJsUrl": config.app_js_url,
        },
        "bookingMs": booking_ms,
        "storeSearch": {
            "keyword": args.store_keyword,
            "gbCityCode": args.gb_city_code,
            "count": len(stores),
            "stores": [
                {
                    "storecode": item.get("storecode"),
                    "storename": item.get("storename"),
                    "address": item.get("address"),
                    "status": item.get("status"),
                    "starttime": item.get("starttime"),
                    "endtime": item.get("endtime"),
                    "gbCityCode": item.get("gbCityCode"),
                }
                for item in stores[:10]
            ],
        },
        "selectedStore": {
            "storecode": store.get("storecode") or store.get("storeCode"),
            "storename": store.get("storename"),
            "address": store.get("address"),
            "status": store.get("status"),
            "starttime": store.get("starttime"),
            "endtime": store.get("endtime"),
        },
        "menu": {
            "totalItems": len(items),
            "query": args.product_query,
            "matches": matches[:30],
            "variants": variants,
        },
    }

    if args.json:
        print(compact_json(output))
    else:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UnsafeEndpointError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc
