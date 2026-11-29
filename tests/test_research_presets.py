from unittest.mock import Mock

import pytest

from backend import stock_research as research


@pytest.mark.parametrize(
    ("query", "symbol", "market"),
    [
        ("沪深300", "000300.SH", "cn"),
        ("000300", "000300.SH", "cn"),
        ("上证 50", "000016.SH", "cn"),
        ("000016", "000016.SH", "cn"),
        ("399006", "399006.SZ", "cn"),
        ("创业板指数", "399006.SZ", "cn"),
        ("SK 海力士", "SKHY", "us"),
        ("海力士", "SKHY", "us"),
        ("美光", "MU", "us"),
    ],
)
def test_local_preset_search_without_provider(monkeypatch, query, symbol, market):
    monkeypatch.setattr(research, "_smartbox_lookup", lambda *_a, **_kw: [])
    assert research.resolve_research_symbol(query) == (symbol, market)
    first, *_ = research.search_research_symbols(query)
    assert first["symbol"] == symbol
    assert first["market"] == market


def test_explicit_exchange_suffix_is_not_reassigned():
    assert research.resolve_research_symbol("000016.SZ") == ("000016.SZ", "cn")


def test_index_profile_skips_company_statement_lookup(monkeypatch, tmp_path):
    from backend.mcp_server import create_mcp_dispatcher
    from backend.public_snapshot import publish_generation

    q = {"price": 3200.0, "q_code": "sh000016"}
    chart = {"dates": ["2026-11-27"], "closes": [3200.0]}
    monkeypatch.setattr(research, "_fetch_cn_quote", lambda *_a, **_kw: q.copy())
    monkeypatch.setattr(research, "fetch_ifzq_kline", lambda *_a, **_kw: chart.copy())
    f10 = Mock()
    monkeypatch.setattr(research, "_fetch_cn_f10", f10)
    monkeypatch.setattr(research, "_fetch_hk_equity_profile", lambda *_a, **_kw: None)
    monkeypatch.setattr(research, "_fetch_crypto_profile", lambda *_a, **_kw: None)
    profiles = research.build_non_us_preset_profiles(risk_gate={"light": "GREEN"}, timeout=1)
    p = profiles["000016.SH"]
    assert (p["name_cn"], p["asset_type"], p["price"]) == ("上证50", "index", 3200.0)
    assert p["health"] is None
    assert p["quick_thesis"] is None
    assert p["chart"]["closes"] == [3200.0]
    assert not any(call.args[0] in research.A_SHARE_INDEX_NAMES for call in f10.call_args_list)

    publish_generation(tmp_path, {"stock_profiles": {"000016.SH": p}}, generation=1)
    dispatcher = create_mcp_dispatcher(store=None, base_dir=tmp_path)
    status, resp = dispatcher.dispatch_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "research_get", "arguments": {"symbol": "000016.SH"}}},
        role="READ_ONLY",
        actor_id="idx-test",
    )
    assert status == 200 and resp is not None
    mcp_prof = resp["result"]["structuredContent"]["profile"]
    assert mcp_prof["asset_type"] == "index"
    assert "health" not in mcp_prof
    assert "quick_thesis" not in mcp_prof
    assert "financials" not in mcp_prof
    assert "valuation" not in mcp_prof


def test_adr_keeps_quote_but_does_not_relabel_korean_financials(monkeypatch):
    f10 = Mock()
    monkeypatch.setattr(research, "_fetch_us_f10", f10)
    history = {"dates": ["2026-11-27"], "closes": [119.5], "candles": []}
    yahoo = research.merge_us_fallbacks("SKHY", {
        "chart": history, "ttm_revenue": 236_510_000_000_000, "eps_ttm": 265685,
        "pe_ttm": 3.9, "quarters": [{"period": "2026/Q9"}],
    }, {"price": 119.5})
    f10.assert_not_called()
    p = research.assemble_profile(
        "SKHY", yahoo, {"price": 119.5, "pe_ttm": 3.9, "eps_ttm": 19.46, "dividend_yield_pct": 0.01}
    )
    assert (p["symbol"], p["price"], p["currency"]) == ("SKHY", 119.5, "USD")
    assert p["overview"]["pe_ttm"] is None
    assert p["overview"]["eps_ttm"] is None
    assert p["overview"]["dividend_yield_fmt"] == "—"
    assert p["financials"]["ttm_revenue_fmt"] == "—"
    assert p["financials"]["quarters"] == []
