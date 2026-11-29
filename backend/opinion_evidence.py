"""Point-in-time professional opinion and discussion context rules."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable
from urllib.parse import urlsplit

from backend.runtime import BJT, finite_float, parse_iso_dt
from backend.signal_text import canon_ticker_sym, extract_tickers, normalize_url, norm_dup_key

ENGAGEMENT_METRICS = ("likes", "retweets", "replies", "impressions")
_BULL = r"看多|看涨|做多|买入|加仓|看好|\b(?:bullish|bull|buy|long(?![- ](?:term|run)))\b"
_BEAR = r"看空|看跌|做空|卖出|减仓|\b(?:bearish|bear|sell|short(?![- ](?:term|squeeze|interest)))\b"
_STANCE = re.compile(f"(?P<bull>{_BULL})|(?P<bear>{_BEAR})", re.I)
_NEGATED = re.compile(r"(?:并非|不是|并不|不|别|尚未|\b(?:not|never|don't|no longer)\s+)$", re.I)
_CLAUSES = re.compile(
    rf"[；;。！？\n]|[.!?](?=\s|$)|[，,]\s*而"
    rf"|[，,]?\s*(?:(?<!不)但(?:是)?(?!凡)|而(?=\s|看|做|对)|反之|\b(?:while|whereas|however|vs\.?)\b)"
    rf"|(?:[，,]|\band\b)\s*(?={_BULL}|{_BEAR})", re.I,
)
_CONDITION = re.compile(r"如果|假如|除非|(?<!倘)若|\b(?:if|unless|provided that)\b", re.I)
_METRIC = re.compile(
    r"\$\s*\d[\d,.]*|\d[\d,.]*\s*(?:[%％]|亿|万|元|倍|基点|bps?\b|[bmkx]\b|"
    r"billion\b|million\b|basis points?\b|美元|个百分点)|(?:营收|毛利率|目标价|revenue|margin|EPS)\s*[:：=]?\s*\d+",
    re.I,
)
_SOURCE = re.compile(
    r"https?://\S+|财报|公告|招股书|监管披露|指引|业绩会|订单|\b(?:10-[KQ]|8-K|filing|earnings|SEC|guidance|"
    r"transcript|release|conference call|order backlog)\b", re.I,
)
_CAUSE = re.compile(
    r"因为|由于|因此|因(?=\S)|带动|推动|受益于|拖累|挤压|导致|传导|意味着|从而|"
    r"\b(?:because|due to|drives?|driven by|leads? to|boosts?|pressures?|erodes?|so that)\b", re.I,
)
_HORIZON = re.compile(
    r"(?:未来|接下来|未来的)?\s*(\d+)\s*(交易日|天|周|个月|年|trading days?|days?|weeks?|months?|years?)"
    r"|下个?季度|本季(?:度)?|明年|年底|短期|中期|长期|\b(?:next quarter|this quarter|next year|"
    r"short[- ]term|medium[- ]term|long[- ]term|Q[1-4])\b", re.I,
)
_DRIVER = re.compile(
    r"需求|订单|产能|利润|成本|份额|利率|库存|供应|流动性|现金流|估值|"
    r"\b(?:demand|capacity|margin|costs?|share|rates?|supply|inventory|liquidity|valuation|cash flow)\b", re.I,
)
_RISK = re.compile(
    r"风险|失效|证伪|止损|撤销|撤回|反例|前提|仍需|\b(?:risk|caveat|invalidate[sd]?|"
    r"wrong|stop[- ]loss)\b", re.I,
)
_THRESHOLD = re.compile(
    r"跌破|低于|上破|高于|不及|未达到|回落至|(?:\b(?:below|above|falls? under|exceeds?|misses?)\b)"
    r"|[<>≤≥]", re.I,
)
_QUOTE = re.compile(r"(?im)(?:^|\s)(?:QT\s+@|Quote\s+@|转发评\s*[:：]?|引用\s*@|RT\s+@|Repost\s+@|转\s*[:：])")
_REPOST = re.compile(r"^(?:RT\s+@|Repost\s+@|转\s*[:：])", re.I)
_OFFICIAL_HOSTS = {"sec.gov", "federalreserve.gov", "ecb.europa.eu", "pbc.gov.cn", "bankofengland.co.uk", "boj.or.jp"}


def split_opinion_post_text(text: str) -> tuple[str, str, bool]:
    """Split explicitly marked quoted material from the archive's author text."""
    text = text.strip()
    marker = _QUOTE.search(text)
    if marker:
        quoted = text[marker.start():].strip()
        return text[:marker.start()].strip(), quoted, bool(_REPOST.match(text))
    return text, "", False


