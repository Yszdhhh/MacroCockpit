"""Professional evidence, public provenance, and point-in-time shadow replay regressions."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from backend import opinion_evidence as evidence
from backend import opinion_shadow as shadow
from backend import signal_advisor as advisor
from backend.guardrails import FORBIDDEN_TERMS
from backend.kol_intel_engine import collect_raw_kol_observations

AS_OF = "2026-11-25T20:00:00+08:00"
PUBLISHED = "2026-11-25T10:00:00+08:00"
CAPTURED = "2026-11-25T10:30:00+08:00"
FUTURE = "2026-11-26T10:00:00+08:00"
THESIS = "看多 NVDA，因为财报显示营收增长 20%，数据中心需求推动下季利润。若毛利率跌破 50% 则观点失效"
ROSTER = Path(__file__).resolve().parents[1] / "config" / "pro_author_roster.json"


def _author(handle, platform="x", **changes):
    return {
        "author_id": handle, "platform": platform, "status": "verified", "domains": ["ai"],
        "effective_from": "2026-01-01T00:00:00+08:00", "last_reviewed_at": "2026-10-15T00:00:00+08:00",
        **changes,
    }


def _post(handle="analyst", text=THESIS, **changes):
    return {
        "platform": "x", "author_handle": handle, "own_text": text, "published_at": PUBLISHED,
        "first_seen": CAPTURED, "captured_at": CAPTURED, "url": f"https://x.com/{handle}/status/1", **changes,
    }


def _layer(posts, authors, **kwargs):
    return evidence.aggregate_symbol_opinion_layer("NVDA", "ai", posts, roster={"authors": authors}, as_of_iso=AS_OF, **kwargs)


def _days(n, *, start=date(2026, 8, 3)):
    days = [start + timedelta(days=delta) for delta in range(n * 2)]
    return [day.isoformat() for day in days if day.weekday() < 5][:n]


def test_roster_is_auditable_and_domain_qualification_fails_closed():
    roster = json.loads(ROSTER.read_text(encoding="utf-8"))
    assert roster["version"] == 1 and roster["review_cycle_days"] == 90
    authors = roster["authors"]
    assert 15 <= len(authors) <= 25
    handles = {author["author_id"] for author in authors}
    assert len(handles) == len(authors) and all(handle == handle.lower() for handle in handles)
    assert handles.isdisjoint({"watcherguru", "unusual_whales", "walterbloomberg", "tier10k", "deitaone", "financialjuice"})
    for row in authors:
        assert "https://" in row["evidence_basis"] and row["disclosure_note"]
        assert not any(term in row["evidence_basis"] for term in FORBIDDEN_TERMS)
    assert evidence.qualify_author_for_domain("@SemiAnalysis_", "x", "ai", roster, as_of_iso=AS_OF)["qualified"]
    for handle, changes in (
        ("expired", {"last_reviewed_at": "2026-08-25T00:00:00+08:00"}),
        ("pending", {"status": "unverified"}), ("revoked", {"status": "revoked"}),
        ("domain", {"domains": ["crypto"]}), ("future", {"last_reviewed_at": FUTURE}),
        ("inactive", {"effective_from": FUTURE}),
    ):
        assert evidence.qualify_author_for_domain(
            handle, "x", "ai", {"authors": [_author(handle, **changes)]}, as_of_iso=AS_OF,
        )["tier"] == "ordinary_observer"
    assert not evidence.qualify_author_for_domain("unknown", "x", "ai", roster, as_of_iso=AS_OF)["qualified"]
    official = _post("analyst", kind="official_announcement")
    for record in (official, _post(url="https://www.sec.gov/Archives/edgar/10q.htm"), _post(source="central bank release")):
        result = evidence.qualify_author_for_domain(record, "x", "ai", roster, as_of_iso=AS_OF)
        assert result["tier"] == "fact_announcement" and not result["qualified"]
    layer = _layer([official, _post("unverified"), _post("analyst", config_role="news_wire", url="")], [_author("analyst")])
    assert layer["bull_count"] == 0 and layer["diversity_flag"] == "no_pro_sample"
    assert layer["excluded_breakdown"] == {"fact_announcement": 1, "ordinary_observer": 2}


def test_raw_archive_distinguishes_markdown_quotes_reposts_times_and_metrics(tmp_path):
    root = tmp_path / "us-stocks"
    root.mkdir()
    (tmp_path / "config.json").write_text('{"accounts":[{"handle":"Analyst","role":"ai_semi"}]}', encoding="utf-8")
    archive = root / "2026-11-25_Analyst_scraped.md"
    unknown = "/".join(("N", "A"))
    archive.write_text(
        f"""# Analyst
