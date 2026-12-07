"""Regression tests for PR #10: author attribution, temporary wait-and-see, and frontend filter parity."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from backend.kol_stance import (
    KOL_STANCE_RULES_VERSION,
    aggregate_kol_stance_views,
    extract_kol_post_claims,
)
from backend.public_snapshot import project_public_state

ROOT = Path(__file__).resolve().parent.parent
APP_JS_PATH = ROOT / "web" / "app.js"
VALID_URL = "https://x.com/tester/status/2129999999999999901"
VALID_PUB = "2026-12-07T10:00+08:00"


def _run_extract(raw_text: str, *, category: str = "us-stocks", url: str = VALID_URL, published_at: str = VALID_PUB, time_precision: str = "minute") -> dict:
    return extract_kol_post_claims(
        raw_text=raw_text,
        handle="tester",
        published_at=published_at,
        time_precision=time_precision,
        url=url,
        category=category,
    )


def _eval_frontend_kol_stats(items: list[dict], *, keyword: str = "", topic: str = "all", server_summary: dict | None = None) -> dict:
    """Execute the real computeKolFilteredStats & renderKolTug from web/app.js in Node."""
    src = APP_JS_PATH.read_text(encoding="utf-8")
    start_marker = "  /* ---------- KOL 观点与历史胜率 ---------- */"
    end_marker = "  function kolScorecardsFiltered()"
    i0 = src.index(start_marker)
    i1 = src.index(end_marker, i0)
    # Extract computeKolFilteredStats & renderKolTug cleanly; renderKolTug lives right after renderKolTopicChips
    end_render_tug = src.index("  function renderKolTopicBars()", i0)
    kol_stats_block = src[i0:i1]
    tug_start = src.index("  function renderKolTug()", i0)
    kol_tug_block = src[tug_start:end_render_tug]

    payload = json.dumps(
        {
            "items": items,
            "keyword": keyword,
            "topic": topic,
            "serverSummary": server_summary,
        },
        ensure_ascii=False,
    )
    js_driver = f"""
