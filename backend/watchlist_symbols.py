"""Offline symbol and daily close rules for explicit watchlist subscriptions."""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any


_SECTORS = frozenset({
    "美股AI与科技", "港股科技", "科创·半导体", "国产大模型", "半导体", "算力芯片",
    "高股息", "加密", "宏观", "美股", "A股", "港股", "AI",
})
_AMBIGUOUS = frozenset({"阿里", "阿里巴巴", "智谱", "ZHIPU", "GLM", "平安", "比亚迪", "黄金"})
_CRYPTO = frozenset({"BTC", "ETH", "SOL", "BNB", "DOGE", "XRP", "ADA", "AVAX"})
_MACRO = frozenset({"GOLD", "SP500", "WTI", "DOLLAR"})
_ALIASES = {
    "腾讯": "00700.HK", "腾讯控股": "00700.HK",
    "小米": "01810.HK", "小米集团": "01810.HK", "小米集团-W": "01810.HK",
    "美团": "03690.HK", "美团-W": "03690.HK",
    "贵州茅台": "600519.SH", "茅台": "600519.SH",
    "长鑫科技": "688825.SH", "长鑫": "688825.SH", "宁德时代": "300750.SZ",
    "特斯拉": "TSLA", "TESLA": "TSLA", "英伟达": "NVDA", "NVIDIA": "NVDA",
    "苹果": "AAPL", "微软": "MSFT", "谷歌": "GOOG", "亚马逊": "AMZN",
    "台积电": "TSM", "TSMC": "TSM", "美光": "MU", "博通": "AVGO",
    "超威半导体": "AMD", "纳指100": "QQQ", "标普500": "SPY", "比特币": "BTC",
    "SPOT:GOLD": "GOLD", "XAUUSD": "GOLD",
}
_US_TICKER = r"[A-Z]{1,5}(?:\.[A-Z])?"


def normalize_watchlist_entry(
    raw: Any, *, declared_contract_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    def reject(reason: str) -> dict[str, Any]:
        return {"status": "rejected", "raw": str(raw or ""), "reason": reason}

    def resolved(symbol: str, market: str, *aliases: str) -> dict[str, Any]:
        return {
            "status": "resolved", "raw": raw, "canonical_symbol": symbol,
            "market": market, "signal_symbols": (symbol, *aliases),
        }

    if not isinstance(raw, str) or not raw.strip():
        return reject("invalid_entry")
    entry = raw.strip().upper()
    if entry in _SECTORS:
        return reject("sector_only")
    if entry.removeprefix("US:") in _AMBIGUOUS:
        return reject("ambiguous_symbol")
    if entry.endswith(("-PERP", "-SWAP", "USDT")):
        if entry not in (declared_contract_map or {}):
            return reject("undeclared_derivative")
        target = normalize_watchlist_entry(declared_contract_map[entry])
        if target["status"] == "resolved":
            return {**target, "raw": raw}
        return reject("undeclared_derivative")

    entry = _ALIASES.get(entry, entry)
    hk = re.fullmatch(r"(?:HK:([0-9]{1,5})|([0-9]{1,5})\.HK)", entry)
    if hk:
        code = int(hk[1] or hk[2])
        symbol, alternate = f"{code:05d}.HK", f"{code:04d}.HK"
        if alternate != symbol:
            return resolved(symbol, "hk", alternate)
        return resolved(symbol, "hk")
    cn = re.fullmatch(r"(?:([0-9]{6})\.(SH|SZ|BJ)|(SH|SZ|BJ)([0-9]{6}))", entry)
    if cn:
        return resolved(f"{cn[1] or cn[4]}.{cn[2] or cn[3]}", "cn")
    if re.fullmatch(r"[0356][0-9]{5}", entry):
        exchange = "SH" if entry[0] in "56" else "SZ"
        return resolved(f"{entry}.{exchange}", "cn")

    coin = entry.removeprefix("CRYPTO:") if entry.startswith("CRYPTO:") else entry.removesuffix("-USD")
    if coin in _CRYPTO:
        return resolved(coin, "crypto")
    if entry == "SP500":
        return resolved(entry, "macro", "SPY")
    if entry in _MACRO:
        return resolved(entry, "macro")

    ticker = entry.removeprefix("US:")
    if ticker == "SPY":
        return resolved(ticker, "us", "SP500")
    if re.fullmatch(_US_TICKER, ticker) and ticker not in _CRYPTO | _MACRO:
        return resolved(ticker, "us")
    return reject("invalid_entry")


def bar_close_bjt_iso(symbol: str, signal_date: str, market: str = "") -> str:
    day = date.fromisoformat(signal_date)
    if market == "cn" or symbol.endswith((".SH", ".SZ", ".BJ")):
        return f"{day}T15:00:00+08:00"
    if market == "hk" or symbol.endswith(".HK"):
        return f"{day}T16:00:00+08:00"
    hour = "08" if market == "crypto" or symbol in _CRYPTO else "05"
    return f"{day + timedelta(days=1)}T{hour}:00:00+08:00"