def is_fact_announcement(record: dict[str, Any]) -> bool:
    if record.get("kind") == "official_announcement" or record.get("is_official_announcement") is True:
        return True
    if str(record.get("source") or "").strip().lower() in {"sec edgar", "central bank release"}:
        return True
    try:
        host = urlsplit(str(record.get("url") or "")).hostname or ""
    except ValueError:
        return False
    return host.removeprefix("www.") in _OFFICIAL_HOSTS


def qualify_author_for_domain(
    author_id: str | dict[str, Any], platform: str, domain: str, roster: dict[str, Any], *, as_of_iso: str,
) -> dict[str, Any]:
    """Return the qualification for one platform identity and research domain."""
    if isinstance(author_id, dict):
        if is_fact_announcement(author_id):
            return {"qualified": False, "tier": "fact_announcement", "reason": "一手公告"}
        author_id = author_id.get("author_id") or author_id.get("author_handle")
    if (platform == "official_announcement" or is_fact_announcement({"source": platform})
            or is_fact_announcement({"source": author_id, "url": author_id})):
        return {"qualified": False, "tier": "fact_announcement", "reason": "一手公告"}
    identity = str(author_id or "").strip().lstrip("@").lower()
    platform = str(platform or "").strip().lower()
    as_of = parse_iso_dt(as_of_iso)
    entries = roster.get("authors", []) if isinstance(roster, dict) else []
    entry = next(
        (row for row in entries if isinstance(row, dict)
         and row.get("author_id") == identity and row.get("platform") == platform),
        {},
    )
    if not entry or entry.get("status") != "verified":
        reason = "资格未核验或已撤销"
    elif domain not in (entry.get("domains") or []):
        reason = "超出核验领域"
    else:
        effective = parse_iso_dt(entry.get("effective_from"))
        reviewed = parse_iso_dt(entry.get("last_reviewed_at"))
        cycle = entry.get("review_cycle_days", roster.get("review_cycle_days", 90))
        if as_of and effective and reviewed and effective <= as_of and reviewed <= as_of:
            if type(cycle) is int and 0 <= (as_of - reviewed).days <= cycle:
                return {"qualified": True, "tier": "pro", "reason": "领域资格在有效期内"}
            reason = "超过复核周期"
        else:
            reason = "决策时点未见有效资格"
    return {"qualified": False, "tier": "ordinary_observer", "reason": reason}


def _symbols(text: str, allowed: set[str] | None) -> set[str]:
    # Keep a bare, unknown all-caps word out unless it is an explicit cashtag.
    clean = re.sub(r"https?://\S+", "", text)
    symbols = {
        canon_ticker_sym(s) for source in ("forum", "kol") for s in extract_tickers(clean, source=source)
    }
    if allowed is not None:
        symbols.update(
            symbol for symbol in allowed
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])", clean)
        )
    return symbols


def _horizon_bucket(text: str) -> str:
    match = _HORIZON.search(text)
    if not match:
        return "unspecified"
    number, unit = match.groups()
    if number:
        days = int(number) * (365 if unit.startswith(("年", "year")) else 30 if unit.startswith(("个", "month"))
                              else 7 if unit.startswith(("周", "week")) else 1)
        return "short" if days <= 30 else "medium" if days <= 180 else "long"
    phrase = match.group().lower()
    if "短" in phrase or phrase.startswith("short"):
        return "short"
    return "long" if any(k in phrase for k in ("年", "长期", "year", "long")) else "medium"


