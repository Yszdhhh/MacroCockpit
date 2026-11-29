from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend import stock_research


def _response(data):
    return SimpleNamespace(status_code=200, json=lambda: data)


def _timestamp(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


def test_yahoo_aligns_ohlc_with_exchange_date_and_does_not_use_adjclose():
    payload = {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": "America/New_York"},
        "timestamp": [_timestamp(f"2026-11-{d}T01:00:00") for d in (18, 19, 20, 21)],
        "indicators": {
            "quote": [{"open": [10, 13, 12], "high": [12, 15, 14, 16],
                       "low": [9, 12, 11, 13], "close": [11, None, 13, 15]}],
            "adjclose": [{"adjclose": [8, None, 10, 12]}],
        },
    }]}}
    session = SimpleNamespace(get=lambda *args, **kwargs: _response(payload))
    raw = stock_research.fetch_yahoo_one("AAPL", session, "")
    chart = stock_research.assemble_profile("AAPL", raw, {"price": 15})["chart"]
    assert (chart["source"], chart["basis"]) == ("yahoo", "quote")
    assert chart["dates"] == ["2026-11-17", "2026-11-19", "2026-11-20"]
    assert chart["closes"] == [11, 13, 15]
    assert chart["candles"] == [
        {"date": "2026-11-17", "open": 10, "high": 12, "low": 9, "close": 11},
        {"date": "2026-11-19", "open": 12, "high": 14, "low": 11, "close": 13},
    ]


@pytest.mark.parametrize(("symbol", "code", "key", "basis"), [
    ("600519.SH", "sh600519", "qfqday", "qfq"),
    ("02513.HK", "hk02513", "day", "raw"),
    ("MU", "usMU", "qfqday", "qfq"),
])
def test_tencent_maps_columns_and_keeps_source_basis(monkeypatch, symbol, code, key, basis):
    rows = [
        ["2026-11-18", "10.111", "11.222", "12.333", "9.444"],
        ["2026-11-19", "10", "11", "9", "8"],  # close exceeds high: line only
        ["2026-11-20", "10", None, "12", "9"],  # omit entirely
        ["2026-11-21", "12", "11", "13", "10"],
    ]
    monkeypatch.setattr(stock_research, "requests", SimpleNamespace(
        get=lambda *args, **kwargs: _response({"data": {code: {key: rows}}})
    ))
    raw = stock_research.fetch_ifzq_kline(code, is_us=code.startswith("us"))
    profile = stock_research.assemble_profile(symbol, {"chart": raw}, {"price": 11})
    assert profile["chart"]["basis"] == basis
    assert profile["chart"]["source"] == "tencent"
    assert profile["chart"]["closes"] == [11.222, 11, 11]
    assert profile["chart"]["candles"][0] == {
        "date": "2026-11-18", "open": 10.111, "high": 12.333, "low": 9.444, "close": 11.222
    }
    assert [bar["date"] for bar in profile["chart"]["candles"]] == ["2026-11-18", "2026-11-21"]


def test_legacy_closes_stay_aligned_without_inventing_candles():
    profile = stock_research.assemble_profile("AAPL", {"chart": {
        "dates": ["2026-11-17", "2026-11-18", "2026-11-19"],
        "closes": [10, None, 12],
    }}, {"price": 12})
    chart = profile["chart"]
    assert chart["dates"] == ["2026-11-17", "2026-11-19"]
    assert chart["closes"] == [10, 12]
    assert "candles" not in chart


def test_tencent_52w_bounds_ignore_discarded_and_corrupt_ohlc_rows(monkeypatch):
    rows = [
        ["2026-11-18", "10", "11", "12", "9"],
        ["2026-11-19", "10", "11", "999", "9999"],  # corrupt OHLC (low > high), close=11 kept as line-only
        ["2026-11-20", "10", None, "888", "0.01"],  # discarded close=None row
    ]
    monkeypatch.setattr(stock_research, "requests", SimpleNamespace(
        get=lambda *args, **kwargs: _response({"data": {"usAAPL": {"qfqday": rows}}})
    ))
    raw = stock_research.fetch_ifzq_kline("usAAPL", is_us=True)
    assert raw["high_52w"] == 12
    assert raw["low_52w"] == 9


def test_yahoo_zoneinfo_missing_falls_back_cleanly_on_windows_without_tzdata(monkeypatch):
    def _raise_tz(_name):
        raise stock_research.ZoneInfoNotFoundError("No time zone found")

    monkeypatch.setattr(stock_research, "ZoneInfo", _raise_tz)
    payload = {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": "America/New_York"},
        "timestamp": [_timestamp("2026-11-18T01:00:00"), _timestamp("2026-07-15T01:00:00")],
        "indicators": {"quote": [{"open": [10, 20], "high": [12, 22], "low": [9, 19], "close": [11, 21]}]},
    }]}}
    session = SimpleNamespace(get=lambda *args, **kwargs: _response(payload))
    raw = stock_research.fetch_yahoo_one("AAPL", session, "")
    assert raw["chart"]["dates"] == ["2026-07-14", "2026-11-17"]


def test_legacy_pre_candle_yahoo_cache_auto_upgrades_via_fallback(monkeypatch):
    legacy_yahoo = {
        "chart": {"dates": ["2026-11-18"], "closes": [150.0]},
        "rev_growth": 0.12,
    }
    monkeypatch.setattr(stock_research, "fetch_ifzq_kline", lambda *args, **kwargs: {
        "dates": ["2026-11-18"],
        "closes": [150.0],
        "candles": [{"date": "2026-11-18", "open": 148.0, "high": 152.0, "low": 147.0, "close": 150.0}],
        "source": "tencent",
        "basis": "qfq",
    })
    upgraded = stock_research.merge_us_fallbacks("MU", legacy_yahoo, {"gtimg_kline_sym": "MU.OQ"})
    assert len(upgraded["chart"]["candles"]) == 1
    assert upgraded["chart"]["candles"][0]["close"] == 150.0
