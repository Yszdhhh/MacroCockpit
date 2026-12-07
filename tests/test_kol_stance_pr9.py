"""Comprehensive regression suite for PR #9: KOL evidence-based stance labels, provenance dedup, and backtest maturity."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import kol_intel_engine as engine
from backend import market_synthesis
from backend import mobile_push
from backend.calendar_events import us_eastern_to_utc
from backend.kol_stance import (
    KOL_BACKTEST_RULES_VERSION,
    KOL_STANCE_RULES_VERSION,
    aggregate_kol_stance_views,
    evaluate_kol_stance_benchmark,
    extract_kol_post_claims,
)
from backend.public_snapshot import project_public_state

BJT = timezone(timedelta(hours=8))
BENCHMARK_PATH = Path(__file__).resolve().parent / "fixtures" / "kol_stance_frozen_benchmark.json"


def _write_raw_note(root: Path, subdir: str, fname: str, content: str, *, mtime_ts: float) -> Path:
    folder = root / subdir
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / fname
    p.write_text(content, encoding="utf-8")
    os.utime(p, (mtime_ts, mtime_ts))
    return p


def test_five_public_mislabeled_cases_and_boundary_fixtures() -> None:
    """Verify the 5 real mislabeled snapshot cases in docs/KOL_STANCE_LABEL_REVIEW.md plus core boundary classes."""
    # 1. Herman Jin: retrospective recall of September stage remark without current reaffirmation -> 未表态, no vote
    c1 = extract_kol_post_claims(
        raw_text="RT @ShanghaoJin: @u1 @u2 不是我腹黑 当我在台上说：所有币ex BTC全归零，BTC一起拖累的时候，真的差点被嘘下台 这还是熊市今年9月啊，我当时就觉得这些人完蛋了",
        handle="ShanghaoJin",
        published_at="2026-12-05T01:25+08:00",
        time_precision="minute",
        url="https://x.com/ShanghaoJin/status/2129024315517788275",
    )
    assert c1["stance"] == "未表态" and c1["eligible_for_vote"] is False

    # 2. Mark Minervini: cybersecurity & custody risk discussion -> 未表态, no vote
    c2 = extract_kol_post_claims(
        raw_text=(
            "Almost overnight, the cybersecurity game has changed. AI has empowered bad actors to exploit vulnerabilities. "
            "Purely digital stores of wealth, such as Bitcoin, carry unique risks when custody arrangements lack adequate safeguards."
        ),
        handle="markminervini",
        published_at="2026-12-03T15:13+08:00",
        time_precision="minute",
        url="https://x.com/markminervini/status/2128508033198149636",
    )
    assert c2["stance"] == "未表态" and c2["eligible_for_vote"] is False

    # 3. Jim Bianco: factual past BTC drawdown report -> 未表态, no vote
    c3 = extract_kol_post_claims(
        raw_text=(
            "It has been 48 hours since the encryption warning (repost). In that time period, $BTC is down nearly 30%. "
            "It traded under $42k a few minutes ago. The all-time high was $126k in Oct 2025 (-67%)."
        ),
        handle="biancoresearch",
        published_at="2026-12-05T00:42+08:00",
        time_precision="minute",
        url="https://x.com/biancoresearch/status/2129013523573608841",
    )
    assert c3["stance"] == "未表态" and c3["eligible_for_vote"] is False

    # 4. cyrilxuq: explicit recommendation to buy Google stock -> GOOG bullish (long horizon), never leaks to other AI stocks
    c4 = extract_kol_post_claims(
        raw_text="现在所有人跟我聊ai 流量 创业的问题，我都是建议找机会梭哈谷歌，你是谁你来自哪里你被谁投资了都不重要，只要不是做ai的，没有一年几十倍的涨幅，10年下来创业赚的可能比不过谷歌股票涨幅，懂的都懂。",
        handle="cyrilxuq",
        published_at="2026-12-04T10:14+08:00",
        time_precision="minute",
        url="https://x.com/cyrilxuq/status/2128795069205672227",
    )
    assert c4["stance"] == "偏多" and c4["stance_label"] == "看多" and c4["eligible_for_vote"] is True
    assert c4["tickers"] == ["GOOG"]
    assert [(o["symbol"], o["horizon"], o["direction"]) for o in c4["opinions"]] == [("GOOG", "long", "看多")]

    # 5. Rewkang: partnership praise at NVIDIA GTC -> 未表态, no vote
    c5 = extract_kol_post_claims(
        raw_text="Figure, Dyna, Apptronik, Standard Bots, Dexmate, Coco on stage at NVIDIA GTC NVIDIA is an incredible partner to our robotics companies you love to see it",
        handle="Rewkang",
        published_at="2026-12-04T14:55+08:00",
        time_precision="minute",
        url="https://x.com/Rewkang/status/2128865692162380133",
    )
    assert c5["stance"] == "未表态" and c5["eligible_for_vote"] is False

    # Explicit neutral vs conditional vs dual-symbol opposite vs short-bear/long-bull vs truncated unverified
    c_neu = extract_kol_post_claims(
        raw_text="$NVDA 目前保持观望，区间震荡为主，等财报落地再看。",
        handle="trader1",
        published_at="2026-12-05T10:00+08:00",
        time_precision="minute",
        url="https://x.com/trader1/status/10",
    )
    assert c_neu["stance"] == "中性" and c_neu["eligible_for_vote"] is True

    c_cond = extract_kol_post_claims(
        raw_text="若 CPI 超预期才看空 $QQQ",
        handle="trader2",
        published_at="2026-12-05T10:00+08:00",
        time_precision="minute",
        url="https://x.com/trader2/status/11",
    )
    assert c_cond["stance"] == "条件未满足" and c_cond["eligible_for_vote"] is False
    assert "CPI" in c_cond["opinions"][0]["condition_text"]

    c_dual = extract_kol_post_claims(
        raw_text="看多 $NVDA 数据中心需求，但做空 $INTC 份额流失。",
        handle="trader3",
        published_at="2026-12-05T10:00+08:00",
        time_precision="minute",
        url="https://x.com/trader3/status/12",
    )
    assert c_dual["stance"] == "多标的分化"
    assert {(o["symbol"], o["direction"]) for o in c_dual["opinions"]} == {("NVDA", "看多"), ("INTC", "看空")}

    c_hz = extract_kol_post_claims(
        raw_text="短期看空 $BTC 回调洗盘，但长期看多 $BTC 配置价值。",
        handle="trader4",
        published_at="2026-12-05T10:00+08:00",
        time_precision="minute",
        url="https://x.com/trader4/status/13",
    )
    assert c_hz["stance"] == "短空·长多"
    assert {(o["symbol"], o["horizon"], o["direction"]) for o in c_hz["opinions"]} == {
        ("BTC", "short", "看空"),
        ("BTC", "long", "看多"),
    }


def test_frozen_88_sample_blind_benchmark_meets_precision_gate() -> None:
    samples = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    assert len(samples) >= 80
    report = evaluate_kol_stance_benchmark(samples, legacy_detector=engine._detect_stance)
    assert report["sample_count"] == len(samples)
    assert report["bull_predicted_denominator"] >= 15
    assert report["bear_predicted_denominator"] >= 15
    assert report["bull_precision"] >= 0.90
    assert report["bear_precision"] >= 0.90
    assert report["v2_cross_target_pollution"] == 0
    assert report["v2_unexpressed_as_neutral"] == 0
    assert report["legacy_unexpressed_as_neutral"] > 0
    assert report["passes_acceptance_gate"] is True


def test_same_source_representative_card_reversal_and_missing_timestamp_isolation(tmp_path: Path) -> None:
    """
    Audit 1 & Missing-meta gate:
    - Morning bearish AAPL, evening explicit neutral MSFT -> MSFT card MUST show neutral (never bearish!).
    - Same-symbol morning bearish NVDA, afternoon reversal to bullish NVDA -> latest bullish view wins.
    - Missing-time or missing-URL post stays in reading list, excluded from effective votes, backtest, and broadcast;
      refreshing archive snapshot does NOT turn old post dates into today.
    """
    kol_dir = tmp_path / "kol"
    kol_dir.mkdir(parents=True, exist_ok=True)
    (kol_dir / "config.json").write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "Alice", "name": "Alice", "type": "kol", "category": "us-stocks", "credibility": 9},
                    {"handle": "Bob", "name": "Bob", "type": "kol", "category": "us-stocks", "credibility": 9},
                    {"handle": "NoTime", "name": "NoTime", "type": "kol", "category": "macro", "credibility": 9},
                ]
            }
        ),
        encoding="utf-8",
    )
    as_of_ts = datetime(2026, 12, 6, 20, 0, tzinfo=BJT).timestamp()
    t_early = as_of_ts - 3600

    # Alice: 09:00 bearish AAPL, 20:30 explicit neutral MSFT
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-05_Alice.md",
        "# Alice\n\n"
        "### 1. [12月05日 09:00]\n> 看空 $AAPL 换机周期放缓，逢高减仓卖出。\n- 链接: https://x.com/Alice/status/101\n\n"
        "### 2. [12月05日 20:30]\n> 对 $MSFT 目前保持观望，等下季云增速数据再看。\n- 链接: https://x.com/Alice/status/102\n",
        mtime_ts=t_early,
    )
    # Bob: 09:30 bearish NVDA, 16:00 explicit reversal to bullish NVDA; also re-scraped on 12-06
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-05_Bob.md",
        "# Bob\n\n"
        "### 1. [12月05日 09:30]\n> 看空 $NVDA 短线估值偏高减仓。\n- 链接: https://x.com/Bob/status/201\n\n"
        "### 2. [12月05日 16:00]\n> 最新供应链核实后转多：坚定看多买入 $NVDA，Blackwell 订单超预期上修指引。\n- 链接: https://x.com/Bob/status/202\n",
        mtime_ts=t_early,
    )
    # Re-scrape Bob's 12-05 post inside a 2026-12-06 batch file -> date MUST remain 2026-12-05!
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-06_Bob.md",
        "# Bob\n\n"
        "### 1. [12月05日 16:00]\n> 最新供应链核实后转多：坚定看多买入 $NVDA，Blackwell 订单超预期上修指引。\n- 点赞: 99\n- 链接: https://x.com/Bob/status/202\n",
        mtime_ts=as_of_ts - 60,
    )
    # NoTime: header has NO timestamp -> kept in reading list, excluded from vote/signals/broadcast
    _write_raw_note(
        kol_dir,
        "macro",
        "2026-12-06_NoTime.md",
        "# NoTime\n\n"
        "### 无时间标题条目\n> 坚定看多黄金 $GLD，央行持续增持买入。\n- 链接: https://x.com/NoTime/status/301\n",
        mtime_ts=t_early,
    )

    digest = engine.build_kol_digest(
        kol_dir=kol_dir,
        stock_profiles_path=tmp_path / "empty_sp.json",
        fred_cache_path=tmp_path / "empty_fred.json",
        cache_path=tmp_path / "sc.json",
        as_of_ts=as_of_ts,
    )
    by_h = {c["handle"]: c for c in digest}

    # Alice representative card MUST be the 20:30 MSFT post with neutral stance (never overwritten by morning bearish AAPL!)
    assert by_h["Alice"]["url"] == "https://x.com/Alice/status/102"
    assert by_h["Alice"]["tickers"] == ["MSFT"]
    assert by_h["Alice"]["stance"] == "中性"

    # Bob representative card MUST be 16:00 bullish NVDA, and its date MUST remain 2026-12-05 despite 12-06 re-scrape
    assert by_h["Bob"]["url"] == "https://x.com/Bob/status/202"
    assert by_h["Bob"]["stance"] == "偏多"
    assert by_h["Bob"]["date"] == "2026-12-05"

    # NoTime stays in reading list with missing timestamp, NOT eligible for vote, wire signals, or broadcast
    assert "NoTime" in by_h
    assert by_h["NoTime"]["time_precision"] == "missing"
    assert by_h["NoTime"]["date"] == ""
    assert by_h["NoTime"]["eligible_for_vote"] is False

    sigs = engine.build_kol_actionable_signals(kol_digest_items=digest, min_reliability_score=0.0)
    sig_handles = {s["id"].split("-")[1] for s in sigs}
    assert "bob" in sig_handles
    assert "notime" not in sig_handles

    summary = engine.build_kol_stance_summary(digest)
    assert summary["missing_source_or_time_count"] >= 1
    nvda_sum = engine.build_kol_stance_summary(digest, target_symbol="NVDA")
    assert nvda_sum["bull_count"] == 1 and nvda_sum["bear_count"] == 0

    md_push = mobile_push.build_muse_markdown_digest({"kol_digest": digest, "signals": []})
    assert "NoTime" not in md_push


def test_backtest_after_close_post_and_independent_5d_vs_20d_maturity(tmp_path: Path) -> None:
    """
    Audit 2 & Audit 5:
    - Friday US post 1 hour after 16:00 ET close CANNOT enter on Friday's close; must enter on Monday's close.
    - 5 predictions matured for T+5 (>=5 bars) but <20 bars -> T+5 denominator is 5 with valid win_rate_5d,
      while T+20 denominator is 0 with win_rate_20d = None.
    - Legacy scorecard cache without KOL_BACKTEST_RULES_VERSION is isolated and recomputed.
    """
    # Build Mon-Fri trading calendar starting 2026-11-02 for 25 trading bars
    dates: list[str] = []
    cur = date(2026, 11, 2)
    while len(dates) < 25:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += timedelta(days=1)

    # Set Friday index 4 (2026-11-06) close = 200.0 (spike), Monday index 5 (2026-11-09) close = 100.0,
    # and subsequent bars rising +2% per bar -> if wrongly entered at Friday 200.0, T+5 would be a huge LOSS;
    # when rightly entered at Monday 100.0, T+5 is a WIN!
    closes: list[float] = []
    px = 100.0
    for idx in range(len(dates)):
        if idx == 4:
            closes.append(200.0)
        elif idx == 5:
            px = 100.0
            closes.append(px)
        else:
            px = round(px * 1.02, 4)
            closes.append(px)

    # Friday 2026-11-06 17:00 US/Eastern (1 hour after 16:00 ET close)
    fri_after_close_utc = us_eastern_to_utc("2026-11-06", 17, 0)
    fri_after_close_bjt = fri_after_close_utc.astimezone(BJT)
    as_of_utc = us_eastern_to_utc(dates[12], 18, 0)

    ev_after = engine._evaluate_call_return(
        date(2026, 11, 6),
        "偏多",
        dates,
        closes,
        as_of_utc.astimezone(BJT).date(),
        published_at=fri_after_close_bjt.isoformat(timespec="minutes"),
        time_precision="minute",
        price_key="NVDA",
        as_of_ts=as_of_utc.timestamp(),
    )
    assert ev_after["entry_date"] == "2026-11-09", "Post 1h after Friday US close must enter on Monday close!"
    assert ev_after["edge_5d"] is not None and ev_after["edge_5d"] > 0

    # Date-only post on 2026-11-06 must also skip 2026-11-06 close
    ev_date_only = engine._evaluate_call_return(
        date(2026, 11, 6),
        "偏多",
        dates,
        closes,
        as_of_utc.astimezone(BJT).date(),
        published_at="2026-11-06",
        time_precision="date_only",
        price_key="NVDA",
        as_of_ts=as_of_utc.timestamp(),
    )
    assert ev_date_only["entry_date"] == "2026-11-09"

    # Now verify 5 calls each with >=5 trading bars elapsed and <20 trading bars elapsed!
    kol_dir = tmp_path / "kol5"
    kol_dir.mkdir(parents=True, exist_ok=True)
    (kol_dir / "config.json").write_text(
        json.dumps({"accounts": [{"handle": "Swing5", "name": "Swing5", "type": "kol", "category": "us-stocks", "credibility": 8}]}),
        encoding="utf-8",
    )
    # 5 calls spaced >5 calendar days apart on 5 distinct symbols, all at bar idx 0, evaluated at bar idx 8 (8 bars > 5, < 20)
    syms = ("NVDA", "AAPL", "MSFT", "GOOG", "AMZN")
    sp_data = {s: {"chart": {"dates": dates[:10], "closes": [100.0 + i * 2.0 for i in range(10)]}} for s in syms}
    sp_path = tmp_path / "sp.json"
    sp_path.write_text(json.dumps(sp_data), encoding="utf-8")
    fred_path = tmp_path / "fred.json"
    fred_path.write_text(json.dumps({"series": {}}), encoding="utf-8")

    eval_utc = us_eastern_to_utc(dates[8], 18, 0)
    eval_ts = eval_utc.timestamp()
    post_bjt = us_eastern_to_utc(dates[0], 10, 0).astimezone(BJT)
    note_lines = ["# Swing5\n"]
    for idx, s in enumerate(syms, start=1):
        note_lines.append(
            f"### {idx}. [{post_bjt.month:02d}月{post_bjt.day:02d}日 {post_bjt.strftime('%H:%M')}]\n"
            f"> Bullish ${s} strong buy breakout!\n"
            f"- 链接: https://x.com/Swing5/status/{800 + idx}\n"
        )
    _write_raw_note(kol_dir, "us-stocks", f"{post_bjt.date().isoformat()}_Swing5.md", "\n".join(note_lines), mtime_ts=eval_ts - 300)

    # Seed polluted legacy cache without rules_version -> must be ignored even when force_refresh=False!
    cache_path = tmp_path / "polluted_cache.json"
    cache_path.write_text(
        json.dumps({"scorecards": [{"handle": "Swing5", "verified_calls": 99, "win_rate_20d": 99.0}]}),
        encoding="utf-8",
    )

    cards = engine.build_kol_scorecards(
        kol_dir=kol_dir,
        stock_profiles_path=sp_path,
        fred_cache_path=fred_path,
        cache_path=cache_path,
        as_of_ts=eval_ts,
        force_refresh=False,
    )
    swing = next(c for c in cards if c["handle"] == "Swing5")
    assert swing["rules_version"] == KOL_BACKTEST_RULES_VERSION
    assert swing["verified_calls_5d"] == 5
    assert swing["win_rate_5d"] == 100.0
    assert swing["verified_calls_20d"] == 0
    assert swing["verified_calls"] == 0
    assert swing["win_rate_20d"] is None
    assert "5日胜率 100.0%（N=5" in swing["sample_note"]


def test_cross_channel_provenance_dedup_1540_timestamp_and_evidence_vs_voter_decoupling() -> None:
    """
    Audit 3 & Audit 4:
    - Single 15:40 bullish post + its derived wire signal -> wire time is 15:40 (NOT 09:00),
      counted ONCE in market_synthesis, does NOT trigger '多源顺风共振' until a truly independent 2nd source arrives.
    - Same author with 2 different links on NVDA gets ONLY 1 effective vote; missing stance never inherits scorecard history.
    - Changing kol_evidence_limit from 3 to 2 changes shown evidence list length while keeping effective voter stats & pattern identical.
    """
    kol_card_1540 = {
        "handle": "alpha_semi",
        "name": "Alpha Semi",
        "stance": "偏多",
        "stance_label": "看多",
        "stance_status": "bull",
        "eligible_for_vote": True,
        "source_verified": True,
        "date": "2026-12-05",
        "time_bjt": "2026-12-05 15:40",
        "published_at": "2026-12-05T15:40+08:00",
        "time_precision": "minute",
        "post_id": "x:status:5551540",
        "rules_version": KOL_STANCE_RULES_VERSION,
        "tickers": ["NVDA"],
        "headline": "[看多 NVDA] Blackwell 机柜出货环比提速",
        "takeaway": "Blackwell 机柜出货环比提速，坚定看多 NVDA。",
        "reliability_score": 82,
        "reliability_badge": "高胜率",
        "verified_calls": 8,
        "win_rate_20d": 75.0,
        "url": "https://x.com/alpha_semi/status/5551540",
        "opinions": [
            {
                "symbol": "NVDA",
                "horizon": "unspecified",
                "horizon_label": "未定期限",
                "direction": "看多",
                "status": "bull",
                "eligible_for_vote": True,
                "evidence_quote": "坚定看多 NVDA",
                "condition_text": "",
                "published_at": "2026-12-05T15:40+08:00",
                "time_precision": "minute",
                "url": "https://x.com/alpha_semi/status/5551540",
                "post_id": "x:status:5551540",
                "reason": "明确看多",
                "rules_version": KOL_STANCE_RULES_VERSION,
            }
        ],
    }

    derived_sigs = engine.build_kol_actionable_signals(kol_digest_items=[kol_card_1540], min_reliability_score=60.0)
    assert len(derived_sigs) == 1
    assert derived_sigs[0]["time_bjt"] == "2026-12-05 15:40"
    assert derived_sigs[0]["origin_post_id"] == "x:status:5551540"

    us_eq = {"mag7_and_ai": [{"symbol": "NVDA", "name": "英伟达", "price": 150.0, "change_pct": 2.1}]}
    rg = {"light": "GREEN", "label": "绿灯顺风"}

    # Only 1 KOL post + its own derived wire signal -> MUST NOT trigger '多源顺风共振'!
    syn_single = market_synthesis.build_market_synthesis(
        macro_fred=[],
        us_equities=us_eq,
        correlations={},
        signals=derived_sigs,
        kol_digest=[kol_card_1540],
        kol_scorecards=[],
        articles=[],
        risk_gate=rg,
    )
    nvda_single = next(c for c in syn_single["cross_source_links"] if c["id"] == "link_nvda_ai_compute")
    assert nvda_single["kol_stance_counts"]["independent_bull_sources"] == 1
    assert nvda_single["pattern"] != "多源顺风共振"

    # Add a truly independent 2nd bullish news wire -> NOW counts as 2nd source and triggers '多源顺风共振'!
    indep_wire = {
        "id": "cls-9001",
        "source": "财联社电报",
        "category": "ai",
        "direction": "bullish",
        "importance": "高",
        "time_bjt": "2026-12-05 16:10",
        "title": "台积电 CoWoS 月产能上修，英伟达 NVDA 追单强劲",
        "tickers": ["NVDA", "TSM"],
        "url": "https://www.cls.cn/telegraph/9001",
    }
    syn_dual = market_synthesis.build_market_synthesis(
        macro_fred=[],
        us_equities=us_eq,
        correlations={},
        signals=derived_sigs + [indep_wire],
        kol_digest=[kol_card_1540],
        kol_scorecards=[],
        articles=[],
        risk_gate=rg,
    )
    nvda_dual = next(c for c in syn_dual["cross_source_links"] if c["id"] == "link_nvda_ai_compute")
    assert nvda_dual["kol_stance_counts"]["independent_bull_sources"] == 2
    assert nvda_dual["pattern"] == "多源顺风共振"

    # Audit 3: Same author 2 different links = 1 vote; missing stance never inherits scorecard; 3 vs 2 display limit invariance
    same_author_link2 = {
        **kol_card_1540,
        "post_id": "x:status:5551599",
        "url": "https://x.com/alpha_semi/status/5551599",
        "headline": "[看多 NVDA] Rubin 架构样片进度超预期",
        "published_at": "2026-12-05T18:00+08:00",
        "opinions": [{**kol_card_1540["opinions"][0], "post_id": "x:status:5551599", "url": "https://x.com/alpha_semi/status/5551599"}],
    }
    missing_stance_kol = {
        "handle": "silent_observer",
        "name": "Silent",
        "stance": "",
        "stance_label": "未表态",
        "eligible_for_vote": False,
        "rules_version": KOL_STANCE_RULES_VERSION,
        "tickers": ["NVDA"],
        "headline": "[未表态 NVDA] GTC 现场机器人展示合作",
        "url": "https://x.com/silent_observer/status/777",
        "opinions": [],
    }
    extra_authors = [
        {
            **kol_card_1540,
            "handle": f"pro_{i}",
            "name": f"Pro {i}",
            "post_id": f"x:status:6600{i}",
            "url": f"https://x.com/pro_{i}/status/6600{i}",
            "headline": f"[看多 NVDA] 独立算力渠道调研 #{i}",
            "opinions": [{**kol_card_1540["opinions"][0], "post_id": f"x:status:6600{i}", "url": f"https://x.com/pro_{i}/status/6600{i}"}],
        }
        for i in (1, 2, 3)
    ]
    polluted_scorecards = [{"handle": "silent_observer", "latest_stance": "偏多", "win_rate_20d": 88.0}]
    digest_pool = [kol_card_1540, same_author_link2, missing_stance_kol, *extra_authors]

    res_cap3 = market_synthesis.build_market_synthesis(
        macro_fred=[],
        us_equities=us_eq,
        correlations={},
        signals=[],
        kol_digest=digest_pool,
        kol_scorecards=polluted_scorecards,
        articles=[],
        risk_gate=rg,
        kol_evidence_limit=3,
    )
    res_cap2 = market_synthesis.build_market_synthesis(
        macro_fred=[],
        us_equities=us_eq,
        correlations={},
        signals=[],
        kol_digest=digest_pool,
        kol_scorecards=polluted_scorecards,
        articles=[],
        risk_gate=rg,
        kol_evidence_limit=2,
    )
    c3 = next(c for c in res_cap3["cross_source_links"] if c["id"] == "link_nvda_ai_compute")
    c2 = next(c for c in res_cap2["cross_source_links"] if c["id"] == "link_nvda_ai_compute")

    # 1 (alpha_semi deduplicated across 2 links) + 3 (pro_1..3) + 0 (silent_observer NOT inheriting scorecard) = 4 effective voters!
    assert len(c3["kol_evidence"]) == 3
    assert len(c2["kol_evidence"]) == 2
    assert c3["kol_stance_counts"]["bull"] == 4
    assert c2["kol_stance_counts"]["bull"] == 4
    assert c3["kol_stance_counts"]["effective_total"] == c2["kol_stance_counts"]["effective_total"] == 4
    assert c3["pattern"] == c2["pattern"] == "多源顺风共振"
    assert "精选证据 3 条" in c3["kol_evidence_label"] and "有效观点人数 4 人" in c3["kol_evidence_label"]
    assert "精选证据 2 条" in c2["kol_evidence_label"] and "有效观点人数 4 人" in c2["kol_evidence_label"]

    # Also verify public_snapshot preserves unified kol_stance_summary and never maps legacy neutral to explicit v2 neutral
    legacy_state = {"kol_digest": [{"handle": "old_item", "stance": "中性", "headline": "legacy row", "tickers": ["BTC"]}]}
    pub = project_public_state(legacy_state)
    assert pub["kol_stance_summary"]["neutral_count"] == 0
    assert pub["kol_stance_summary"]["unverified_count"] == 1


def test_round2_audit_blockers_cross_target_dual_ticker_missing_url_and_pinned_year_guard(tmp_path: Path) -> None:
    """Mechanically lock down all 6 Round-2 independent review blocker paths."""
    from backend import notion_sync, periodic_report, stock_research
    from backend.kol_stance import parse_kol_header_timestamp

    # 1. [BLOCKER-6] Pinned old post [12月05日 10:00] scraped on 2026-12-02 MUST resolve to 2025-12-05, never future 2026-12-05!
    pinned = parse_kol_header_timestamp("1. [12月05日 10:00]", ref_date=date(2026, 12, 2))
    assert pinned["date"] == "2025-12-05"
    assert pinned["published_at"] == "2025-12-05T10:00+08:00"

    # 2. [BLOCKER-1] Bullish GOOG + unexpressed NVDA co-mention NEVER copies bullish onto NVDA!
    kol_dir = tmp_path / "x-kol-r2"
    kol_dir.mkdir(parents=True, exist_ok=True)
    (kol_dir / "config.json").write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "GoogBull", "name": "Goog Bull", "category": "us-stocks", "role": "ai_semi", "credibility": 9},
                    {"handle": "NoUrlRecent", "name": "No Url", "category": "us-stocks", "role": "ai_semi", "credibility": 9},
                ]
            }
        ),
        encoding="utf-8",
    )
    as_of_ts = datetime(2026, 12, 6, 22, 0, tzinfo=BJT).timestamp()
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-06_GoogBull.md",
        "# GoogBull\n- 抓取源：graphql\n\n"
        "### 1. [12月06日 11:20]\n"
        "> 建议找机会梭哈谷歌 $GOOG，长期云与自研芯片算力效率极强。另外今天看到 $NVDA 在 GTC 舞台展示了机器人合作伙伴。\n"
        "- 点赞: 10\n"
        "- 链接: https://x.com/GoogBull/status/2129900000000000001\n",
        mtime_ts=as_of_ts - 600,
    )
    # Re-scrape same Snowflake status ID with date-only header & higher likes -> must dedup on pid and preserve 11:20 minute timestamp!
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-06_GoogBull_scraped.md",
        "# GoogBull\n\n"
        "### 1. [12月06日]\n"
        "> 建议找机会梭哈谷歌 $GOOG，长期云与自研芯片算力效率极强。另外今天看到 $NVDA 在 GTC 舞台展示了机器人合作伙伴。\n"
        "- 点赞: 99\n"
        "- 链接: https://x.com/GoogBull/status/2129900000000000001\n",
        mtime_ts=as_of_ts - 120,
    )
    # [BLOCKER-4] Recent post (after 2026-11-23) WITHOUT URL -> stays in reading list, blocked from votes/signals/push/Notion/report
    _write_raw_note(
        kol_dir,
        "us-stocks",
        "2026-12-06_NoUrlRecent.md",
        "# NoUrlRecent\n- 抓取源：graphql\n\n"
        "### 1. [12月06日 14:00]\n"
        "> 坚定看多买入 $NVDA，数据中心排产继续上修。\n"
        "- 点赞: 50\n",
        mtime_ts=as_of_ts - 300,
    )

    digest = engine.build_kol_digest(
        kol_dir=kol_dir,
        stock_profiles_path=tmp_path / "sp.json",
        fred_cache_path=tmp_path / "fred.json",
        cache_path=tmp_path / "sc.json",
        as_of_ts=as_of_ts,
    )
    by_h = {c["handle"]: c for c in digest}
    gb = by_h["GoogBull"]
    assert gb["published_at"] == "2026-12-06T11:20+08:00"
    assert gb["headline"].startswith("[看多 GOOG]") and "NVDA" not in gb["headline"].split("]")[0]
    op_by_sym = {o["symbol"]: o for o in gb["opinions"]}
    assert op_by_sym["GOOG"]["status"] == "bull" and op_by_sym["GOOG"]["eligible_for_vote"] is True
    assert op_by_sym["NVDA"]["status"] == "unexpressed" and op_by_sym["NVDA"]["eligible_for_vote"] is False

    nu = by_h["NoUrlRecent"]
    assert nu["source_verified"] is False
    assert nu["eligible_for_vote"] is False

    sigs = engine.build_kol_actionable_signals(kol_digest_items=digest, min_reliability_score=0.0)
    assert len(sigs) == 1
    assert sigs[0]["tickers"] == ["GOOG"]

    nvda_sum = engine.build_kol_stance_summary(digest, target_symbol="NVDA")
    assert nvda_sum["bull_count"] == 0 and nvda_sum["effective_total"] == 0

    state_probe = {"kol_digest": digest, "signals": sigs}
    assert "NoUrlRecent" not in mobile_push.build_muse_markdown_digest(state_probe)
    bulls_r, _, _ = periodic_report._summarize_kol_consensus(state_probe)
    assert all(x["handle"] != "NoUrlRecent" for x in bulls_r)
    home_sec = notion_sync.build_home_live_sections_data(state_probe)
    assert "NoUrlRecent" not in json.dumps(home_sec, ensure_ascii=False)

    # 3. [BLOCKER-1 & BLOCKER-2] Market synthesis: GOOG chip post gives 0 votes to NVDA theme;
    # single dual-ticker ($NVDA + $TSM) post + derived wire gives 1 voter & 1 source (NO 多源顺风共振)!
    dual_claim = extract_kol_post_claims(
        raw_text="Bullish $NVDA and $TSM: CoWoS supply remains constrained through 2027.",
        handle="Serenity",
        published_at="2026-12-06T15:40+08:00",
        time_precision="minute",
        url="https://x.com/Serenity/status/2129900000000000099",
    )
    serenity_card = {
        "handle": "Serenity",
        "name": "Serenity",
        "group": "AI与美股",
        "topic": "AI算力与半导体",
        "stance": dual_claim["stance"],
        "stance_label": dual_claim["stance_label"],
        "eligible_for_vote": True,
        "source_verified": True,
        "date": "2026-12-06",
        "time_bjt": "2026-12-06 15:40",
        "published_at": "2026-12-06T15:40+08:00",
        "time_precision": "minute",
        "post_id": dual_claim["post_id"],
        "rules_version": KOL_STANCE_RULES_VERSION,
        "opinions": dual_claim["opinions"],
        "tickers": dual_claim["tickers"],
        "directional_tickers": dual_claim["directional_tickers"],
        "headline": "[看多 NVDA、TSM] CoWoS 产能紧缺持续至 2027",
        "takeaway": "Bullish NVDA and TSM on CoWoS supply.",
        "url": "https://x.com/Serenity/status/2129900000000000099",
        "reliability_score": 82,
        "reliability_badge": "高胜率",
        "verified_calls": 8,
        "win_rate_20d": 75.0,
    }
    serenity_sigs = engine.build_kol_actionable_signals(kol_digest_items=[serenity_card], min_reliability_score=0.0)
    syn = market_synthesis.build_market_synthesis(
        macro_fred=[],
        us_equities={"indices": [], "mag7_and_ai": [{"symbol": "NVDA", "price": 150.0, "change_pct": 2.1}], "sectors": []},
        correlations={},
        signals=serenity_sigs,
        kol_digest=[gb, serenity_card],
        kol_scorecards=[],
        articles=[],
        risk_gate={"light": "GREEN", "label": "绿灯"},
    )
    nvda_link = next(c for c in syn["cross_source_links"] if c["id"] == "link_nvda_ai_compute")
    assert nvda_link["kol_stance_counts"]["bull"] == 1
    assert nvda_link["kol_stance_counts"]["effective_total"] == 1
    assert nvda_link["kol_stance_counts"]["independent_bull_sources"] == 1
    assert nvda_link["pattern"] != "多源顺风共振"

    # 4. [BLOCKER-3] stock_research.build_quick_thesis deduplicates derived KOL signal against kol_digest
    prof = {"symbol": "NVDA", "name_cn": "英伟达", "market": "us", "price": 150.0, "ma20": 146.0, "ma50": 140.0, "bias20_pct": 2.7}
    qt_dedup = stock_research.build_quick_thesis(prof, signals=serenity_sigs, kol_digest=[serenity_card])
    qt_kol_only = stock_research.build_quick_thesis(prof, signals=[], kol_digest=[serenity_card])
    assert qt_dedup["score"] == qt_kol_only["score"]

    # 5. [BLOCKER-5] web/app.js keeps .xlink-lane-lbl short and puts kol_evidence_label inside .xlink-lane-note
    app_js = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    assert 'xlink-lane-note' in app_js
    assert '{ label: "精选观点", note: kolLaneNote' in app_js