def _score(text: str, parts: list[str]) -> tuple[int, int, int]:
    metric, source = bool(_METRIC.search(text)), bool(_SOURCE.search(text))
    mechanism = bool(_CAUSE.search(text))
    boundary = any(_THRESHOLD.search(part) and re.search(r"\d", part)
                   and (_RISK.search(part) or _CONDITION.search(part)) for part in parts)
    return (
        int(metric) + int(source),
        int(mechanism) + int(mechanism and bool(_HORIZON.search(text) or _DRIVER.search(text))),
        2 if boundary else int(bool(_RISK.search(text) or _CONDITION.search(text))),
    )


def extract_post_symbol_opinions(
    post: dict[str, Any], *, allowed_symbols: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract only the author's symbol-specific stance and supporting text."""
    raw = str(post.get("own_text") or "")
    own, marked_quote, is_repost = split_opinion_post_text(raw)
    quoted = str(post.get("quoted_text") or marked_quote)
    allowed = {canon_ticker_sym(str(x)) for x in allowed_symbols} if allowed_symbols is not None else None
    excluded = bool(post.get("is_repost_only") or is_repost or (quoted and not _STANCE.search(own)))
    if excluded:
        matched = _symbols(f"{own} {quoted}", allowed)
        return [
            {"symbol": symbol, "stance": "neutral", "stance_sign": 0, "excluded_reason": "repost_without_stance"}
            for symbol in sorted(matched if allowed is None else matched & allowed)
        ]

    groups: dict[str, list[tuple[str, bool]]] = {}
    previous: set[str] = set()
    leading: list[str] = []
    # Protect URLs from punctuation and conditional words in paths.
    links: list[str] = []

    def protect_link(match: re.Match[str]) -> str:
        links.append(match.group())
        return f"\x01{len(links) - 1}\x02"

    for clause in _CLAUSES.split(re.sub(r"https?://[^\s，。；！？]+", protect_link, own)):
        clause = re.sub(r"\x01(\d+)\x02", lambda m: links[int(m[1])], clause.strip())
        if not clause:
            continue
        # A symbol in the rationale does not inherit a trade stance on the causal subject.
        cause = _CAUSE.search(clause)
        subject = clause[:cause.start()] if cause and _STANCE.search(clause[:cause.start()]) else clause
        matched = _symbols(subject, allowed) or _symbols(clause, allowed)
        explicit_symbols = {
            symbol for symbol in matched
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])", subject)
        }
        matched = explicit_symbols or matched
        if matched:
            previous = matched
        elif not previous:
            leading.append(clause)
        for symbol in previous:
            groups.setdefault(symbol, []).append((clause, bool(matched)))

    result = []
    for symbol, parts in sorted(groups.items()):
        if allowed is not None and symbol not in allowed:
            continue
        supporting_parts = (leading if len(groups) == 1 else []) + [part for part, _ in parts]
        text = " ".join(supporting_parts)
        signs: set[str] = set()
        conditional = False
        pending_condition = bool(len(groups) == 1 and _CONDITION.search(" ".join(leading)))
        for part, explicit in parts:
            stance_text = re.sub(r"https?://\S+", "", part)
            condition = _CONDITION.search(stance_text)
            has_stance = False
            for match in _STANCE.finditer(stance_text):
                prefix = stance_text[:match.start()]
                if _NEGATED.search(prefix[-25:]) or (not explicit and not pending_condition):
                    continue
                has_stance = True
                if pending_condition or (condition and (
                    condition.start() < match.start() or re.search(r"才|only\s*$|\bwill\b", prefix, re.I)
                )):
                    conditional = True
                else:
                    signs.add(match.lastgroup)
            pending_condition = bool(condition and not has_stance and not signs)
        stance = next(iter(signs)) if len(signs) == 1 else "conditional" if not signs and conditional else "neutral"
        evidence, reasoning, counter = _score(text, supporting_parts)
        total = evidence + reasoning + counter
        result.append({
            "symbol": symbol, "stance": stance, "stance_sign": {"bull": 1, "bear": -1}.get(stance, 0),
            "horizon_bucket": _horizon_bucket(text), "summary": text,
            "evidence_score": evidence, "reasoning_score": reasoning, "counter_score": counter,
            "total_score": total, "passes_quality_gate": total >= 4 and evidence >= 1 and reasoning >= 1,
        })
    if quoted and not any(item["stance_sign"] for item in result):
        matched = _symbols(f"{own} {quoted}", allowed)
        return [
            {"symbol": symbol, "stance": "neutral", "stance_sign": 0, "excluded_reason": "repost_without_stance"}
            for symbol in sorted(matched if allowed is None else matched & allowed)
        ]
    return result