### 1. [11月25日 10:00]
> {THESIS}
- 转发: 0 | 点赞: {unknown} | 评论/回复: 2
- 曝光/阅读: 1,234
- 链接: https://x.com/Analyst/status/1
### 2. [11-25 10:10]
> RT @other: {THESIS}
- 转发: 12 | 点赞: 0
- 链接: https://x.com/Analyst/status/2
### 3. [2026-11-25]
> Short INTC
> QT @other: Long BTC
- 点赞: 0
### 4. [11月25日 20:30]
> Long BTC
""",
        encoding="utf-8",
    )
    cutoff = datetime.fromisoformat(AS_OF).timestamp()
    os.utime(archive, (cutoff, cutoff))
    later = root / "2026-11-25_Newer.md"
    later.write_text("### 1. [11-25 10:00]\n> Long ETH\n", encoding="utf-8")
    os.utime(later, (cutoff + 1, cutoff + 1))
    posts = collect_raw_kol_observations(kol_dir=tmp_path, as_of_ts=cutoff)
    assert len(posts) == 3
    original, repost, quote = posts
    assert (original["author_handle"], original["config_role"]) == ("analyst", "ai_semi")
    assert original["own_text"] == THESIS and original["quoted_text"] == ""
    assert (original["likes"], original["retweets"], original["replies"], original["impressions"]) == (None, 0, 2, 1234)
    assert original["published_at"] == "2026-11-25T10:00+08:00" and original["time_precision"] == "minute"
    assert original["first_seen_ts"] == cutoff and original["captured_at"] == cutoff
    assert repost["is_repost_only"] and repost["likes"] is None and repost["replies"] is None
    assert repost["own_text"] == "" and "RT @other" in repost["quoted_text"]
    assert quote["likes"] == 0 and quote["impressions"] is None
    assert quote["published_at"] == "2026-11-25" and quote["time_precision"] == "date_only"
    assert quote["own_text"] == "Short INTC" and "Long BTC" in quote["quoted_text"]
    assert [post["post_id"] for post in posts] == [
        post["post_id"] for post in collect_raw_kol_observations(kol_dir=tmp_path, as_of_ts=cutoff)
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("看多 NVDA 数据中心需求，但做空 INTC 份额流失", {"NVDA": "bull", "INTC": "bear"}),
        ("Long BTC, short ETH", {"BTC": "bull", "ETH": "bear"}),
        ("Long BTC whereas short ETH", {"BTC": "bull", "ETH": "bear"}),
        ("Long NVDA because Intel loses market share", {"NVDA": "bull"}),
        ("看多 NVDA，而我做空 INTC", {"NVDA": "bull", "INTC": "bear"}),
        ("如果 NVDA 跌破 $100，我才做多", {"NVDA": "conditional"}),
        ("If NVDA hits $100, buy NVDA", {"NVDA": "conditional"}),
        ("NVDA 不看多，等财报", {"NVDA": "neutral"}),
    ],
)
def test_stance_is_bound_to_author_and_clause(text, expected):
    assert {row["symbol"]: row["stance"] for row in evidence.extract_post_symbol_opinions(_post(text=text))} == expected


def test_repost_cannot_vote_and_own_commentary_cannot_inherit_quoted_evidence():
    posts = [
        _post(text=f"RT @other: {THESIS}", url=""),
        _post(text="观点值得关注", quoted_text=THESIS, url=""),
        _post(text="看多 NVDA", quoted_text=THESIS, url=""),
        _post(text="转：看多 NVDA", url=""),
    ]
    assert evidence.extract_post_symbol_opinions(posts[0])[0]["excluded_reason"] == "repost_without_stance"
    layer = _layer(posts, [_author("analyst")])
    assert layer["effective_pro_authors"] == 0
    assert layer["excluded_breakdown"] == {"low_quality": 1, "repost_without_stance": 3}


@pytest.mark.parametrize(
    ("text", "scores", "passes"),
    [
        (THESIS, (2, 2, 2), True),
        ("看多 NVDA，由于需求可能回暖，风险是库存", (0, 2, 1), False),
        ("看多 NVDA，财报显示 20% 增长，若毛利率跌破 50% 则失效", (2, 0, 2), False),
        ("NVDA bullish because prices rise 4%", (1, 1, 0), False),
    ],
)
def test_quality_rubric_requires_evidence_and_reasoning(text, scores, passes):
    row, = evidence.extract_post_symbol_opinions(_post(text=text))
    assert (row["evidence_score"], row["reasoning_score"], row["counter_score"]) == scores
    assert row["total_score"] == sum(scores) and row["passes_quality_gate"] is passes


def test_newest_independent_thesis_and_late_scrape_are_deduplicated():
    posts = [
        _post(thesis_fingerprint="chip-report"),  # Same thesis, translated and cross-posted
        _post("translator", "Long NVDA next quarter because earnings show 20% growth and demand drives margin",
              thesis_fingerprint="chip-report", published_at="2026-11-24T10:00:00+08:00"),
        _post(text=THESIS.replace("看多", "看空").replace("20%", "19%"), url="https://x.com/analyst/status/2",
              published_at="2026-11-24T10:00:00+08:00"),
        _post("late", text=THESIS.replace("20%", "21%"), first_seen=FUTURE),
        _post("unknown-time", first_seen=None),
    ]
    layer = _layer(posts, [_author(handle) for handle in ("analyst", "translator", "late", "unknown-time")])
    assert layer["bull_count"] == 1 and layer["bear_count"] == 0
    assert layer["excluded_breakdown"] == {"duplicate_thesis": 2}


def _engagement(**changes):
    post = _post(as_of=AS_OF, author_tier="pro", likes=200, retweets=0, **changes)
    cohort = {
        "platform": "x", "author_tier": "pro", "content_type": "original", "age_bucket": "1h",
        "as_of": CAPTURED, "samples": [{"likes": n} for n in (8, 9, 10, 11, 12)],
    }
    return post, cohort


def _replies(support, oppose, **changes):
    return {
        "support_count": support, "oppose_count": oppose, "question_count": 1,
        "independent_repliers": support + oppose + 1, **changes,
    }


def test_engagement_uses_comparable_captured_cohort_and_independent_replies():
    post, cohort = _engagement()
    result = evidence.evaluate_engagement_resonance(post, cohort)
    assert result["z_score"] == 2.5 and result["resonance_state"] == "unverified"
    assert result["retweets"] == 0 and result["replies"] is result["impressions"] is result["engagement_rate"] is None
    divergent = evidence.evaluate_engagement_resonance(post, cohort, _replies(2, 4))
    assert divergent["resonance_state"] == "divergent" and divergent["resonance_factor"] == 1.0
    support = evidence.evaluate_engagement_resonance(post, cohort, _replies(5, 1))
    assert support["resonance_state"] == "supportive" and 1.0 < support["resonance_factor"] <= 1.25
    small = evidence.evaluate_engagement_resonance({**post, "likes": 12}, {**cohort, "samples": [{"likes": 10}]})
    assert small["z_score"] == pytest.approx(2 / 6)
    for new_post, new_cohort, replies in (
        ({**post, "captured_at": FUTURE}, cohort, _replies(5, 1)),
        (post, {**cohort, "platform": "xueqiu"}, _replies(5, 1)),
        (post, {**cohort, "samples": [{"likes": 0, "captured_at": FUTURE}]}, _replies(5, 1)),
        (post, cohort, _replies(5, 1, captured_at=FUTURE)),
        (post, cohort, _replies(5, 1, independent_repliers=2)),
    ):
        result = evidence.evaluate_engagement_resonance(new_post, new_cohort, replies)
        assert result["resonance_state"] == "unverified" and result["resonance_factor"] == 1.0
    assert evidence.evaluate_engagement_resonance({**post, "captured_at": FUTURE}, cohort)["likes"] is None
    assert evidence.evaluate_engagement_resonance({"likes": 0})["likes"] == 0


def test_author_and_platform_caps_never_redistribute_clipped_weight():
    solo = _layer([_post()], [_author("analyst")])
    assert solo["diversity_flag"] == "single_source" and solo["capped_net_score"] == pytest.approx(0.20)
    two_horizons = _layer(
        [_post(), _post(text=THESIS.replace("下季", "未来 7 天"), url="https://x.com/analyst/status/2")],
        [_author("analyst")],
    )
    assert two_horizons["bull_count"] == 2 and two_horizons["effective_pro_authors"] == 1
    assert two_horizons["capped_net_score"] == pytest.approx(0.20)
    authors = [_author(f"analyst_{idx}", "x" if idx < 5 else "xueqiu") for idx in range(10)]
    posts = [
        _post(row["author_id"], text=THESIS.replace("20%", f"{20 + idx}%"), platform=row["platform"])
        for idx, row in enumerate(authors)
    ]
    layer = _layer(posts[:5], authors, offline_platforms=("xueqiu",))
    assert layer["effective_pro_authors"] == 5 and layer["capped_net_score"] == pytest.approx(0.50)
    assert layer["diversity_flag"] == "insufficient_diversity"
    assert layer["platforms_covered"] == ["x"] and layer["missing_platforms"] == ["xueqiu"]
    distributed = _layer(posts, authors)
    assert distributed["diversity_flag"] == "ok" and distributed["capped_net_score"] == pytest.approx(1.0)
    skewed = _layer(posts, authors, platform_reliability={"x": 2.0})
    assert skewed["capped_net_score"] == pytest.approx(0.5 + 1 / 3)


def _forum(symbol, *, warming=False, updated_at=PUBLISHED):
    return {
        "updated_at_bjt": updated_at, "hot_discussions": [{"platform": "雪球", "title": f"{symbol} 当日人气榜"}],
        "discussion_trends": {
            "as_of": updated_at[:10], "assets": [{"asset": "US_AI", "windows": [
                {"days": 7, "state": "warming" if warming else "stable", "sources": [
                    {"platform": platform, "state": "warming" if warming else "stable"} for platform in ("X", "雪球")
                ]},
                {"days": 30, "state": "high"}, {"days": 90, "state": "insufficient"},
            ]}],
        },
    }


def test_heat_is_context_only_and_requires_two_comparable_warming_platforms():
    daily = _forum("TSLA")
    assert evidence.summarize_ordinary_heat_context("TSLA", "US_AI", daily)["heat_tag"] == "单日热度波动"
    warm = evidence.summarize_ordinary_heat_context("TSLA", "US_AI", _forum("TSLA", warming=True))
    assert warm == {"heat_tag": "讨论持续升温", "discussion_windows": {7: "warming", 30: "high", 90: "insufficient"}}
    assert evidence.summarize_ordinary_heat_context("TSLA", "US_AI", None)["heat_tag"] == "热度样本不足"
    dates, closes = _days(52), [100.0] * 51 + [120.0]
    plans, _ = advisor.update_signal_advisor(
        {"forum_sentiment": _forum("TSLA", updated_at=f"{dates[-1]}T10:00:00+08:00")},
        price_series={"TSLA": (dates, closes)}, persist=False,
    )
    assert not plans


def test_freeze_removes_future_data_and_writes_only_explicit_jsonl(tmp_path):
    post, cohort = _engagement()
    peer_future = {**cohort, "samples": [{"likes": 33, "captured_at": FUTURE}]}
    posts = [
        _post("late", first_seen_ts=datetime.fromisoformat(FUTURE).timestamp()),
        _post("future-post", published_at=FUTURE),
        _post("late-likes", likes=123, captured_at=FUTURE),
        {**post, "peer_baseline": peer_future, "reply_breakdown": _replies(5, 1, captured_at=FUTURE)},
    ]
    kwargs = {
        "symbols": ["NVDA"], "raw_posts": posts,
        "roster": {"authors": [_author("analyst"), _author("future", last_reviewed_at=FUTURE)]},
        "market_bars": {"NVDA": (["2026-11-25", "2026-11-26"], [100.0, 105.0])},
        "forum_sentiment": _forum("NVDA", updated_at=FUTURE),
    }
    snapshot = shadow.freeze_decision_snapshot(AS_OF, **kwargs)
    assert not list(tmp_path.iterdir())
    assert snapshot["rules_version"] == "shadow-v1" and len(snapshot["data_version"]) == 64
    assert snapshot["market_bars"]["NVDA"] == (["2026-11-25"], [100.0])
    assert not snapshot["forum_sentiment"] and len(snapshot["roster"]["authors"]) == 1
    late_likes, analyst = snapshot["raw_posts"]
    assert late_likes["likes"] is None and "captured_at" not in late_likes
    assert analyst["likes"] == 200 and analyst["peer_baseline"]["samples"] == []
    assert "reply_breakdown" not in analyst
    target = tmp_path / "data" / "opinion_shadow"
    for _ in range(2):
        assert shadow.freeze_decision_snapshot(AS_OF, output_dir=target, **kwargs) == snapshot
    lines = [json.loads(line) for line in (target / "shadow_snapshots.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["data_version"] for row in lines] == [snapshot["data_version"]] * 2
    posts[-1]["likes"] = 5
    assert analyst["likes"] == 200


def test_embargo_purges_boundary_label_including_same_day_and_sparse_trades():
    dates = _days(50)
    records = [
        {"signal_date": dates[idx], "symbol": symbol} for idx in (0, 4, 5, 6, 25, 30, 40)
        for symbol in ("TSLA", "NVDA")
    ]
    records[2]["label_end_date"] = dates[25]
    train, test, meta = shadow.split_chronological_with_embargo(
        list(reversed(records)), train_ratio=0.6, embargo_bars=20, trading_calendar=dates,
    )
    assert meta["split_date"] == dates[25] and meta["purged_n"] == 5
    assert [row["signal_date"] for row in train] == [dates[0], dates[0], dates[4]]
    assert len(test) == 6 and min(row["signal_date"] for row in test) == dates[25]


def test_four_way_replay_pairs_universe_and_reports_both_denominators():
    dates = _days(70, start=date(2026, 10, 5))
    bars = ([*dates], [float(100 + idx) for idx in range(70)])
    days = [dates[20], dates[30], dates[40]]
    thesis = {
        **_post("analyst", THESIS.replace("看多", "看空")),
        "published_at": f"{days[1]}T10:00:00+08:00",
        "first_seen": f"{days[1]}T11:00:00+08:00", "captured_at": f"{days[1]}T11:00:00+08:00",
    }
    plans = [{"signal_date": day, "symbol": "NVDA", "stance_sign": 1} for day in days]
    plans[1].update(raw_posts=[thesis], forum_sentiment=_forum("NVDA", updated_at=thesis["first_seen"]))
    replay = shadow.evaluate_shadow_schemes(plans, {"NVDA": bars}, roster={"authors": [_author("analyst")]})
    assert set(replay["schemes"]) == {
        "tech_only", "tech_plus_equal_pro", "tech_plus_platform_calibrated", "tech_plus_calibrated_resonance",
    }
    for scheme, metrics in replay["schemes"].items():
        whole, subset = metrics["all_sample"], metrics["covered_subset"]
        assert whole["n"] == whole["n_5d"] == whole["n_20d"] == 3
        assert all(f"{metric}_{days}d" in whole for days in (5, 20) for metric in ("mean_dir_return", "mae", "hit_rate"))
        if scheme == "tech_only":
            assert whole == subset and whole["hit_rate_20d"] == 1.0
        else:
            assert subset["n"] == 1 and whole["effective_coverage"] == pytest.approx(1 / 3)
            assert subset["selected_n"] == 0 and whole["hit_rate_20d"] == pytest.approx(2 / 3)
    assert replay["ordinary_heat_background"]["单日热度波动"]["n"] == 1
    assert replay["split"]["purged_n"] == 1
    assert replay["out_of_sample"]["tech_only"]["all_sample"]["n"] == 2


def test_only_visible_validated_resonance_changes_the_shadow_decision():
    dates = _days(30, start=date(2026, 11, 25))
    series = {"NVDA": (dates, [100.0 + idx for idx in range(30)])}
    roster = {"authors": [_author(f"a{i}", "x" if i < 3 else "xueqiu") for i in range(6)]}
    posts = [
        _post(row["author_id"], THESIS.replace("20%", f"{20 + idx}%").replace("看多", stance),
              platform=row["platform"])
        for idx, (row, stance) in enumerate(zip(roster["authors"], ["看空", "看多", "看多", "看空", "看空", "看多"]))
    ]
    _, cohort = _engagement()
    posts[0].update(likes=200, peer_baseline=cohort, reply_breakdown=_replies(5, 1))
    plan = {"symbol": "NVDA", "signal_date": dates[0], "stance_sign": 1, "raw_posts": posts, "as_of_iso": AS_OF}
    schemes = shadow.evaluate_shadow_schemes([plan], series, roster=roster)["schemes"]
    assert schemes["tech_plus_platform_calibrated"]["all_sample"]["selected_n"] == 1
    resonance = schemes["tech_plus_calibrated_resonance"]["all_sample"]
    assert resonance["effective_coverage"] == 1.0 and resonance["selected_n"] == 0
    posts[0]["captured_at"] = FUTURE
    schemes = shadow.evaluate_shadow_schemes([plan], series, roster=roster)["schemes"]
    assert schemes["tech_plus_calibrated_resonance"] == schemes["tech_plus_platform_calibrated"]


def test_tsla_provenance_and_snapshot_use_original_trigger_and_reviews(tmp_path):
    dates = _days(76, start=date(2026, 9, 7))
    prices = [120.0] * 35 + [118, 115, 112, 109, 106, 104, 102, 100, 99, 98, 98.5, 99.5, 100.5, 101.5,
                                102.5, 103.5, 104, 104.5, 105, 106.5, 111.5]
    prices += [112.5, 113.5, 115, 116.5, 118, 119, 120, 121.5, 122, 123, 124, 125.5, 126.5, 127.5,
               128.5, 129, 129.5, 130, 131, 132]
    day = dates[54]
    as_of = f"{day}T20:00:00+08:00"
    stamp = f"{day}T10:00:00+08:00"
    future = f"{dates[56]}T10:00:00+08:00"
    fact = {"event_id": "quarterly-report", "source": "公司公告", "title": "TSLA 季报发布", "tickers": ["TSLA"],
            "published_at": stamp, "url": "https://example.com/tsla/quarterly-report"}
    state = {
        "risk_gate": {"light": "YELLOW", "label": "黄灯控险", "as_of": stamp},
        "forum_sentiment": _forum("TSLA", warming=True, updated_at=stamp),
        "signals": [
            fact, {**fact, "url": fact["url"] + "?utm_source=example"}, {**fact, "published_at": future},
            {**fact, "event_id": "private", "title": "account balance: $84123", "url": "https://example.com/private"},
            {**fact, "event_id": "late", "first_seen": future, "url": "https://example.com/late"},
        ],
        "kol_digest": [
            _post("beth_kindig", THESIS.replace("NVDA", "TSLA"), first_seen=stamp, captured_at=stamp, published_at=stamp),
            {"handle": "coatue", "headline": THESIS.replace("NVDA", "TSLA"), "tickers": ["TSLA"], "date": day},
        ],
    }
    series = {"TSLA": (dates, prices)}
    baseline, _ = advisor.update_signal_advisor(price_series=series, data_dir=tmp_path)
    baseline_plan = next(plan for plan in baseline if plan["signal_date"] == day)
    current, _ = advisor.update_signal_advisor(state, price_series=series, data_dir=tmp_path)
    plan = next(plan for plan in current if plan["signal_date"] == day)
    assert advisor.detect_day_setup("TSLA", dates, prices, 54)["setup_code"] == "trend_reversal"
    for field in ("plan_id", "setup_code", "signal_reason", "action_plan", "invalidation", "short_review", "mid_review"):
        assert plan[field] == baseline_plan[field]
    assert plan["short_review"]["return_pct"] == pytest.approx(9.39)
    assert plan["mid_review"]["return_pct"] == pytest.approx(23.00)
    summary = plan["source_summary"]
    assert summary["trigger_tag"] == "技术面触发" and summary["risk_tag"] == "风控背景·黄灯"
    assert summary["heat_tag"] == "讨论持续升温" and summary["effective_pro_authors"] == 1
    assert summary["opinion_tag"] == "专业样本不足"
    assert [item["kind"] for item in summary["evidence_items"]] == ["pro_opinion", "fact_event"]
    assert all(set(item) == {"kind", "source", "published_at", "stance", "summary", "url"} for item in summary["evidence_items"])
    assert summary["evidence_items"][1]["stance"] == "neutral"
    assert advisor.project_signal_plan({**plan, "source_summary": []}) is None
    assert advisor.project_signal_plan({**plan, "source_summary": {**summary, "workspace": "private"}})["source_summary"] == summary
    restored, _ = advisor.try_load_public_signal_plans_from_ledger(tmp_path, state={})
    assert next(row for row in restored if row["signal_date"] == day)["source_summary"] == summary
    refreshed, _ = advisor.update_signal_advisor({}, price_series=series, data_dir=tmp_path)
    assert next(row for row in refreshed if row["signal_date"] == day)["source_summary"] == summary
    context = advisor._build_context_note("TSLA", 1, {"forum_sentiment": {"discussion_trends": {"assets": [
        {"asset": "US_AI", "windows": [{"days": 7, "label": "有升温"}]},
    ]}}})
    assert "近7日社媒温度：有升温" in context
    roster = json.loads(ROSTER.read_text(encoding="utf-8"))
    frozen = shadow.freeze_decision_snapshot(
        as_of, symbols=["TSLA"], raw_posts=state["kol_digest"], roster=roster,
        market_bars=series, forum_sentiment=state["forum_sentiment"],
    )
    replay = shadow.evaluate_shadow_schemes([frozen], series, roster={})
    tech = replay["schemes"]["tech_only"]["all_sample"]
    assert tech["n"] == 1 and tech["mean_dir_return_5d"] == pytest.approx(100 * (116.5 / 106.5 - 1))
    assert tech["mean_dir_return_20d"] == pytest.approx(100 * (131 / 106.5 - 1))
    assert replay["ordinary_heat_background"]["讨论持续升温"]["n"] == 1