const payload = {payload};
const appState = {{
  kol: {{ topic: payload.topic || "all", stance: "all", highWinOnly: false, keyword: payload.keyword || "" }},
  raw: {{ kol_digest: payload.items, kol_stance_summary: payload.serverSummary }}
}};
const dom = {{ kolTug: {{ innerHTML: "" }} }};
function state() {{ return appState.raw; }}
function arr(v) {{ return Array.isArray(v) ? v : []; }}
function toNum(v) {{
  if (v === null || v === undefined || v === "") return NaN;
  const n = Number(v);
  return Number.isFinite(n) ? n : NaN;
}}
function isBlank(v) {{
  return v === null || v === undefined || String(v).trim() === "";
}}
function escapeHtml(s) {{
  return String(s || "").replace(/[&<>"]/g, (c) => ({{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }}[c]));
}}
function isHighWinKol() {{ return false; }}
{kol_stats_block}
{kol_tug_block}
const filtered = kolFiltered(false);
const stats = computeKolFilteredStats(filtered);
renderKolTug();
console.log(JSON.stringify({{ filteredCount: filtered.length, stats, tugHtml: dom.kolTug.innerHTML }}));
"""
    proc = subprocess.run(
        ["node", "-e", js_driver],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def test_pr10_table_and_author_attribution_boundaries() -> None:
    """Verify PR #10 Section 1 table plus ZH/EN counterexamples."""
    # 1. Factual price tape report -> 未表态
    r1 = _run_extract("英伟达今天下跌了 5%，成交量放大。")
    assert r1["stance"] == "未表态" and r1["eligible_for_vote"] is False

    # 2. Third-party bear + author has not formed a judgment -> 未表态 (NOT 偏空!)
    r2 = _run_extract("有人看空 NVDA，但我还没形成判断。")
    assert r2["stance"] == "未表态"
    assert r2["eligible_for_vote"] is False
    assert all(op["status"] == "unexpressed" and op["eligible_for_vote"] is False for op in r2["opinions"])

    # 3. Deliberate temporary wait-and-see -> explicit 中性 & eligible
    r3 = _run_extract("我对 NVDA 暂时观望。")
    assert r3["stance"] == "中性"
    assert r3["stance_status"] == "neutral"
    assert r3["eligible_for_vote"] is True
    assert [(o["symbol"], o["horizon"], o["status"], o["eligible_for_vote"]) for o in r3["opinions"]] == [
        ("NVDA", "unspecified", "neutral", True)
    ]
    assert r3["opinions"][0]["post_id"] == "x:status:2129999999999999901"
    assert r3["opinions"][0]["url"] == VALID_URL
    assert r3["opinions"][0]["published_at"] == VALID_PUB
    assert "观望" in r3["opinions"][0]["evidence_quote"]

    # 4. Sustained wait-and-see -> explicit 中性
    r4 = _run_extract("我对 NVDA 保持观望。")
    assert r4["stance"] == "中性" and r4["eligible_for_vote"] is True

    # 5. Pure conditional -> 条件未满足, not voting, preserves condition_text
    r5 = _run_extract("如果英伟达财报不及预期，我就看空。")
    assert r5["stance"] == "条件未满足"
    assert r5["eligible_for_vote"] is False
    assert r5["opinions"][0]["status"] == "conditional"
    assert "如果英伟达财报不及预期" in r5["opinions"][0]["condition_text"]

    # 6. Multi-horizon opposites on same ticker -> 2 independent opinions, never merged to neutral
    r6 = _run_extract("我短线看空 NVDA，但长期看多 NVDA。")
    assert r6["stance"] == "短空·长多"
    assert r6["eligible_for_vote"] is True
    hz_map = {(o["symbol"], o["horizon"]): (o["status"], o["eligible_for_vote"]) for o in r6["opinions"]}
    assert hz_map == {("NVDA", "short"): ("bear", True), ("NVDA", "long"): ("bull", True)}

    # 7. Third-party bear explicitly endorsed by author -> author's 偏空 votes
    r7 = _run_extract("某机构看空 NVDA，我同意他们的判断。")
    assert r7["stance"] == "偏空"
    assert r7["eligible_for_vote"] is True
    assert any(o["symbol"] == "NVDA" and o["status"] == "bear" and o["eligible_for_vote"] is True for o in r7["opinions"])

    # 8. ZH same-sentence third-party quote + author's OPPOSITE stance -> author's 偏多 wins (not 待核实!)
    r8_zh = _run_extract("高盛看空 NVDA，但我坚定看多买入 NVDA。")
    assert r8_zh["stance"] == "偏多"
    assert r8_zh["eligible_for_vote"] is True
    assert r8_zh["opinions"][0]["status"] == "bull"

    # 9. EN same-sentence third-party quote + author's OPPOSITE stance
    r8_en = _run_extract("Goldman is bearish on $NVDA, but I am bullish and buying dips on $NVDA.")
    assert r8_en["stance"] == "偏多"
    assert r8_en["eligible_for_vote"] is True
    assert r8_en["opinions"][0]["status"] == "bull"

    # 10. Author disagrees without stating opposite price expectation -> 未表态
    r9 = _run_extract("某机构看空 NVDA，但我不同意他们的判断。")
    assert r9["stance"] == "未表态" and r9["eligible_for_vote"] is False

    # 11. English unformed judgment, temporary sidelines, third-party agreement
    r10_en = _run_extract("Some people are bearish on $NVDA, but I haven't formed a view yet.")
    assert r10_en["stance"] == "未表态" and r10_en["eligible_for_vote"] is False

    r11_en = _run_extract("Temporarily on the sidelines on $NVDA for now.")
    assert r11_en["stance"] == "中性" and r11_en["eligible_for_vote"] is True

    r12_en = _run_extract("Goldman is bearish on $NVDA and I agree with their call.")
    assert r12_en["stance"] == "偏空" and r12_en["eligible_for_vote"] is True

    # 12. Targetless wait-and-see counterexample (even under macro category!) -> 未表态
    for cat in ("us-stocks", "macro", "crypto"):
        r_no_sym = _run_extract("目前暂时观望，等下周再决定。", category=cat)
        assert r_no_sym["stance"] == "未表态"
        assert r_no_sym["eligible_for_vote"] is False

    # 13. Ambiguous / broken speaker attribution -> 待核实, preserves text, no vote
    r_ambig = _run_extract("「看空 $NVDA 目标下看」——（归属不明）")
    assert r_ambig["stance"] == "待核实"
    assert r_ambig["stance_status"] == "unverified"
    assert r_ambig["eligible_for_vote"] is False
    assert any("NVDA" in o["symbol"] and "归属不明" in o["evidence_quote"] for o in r_ambig["opinions"])

    # 14. Missing timestamp or missing URL never votes even on explicit temporary wait-and-see
    r_no_time = _run_extract("我对 NVDA 暂时观望。", published_at="", time_precision="missing")
    assert r_no_time["stance"] == "中性" and r_no_time["eligible_for_vote"] is False
    r_no_url = _run_extract("我对 NVDA 暂时观望。", url="")
    assert r_no_url["stance"] == "中性" and r_no_url["eligible_for_vote"] is False

    # 15. Round-2 Blocker fixes: single-clause endorsement, temporal/adverb third-party attribution, EN remain split, mixed conditional
    for agree_txt in (
        "我同意高盛看空 $NVDA 的判断。",
        "I agree with Goldman that $NVDA is bearish.",
        "I agree with Goldman's bearish call on $NVDA.",
    ):
        ra = _run_extract(agree_txt)
        assert ra["stance"] == "偏空" and ra["eligible_for_vote"] is True, f"Failed single-clause agree: {agree_txt} -> {ra}"

    for tp_txt in (
        "有人看空 NVDA，同时也有人看多 NVDA。",
        "今天有人看空 NVDA，但我还没形成判断。",
    ):
        rtp = _run_extract(tp_txt)
        assert rtp["stance"] == "未表态" and rtp["eligible_for_vote"] is False, f"Failed third-party opener: {tp_txt} -> {rtp}"

    r_today_tp = _run_extract("今天高盛看空 NVDA，但我坚定看多 NVDA。")
    assert r_today_tp["stance"] == "偏多" and r_today_tp["eligible_for_vote"] is True

    r_en_rem = _run_extract("Someone is bearish on $NVDA, and I remain bullish on $NVDA.")
    assert r_en_rem["stance"] == "偏多" and r_en_rem["eligible_for_vote"] is True

    r_mix_cond = _run_extract("如果英伟达财报不及预期，我就看空 $NVDA，但我目前看多买入 $AAPL。")
    assert {o["symbol"]: o["status"] for o in r_mix_cond["opinions"] if o["symbol"] in ("NVDA", "AAPL")} == {
        "NVDA": "conditional",
        "AAPL": "bull",
    }


def test_pr10_frontend_filter_stats_parity_provenance_dedup_and_bucket_guards() -> None:
    """Verify web/app.js computeKolFilteredStats & renderKolTug match backend rules_version kol-stance-v2."""
    c_nvda_a = {
        "handle": "AccountA",
        "name": "Account A",
        "group": "AI与美股",
        "topic": "AI算力与半导体",
        "stance": "偏多",
        "stance_label": "看多",
        "eligible_for_vote": True,
        "rules_version": KOL_STANCE_RULES_VERSION,
        "post_id": "x:status:2129999000001",
        "url": "https://x.com/AccountA/status/2129999000001",
        "published_at": "2026-12-07T09:00+08:00",
        "time_precision": "minute",
        "tickers": ["NVDA"],
        "headline": "[看多 NVDA] 产能继续扩张",
        "opinions": [
            {
                "symbol": "NVDA",
                "horizon": "unspecified",
                "horizon_label": "未定期限",
                "direction": "看多",
                "status": "bull",
                "eligible_for_vote": True,
                "evidence_quote": "Bullish NVDA capacity expansion.",
                "post_id": "x:status:2129999000001",
                "url": "https://x.com/AccountA/status/2129999000001",
                "published_at": "2026-12-07T09:00+08:00",
            }
        ],
    }
    # Second display account carrying the EXACT SAME post_id (reprint/translator)
    c_nvda_reprint = {
        **c_nvda_a,
        "handle": "TranslatorB",
        "name": "Translator B",
        "headline": "[看多 NVDA] 翻译转述：产能继续扩张",
        "opinions": [{**c_nvda_a["opinions"][0], "evidence_quote": "翻译转述 NVDA 产能扩张"}],
    }
    # Second genuinely independent author with a distinct post_id
    c_nvda_second_author = {
        **c_nvda_a,
        "handle": "IndepC",
        "name": "Independent C",
        "post_id": "x:status:2129999000002",
        "url": "https://x.com/IndepC/status/2129999000002",
        "published_at": "2026-12-07T10:30+08:00",
        "headline": "[看多 NVDA] 二次调研确认需求",
        "opinions": [
            {
                **c_nvda_a["opinions"][0],
                "evidence_quote": "Independent channel check confirms NVDA upside.",
                "post_id": "x:status:2129999000002",
                "url": "https://x.com/IndepC/status/2129999000002",
                "published_at": "2026-12-07T10:30+08:00",
            }
        ],
    }
    # Third genuinely independent author with a distinct post_id
    c_nvda_third_author = {
        **c_nvda_a,
        "handle": "IndepD",
        "name": "Independent D",
        "post_id": "x:status:2129999000003",
        "url": "https://x.com/IndepD/status/2129999000003",
        "published_at": "2026-12-07T11:00+08:00",
        "headline": "[看多 NVDA] 第三路看多预期",
        "opinions": [
            {
                **c_nvda_a["opinions"][0],
                "evidence_quote": "Strong NVDA demand outlook for 2027.",
                "post_id": "x:status:2129999000003",
                "url": "https://x.com/IndepD/status/2129999000003",
                "published_at": "2026-12-07T11:00+08:00",
            }
        ],
    }

    # 1. Two display handles with SAME post_id under keyword "NVDA" -> MUST count 1 vote (backend & frontend parity!)
    be_same = aggregate_kol_stance_views([c_nvda_a, c_nvda_reprint], target_symbol="NVDA")
    fe_same = _eval_frontend_kol_stats([c_nvda_a, c_nvda_reprint], keyword="NVDA")
    assert be_same["bull_count"] == 1 and be_same["effective_total"] == 1
    assert fe_same["stats"]["bull_count"] == 1
    assert fe_same["stats"]["effective_total"] == 1

    # Adding a genuinely independent 2nd author increases count to 2 (<3 sample threshold -> no proportion bar)
    fe_two = _eval_frontend_kol_stats([c_nvda_a, c_nvda_reprint, c_nvda_second_author], keyword="NVDA")
    assert fe_two["stats"]["bull_count"] == 2
    assert fe_two["stats"]["effective_total"] == 2
    assert "tug-bar" not in fe_two["tugHtml"]
    assert "有效样本不足，暂不定调" in fe_two["tugHtml"]

    # Adding 3rd independent author reaches >= 3 on single (symbol, horizon) -> shows ratio bar
    fe_three = _eval_frontend_kol_stats(
        [c_nvda_a, c_nvda_reprint, c_nvda_second_author, c_nvda_third_author],
        keyword="NVDA",
        server_summary={"rules_version": KOL_STANCE_RULES_VERSION, "ratio_enabled": True},
    )
    assert fe_three["stats"]["bull_count"] == 3
    assert "tug-bar" in fe_three["tugHtml"]

    # Ratio rollback gate: ratio_enabled=false suppresses proportion bar even when >= 3
    fe_ratio_off = _eval_frontend_kol_stats(
        [c_nvda_a, c_nvda_second_author, c_nvda_third_author],
        keyword="NVDA",
        server_summary={"rules_version": KOL_STANCE_RULES_VERSION, "ratio_enabled": False},
    )
    assert fe_ratio_off["stats"]["bull_count"] == 3
    assert "tug-bar" not in fe_ratio_off["tugHtml"]

    # Same-quote reprint WITHOUT matching post_id also collapses to 1 vote
    c_nvda_quote_reprint = {
        **c_nvda_a,
        "handle": "RepostC",
        "post_id": "x:status:2129999000999",
        "url": "https://x.com/RepostC/status/2129999000999",
        "opinions": [{**c_nvda_a["opinions"][0], "post_id": "x:status:2129999000999", "url": "https://x.com/RepostC/status/2129999000999"}],
    }
    fe_quote_dup = _eval_frontend_kol_stats([c_nvda_a, c_nvda_quote_reprint], keyword="NVDA")
    assert fe_quote_dup["stats"]["bull_count"] == 1
    assert fe_quote_dup["stats"]["duplicate_collapsed_count"] == 1

    # 2. Keyword hitting multiple symbols/horizons -> parallel buckets, NEVER combined into one single bar
    c_multi = {
        **c_nvda_a,
        "handle": "MacroPro",
        "post_id": "x:status:2129999000010",
        "url": "https://x.com/MacroPro/status/2129999000010",
        "headline": "[多标的分化] 看多 NVDA、看空 GOOG",
        "tickers": ["NVDA", "GOOG"],
        "opinions": [
            {**c_nvda_a["opinions"][0], "evidence_quote": "Short-term bullish setup on NVDA breakout.", "post_id": "x:status:2129999000010", "url": "https://x.com/MacroPro/status/2129999000010", "symbol": "NVDA", "horizon": "short", "horizon_label": "短期", "status": "bull", "direction": "看多"},
            {**c_nvda_a["opinions"][0], "evidence_quote": "Long-term bearish valuation risk on GOOG.", "post_id": "x:status:2129999000010", "url": "https://x.com/MacroPro/status/2129999000010", "symbol": "GOOG", "horizon": "long", "horizon_label": "长期", "status": "bear", "direction": "看空"},
        ],
    }
    fe_multi = _eval_frontend_kol_stats([c_nvda_a, c_nvda_second_author, c_multi], keyword="NVDA")
    assert len(fe_multi["stats"]["by_symbol_horizon"]) >= 3
    assert fe_multi["stats"]["effective_total"] == 4
    assert "tug-sector-row" in fe_multi["tugHtml"]
    assert "tug-bar" not in fe_multi["tugHtml"]
    assert "不合并单一结论" in fe_multi["tugHtml"]

    # 3. Default overview, filtered view, and public snapshot consistently separate 中性 / 未表态 / 条件未满足 / 待核实
    pub = project_public_state(
        {
            "kol_digest": [
                _run_extract("我对 NVDA 暂时观望。"),
                _run_extract("有人看空 NVDA，但我还没形成判断。"),
                _run_extract("如果英伟达财报不及预期，我就看空。"),
                _run_extract("「看空 $NVDA」——（归属不明）"),
            ]
        }
    )
    kss = pub["kol_stance_summary"]
    assert kss["neutral_count"] == 1
    assert kss["effective_total"] == 1
    assert kss["unexpressed_count"] == 1
    assert kss["conditional_count"] == 1
    assert kss["unverified_count"] == 1

    # 4. Empty-opinions 待核实 stays unverified_count (never unexpressed_count), overview obeys ratio_enabled=false & >=3 gate,
    # and backend target_symbol never merges multi-horizon buckets into one verdict
    trunc_unver = _run_extract("短")
    assert trunc_unver["stance"] == "待核实" and trunc_unver["opinions"] == []
    fe_trunc = _eval_frontend_kol_stats([trunc_unver], keyword="")
    assert fe_trunc["stats"]["unverified_count"] == 1 and fe_trunc["stats"]["unexpressed_count"] == 0

    fe_overview_off = _eval_frontend_kol_stats(
        [c_nvda_a],
        keyword="",
        server_summary={
            "rules_version": KOL_STANCE_RULES_VERSION,
            "ratio_enabled": False,
            "bull_count": 1,
            "bear_count": 0,
            "neutral_count": 0,
            "effective_total": 1,
            "unexpressed_count": 0,
            "unverified_count": 0,
            "conditional_count": 0,
            "missing_source_or_time_count": 0,
            "by_sector": {"AI与美股": {"bull": 1, "bear": 0, "neutral": 0, "effective_total": 1}},
        },
    )
    assert "tug-bar" not in fe_overview_off["tugHtml"]

    c_nvda_short = {**c_nvda_a, "handle": "S1", "post_id": "x:status:2129999000101", "opinions": [{**c_nvda_a["opinions"][0], "horizon": "short", "status": "bull", "post_id": "x:status:2129999000101"}]}
    c_nvda_long = {**c_nvda_a, "handle": "L1", "post_id": "x:status:2129999000102", "opinions": [{**c_nvda_a["opinions"][0], "evidence_quote": "Long-term bear valuation risk on NVDA.", "horizon": "long", "status": "bear", "post_id": "x:status:2129999000102"}]}
    c_nvda_unsp = {**c_nvda_a, "handle": "U1", "post_id": "x:status:2129999000103", "opinions": [{**c_nvda_a["opinions"][0], "evidence_quote": "Unspec bull NVDA setup.", "horizon": "unspecified", "status": "bull", "post_id": "x:status:2129999000103"}]}
    be_mh = aggregate_kol_stance_views([c_nvda_short, c_nvda_long, c_nvda_unsp], target_symbol="NVDA")
    assert "并列" in be_mh["verdict"]