def observation_at(value: Any) -> datetime | None:
    """Resolve a capture time expressed as an ISO timestamp or Unix seconds."""
    if type(value) in (int, float):
        try:
            return datetime.fromtimestamp(value, tz=BJT)
        except (ValueError, OverflowError, OSError):
            return None
    return parse_iso_dt(value)


def _first_seen(post: dict[str, Any]) -> datetime | None:
    # If both forms exist, the later bound is the safe one.
    return max(filter(None, (observation_at(post.get(key)) for key in ("first_seen_ts", "first_seen"))), default=None)


def _metric_value(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def observed_post_as_of(post: dict[str, Any], as_of: datetime) -> dict[str, Any] | None:
    """Keep a visible post and remove interaction observations unavailable at the decision."""
    seen = _first_seen(post)
    published = observation_at(post.get("published_at"))
    if not seen or not published or max(seen, published) > as_of:
        return None
    out = {**post, "as_of": as_of.isoformat()}
    captured = observation_at(post.get("captured_at"))
    if not captured or not seen <= captured <= as_of:
        for key in (*ENGAGEMENT_METRICS, "captured_at", "reply_breakdown", "peer_baseline"):
            out.pop(key, None)
    else:
        replies = post.get("reply_breakdown")
        if isinstance(replies, dict) and "captured_at" in replies:
            reply_at = observation_at(replies["captured_at"])
            if not reply_at or not seen <= reply_at <= as_of:
                out.pop("reply_breakdown", None)
        baseline = post.get("peer_baseline")
        if isinstance(baseline, dict):
            cohort_at = observation_at(baseline.get("as_of") or baseline.get("captured_at"))
            if cohort_at and cohort_at > as_of:
                out.pop("peer_baseline", None)
            elif isinstance(baseline.get("samples"), list):
                out["peer_baseline"] = {
                    **baseline,
                    "samples": [
                        sample for sample in baseline["samples"] if isinstance(sample, dict)
                        and (sample_at := observation_at(sample.get("captured_at")) or cohort_at)
                        and sample_at <= as_of
                    ],
                }
    for key in ENGAGEMENT_METRICS:
        out[key] = _metric_value(out.get(key))
    return out


def observed_forum_as_of(forum: Any, as_of: datetime) -> dict[str, Any]:
    """Keep dated trend windows and hotlist rows visible at the cutoff."""
    if not isinstance(forum, dict):
        return {}
    updated = observation_at(forum.get("updated_at_bjt") or forum.get("captured_at"))
    if updated and updated > as_of:
        return {}
    out: dict[str, Any] = {}
    if updated:
        out["updated_at_bjt"] = updated.isoformat()
    trends = forum.get("discussion_trends")
    if isinstance(trends, dict):
        trend_stamp = trends.get("captured_at") or trends.get("as_of")
        trend_at = observation_at(trend_stamp)
        if trend_at and trend_at <= as_of and (
            len(str(trend_stamp)) != 10 or trend_at.date() < as_of.date() or updated
        ):
            out["discussion_trends"] = trends
    hotlist = []
    for row in forum.get("hot_discussions") or []:
        if isinstance(row, dict):
            row_at = observation_at(row.get("captured_at") or row.get("published_at")) or updated
            if row_at and row_at <= as_of:
                hotlist.append(row)
    if hotlist:
        out["hot_discussions"] = hotlist
    return out


def _age_bucket(post: dict[str, Any], captured: datetime) -> str:
    published = observation_at(post.get("published_at"))
    if not published or post.get("time_precision") == "date_only" or captured < published:
        age = post.get("age_bucket")
        return age if age in ("1h", "6h", "24h", "older") else ""
    hours = (captured - published).total_seconds() / 3600
    return "1h" if hours <= 1 else "6h" if hours <= 6 else "24h" if hours <= 24 else "older"


def evaluate_engagement_resonance(
    post: dict[str, Any], peer_baseline: dict[str, Any] | None = None,
    reply_breakdown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare same-cohort counts and require independently sampled reply stance."""
    metrics = {key: _metric_value(post.get(key)) for key in ENGAGEMENT_METRICS}
    as_of = observation_at(post.get("as_of") or post.get("as_of_iso"))
    captured = observation_at(post.get("captured_at"))
    published = observation_at(post.get("published_at"))
    seen = _first_seen(post)
    comparable = bool(as_of and captured and captured <= as_of
                      and (not published or published <= captured) and (not seen or seen <= captured))
    baseline = peer_baseline if isinstance(peer_baseline, dict) else {}
    cohort = {
        "platform": post.get("platform"), "author_tier": post.get("author_tier"),
        "content_type": post.get("content_type") or "original",
        "age_bucket": _age_bucket(post, captured) if comparable else "",
    }
    baseline_at = observation_at(baseline.get("as_of") or baseline.get("captured_at"))
    z_scores: dict[str, float] = {}
    if comparable and (not baseline_at or baseline_at <= as_of) and all(
        value and baseline.get(key) == value for key, value in cohort.items()
    ):
        samples = [
            row for row in (baseline.get("samples") or []) if isinstance(row, dict)
            and (stamp := observation_at(row.get("captured_at")) if "captured_at" in row else baseline_at)
            and stamp <= as_of and all(key not in row or row[key] == value for key, value in cohort.items())
            and (not post.get("post_id") or row.get("post_id") != post["post_id"])
        ]
        for key, value in metrics.items():
            peers = [point for row in samples if (point := _metric_value(row.get(key))) is not None]
            if value is None or not peers:
                continue
            center = median(peers)
            mad = median(abs(point - center) for point in peers)
            raw_z = (value - center) / max(1.0, 1.4826 * mad)
            z_scores[key] = max(-2.5, min(2.5, raw_z * len(peers) / (len(peers) + 5)))
    z_score = median(z_scores.values()) if z_scores else None
    replies = reply_breakdown if isinstance(reply_breakdown, dict) else {}
    support, oppose, question, independent = (
        _metric_value(replies.get(key))
        for key in ("support_count", "oppose_count", "question_count", "independent_repliers")
    )
    reply_at = observation_at(replies.get("captured_at")) if "captured_at" in replies else captured
    total = (support or 0) + (oppose or 0) + (question or 0)
    validated = bool(
        comparable and replies.get("validated") is not False and reply_at and reply_at <= as_of
        and (not seen or seen <= reply_at) and (not published or published <= reply_at)
        and None not in (support, oppose, question, independent)
        and 0 < total <= independent and (metrics["replies"] is None or independent <= metrics["replies"])
    )
    state, factor = "unverified", 1.0
    if z_score is not None and validated:
        state = "neutral"
        if z_score >= 1.0 and oppose >= max(2, support):
            state = "divergent"
        elif support >= 3 and support >= 2 * oppose and z_score > 0:
            state, factor = "supportive", 1.0 + min(0.25, z_score / 10)
    if captured and as_of and not comparable:
        metrics = dict.fromkeys(ENGAGEMENT_METRICS)
    exposure = metrics["impressions"]
    rate = sum(metrics[key] for key in ENGAGEMENT_METRICS[:3]) / exposure if (
        comparable and exposure and all(metrics[key] is not None for key in ENGAGEMENT_METRICS[:3])
    ) else None
    return {
        **metrics, "engagement_rate": rate, "z_score": z_score, "reply_stance_validated": validated,
        "resonance_state": state, "resonance_factor": factor,
    }


def aggregate_symbol_opinion_layer(
    symbol: str, domain: str, posts: Iterable[dict[str, Any]], *, roster: dict[str, Any], as_of_iso: str,
    window_days: int = 14, platform_reliability: dict[str, float] | None = None,
    enable_resonance: bool = False, offline_platforms: Iterable[str] = (),
) -> dict[str, Any]:
    """Aggregate independent, qualified opinions with non-redistributing author and platform caps."""
    symbol = canon_ticker_sym(symbol)
    as_of = observation_at(as_of_iso)
    candidates = []
    excluded: Counter[str] = Counter()
    missing: set[str] = set()
    offline = set(offline_platforms)
    if as_of:
        for raw in posts:
            if not isinstance(raw, dict) or (post := observed_post_as_of(raw, as_of)) is None:
                continue
            published = observation_at(post["published_at"])
            if window_days <= 0 or not as_of - timedelta(days=window_days) <= published <= as_of:
                continue
            platform = str(post.get("platform") or "").lower()
            author = str(post.get("author_id") or post.get("author_handle") or "").lstrip("@").lower()
            qualifications = qualify_author_for_domain(post, platform, domain, roster, as_of_iso=as_of_iso)
            if qualifications["tier"] == "fact_announcement":
                if symbol in (post.get("tickers") or []) or symbol in _symbols(str(post.get("own_text") or ""), {symbol}):
                    excluded["fact_announcement"] += 1
                continue
            for item in extract_post_symbol_opinions(post, allowed_symbols={symbol}):
                reason = item.get("excluded_reason")
                if not reason and post.get("config_role") == "news_wire":
                    reason = "ordinary_observer"
                if not reason and item["stance_sign"] == 0:
                    reason = item["stance"]
                if not reason and not qualifications["qualified"]:
                    reason = qualifications["tier"]
                if not reason and not item["passes_quality_gate"]:
                    reason = "low_quality"
                if reason:
                    excluded[reason] += 1
                    continue
                candidates.append((published, post, item, platform, author))

    selected: list[dict[str, Any]] = []
    keys: set[tuple[str, str]] = set()
    fingerprints: set[tuple[str, str]] = set()
    for published, post, item, platform, author in sorted(
        candidates,
        key=lambda row: (row[0], _first_seen(row[1]), str(row[1].get("post_id") or ""), row[4], row[2]["summary"]),
        reverse=True,
    ):
        key = (author, item["horizon_bucket"])
        text = item["summary"]
        source_links = (
            f"source:{url}:{','.join(metrics)}"
            for link in re.findall(r"https?://\S+", text)
            if (url := normalize_url(link.rstrip(").,，。"))) and (metrics := _METRIC.findall(text))
        )
        thesis_keys = {
            (item["stance"], evidence) for evidence in (
                str(post.get("thesis_fingerprint") or ""),
                normalize_url(post.get("report_url")), normalize_url(post.get("url")), norm_dup_key(text), *source_links,
            ) if evidence
        }
        if key in keys or thesis_keys & fingerprints:
            excluded["duplicate_thesis"] += 1
            continue
        keys.add(key)
        fingerprints.update(thesis_keys)
        resonance = evaluate_engagement_resonance(
            {**post, "author_tier": "pro"}, post.get("peer_baseline"), post.get("reply_breakdown"),
        )
        if resonance["impressions"] is None:
            missing.add("曝光分母未采集")
        if not resonance["reply_stance_validated"]:
            missing.add("原帖回复明细未采集")
        reliability = finite_float((platform_reliability or {}).get(platform), 1.0)
        reliability = reliability if reliability > 0 else 1.0
        decay = 0.5 ** ((as_of - published).total_seconds() / 86400 / window_days)
        factor = resonance["resonance_factor"] if enable_resonance else 1.0
        base_weight = item["total_score"] / 6 * decay * factor
        raw_weight = finite_float(base_weight * reliability)
        selected.append({
            **item, "kind": "pro_opinion", "source": str(post.get("display_name") or f"@{author}"),
            "author_id": author, "platform": platform, "published_at": str(post["published_at"]),
            "url": str(post.get("url") or ""), "raw_weight": raw_weight or base_weight,
            "resonance_state": resonance["resonance_state"], "resonance_factor": factor,
        })

    max_weight = max((row["raw_weight"] for row in selected), default=1.0)
    total_weight = sum(row["raw_weight"] / max_weight for row in selected)
    author_weights: Counter[str] = Counter()
    platform_weights: Counter[str] = Counter()
    for row in selected:
        row["normalized_weight"] = (row["raw_weight"] / max_weight) / total_weight
        author_weights[row["author_id"]] += row["normalized_weight"]
    for row in selected:
        author_total = author_weights[row["author_id"]]
        row["capped_weight"] = row["normalized_weight"] * (0.20 / author_total if author_total > 0.20 else 1.0)
        platform_weights[row["platform"]] += row["capped_weight"]
    for row in selected:
        platform_total = platform_weights[row["platform"]]
        if platform_total > 0.50:
            row["capped_weight"] *= 0.50 / platform_total
    total_capped = sum(row["capped_weight"] for row in selected)
    bull = [row for row in selected if row["stance"] == "bull"]
    authors = len(author_weights)
    diversity = ("no_pro_sample" if authors == 0 else "single_source" if authors == 1
                 else "insufficient_diversity" if total_capped < 0.999 else "ok")
    return {
        "bull_count": len(bull), "bear_count": len(selected) - len(bull),
        "effective_pro_authors": authors, "platforms_covered": sorted(platform_weights),
        "missing_platforms": sorted(offline), "missing_dimensions": sorted(missing),
        "excluded_breakdown": dict(sorted(excluded.items())),
        "raw_bull_ratio": sum(row["normalized_weight"] for row in bull) if selected else None,
        "capped_net_score": max(-1.0, min(1.0, sum(row["stance_sign"] * row["capped_weight"] for row in selected))),
        "diversity_flag": diversity, "has_divergent_replies": any(row["resonance_state"] == "divergent" for row in selected),
        "evidence_items": sorted(selected, key=lambda row: row["capped_weight"], reverse=True)[:4],
    }


def summarize_ordinary_heat_context(
    symbol: str, track_id: str, forum_sentiment: dict[str, Any] | None,
) -> dict[str, Any]:
    """Read comparable discussion windows and surface isolated hotlist activity as context."""
    forum = forum_sentiment if isinstance(forum_sentiment, dict) else {}
    trends = forum.get("discussion_trends")
    assets = trends.get("assets", []) if isinstance(trends, dict) else []
    asset = next((row for row in assets if isinstance(row, dict) and row.get("asset") == (track_id or symbol)), {})
    windows = {
        row["days"]: row for row in asset.get("windows") or []
        if isinstance(row, dict) and row.get("days") in (7, 30, 90)
    }
    week = windows.get(7, {})
    warming = {
        row.get("platform") for row in (week.get("sources") or [])
        if isinstance(row, dict) and row.get("platform") and row.get("state") == "warming"
        and row.get("comparable") is not False
    }
    hotlist = [
        row for row in (forum.get("hot_discussions") or [])
        if isinstance(row, dict) and (
            row.get("track_id") == (track_id or symbol)
            or symbol in (row.get("tickers") or []) or canon_ticker_sym(symbol) in _symbols(
                f"{row.get('title') or ''} {row.get('topic') or ''}", {canon_ticker_sym(symbol)}
            )
        )
    ]
    if len(warming) >= 2 and week.get("state") in (None, "warming"):
        tag = "讨论持续升温"
    elif hotlist or week.get("state") in ("daily_spike", "hotlist_spike"):
        tag = "单日热度波动"
    elif not week or week.get("state") == "insufficient":
        tag = "热度样本不足"
    else:
        tag = ""
    return {"heat_tag": tag, "discussion_windows": {days: row.get("state") for days, row in windows.items()}}
