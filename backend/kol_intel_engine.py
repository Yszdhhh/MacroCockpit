"""KOL historical backtest evaluator, Chinese view distiller, and signal converter."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from bisect import bisect_left
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR.parent))

from backend.guardrails import (
    FORBIDDEN_TERMS as FORBIDDEN_TERMS,
    has_private_article_content,
    safe_article_filename,
    sanitize_public_value,
    scrub_forbidden,
)
from backend.runtime import (
    BJT,
    DATA_DIR,
    UTC,
    atomic_write_json,
    read_json_safe as _read_json,
    resolve_kol_dir,
)
from backend.calendar_events import us_eastern_to_utc
from backend.fred_and_market import FRED_CACHE_PATH
from backend.kol_stance import (
    KOL_BACKTEST_RULES_VERSION,
    KOL_STANCE_RULES_VERSION,
    aggregate_kol_stance_views,
    canonical_kol_post_id,
    extract_kol_post_claims,
    get_kol_stance_mode,
    is_explicit_reversal_text,
    parse_kol_header_timestamp,
    parse_published_sort_key,
)
from backend.opinion_evidence import ENGAGEMENT_METRICS, split_opinion_post_text
from backend.signal_text import AI_TOKEN_CONTEXT_RE, CRYPTO_EXPLICIT_RE, classify_kol_topic, extract_tickers as _extract_tickers

extract_tickers = partial(_extract_tickers, source="kol")

DEFAULT_KOL_DIR = resolve_kol_dir()
DEFAULT_STOCK_PROFILES_CACHE_PATH = DATA_DIR / "stock_profiles_cache.json"
DEFAULT_FRED_CACHE_PATH = FRED_CACHE_PATH
DEFAULT_SCORECARD_CACHE_PATH = DATA_DIR / "kol_scorecard_cache.json"

MIN_VERIFIED_SAMPLE = 5
CONSOLIDATION_DAYS = 5
LOOKAHEAD_DAYS_5 = 5
LOOKAHEAD_DAYS_20 = 20

# Pure news wires / spam accounts to exclude from KOL evaluation & article digests
MEDIA_WIRE_HANDLES: frozenset[str] = frozenset(
    {
        "benzinga",
        "deitaone",
        "firstsquawk",
        "watcherguru",
        "stockmktnewz",
        "reuters",
        "business",
        "bloomberg",
        "ft",
        "cnbc",
        "wsjmarkets",
        "yahoofinance",
        "investing.com",
        "investingcom",
        "politlcsglobal",
        "politlcsuk",
        "therundownai",
        "theblock__",
        "theblock",
        "csis",
        "fxhedge",
        "zerohedge",
        "unusualwhales_news",
        "financialjuice",
        "tier10k",
        "newsquawk",
    }
)

# Official AI labs / research leaders allowed in quality longform articles when deep & substantial
OFFICIAL_AI_RESEARCH_HANDLES: frozenset[str] = frozenset(
    {
        "openai",
        "anthropicai",
        "googleai",
        "deepmind",
        "nvidia",
        "karpathy",
        "sama",
        "gdb",
        "demishassabis",
        "ylecun",
    }
)

# Backtest symbol mapping (to real price series keys)
_BACKTEST_PRICE_ALIASES: dict[str, str] = {
    "SPY": "SP500",
    "SPX": "SP500",
    "SP500": "SP500",
    "GLD": "GOLD",
    "XAU": "GOLD",
    "GOLD": "GOLD",
    "USO": "WTI",
    "WTI": "WTI",
    "DXY": "DOLLAR",
    "DOLLAR": "DOLLAR",
    "BTC": "BTC",
}

# Stance regexes with negation awareness
_BULL_RE = re.compile(
    r"(?i)\b(?:bull|bullish|buy|buying|bought|long|longing|breakout|rally|rallies|accumulate|"
    r"undervalued|upside|rebound|recovery|outperform|beat|beats|surge|soar|boom|tailwind|"
    r"accelerate|accelerating|constrained\s+to|price\s+hike|raise\s+guidance|upgraded?)\b|"
    r"看多|看好|看涨|抄底|做多|突破|低估|反弹|利好|买入|加仓|建仓|见底|回暖|超预期|大涨|走强|上修|上调|供不应求|景气|顺风|增持"
)
_BEAR_RE = re.compile(
    r"(?i)\b(?:bear|bearish|short|shorting|sell|selling|sold|crash|dump|bubble|overvalued|"
    r"recession|outflow|warning|beware|breakdown|liquidation|risk-off|tightening|headwind|"
    r"selloff|sell-off|plunge|drop|decline|slump|weak|miss|missed|cut\s+guidance|downgrade|"
    r"drawdown|default|bankrupt|layoff|tariff\s+shock)\b|"
    r"看空|看跌|做空|暴跌|泡沫|减仓|清仓|止损|破位|风险|利空|抽血|崩盘|熊市|缩表|承压|撤退|"
    r"割肉|抛售|亏损|下跌|跌至|爆仓|砸盘|恐慌|走弱|不及预期|下修|下调|收紧|鹰派|警惕|高估|见顶"
)
_NEGATION_PREFIX_RE = re.compile(
    r"(?i)(?:\b(?:not|never|no|hardly|unlikely\s+to|don't|do\s+not|isn't|aren't|won't)\s+$|"
    r"(?:并非|不是|并不|不要|别|切勿|尚未|难以)$)"
)
_FALSE_BEAR_PHRASES_RE = re.compile(r"(?i)\b(?:short\s+squeeze|short\s+term|short-term|shortage|short\s+supply|in\s+short|sell\s+out|sold\s+out|drop\s+in\s+yields)\b")
_FALSE_BULL_PHRASES_RE = re.compile(r"(?i)\b(?:long\s+term|long-term|long\s+run|long\s+way|before\s+long|bull\s+trap)\b")

_FINANCE_ENTITY_RE = re.compile(
    r"(?i)(?:\$[A-Z]{2,5}\b|\b(?:fed|fomc|cpi|pce|gdp|ism|nfp|powell|treasury|yields?|rates?|"
    r"inflation|deflation|recession|liquidity|deficit|debt|tariff|equity|equities|stocks?|"
    r"market|markets|nasdaq|sp500|s&p|dow|russell|vix|etf|options?|option\s+(?:calls?|puts?)|"
    r"(?:calls?|puts?)\s+(?:sweep|sweeps|flow|volume|oi|open\s+interest)|call/put|put/call|gamma|strike\s+price|"
    r"earnings|revenue|guidance|margin|capex|valuation|pe\s+ratio|buyback|dividend|"
    r"semiconductor|gpu|hbm|dram|nand|cowos|foundry|wafer|datacenter|data\s+center|"
    r"bitcoin|crypto|btc|eth|sol|stablecoin|usdc|usdt|on-?chain|whale|exchange|defi|perp|"
    r"gold|silver|crude|oil|wti|brent|dollar|dxy|fx|yen|jpy|eur|cnh|portfolio|hedge)\b|"
    r"美联储|联储|利率|降息|加息|通胀|通缩|非农|美债|收益率|财政|赤字|流动性|估值|市盈率|"
    r"财报|营收|利润|毛利率|资本开支|回购|股息|期权|看涨期权|看跌期权|做多|做空|看多|看空|牛市|熊市|回调|"
    r"仓位|止损|杠杆|量化|因子|回撤|波动率|标普|纳指|美股|港股|A股|半导体|晶圆|算力|"
    r"芯片|存储|链上|巨鲸|鲸鱼|交易所|稳定币|比特币|以太坊|加密货币|黄金|原油|美元|汇率|股市|股票|股价|市场|宏观|经济|关税)"
)

_OPTIONS_EXPLICIT_RE = re.compile(
    r"(?i)\b(?:options?|option\s+(?:calls?|puts?)|(?:calls?|puts?)\s+(?:sweep|sweeps|flow|volume|oi|open\s+interest)|"
    r"(?:call|put)\s+option|call/put|put/call|gamma|dark\s+pool|strike\s+price)\b|期权|看涨期权|看跌期权"
)

_CHATTER_NOISE_RE = re.compile(
    r"(?i)(?:happy\s+thanksgiving|merry\s+christmas|good\s+morning|standup\s+comedy|"
    r"updog|mimosas|breakfast|breakkie|bands\s+have\s+the\s+most\s+misleading|"
    r"manage\s+women['’]s\s+emotions|psychology\s+of\s+money\s+podcast|"
    r"being\s+an\s+expert\s+on\s+a\s+life|how\s+do\s+you\s+come\s+up\s+with\s+your\s+jokes)"
)

_AD_FOOTER_RE = re.compile(
    r"(?:本条由\s*@\S+\s*赞助.*|[-—]{6,}\s*#?(?:Bitget|OKX|Bybit|Binance).*|"
    r"「?(?:Bitget|OKX|Bybit)[^」\n]*(?:返现|邀请|VIP|买美股).*)",
    re.IGNORECASE | re.DOTALL,
)

_CATEGORY_LABEL_MAP: dict[str, str] = {
    "macro": "宏观与流动性",
    "us-stocks": "AI与美股",
    "quant": "量化与因子",
    "crypto": "加密与链上",
    "investing": "长期配置",
}

_GROUP_LABEL_MAP: dict[str, str] = {
    "macro": "宏观与风控",
    "us-stocks": "AI与美股",
    "quant": "量化与配置",
    "crypto": "加密与链上",
    "investing": "量化与配置",
}

_ROLE_LABEL_MAP: dict[str, str] = {
    "macro_guru": "宏观策略",
    "hedge_fund": "机构投研",
    "ai_semi": "AI算力产业",
    "quant_trader": "量化系统",
    "crypto_alpha": "加密链上",
    "news_wire": "媒体快讯",
}

_TRANSLATION_TOPICS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(?:cowos|packaging|foundry|wafer|tsmc)\b|台积电"), "先进封装与晶圆产能"),
    (re.compile(r"(?i)\b(?:hbm4?|dram|nand|memory|storage)\b|存储|美光"), "存储与高带宽内存供需"),
    (re.compile(r"(?i)\b(?:blackwell|rubin|gpu|datacenter|capex)\b|data\s+center|算力|服务器"), "AI算力资本开支"),
    (re.compile(r"(?i)purchase\s+commitments|\b(?:backlog|constrained)\b|supply\s+chain|供应链|排产"), "算力供应链订单约束"),
    (re.compile(r"(?i)\b(?:earnings|revenue|guidance|margin|eps)\b|财报|营收|利润|指引"), "业绩指引与盈利兑现"),
    (re.compile(r"(?i)\b(?:fed|fomc|powell|interest\s+rate)\b|rate\s+cut|rate\s+hike|美联储|降息|加息|利率"), "美联储利率路径"),
    (re.compile(r"(?i)\b(?:cpi|pce|inflation|stagflation)\b|通胀|物价"), "通胀粘性与政策掣肘"),
    (re.compile(r"(?i)\b(?:deficit|fiscal|treasury|auction|debt)\b|bond\s+yield|财政|赤字|美债|发债"), "财政赤字与美债供给"),
    (re.compile(r"(?i)\b(?:sp500|nasdaq|qqq|spy|correction|breadth|drawdown)\b|s&p\s*500|回调|市场宽度|均线"), "美股指数与市场宽度"),
    (_OPTIONS_EXPLICIT_RE, "期权资金流与波动"),
    (re.compile(r"(?i)\b(?:whale|on-?chain|inflow|outflow)\b|鲸鱼|链上|交易所|转入|转出"), "链上巨鲸与筹码流向"),
    (CRYPTO_EXPLICIT_RE, "加密资金面与周期"),
    (re.compile(r"(?i)\b(?:gold|silver|oil|wti|brent|commodity)\b|黄金|原油|大宗"), "大宗商品与避险资产"),
    (re.compile(r"(?i)\b(?:tariff|sanction|geopolit\w*)\b|export\s+control|关税|制裁|出口管制|地缘"), "地缘政策与贸易冲击"),
    (re.compile(r"(?i)\b(?:valuation|multiple|bubble|overvalued|undervalued)\b|估值|泡沫|低估"), "估值性价比与风险溢价"),
)


def sanitize_output(obj: Any) -> Any:
    return sanitize_public_value(obj, scrub_keys=True, skip_keys=frozenset())


def _is_media_wire(handle: str, acct_info: dict[str, Any] | None = None, *, allow_official_ai: bool = False) -> bool:
    h_low = handle.strip().lower()
    if h_low in MEDIA_WIRE_HANDLES:
        return True
    if allow_official_ai and h_low in OFFICIAL_AI_RESEARCH_HANDLES:
        return False
    if acct_info:
        if str(acct_info.get("role") or "").lower() == "news_wire":
            return True
        if str(acct_info.get("type") or "").lower() == "news":
            if allow_official_ai and h_low in OFFICIAL_AI_RESEARCH_HANDLES:
                return False
            return True
    return False


def _infer_category(handle: str, subdir: str, acct_info: dict[str, Any]) -> str:
    cat = str(acct_info.get("category") or "").strip().lower()
    if cat in _CATEGORY_LABEL_MAP:
        return cat
    sub = subdir.strip().lower()
    if sub in _CATEGORY_LABEL_MAP:
        return sub
    tags = {str(t).strip().lower() for t in (acct_info.get("tags") or [])}
    if "加密" in tags or "链上分析" in tags:
        return "crypto"
    if "量化" in tags or "因子" in tags:
        return "quant"
    if "宏观" in tags and "美股" not in tags and "ai" not in tags:
        return "macro"
    if "投资" in tags and "美股" not in tags:
        return "investing"
    return "us-stocks"


def _infer_role_label(category: str, acct_info: dict[str, Any]) -> str:
    role = str(acct_info.get("role") or "").strip().lower()
    if role in _ROLE_LABEL_MAP:
        return _ROLE_LABEL_MAP[role]
    tags = " ".join(str(t) for t in (acct_info.get("tags") or []))
    focus = str(acct_info.get("focus") or "")
    combined = f"{tags} {focus}".lower()
    if any(k in combined for k in ("机构", "高盛", "aqr", "hedge", "fomc", "经济学家")):
        return "机构投研"
    if any(k in combined for k in ("半导体", "存储", "ai", "芯片", "机器人")):
        return "AI算力产业"
    if category == "crypto" or "链上" in combined or "鲸鱼" in combined:
        return "加密链上"
    if category == "quant" or "量化" in combined or "因子" in combined:
        return "量化系统"
    if category == "macro" or "宏观" in combined or "利率" in combined:
        return "宏观策略"
    if category == "investing":
        return "长期配置"
    return "美股实战"


def _strip_tweet_noise(raw_text: str) -> str:
    s = raw_text.strip()
    s = _AD_FOOTER_RE.sub("", s).strip()
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_third_party_rt(raw_text: str, handle: str) -> bool:
    m = re.match(r"^\s*RT\s+@([A-Za-z0-9_]+)\s*:", raw_text, re.IGNORECASE)
    if not m:
        return False
    return m.group(1).lower() != handle.lower()


def _detect_stance(text: str) -> tuple[str, float]:
    """Return ('偏多'|'偏空'|'中性', directional_score in [-1.0, 1.0])."""
    cleaned = _FALSE_BEAR_PHRASES_RE.sub(" ", text)
    cleaned = _FALSE_BULL_PHRASES_RE.sub(" ", cleaned)

    bull_hits = 0
    for m in _BULL_RE.finditer(cleaned):
        prefix = cleaned[max(0, m.start() - 18) : m.start()]
        if _NEGATION_PREFIX_RE.search(prefix):
            bull_hits -= 1
        else:
            bull_hits += 1

    bear_hits = 0
    for m in _BEAR_RE.finditer(cleaned):
        prefix = cleaned[max(0, m.start() - 18) : m.start()]
        if _NEGATION_PREFIX_RE.search(prefix):
            bear_hits -= 1
        else:
            bear_hits += 1

    bull_n = max(0, bull_hits)
    bear_n = max(0, bear_hits)
    if bull_n == 0 and bear_n == 0:
        return ("中性", 0.0)
    total = bull_n + bear_n
    score = (bull_n - bear_n) / (total + 1.0)
    if bull_n > bear_n and score >= 0.15:
        return ("偏多", round(score, 3))
    if bear_n > bull_n and score <= -0.15:
        return ("偏空", round(score, 3))
    return ("中性", round(score, 3))


def _is_market_relevant(text: str, tickers: list[str]) -> bool:
    if not text or len(text.strip()) < 14:
        return False
    if _CHATTER_NOISE_RE.search(text) and not tickers:
        return False
    if tickers:
        return True
    return bool(_FINANCE_ENTITY_RE.search(text))


def _parse_daily_file(
    path: Path,
    subdir: str,
    *,
    as_of_date: date,
) -> tuple[str, list[dict[str, Any]]]:
    """Parse one daily KOL note file into structured per-tweet records."""
    fname = path.name
    if "profile" in fname.lower() or fname.lower().startswith(("readme", "kol_", "library_")):
        return ("", [])

    m_std = re.match(r"^(\d{4}-\d{2}-\d{2})_([A-Za-z0-9_.-]+)\.md$", fname)
    if not m_std:
        return ("", [])

    file_date_str = m_std.group(1)
    handle_raw = re.sub(r"_scraped$", "", m_std.group(2), flags=re.IGNORECASE)
    handle = handle_raw.lower()
    try:
        file_date = datetime.strptime(file_date_str, "%Y-%m-%d").date()
    except ValueError:
        return ("", [])

    if file_date > as_of_date:
        return ("", [])

    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ("", [])

    if "_无新内容_" in txt or len(txt.strip()) < 80:
        return (handle, [])

    tweets: list[dict[str, Any]] = []
    # Standard daily note blocks: ### 1. [11月25日 20:43] or ### 1. [06-21 01:17] or ### 2025-11-14 | ...
    parts = re.split(r"(?m)^###\s+", txt)
    for blk in parts[1:]:
        lines = blk.splitlines()
        if not lines:
            continue
        hdr = lines[0].strip()
        ts_meta = parse_kol_header_timestamp(hdr, ref_date=file_date)
        time_precision = ts_meta["time_precision"]
        published_at = ts_meta["published_at"]
        tweet_date: date | None = None
        if ts_meta["date"]:
            try:
                tweet_date = date.fromisoformat(ts_meta["date"])
            except ValueError:
                tweet_date = None

        if tweet_date is not None and tweet_date > as_of_date:
            continue
        if time_precision == "minute" and published_at:
            pub_dt_chk = datetime.fromisoformat(published_at)
            # Zero-lookahead guard when caller passes an intraday cutoff on as_of_date
            if pub_dt_chk.date() > as_of_date:
                continue

        quote_lines: list[str] = []
        body_lines: list[str] = []
        url = ""
        likes = 0
        retweets = 0

        for ln in lines[1:]:
            s = ln.strip()
            if s.startswith(">"):
                quote_lines.append(s.lstrip("> ").strip())
            elif re.search(r"https?://(?:x|twitter)\.com/[A-Za-z0-9_]+/status/\d+", s):
                m_u = re.search(r"https?://(?:x|twitter)\.com/[A-Za-z0-9_]+/status/\d+", s)
                if m_u:
                    url = m_u.group(0)
            elif s.startswith(("- 转发", "- RT", "- 互动")):
                m_rt = re.search(r"(?:转发|RT)\s*[:：]\s*(\d+)", s)
                m_lk = re.search(r"(?:点赞|❤️)\s*[:：]\s*(\d+)", s)
                if m_rt:
                    retweets = int(m_rt.group(1))
                if m_lk:
                    likes = int(m_lk.group(1))
            elif s and not s.startswith(("-", "*", "#")):
                body_lines.append(s)

        raw_body = "\n".join(quote_lines if quote_lines else body_lines).strip()
        if not raw_body:
            continue

        third_party_rt = _is_third_party_rt(raw_body, handle_raw)
        stripped_noise = _strip_tweet_noise(raw_body)
        clean_body = re.sub(r"^RT\s+@[A-Za-z0-9_]+\s*:\s*", "", stripped_noise, flags=re.IGNORECASE).strip()
        if len(clean_body) < 10:
            continue

        is_longform = "【X长文】" in raw_body or len(clean_body) >= 420
        raw_tickers = extract_tickers(clean_body)
        if not _is_market_relevant(clean_body, raw_tickers):
            continue

        legacy_stance, legacy_conv = _detect_stance(clean_body)
        # Only historical timeline archives on/before 2026-11-23 (before scraper wrote status URLs) may verify via archive metadata;
        # any newer post missing a status URL stays source_verified=False and is excluded from voting, backtest, and broadcast!
        is_hist_archive = (
            (not url)
            and bool(handle_raw)
            and time_precision in ("minute", "date_only")
            and file_date <= date(2026, 11, 23)
            and ("抓取源" in txt[:500] or "关注领域" in txt[:500])
        )
        claims = extract_kol_post_claims(
            raw_text=stripped_noise,
            handle=handle_raw,
            published_at=published_at,
            time_precision=time_precision,
            url=url,
            category=subdir,
            archive_verified=is_hist_archive,
        )
        mode = get_kol_stance_mode()
        if mode == "legacy":
            stance = legacy_stance
            stance_label = "看多" if legacy_stance == "偏多" else ("看空" if legacy_stance == "偏空" else "中性")
            conv_score: float | None = legacy_conv
            tickers = raw_tickers
            eligible_for_vote = (not third_party_rt) and bool(url) and time_precision != "missing"
        else:
            stance = claims["stance"]
            stance_label = claims["stance_label"]
            conv_score = claims["score"]
            tickers = claims["tickers"] or raw_tickers
            eligible_for_vote = claims["eligible_for_vote"]

        has_numbers = bool(re.search(r"\d+(?:\.\d+)?\s*(?:%|B|M|K|亿|万|倍|bps|bp|x)\b|\$\d+", clean_body, re.IGNORECASE))

        tweets.append(
            {
                "handle": handle,
                "subdir": subdir,
                "date": ts_meta["date"],
                "date_obj": tweet_date,
                "file_date": file_date_str,
                "time_bjt": ts_meta["time_bjt"],
                "published_at": published_at,
                "time_precision": time_precision,
                "post_id": claims["post_id"],
                "source_verified": claims["source_verified"],
                "raw_text": raw_body,
                "clean_text": clean_body,
                "tickers": tickers,
                "directional_tickers": claims.get("directional_tickers") or [],
                "stance": stance,
                "stance_label": stance_label,
                "stance_status": claims["stance_status"],
                "stance_reason": claims["stance_reason"],
                "eligible_for_vote": eligible_for_vote,
                "opinions": claims["opinions"],
                "rules_version": KOL_STANCE_RULES_VERSION if mode != "legacy" else "legacy",
                "legacy_stance": legacy_stance,
                "legacy_conviction": legacy_conv,
                "conviction": conv_score if conv_score is not None else 0.0,
                "score": conv_score,
                "third_party_rt": third_party_rt,
                "is_longform": is_longform,
                "has_numbers": has_numbers,
                "likes": likes,
                "retweets": retweets,
                "url": url,
            }
        )

    return (handle, tweets)


_OBSERVATION_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})_([A-Za-z0-9_.-]+?)(?:_scraped)?\.md", re.I)
_OBSERVATION_DATE = re.compile(
    r"(?:^|\[)(?:\d{4}-\d{2}-\d{2}|\d{1,2}月\d{1,2}日|\d{1,2}-\d{1,2})(?:[ T]\d{2}:\d{2})?"
)
_OBSERVATION_URL = re.compile(
    r"^(?:[-*]\s*)?(?:(?:链接|原文链接|URL)\s*[:：]\s*)?"
    r"<?(https?://(?:www\.)?(?:x|twitter)\.com/[A-Za-z0-9_]+/status/\d+)\b", re.I
)
_OBSERVATION_METRIC_NAMES = {
    "点赞": "likes", "❤️": "likes", "Likes": "likes", "转发": "retweets", "RT": "retweets",
    "评论": "replies", "回复": "replies", "评论/回复": "replies", "Replies": "replies",
    "曝光": "impressions", "阅读": "impressions", "曝光/阅读": "impressions", "Views": "impressions",
}
_OBSERVATION_METRIC = re.compile(
    rf"(?:^|\|)\s*({'|'.join(_OBSERVATION_METRIC_NAMES)})\s*[:：]\s*(\d+(?:,\d{{3}})*)(?=\s*(?:\||$))"
)
_OBSERVATION_META = re.compile(rf"^(?:互动\s*[:：]|(?:{'|'.join(_OBSERVATION_METRIC_NAMES)})\s*[:：])")


def _observation_time(header: str, file_date: date) -> tuple[date, str]:
    match = _OBSERVATION_DATE.search(re.sub(r"^\d+\.\s*", "", header.strip()))
    if not match:
        return file_date, ""
    day, *clock = match.group().lstrip("[").replace("T", " ").split()
    try:
        if len(day) == 10 and day[4] == "-":
            published_date = date.fromisoformat(day)
        else:
            month, day_of_month = map(int, re.sub(r"[月日]", "-", day).strip("-").split("-"))
            year = file_date.year - int(file_date.month == 1 and month == 12)
            published_date = date(year, month, day_of_month)
        if clock:
            datetime.strptime(clock[0], "%H:%M")
        return published_date, clock[0] if clock else ""
    except ValueError:
        return file_date, ""


def collect_raw_kol_observations(
    *, kol_dir: Path | str | None = None, as_of_ts: float | None = None, lookback_days: int = 14,
) -> list[dict[str, Any]]:
    """Read timestamped raw daily archive observations without changing the legacy digest."""
    root = Path(kol_dir) if kol_dir is not None else DEFAULT_KOL_DIR
    cutoff = datetime.fromtimestamp(as_of_ts, BJT) if as_of_ts is not None else datetime.now(BJT)
    min_date = cutoff.date() - timedelta(days=max(1, lookback_days) - 1)
    config = _read_json(root / "config.json", {}) or {}
    roles = {
        str(entry.get("handle") or "").strip().lower(): str(entry.get("role") or "").strip().lower()
        for entry in (config.get("accounts") or []) if isinstance(entry, dict)
    } if isinstance(config, dict) else {}
    observations: list[dict[str, Any]] = []
    for path in sorted([*root.glob("*.md"), *root.glob("*/*.md")]):
        match = _OBSERVATION_FILE.fullmatch(path.name)
        if not match or path.parent.name == "articles":
            continue
        handle = match.group(2).lower()
        try:
            file_date = date.fromisoformat(match.group(1))
            stat = path.stat()
            if as_of_ts is not None and stat.st_mtime > as_of_ts:
                continue
            archive = path.read_text(encoding="utf-8", errors="replace")
            current = path.stat()
            if (stat.st_mtime_ns, stat.st_size) != (current.st_mtime_ns, current.st_size):
                continue
        except (OSError, ValueError):
            continue
        for block in re.split(r"(?m)^###[ \t]+", archive)[1:]:
            header, *lines = block.splitlines()
            published_date, clock = _observation_time(header, file_date)
            if not min_date <= published_date <= cutoff.date():
                continue
            published_at = published_date.isoformat()
            if clock:
                published = datetime.fromisoformat(f"{published_at}T{clock}").replace(tzinfo=BJT)
                if published > cutoff:
                    continue
                published_at = published.isoformat(timespec="minutes")

            body: list[str] = []
            url = ""
            metrics: dict[str, int | None] = dict.fromkeys(ENGAGEMENT_METRICS)
            for line in lines:
                row = line.strip()
                meta = re.sub(r"^[-*]\s+|\*\*", "", row)
                if _OBSERVATION_META.match(meta):
                    meta = re.sub(r"^互动\s*[:：]\s*", "", meta)
                    for name, number in _OBSERVATION_METRIC.findall(meta):
                        metrics[_OBSERVATION_METRIC_NAMES[name]] = int(number.replace(",", ""))
                elif link := _OBSERVATION_URL.match(meta):
                    if not url:
                        url = link.group(1)
                elif row and row not in {"---", "***", "___"}:
                    body.append(re.sub(r"^>\s?", "", row))

            own_text, quoted_text, is_repost_only = split_opinion_post_text("\n".join(body))
            if not (own_text or quoted_text):
                continue
            if is_repost_only:
                metrics = {key: value or None for key, value in metrics.items()}
                metrics["likes"] = None
            identity = f"x:{url.rsplit('/', 1)[-1]}" if url else f"x:{handle}:{published_at}:{own_text}:{quoted_text}"
            observations.append({
                "post_id": hashlib.sha256(identity.encode()).hexdigest(), "platform": "x",
                "author_handle": handle, "config_role": roles.get(handle) or ("news_wire" if handle in MEDIA_WIRE_HANDLES else ""),
                "published_at": published_at, "time_precision": "minute" if clock else "date_only",
                "first_seen_ts": stat.st_mtime, "captured_at": stat.st_mtime,
                "own_text": own_text, "quoted_text": quoted_text, "is_repost_only": is_repost_only,
                "content_type": "repost" if is_repost_only else "quote" if quoted_text else "original",
                "url": url, **metrics,
            })
    return observations


def load_price_series(
    *,
    stock_profiles_path: Path | None = None,
    fred_cache_path: Path | None = None,
    price_series: dict[str, tuple[list[str], list[float]]] | None = None,
) -> dict[str, tuple[list[str], list[float]]]:
    """Load daily closing price series from stock_profiles_cache.json and fred_cache.json."""
    if price_series is not None:
        return price_series

    out: dict[str, tuple[list[str], list[float]]] = {}
    sp_path = stock_profiles_path or DEFAULT_STOCK_PROFILES_CACHE_PATH
    sp_data = _read_json(sp_path, {})
    if isinstance(sp_data, dict):
        for sym, payload in sp_data.items():
            if not isinstance(payload, dict):
                continue
            chart = payload.get("chart") or {}
            dates = chart.get("dates") or []
            closes = chart.get("closes") or []
            if len(dates) == len(closes) and len(dates) >= 2:
                paired = sorted(
                    ((str(d)[:10], float(c)) for d, c in zip(dates, closes) if d and c is not None and float(c) > 0),
                    key=lambda x: x[0],
                )
                if paired:
                    out[str(sym).upper()] = ([p[0] for p in paired], [p[1] for p in paired])

    fc_path = fred_cache_path or DEFAULT_FRED_CACHE_PATH
    fc_data = _read_json(fc_path, {})
    series_map = fc_data.get("series") if isinstance(fc_data, dict) else {}
    if isinstance(series_map, dict):
        # Skip US10Y & VIX in directional price backtest due to yield-vs-price polarity ambiguity
        for key in ("BTC", "GOLD", "SP500", "WTI", "DOLLAR"):
            pts = series_map.get(key) or []
            paired = sorted(
                ((str(p[0])[:10], float(p[1])) for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2 and p[1] is not None and float(p[1]) > 0),
                key=lambda x: x[0],
            )
            if paired:
                out[key] = ([p[0] for p in paired], [p[1] for p in paired])

    return out


def _market_kind_for_symbol(price_key: str) -> str:
    sym = str(price_key or "").strip().upper()
    if sym in ("BTC", "ETH", "SOL", "BNB"):
        return "crypto_24_7"
    if sym.endswith(".HK"):
        return "hk_equity"
    if sym.endswith((".SH", ".SZ", ".SS", ".BJ")) or re.fullmatch(r"\d{6}", sym):
        return "cn_equity"
    return "us_equity"


def _bar_close_utc(bar_date_str: str, market_kind: str) -> datetime:
    """Return exact daily bar close timestamp in UTC for tradability and maturity checks."""
    d_obj = date.fromisoformat(bar_date_str[:10])
    if market_kind == "crypto_24_7":
        # Explicit 24/7 daily bar cut: [D 00:00 UTC, D+1 00:00 UTC), closes at D+1 00:00 UTC (08:00 BJT)
        nxt = d_obj + timedelta(days=1)
        return datetime(nxt.year, nxt.month, nxt.day, 0, 0, tzinfo=UTC)
    if market_kind == "hk_equity":
        return datetime(d_obj.year, d_obj.month, d_obj.day, 16, 0, tzinfo=BJT).astimezone(UTC)
    if market_kind == "cn_equity":
        return datetime(d_obj.year, d_obj.month, d_obj.day, 15, 0, tzinfo=BJT).astimezone(UTC)
    # Default US equity / macro daily close: 16:00 America/New_York
    return us_eastern_to_utc(d_obj.isoformat(), 16, 0)


def _evaluate_call_return(
    call_date: date | None,
    stance: str,
    dates: list[str],
    closes: list[float],
    as_of_date: date,
    *,
    published_at: str = "",
    time_precision: str = "",
    price_key: str = "SP500",
    as_of_ts: float | None = None,
) -> dict[str, Any]:
    """Compute zero-lookahead T+5 and T+20 directional returns strictly from tradable post-publication closes."""
    sign = 1.0 if stance in ("偏多", "看多", "bull") else (-1.0 if stance in ("偏空", "看空", "bear") else 0.0)
    if sign == 0.0:
        return {"status": "neutral", "edge_5d": None, "edge_20d": None}
    if not dates or len(dates) != len(closes):
        return {"status": "no_entry", "edge_5d": None, "edge_20d": None}

    market_kind = _market_kind_for_symbol(price_key)
    cutoff_utc = (
        datetime.fromtimestamp(float(as_of_ts), tz=UTC)
        if as_of_ts is not None
        else datetime(as_of_date.year, as_of_date.month, as_of_date.day, 23, 59, 59, tzinfo=BJT).astimezone(UTC)
    )

    if time_precision == "missing" or (call_date is None and not published_at):
        return {"status": "unverified", "edge_5d": None, "edge_20d": None}

    pub_utc: datetime | None = None
    ref_day: date | None = call_date
    if time_precision == "minute" and published_at:
        try:
            parsed = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=BJT)
            pub_utc = parsed.astimezone(UTC)
            if pub_utc > cutoff_utc:
                return {"status": "future", "edge_5d": None, "edge_20d": None}
            ref_day = pub_utc.astimezone(BJT).date() if market_kind in ("cn_equity", "hk_equity") else pub_utc.date()
        except ValueError:
            pub_utc = None

    idx_0: int | None = None
    if pub_utc is not None:
        # Minute-level timestamp: pick first daily bar whose close is STRICTLY after publication
        start_search = max(0, bisect_left(dates, (pub_utc - timedelta(days=2)).date().isoformat()))
        for idx in range(start_search, len(dates)):
            b_close = _bar_close_utc(dates[idx], market_kind)
            if b_close > pub_utc:
                idx_0 = idx
                break
    else:
        # Date-only: cannot verify pre-close posting on same date -> strictly require first bar AFTER call_date;
        # any missing or malformed precision returns unverified!
        if ref_day is None or time_precision != "date_only":
            return {"status": "unverified", "edge_5d": None, "edge_20d": None}
        next_day = (ref_day + timedelta(days=1)).isoformat()
        cand = bisect_left(dates, next_day)
        if cand < len(dates):
            idx_0 = cand

    if idx_0 is None or idx_0 >= len(dates):
        return {"status": "no_entry", "edge_5d": None, "edge_20d": None}

    entry_bar_str = dates[idx_0]
    entry_close_utc = _bar_close_utc(entry_bar_str, market_kind)
    entry_date = date.fromisoformat(entry_bar_str[:10])
    anchor_date = ref_day or entry_date
    # Entry bar itself must already be closed at evaluation time and within 5 calendar days of the post
    if entry_close_utc > cutoff_utc or (entry_date - anchor_date).days > 5:
        return {"status": "no_entry", "edge_5d": None, "edge_20d": None}

    p0 = closes[idx_0]
    if p0 <= 0:
        return {"status": "no_entry", "edge_5d": None, "edge_20d": None}

    edge_5d: float | None = None
    idx_5 = idx_0 + LOOKAHEAD_DAYS_5
    if idx_5 < len(dates) and _bar_close_utc(dates[idx_5], market_kind) <= cutoff_utc:
        edge_5d = sign * ((closes[idx_5] / p0) - 1.0) * 100.0

    edge_20d: float | None = None
    idx_20 = idx_0 + LOOKAHEAD_DAYS_20
    if idx_20 < len(dates) and _bar_close_utc(dates[idx_20], market_kind) <= cutoff_utc:
        edge_20d = sign * ((closes[idx_20] / p0) - 1.0) * 100.0

    if edge_20d is not None:
        status = "verified"
    elif edge_5d is not None:
        status = "verified_5d"
    else:
        status = "pending"
    return {
        "status": status,
        "entry_date": entry_bar_str,
        "edge_5d": edge_5d,
        "edge_20d": edge_20d,
    }


def _consolidate_directional_calls(tweets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract verified per-symbol directional calls and deduplicate same-stance repeats within 5 calendar days."""
    raw_calls: list[dict[str, Any]] = []
    seen_exact_posts: set[tuple[str, str, str]] = set()

    for tw in tweets:
        if tw.get("third_party_rt"):
            continue
        t_prec = str(tw.get("time_precision") or ("minute" if tw.get("time_bjt") else ("date_only" if tw.get("date") else "missing")))
        pub_at = str(tw.get("published_at") or "")
        d_obj = tw.get("date_obj")
        if d_obj is None and tw.get("date"):
            try:
                d_obj = date.fromisoformat(str(tw["date"])[:10])
            except ValueError:
                d_obj = None
        if t_prec == "missing" or d_obj is None:
            continue

        post_id = str(tw.get("post_id") or "")
        if tw.get("source_verified") and post_id:
            sid_part = post_id.rsplit(":", 1)[-1]
            dedup_post_k = (
                (str(tw.get("handle") or ""), post_id, "")
                if (post_id.startswith("x:status:") and len(sid_part) >= 10)
                else (str(tw.get("handle") or ""), post_id, pub_at or d_obj.isoformat())
            )
            if dedup_post_k in seen_exact_posts:
                continue
            seen_exact_posts.add(dedup_post_k)

        opinions = tw.get("opinions")
        if isinstance(opinions, list) and tw.get("rules_version") == KOL_STANCE_RULES_VERSION:
            # Skip symbols where the same post expresses opposite horizons (e.g. short bear + long bull at identical entry price)
            sym_dirs_in_post: dict[str, set[str]] = {}
            for op in opinions:
                if isinstance(op, dict) and op.get("eligible_for_vote") and str(op.get("status") or "") in ("bull", "bear"):
                    sym_dirs_in_post.setdefault(str(op.get("symbol") or "").strip().upper(), set()).add(str(op["status"]))
            for op in opinions:
                if not isinstance(op, dict) or not op.get("eligible_for_vote"):
                    continue
                op_st = str(op.get("status") or "")
                if op_st not in ("bull", "bear"):
                    continue
                sym = str(op.get("symbol") or "").strip().upper()
                if not sym or sym in ("MACRO", "CRYPTO", "GENERAL") or len(sym_dirs_in_post.get(sym, set())) > 1:
                    continue
                mapped = _BACKTEST_PRICE_ALIASES.get(sym, sym)
                raw_calls.append(
                    {
                        "handle": tw["handle"],
                        "ticker": sym,
                        "price_key": mapped,
                        "horizon": str(op.get("horizon") or "unspecified"),
                        "stance": "偏多" if op_st == "bull" else "偏空",
                        "date_obj": d_obj,
                        "date": d_obj.isoformat(),
                        "published_at": pub_at or d_obj.isoformat(),
                        "time_precision": t_prec,
                    }
                )
        else:
            stance = tw.get("stance")
            if stance not in ("偏多", "偏空"):
                continue
            for sym in tw.get("tickers") or []:
                mapped = _BACKTEST_PRICE_ALIASES.get(sym, sym)
                raw_calls.append(
                    {
                        "handle": tw["handle"],
                        "ticker": sym,
                        "price_key": mapped,
                        "horizon": "unspecified",
                        "stance": stance,
                        "date_obj": d_obj,
                        "date": d_obj.isoformat(),
                        "published_at": pub_at or d_obj.isoformat(),
                        "time_precision": t_prec,
                    }
                )

    raw_calls.sort(key=lambda c: (c["handle"], c["ticker"], parse_published_sort_key(c["published_at"]), c["date_obj"]))
    consolidated: list[dict[str, Any]] = []
    last_seen: dict[tuple[str, str], tuple[date, str]] = {}

    for c in raw_calls:
        key = (c["handle"], c["ticker"])
        prev = last_seen.get(key)
        if prev is not None:
            prev_date, prev_stance = prev
            if prev_stance == c["stance"] and (c["date_obj"] - prev_date).days <= CONSOLIDATION_DAYS:
                continue
        last_seen[key] = (c["date_obj"], c["stance"])
        consolidated.append(c)

    return consolidated


def _compute_reliability_metrics(
    *,
    handle: str,
    acct_info: dict[str, Any],
    category: str,
    verified_outcomes_5d: list[dict[str, Any]],
    verified_outcomes_20d: list[dict[str, Any]],
    pending_count: int,
    all_tweets: list[dict[str, Any]],
    article_count: int,
) -> dict[str, Any]:
    """Compute independent T+5 and T+20 sample-gated win rates and reliability metrics."""
    n_5d = len(verified_outcomes_5d)
    n_20d = len(verified_outcomes_20d)

    cred = float(acct_info.get("credibility") or 7.0)
    bg_score = max(40.0, min(90.0, cred * 9.0))
    role = str(acct_info.get("role") or "").lower()
    if role in ("macro_guru", "hedge_fund", "quant_trader", "ai_semi"):
        bg_score = min(92.0, bg_score + 4.0)
    if handle == "themarketmemo" or "争议" in str(acct_info.get("notes") or ""):
        bg_score = max(35.0, bg_score - 12.0)

    # Argument / evidence density
    num_ratio = (sum(1 for t in all_tweets if t.get("has_numbers")) / len(all_tweets)) if all_tweets else 0.0
    long_ratio = (sum(1 for t in all_tweets if t.get("is_longform")) / len(all_tweets)) if all_tweets else 0.0
    evidence_score = 45.0 + 25.0 * min(1.0, num_ratio * 1.4) + 15.0 * min(1.0, long_ratio * 2.0 + article_count * 0.15)
    evidence_score += 10.0 * min(1.0, max(n_5d, n_20d) / 12.0)
    evidence_score = max(35.0, min(95.0, evidence_score))

    win_rate_5d: float | None = None
    win_rate_20d: float | None = None
    avg_edge_5d_pct: float | None = None
    avg_edge_20d_pct: float | None = None
    profit_factor_20d: float | None = None
    best_tickers: list[str] = []

    # Independent T+5 maturity & sample gate
    if n_5d >= MIN_VERIFIED_SAMPLE:
        edges_5 = [float(o["edge_5d"]) for o in verified_outcomes_5d]
        wins_5 = sum(1 for e in edges_5 if e > 0.0)
        win_rate_5d = round(wins_5 / n_5d * 100.0, 1)
        avg_edge_5d_pct = round(sum(edges_5) / n_5d, 2)

    # Independent T+20 maturity & sample gate
    if n_20d >= MIN_VERIFIED_SAMPLE:
        edges_20 = [float(o["edge_20d"]) for o in verified_outcomes_20d]
        wins_20 = sum(1 for e in edges_20 if e > 0.0)
        win_rate_20d = round(wins_20 / n_20d * 100.0, 1)
        avg_edge_20d_pct = round(sum(edges_20) / n_20d, 2)

        pos_sum = sum(e for e in edges_20 if e > 0.0)
        neg_sum = sum(abs(e) for e in edges_20 if e < 0.0)
        if neg_sum > 0:
            profit_factor_20d = round(min(9.99, pos_sum / neg_sum), 2)
        elif pos_sum > 0:
            profit_factor_20d = 9.99
        else:
            profit_factor_20d = 0.0

        prior_m = 6.0
        eb_win_20 = (wins_20 + prior_m * 0.50) / (n_20d + prior_m)
        if n_5d >= MIN_VERIFIED_SAMPLE:
            wins_5_eb = sum(1 for o in verified_outcomes_5d if float(o["edge_5d"]) > 0.0)
            eb_win_5 = (wins_5_eb + prior_m * 0.50) / (n_5d + prior_m)
            blended_win = 0.72 * eb_win_20 + 0.28 * eb_win_5
        else:
            blended_win = eb_win_20

        edge_bonus = math.tanh(avg_edge_20d_pct / 7.0) * 16.0
        pf_bonus = max(-10.0, min(10.0, (profit_factor_20d - 1.0) * 6.5))
        perf_score = max(15.0, min(98.0, 52.0 + (blended_win - 0.50) * 145.0 + edge_bonus + pf_bonus))

        sample_trust = min(1.0, n_20d / 10.0)
        w_perf = 0.35 + 0.35 * sample_trust
        w_bg = 0.45 - 0.25 * sample_trust
        w_ev = 0.20 - 0.10 * sample_trust
        reliability_score = int(round(max(10.0, min(99.0, w_perf * perf_score + w_bg * bg_score + w_ev * evidence_score))))

        if win_rate_20d < 42.0 and avg_edge_20d_pct < 0.0:
            reliability_badge = "反向警示"
        elif (win_rate_20d >= 60.0 and avg_edge_20d_pct > 0.5 and n_20d >= 6) or (
            eb_win_20 >= 0.58 and avg_edge_20d_pct >= 2.0
        ):
            reliability_badge = "高胜率"
        elif win_rate_20d >= 52.0 and avg_edge_20d_pct >= 0.0:
            reliability_badge = "稳健参考"
        else:
            reliability_badge = "观点敏锐"

        by_tkr: dict[str, list[float]] = {}
        for o in verified_outcomes_20d:
            by_tkr.setdefault(o["ticker"], []).append(float(o["edge_20d"]))
        ranked_tkrs = sorted(
            by_tkr.items(),
            key=lambda kv: (sum(1 for x in kv[1] if x > 0) / len(kv[1]), sum(kv[1]) / len(kv[1]), len(kv[1])),
            reverse=True,
        )
        best_tickers = [t for t, vals in ranked_tkrs if sum(vals) > 0][:3]
        if not best_tickers:
            best_tickers = [t for t, _ in ranked_tkrs[:3]]

        note_5 = f"5日胜率 {win_rate_5d:.1f}%（N={n_5d}） · " if win_rate_5d is not None else f"5日已核验 {n_5d} 次 · "
        sample_note = f"{note_5}20日胜率 {win_rate_20d:.1f}%（N={n_20d}，20日均幅 {avg_edge_20d_pct:+.2f}%）"
    else:
        raw_qual = 0.72 * bg_score + 0.28 * evidence_score
        if n_5d >= MIN_VERIFIED_SAMPLE and win_rate_5d is not None and avg_edge_5d_pct is not None:
            reliability_score = int(round(max(42.0, min(76.0, raw_qual + (win_rate_5d - 50.0) * 0.15))))
            reliability_badge = "样本积累"
            sample_note = f"5日胜率 {win_rate_5d:.1f}%（N={n_5d}，5日均幅 {avg_edge_5d_pct:+.2f}%） · 20日已核验 {n_20d} 次（未满 {MIN_VERIFIED_SAMPLE} 次）"
        elif n_20d > 0 or n_5d > 0:
            reliability_score = int(round(max(38.0, min(72.0, raw_qual))))
            reliability_badge = "样本积累"
            sample_note = f"5日已核验 {n_5d} 次 / 20日已核验 {n_20d} 次（不足 {MIN_VERIFIED_SAMPLE} 次暂不计胜率），待验证 {pending_count} 次"
        else:
            reliability_score = int(round(max(35.0, min(70.0, raw_qual - (4.0 if not all_tweets else 0.0)))))
            reliability_badge = "定性观察"
            if pending_count > 0:
                sample_note = f"定性研究观察，近期 {pending_count} 次观点待交易日收盘核验"
            else:
                sample_note = "定性研究观察，以行业框架与宏观叙事为主"

        freq: dict[str, int] = {}
        for t in all_tweets:
            for sym in t.get("tickers") or []:
                freq[sym] = freq.get(sym, 0) + 1
        best_tickers = [k for k, _ in sorted(freq.items(), key=lambda x: -x[1])[:3]]

    return {
        "reliability_score": reliability_score,
        "reliability_badge": reliability_badge,
        "verified_calls": n_20d,
        "verified_calls_5d": n_5d,
        "verified_calls_20d": n_20d,
        "pending_calls": pending_count,
        "win_rate_5d": win_rate_5d,
        "win_rate_20d": win_rate_20d,
        "avg_edge_5d_pct": avg_edge_5d_pct,
        "avg_edge_20d_pct": avg_edge_20d_pct,
        "profit_factor_20d": profit_factor_20d,
        "best_tickers": best_tickers,
        "sample_note": sample_note,
        "rules_version": KOL_BACKTEST_RULES_VERSION,
    }


def _has_cjk(text: str, *, min_chars: int = 4) -> bool:
    return len(re.findall(r"[\u4e00-\u9fff]", text)) >= min_chars


def _distill_zh_topic_phrase(text: str, category: str) -> str:
    for rx, label in _TRANSLATION_TOPICS:
        if rx.search(text):
            return label
    defaults = {
        "macro": "宏观流动性与政策走向",
        "us-stocks": "美股科技与基本面跟踪",
        "quant": "系统化因子与仓位纪律",
        "crypto": "加密资金面与结构演变",
        "investing": "长期资产配置与估值纪律",
    }
    return defaults.get(category, "市场热点与结构观察")


def _extract_key_numbers_snippet(text: str) -> str:
    nums = re.findall(r"(?:(?<![0-9])[+-]?\d+(?:\.\d+)?%|\$\d+(?:\.\d+)?[BMKTbmkt]?|\d+(?:\.\d+)?\s*(?:bps|bp|x|倍|亿|万))", text)
    uniq: list[str] = []
    for n in nums:
        c = n.strip()
        if c not in uniq:
            uniq.append(c)
        if len(uniq) >= 3:
            break
    return "、".join(uniq)


def _extract_best_core_sentence(text: str, *, max_chars: int = 46) -> str:
    """Pick the highest-information sentence or data excerpt from a tweet/article."""
    cleaned = re.sub(r"^【X长文】《?([^》\n]+)》?[:：]?", r"\1：", text.strip())
    cleaned = re.sub(r"^(?:BREAKING|UPDATE|THREAD)[:：]\s*", "", cleaned, flags=re.IGNORECASE)
    chunks = [c.strip(" \t\r\n-•|") for c in re.split(r"(?<=[。！？.!?])\s+|\n+", cleaned) if c.strip()]
    if not chunks:
        return cleaned[:max_chars]

    def _score_chunk(s: str) -> tuple[int, int]:
        if len(s) < 12:
            return (-10, len(s))
        sc = 0
        if re.search(r"\d+(?:\.\d+)?%|\$\d+|\d+[BMKbmk]\b|\d+亿|\d+万", s):
            sc += 5
        if extract_tickers(s):
            sc += 4
        if not re.match(r"^(?:here'?s|this is|a quick|thread|look at|sometimes)\b", s, re.IGNORECASE):
            sc += 2
        if 18 <= len(s) <= 140:
            sc += 2
        return (sc, -abs(len(s) - 48))

    best = max(chunks[:4], key=_score_chunk)
    if len(best) > max_chars:
        cut = best[: max_chars - 1].rstrip(" ,;，；：")
        if " " in cut and not _has_cjk(cut, min_chars=2) and len(cut) > 20:
            cut = cut.rsplit(" ", 1)[0]
        return cut + "…"
    return best


def distill_chinese_view(
    *,
    clean_text: str,
    stance: str,
    tickers: list[str],
    category: str,
    name: str,
    reliability_badge: str,
    win_rate_20d: float | None,
    verified_calls: int,
    is_longform: bool,
    stance_reason: str = "",
) -> tuple[str, str, str]:
    """Convert English or mixed tweets into concrete headline, takeaway, and why_usable without guessing stance."""
    if stance == "偏多":
        verb = "看多"
    elif stance == "偏空":
        verb = "看空"
    elif stance == "中性":
        verb = "中性"
    elif stance in ("未表态", "待核实", "条件未满足", "短空·长多", "短多·长空", "多标的分化"):
        verb = stance
    else:
        verb = stance or "未表态"

    raw_tkr_join = "/".join(tickers[:2])
    tkr_label = ("、".join(tickers[:2]) if "N/A" in raw_tkr_join.upper() else raw_tkr_join) if tickers else _CATEGORY_LABEL_MAP.get(category, "市场")
    # Detect Chinese vs English BEFORE scrubbing English forbidden terms into Chinese placeholders
    is_zh_source = _has_cjk(clean_text, min_chars=6)
    raw_clean = scrub_forbidden(clean_text)

    if is_zh_source:
        core_zh = _extract_best_core_sentence(raw_clean, max_chars=48)
        prefix = f"[{verb} {tkr_label}]"
        headline = f"{prefix} {core_zh}"
        if len(headline) > 65:
            headline = headline[:64].rstrip(" ,;，；：") + "…"
        takeaway = raw_clean[:220].rstrip() + ("..." if len(raw_clean) > 220 else "")
    else:
        core_en = _extract_best_core_sentence(raw_clean, max_chars=50)
        prefix = f"[{verb} {tkr_label}]"
        headline = f"{prefix} {core_en}"
        if len(headline) > 65:
            headline = headline[:64].rstrip(" ,;，；：") + "…"

        topic_phrase = _distill_zh_topic_phrase(raw_clean, category)
        if AI_TOKEN_CONTEXT_RE.search(raw_clean) and not CRYPTO_EXPLICIT_RE.search(raw_clean):
            topic_phrase = "AI模型架构与安全研究"
        num_hint = _extract_key_numbers_snippet(raw_clean)
        quote_excerpt = raw_clean[:160].rstrip() + ("..." if len(raw_clean) > 160 else "")
        num_part = f"（关键数据：{num_hint}）" if num_hint else ""
        if stance == "偏多":
            action_phrase = "给出明确看多依据"
        elif stance == "偏空":
            action_phrase = "提示下行与减仓风险"
        elif stance == "中性":
            action_phrase = "明确表态观望或区间震荡"
        elif stance == "条件未满足":
            action_phrase = "给出附带前提的条件判断"
        elif stance in ("短空·长多", "短多·长空", "多标的分化"):
            action_phrase = f"区分期限或标的（{stance}）"
        elif stance == "待核实":
            action_phrase = "信息待核实，暂不计入方向票"
        else:
            action_phrase = "客观陈述事实或行业观察，未表态价格方向"
        takeaway = f"{name}围绕{'、'.join(tickers[:3]) or _CATEGORY_LABEL_MAP.get(category, '市场')}聚焦{topic_phrase}{num_part}，{action_phrase}。｜原话要点：\"{quote_excerpt}\""

    target_str = "、".join(tickers[:2]) if tickers else _CATEGORY_LABEL_MAP.get(category, "相关资产")
    if stance == "未表态":
        reason_tail = f"（{stance_reason}）" if stance_reason else ""
        why_usable = f"该帖未对 {target_str} 表达当前价格预期或仓位倾向{reason_tail}，仅作背景阅读，不计入有效方向票。"
    elif stance == "待核实":
        reason_tail = f"（{stance_reason}）" if stance_reason else ""
        why_usable = f"该帖原文或来源信息不完整{reason_tail}，保留阅读记录，不计入投票、胜率与播报。"
    elif stance == "条件未满足":
        why_usable = f"该帖属于条件式判断，触发条件未验明前不计入 {target_str} 当前方向票。"
    elif win_rate_20d is not None and verified_calls >= MIN_VERIFIED_SAMPLE:
        if reliability_badge == "反向警示":
            why_usable = f"该博主历史20日顺向胜率仅 {win_rate_20d:.1f}%（{verified_calls}次核验），当前对 {target_str} 的{stance}观点宜作反向情绪风控参考。"
        elif stance == "偏多":
            why_usable = f"该博主历史20日胜率 {win_rate_20d:.1f}%（{verified_calls}次核验），可结合 {target_str} 均线趋势与量能确认顺势跟踪。"
        elif stance == "偏空":
            why_usable = f"该博主历史20日胜率 {win_rate_20d:.1f}%（{verified_calls}次核验），对 {target_str} 的谨慎提示可用于收紧追高与多头仓位。"
        else:
            why_usable = f"该博主历史20日胜率 {win_rate_20d:.1f}%（{verified_calls}次核验），当前明确表态{stance}，可作 {target_str} 跟踪参考。"
    else:
        depth_hint = "长文" if is_longform else "观点"
        why_usable = f"历史20日已核验样本尚少（{verified_calls}次），建议将该{depth_hint}作为 {target_str} 交叉验证线索，不单独作为买卖依据。"

    return (scrub_forbidden(headline), scrub_forbidden(takeaway), scrub_forbidden(why_usable))


def _scan_corpus(
    *,
    kol_dir: Path,
    as_of_ts: float,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int], dict[str, Any]]:
    """Scan daily KOL notes and articles with strict mtime <= as_of_ts gate."""
    as_of_date = datetime.fromtimestamp(as_of_ts, tz=BJT).date()
    cfg = _read_json(kol_dir / "config.json", {}) or {}
    acct_map: dict[str, dict[str, Any]] = {}
    for a in cfg.get("accounts") or []:
        if isinstance(a, dict) and a.get("handle"):
            acct_map[str(a["handle"]).strip().lower()] = a

    tweets_by_handle: dict[str, list[dict[str, Any]]] = {}
    inferred_sub_by_handle: dict[str, str] = {}
    article_counts: dict[str, int] = {}
    article_by_post_id: dict[str, str] = {}
    stats = {"scanned_files": 0, "excluded_future_files": 0, "parsed_tweets": 0}

    for sub in ("macro", "us-stocks", "crypto", "quant", "investing"):
        sd = kol_dir / sub
        if not sd.exists():
            continue
        for p in sorted(sd.glob("*.md")):
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime > as_of_ts:
                stats["excluded_future_files"] += 1
                continue
            handle, tws = _parse_daily_file(p, sub, as_of_date=as_of_date)
            if not handle:
                continue
            stats["scanned_files"] += 1
            inferred_sub_by_handle.setdefault(handle, sub)
            if tws:
                tweets_by_handle.setdefault(handle, []).extend(tws)
                stats["parsed_tweets"] += len(tws)

    # Collapse cross-day duplicate scrapes of the exact same tweet while preserving authentic published_at
    for h_key, raw_list in list(tweets_by_handle.items()):
        deduped: list[dict[str, Any]] = []
        by_pid: dict[tuple[str, str], int] = {}
        for tw in raw_list:
            pid = str(tw.get("post_id") or "")
            pub_key = str(tw.get("published_at") or tw.get("date") or "")
            if tw.get("source_verified") and pid.startswith("x:status:"):
                sid_part = pid.rsplit(":", 1)[-1]
                dedup_k = (
                    (pid, "")
                    if len(sid_part) >= 10
                    else (pid, pub_key)
                )
                prev_idx = by_pid.get(dedup_k)
                if prev_idx is not None:
                    prev_tw = deduped[prev_idx]
                    if (tw.get("likes", 0) + tw.get("retweets", 0)) > (prev_tw.get("likes", 0) + prev_tw.get("retweets", 0)):
                        merged_tw = dict(tw)
                        if prev_tw.get("published_at"):
                            merged_tw["published_at"] = prev_tw["published_at"]
                            merged_tw["date"] = prev_tw["date"]
                            merged_tw["date_obj"] = prev_tw["date_obj"]
                            merged_tw["time_bjt"] = prev_tw["time_bjt"]
                            merged_tw["time_precision"] = prev_tw["time_precision"]
                            if isinstance(merged_tw.get("opinions"), list):
                                merged_tw["opinions"] = [
                                    {
                                        **op,
                                        "published_at": prev_tw["published_at"],
                                        "time_precision": prev_tw["time_precision"],
                                    }
                                    for op in merged_tw["opinions"]
                                    if isinstance(op, dict)
                                ]
                        deduped[prev_idx] = merged_tw
                    continue
                by_pid[dedup_k] = len(deduped)
            deduped.append(tw)
        tweets_by_handle[h_key] = deduped

    articles_dir = kol_dir / "articles"
    if articles_dir.exists():
        for p in sorted(articles_dir.glob("*.md"), reverse=True):
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime > as_of_ts:
                stats["excluded_future_files"] += 1
                continue
            m = re.match(r"^([A-Za-z0-9_.-]+)_(\d{4}-\d{2}-\d{2})_", p.name)
            if not m:
                continue
            h_low = m.group(1).lower()
            if h_low in MEDIA_WIRE_HANDLES:
                continue
            article_counts[h_low] = article_counts.get(h_low, 0) + 1
            url = ""
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:1500]
                mu = re.search(r"https?://(?:x|twitter)\.com/[A-Za-z0-9_]+/status/\d+", head)
                if mu:
                    url = mu.group(0)
            except OSError:
                pass
            if url:
                pid, ok = canonical_kol_post_id(url, handle=h_low)
                if ok and pid not in article_by_post_id:
                    article_by_post_id[pid] = p.name

    meta_ctx = {
        "inferred_sub": inferred_sub_by_handle,
        "article_by_post_id": article_by_post_id,
        "stats": stats,
    }
    return (acct_map, tweets_by_handle, article_counts, meta_ctx)


def build_kol_scorecards(
    *,
    kol_dir: Path | str | None = None,
    stock_profiles_path: Path | str | None = None,
    fred_cache_path: Path | str | None = None,
    price_series: dict[str, tuple[list[str], list[float]]] | None = None,
    cache_path: Path | str | None = DEFAULT_SCORECARD_CACHE_PATH,
    as_of_ts: float | None = None,
    force_refresh: bool = True,
    _scanned_corpus: tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run zero-lookahead historical backtest across all KOLs and rank scorecards."""
    root = Path(kol_dir) if kol_dir is not None else DEFAULT_KOL_DIR
    dec_ts = float(as_of_ts if as_of_ts is not None else datetime.now(UTC).timestamp())
    as_of_date = datetime.fromtimestamp(dec_ts, tz=BJT).date()

    resolved_cache = Path(cache_path) if cache_path is not None else None
    if not force_refresh and resolved_cache and resolved_cache.exists():
        cached = _read_json(resolved_cache, {})
        # Isolate legacy scorecard cache: only reuse cache generated under KOL_BACKTEST_RULES_VERSION
        if (
            isinstance(cached, dict)
            and cached.get("rules_version") == KOL_BACKTEST_RULES_VERSION
            and isinstance(cached.get("scorecards"), list)
            and cached.get("scorecards")
        ):
            return sanitize_output(cached["scorecards"])

    prices = load_price_series(
        stock_profiles_path=Path(stock_profiles_path) if stock_profiles_path else None,
        fred_cache_path=Path(fred_cache_path) if fred_cache_path else None,
        price_series=price_series,
    )

    acct_map, tweets_by_handle, article_counts, meta_ctx = (
        _scanned_corpus if _scanned_corpus is not None else _scan_corpus(kol_dir=root, as_of_ts=dec_ts)
    )
    inferred_sub = meta_ctx["inferred_sub"]

    all_handles = set(acct_map.keys()) | set(tweets_by_handle.keys())
    scorecards: list[dict[str, Any]] = []
    total_consolidated_calls = 0
    total_verified_calls_5d = 0
    total_verified_calls_20d = 0

    for h_low in sorted(all_handles):
        acct_info = acct_map.get(h_low, {})
        if _is_media_wire(h_low, acct_info, allow_official_ai=False):
            continue

        tws = sorted(
            tweets_by_handle.get(h_low, []),
            key=lambda x: (parse_published_sort_key(x.get("published_at") or ""), x.get("date") or "", x.get("time_bjt") or ""),
        )
        subdir = inferred_sub.get(h_low, "")
        if not tws and h_low not in acct_map:
            continue
        if not tws and str(acct_info.get("type") or "").lower() != "kol":
            continue

        canonical_handle = str(acct_info.get("handle") or h_low).strip()
        name = str(acct_info.get("name") or canonical_handle).strip()
        category = _infer_category(h_low, subdir, acct_info)
        category_label = _CATEGORY_LABEL_MAP.get(category, "美股与市场")
        role_label = _infer_role_label(category, acct_info)
        focus = scrub_forbidden(str(acct_info.get("focus") or category_label))

        calls = _consolidate_directional_calls(tws)
        total_consolidated_calls += len(calls)

        verified_outcomes_5d: list[dict[str, Any]] = []
        verified_outcomes_20d: list[dict[str, Any]] = []
        pending_count = 0
        for c in calls:
            pkey = c["price_key"]
            if pkey not in prices:
                continue
            ds, cs = prices[pkey]
            ev = _evaluate_call_return(
                c["date_obj"],
                c["stance"],
                ds,
                cs,
                as_of_date,
                published_at=c.get("published_at") or "",
                time_precision=c.get("time_precision") or "",
                price_key=pkey,
                as_of_ts=dec_ts,
            )
            if ev["edge_5d"] is not None:
                verified_outcomes_5d.append(
                    {
                        "ticker": c["ticker"],
                        "date": c["date"],
                        "stance": c["stance"],
                        "edge_5d": ev["edge_5d"],
                    }
                )
            if ev["edge_20d"] is not None:
                verified_outcomes_20d.append(
                    {
                        "ticker": c["ticker"],
                        "date": c["date"],
                        "stance": c["stance"],
                        "edge_5d": ev["edge_5d"],
                        "edge_20d": ev["edge_20d"],
                    }
                )
            if ev["status"] == "pending":
                pending_count += 1

        total_verified_calls_5d += len(verified_outcomes_5d)
        total_verified_calls_20d += len(verified_outcomes_20d)

        metrics = _compute_reliability_metrics(
            handle=h_low,
            acct_info=acct_info,
            category=category,
            verified_outcomes_5d=verified_outcomes_5d,
            verified_outcomes_20d=verified_outcomes_20d,
            pending_count=pending_count,
            all_tweets=tws,
            article_count=article_counts.get(h_low, 0),
        )

        # Latest view summary strictly from the author's newest own post (never synthesize or guess)
        own_tws = [x for x in tws if not x.get("third_party_rt")] or tws
        latest_tw = (
            max(
                own_tws,
                key=lambda x: (
                    x.get("time_precision") != "missing",
                    parse_published_sort_key(x.get("published_at") or ""),
                    len(x.get("clean_text") or ""),
                ),
            )
            if own_tws
            else None
        )
        if latest_tw:
            latest_stance = latest_tw["stance"]
            latest_date = latest_tw["date"]
            latest_headline, _, _ = distill_chinese_view(
                clean_text=latest_tw["clean_text"],
                stance=latest_stance,
                tickers=latest_tw["tickers"],
                category=category,
                name=name,
                reliability_badge=metrics["reliability_badge"],
                win_rate_20d=metrics["win_rate_20d"],
                verified_calls=metrics["verified_calls"],
                is_longform=latest_tw["is_longform"],
                stance_reason=str(latest_tw.get("stance_reason") or ""),
            )
        else:
            latest_stance = "未表态"
            latest_date = ""
            latest_headline = f"{name} · {focus}"

        scorecards.append(
            {
                "handle": canonical_handle,
                "name": name,
                "role_label": role_label,
                "category": category,
                "category_label": category_label,
                "focus": focus,
                "reliability_score": metrics["reliability_score"],
                "reliability_badge": metrics["reliability_badge"],
                "verified_calls": metrics["verified_calls"],
                "verified_calls_5d": metrics["verified_calls_5d"],
                "verified_calls_20d": metrics["verified_calls_20d"],
                "pending_calls": metrics["pending_calls"],
                "win_rate_5d": metrics["win_rate_5d"],
                "win_rate_20d": metrics["win_rate_20d"],
                "avg_edge_5d_pct": metrics["avg_edge_5d_pct"],
                "avg_edge_20d_pct": metrics["avg_edge_20d_pct"],
                "profit_factor_20d": metrics["profit_factor_20d"],
                "best_tickers": metrics["best_tickers"],
                "latest_stance": latest_stance,
                "latest_date": latest_date,
                "latest_headline": latest_headline,
                "sample_note": metrics["sample_note"],
                "rules_version": KOL_BACKTEST_RULES_VERSION,
            }
        )

    scorecards.sort(
        key=lambda x: (
            float(x["reliability_score"]),
            int(x["verified_calls_20d"]),
            int(x["verified_calls_5d"]),
            float(x["win_rate_20d"] or 0.0),
            float(x["avg_edge_20d_pct"] or 0.0),
        ),
        reverse=True,
    )

    cleaned = sanitize_output(scorecards)
    if resolved_cache is not None:
        try:
            atomic_write_json(
                resolved_cache,
                {
                    "rules_version": KOL_BACKTEST_RULES_VERSION,
                    "updated_at_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S+08:00"),
                    "as_of_date": as_of_date.isoformat(),
                    "total_kols": len(cleaned),
                    "verified_kols": sum(1 for s in cleaned if s["verified_calls_20d"] >= MIN_VERIFIED_SAMPLE),
                    "verified_kols_5d": sum(1 for s in cleaned if s["verified_calls_5d"] >= MIN_VERIFIED_SAMPLE),
                    "total_consolidated_calls": total_consolidated_calls,
                    "total_verified_calls": total_verified_calls_20d,
                    "total_verified_calls_5d": total_verified_calls_5d,
                    "scorecards": cleaned,
                },
            )
        except Exception:
            pass

    return cleaned


def kol_scorecards(
    *,
    kol_dir: Path | str | None = None,
    stock_profiles_path: Path | str | None = None,
    fred_cache_path: Path | str | None = None,
    price_series: dict[str, tuple[list[str], list[float]]] | None = None,
    cache_path: Path | str | None = DEFAULT_SCORECARD_CACHE_PATH,
    as_of_ts: float | None = None,
    force_refresh: bool = True,
) -> list[dict[str, Any]]:
    """Alias entry point returning ranked KOL scorecards."""
    return build_kol_scorecards(
        kol_dir=kol_dir,
        stock_profiles_path=stock_profiles_path,
        fred_cache_path=fred_cache_path,
        price_series=price_series,
        cache_path=cache_path,
        as_of_ts=as_of_ts,
        force_refresh=force_refresh,
    )


def build_kol_digest(
    *,
    kol_dir: Path | str | None = None,
    scorecards: list[dict[str, Any]] | None = None,
    stock_profiles_path: Path | str | None = None,
    fred_cache_path: Path | str | None = None,
    price_series: dict[str, tuple[list[str], list[float]]] | None = None,
    cache_path: Path | str | None = DEFAULT_SCORECARD_CACHE_PATH,
    lookback_days: int = 5,
    as_of_ts: float | None = None,
    limit: int = 36,
    _scanned_corpus: tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build balanced readable Chinese KOL digest (up to 36 items across 4 tracks)."""
    root = Path(kol_dir) if kol_dir is not None else DEFAULT_KOL_DIR
    dec_ts = float(as_of_ts if as_of_ts is not None else datetime.now(UTC).timestamp())
    as_of_date = datetime.fromtimestamp(dec_ts, tz=BJT).date()
    min_date = as_of_date - timedelta(days=max(1, lookback_days) - 1)

    corpus = _scanned_corpus if _scanned_corpus is not None else _scan_corpus(kol_dir=root, as_of_ts=dec_ts)
    if scorecards is None:
        scorecards = build_kol_scorecards(
            kol_dir=root,
            stock_profiles_path=stock_profiles_path,
            fred_cache_path=fred_cache_path,
            price_series=price_series,
            cache_path=cache_path,
            as_of_ts=dec_ts,
            force_refresh=True,
            _scanned_corpus=corpus,
        )
    sc_by_handle = {str(s["handle"]).lower(): s for s in scorecards}

    acct_map, tweets_by_handle, _, meta_ctx = corpus
    inferred_sub = meta_ctx["inferred_sub"]
    article_by_post_id = meta_ctx["article_by_post_id"]
    cutoff_dt = datetime.fromtimestamp(dec_ts, tz=UTC)

    candidates_by_group: dict[str, list[dict[str, Any]]] = {
        "宏观与风控": [],
        "AI与美股": [],
        "量化与配置": [],
        "加密与链上": [],
    }

    for h_low, tws in tweets_by_handle.items():
        acct_info = acct_map.get(h_low, {})
        if _is_media_wire(h_low, acct_info, allow_official_ai=False):
            continue

        recent: list[dict[str, Any]] = []
        for t in tws:
            d_obj = t.get("date_obj")
            if d_obj is not None:
                if not (min_date <= d_obj <= as_of_date):
                    continue
                if t.get("time_precision") == "minute" and t.get("published_at"):
                    if parse_published_sort_key(t["published_at"]) > cutoff_dt:
                        continue
                recent.append(t)
            else:
                # Missing post timestamp: keep in reading list if captured in recent archive window,
                # NEVER fabricate a timestamp or allow it into voting / backtest / broadcast.
                try:
                    f_date = date.fromisoformat(str(t.get("file_date") or ""))
                except ValueError:
                    continue
                if min_date <= f_date <= as_of_date:
                    recent.append(t)
        if not recent:
            continue

        # Chronologicalnewest-first selection:
        # 1) Original posts with authentic timestamps & verifiable links first
        # 2) Strictly newest published_at wins (so a newer view or reversal ALWAYS supersedes an older post,
        #    and a representative post NEVER inherits or gets overwritten by another post's stance!)
        recent.sort(
            key=lambda t: (
                not t["third_party_rt"],
                t.get("time_precision") != "missing",
                bool(t.get("source_verified")),
                parse_published_sort_key(t.get("published_at") or ""),
                t["is_longform"],
                t["has_numbers"],
                len(t["clean_text"]),
            ),
            reverse=True,
        )
        best_tw = recent[0]

        # Collect all latest per-(symbol, horizon) valid claims across the author's window so
        # multi-post distinct-symbol views (e.g. morning bearish A, evening neutral B) preserve both
        # exact per-symbol votes without ever overwriting the representative card's own stance!
        seen_win_sym_hz: dict[str, set[str]] = {}
        reversed_win_syms: set[str] = set()
        window_opinions: list[dict[str, Any]] = []
        for t in sorted(
            recent,
            key=lambda x: (parse_published_sort_key(x.get("published_at") or ""), len(x.get("clean_text") or "")),
            reverse=True,
        ):
            post_reversed = is_explicit_reversal_text(t.get("clean_text") or "")
            for op in t.get("opinions") or []:
                if not isinstance(op, dict):
                    continue
                sym_k = str(op.get("symbol") or "GENERAL")
                hz_k = str(op.get("horizon") or "unspecified")
                if op.get("status") in ("bull", "bear", "neutral") and op.get("eligible_for_vote"):
                    existing_hzs = seen_win_sym_hz.get(sym_k, set())
                    if (
                        hz_k in existing_hzs
                        or sym_k in reversed_win_syms
                        or "unspecified" in existing_hzs
                        or (hz_k == "unspecified" and bool(existing_hzs))
                    ):
                        continue
                    seen_win_sym_hz.setdefault(sym_k, set()).add(hz_k)
                    if post_reversed:
                        reversed_win_syms.add(sym_k)
                window_opinions.append(op)

        sc = sc_by_handle.get(h_low, {})
        category = sc.get("category") or _infer_category(h_low, inferred_sub.get(h_low, ""), acct_info)
        group_label = _GROUP_LABEL_MAP.get(category, "AI与美股")
        name = str(sc.get("name") or acct_info.get("name") or h_low)
        canonical_handle = str(sc.get("handle") or acct_info.get("handle") or h_low)
        role_label = str(sc.get("role_label") or _infer_role_label(category, acct_info))
        rel_score = int(sc.get("reliability_score") or 62)
        rel_badge = str(sc.get("reliability_badge") or "定性观察")
        verified_calls = int(sc.get("verified_calls") or 0)
        verified_calls_5d = int(sc.get("verified_calls_5d") or 0)
        verified_calls_20d = int(sc.get("verified_calls_20d") or verified_calls)
        win_5d = sc.get("win_rate_5d")
        win_20d = sc.get("win_rate_20d")
        edge_20d = sc.get("avg_edge_20d_pct")
        best_tickers = list(sc.get("best_tickers") or [])

        # STRICT SAME-SOURCE INVARIANT: card stance, score, tickers, URL, and published_at come ONLY from best_tw!
        stance = best_tw["stance"]
        stance_label = str(best_tw.get("stance_label") or stance)
        score_val = best_tw.get("score")

        # Use directional_tickers for directional headline prefix so unexpressed co-mentions never inherit the stance!
        headline_tickers = (
            list(best_tw.get("directional_tickers") or [])
            if stance in ("偏多", "偏空", "中性") and best_tw.get("directional_tickers")
            else best_tw["tickers"]
        )
        headline, takeaway, why_usable = distill_chinese_view(
            clean_text=best_tw["clean_text"],
            stance=stance,
            tickers=headline_tickers,
            category=category,
            name=name,
            reliability_badge=rel_badge,
            win_rate_20d=win_20d,
            verified_calls=verified_calls,
            is_longform=best_tw["is_longform"],
            stance_reason=str(best_tw.get("stance_reason") or ""),
        )

        post_id = str(best_tw.get("post_id") or "")
        art_file = article_by_post_id.get(post_id, "")
        url = best_tw["url"] or (f"https://x.com/{canonical_handle}" if not best_tw.get("source_verified") else "")
        topic = classify_kol_topic(headline, takeaway, category)

        # Do NOT double-boost historical win_rate in candidate selection & final sort
        evidence_rank = (
            (20 if best_tw.get("eligible_for_vote") else 0)
            + (10 if best_tw["tickers"] else 0)
            + (6 if best_tw["is_longform"] or art_file else 0)
            + (4 if best_tw["has_numbers"] else 0)
        )

        card = {
            # Legacy keys
            "handle": canonical_handle,
            "group": group_label,
            "topic": topic,
            "stance": stance,
            "stance_label": stance_label,
            "stance_status": best_tw.get("stance_status") or "unverified",
            "stance_reason": best_tw.get("stance_reason") or "",
            "eligible_for_vote": bool(best_tw.get("eligible_for_vote")),
            "source_verified": bool(best_tw.get("source_verified")),
            "score": score_val,
            "date": best_tw["date"],
            "time_bjt": best_tw.get("time_bjt") or "",
            "published_at": best_tw.get("published_at") or "",
            "time_precision": best_tw.get("time_precision") or "missing",
            "post_id": post_id,
            "rules_version": best_tw.get("rules_version") or KOL_STANCE_RULES_VERSION,
            "opinions": best_tw.get("opinions") or [],
            "window_opinions": window_opinions,
            "legacy_stance": best_tw.get("legacy_stance") or "中性",
            "headline": headline,
            "takeaway": takeaway,
            "article_file": art_file,
            "url": url,
            # Author background & independent backtest keys
            "name": name,
            "role_label": role_label,
            "tickers": best_tw["tickers"],
            "directional_tickers": list(best_tw.get("directional_tickers") or []),
            "why_usable": why_usable,
            "is_longform": bool(best_tw["is_longform"] or art_file),
            "reliability_score": rel_score,
            "reliability_badge": rel_badge,
            "verified_calls": verified_calls,
            "verified_calls_5d": verified_calls_5d,
            "verified_calls_20d": verified_calls_20d,
            "win_rate_5d": win_5d,
            "win_rate_20d": win_20d,
            "avg_edge_20d_pct": edge_20d,
            "best_tickers": best_tickers,
            "_sort_ts": parse_published_sort_key(best_tw.get("published_at") or "").timestamp() if best_tw.get("published_at") else -1e15,
            "_rank": evidence_rank,
        }
        candidates_by_group.setdefault(group_label, []).append(card)

    for grp in candidates_by_group:
        candidates_by_group[grp].sort(key=lambda c: (c["_rank"], c["_sort_ts"]), reverse=True)

    # Balanced round-robin quota across all 4 tracks up to `limit` (36)
    quotas = {
        "宏观与风控": 9,
        "AI与美股": 13,
        "量化与配置": 6,
        "加密与链上": 8,
    }
    selected: list[dict[str, Any]] = []
    used_handles: set[str] = set()

    for grp, quota in quotas.items():
        for c in candidates_by_group.get(grp, [])[:quota]:
            h_k = c["handle"].lower()
            if h_k not in used_handles and len(selected) < limit:
                used_handles.add(h_k)
                selected.append(c)

    if len(selected) < limit:
        leftover = [
            c
            for grp_list in candidates_by_group.values()
            for c in grp_list
            if c["handle"].lower() not in used_handles
        ]
        leftover.sort(key=lambda c: (c["_rank"], c["_sort_ts"]), reverse=True)
        for c in leftover:
            if len(selected) >= limit:
                break
            used_handles.add(c["handle"].lower())
            selected.append(c)

    selected.sort(key=lambda c: (c["_sort_ts"], c["_rank"]), reverse=True)
    for c in selected:
        c.pop("_rank", None)
        c.pop("_sort_ts", None)

    return sanitize_output(selected)


def kol_digest(
    *,
    kol_dir: Path | str | None = None,
    scorecards: list[dict[str, Any]] | None = None,
    lookback_days: int = 5,
    as_of_ts: float | None = None,
    limit: int = 36,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Alias entry point returning balanced KOL digest cards."""
    return build_kol_digest(
        kol_dir=kol_dir,
        scorecards=scorecards,
        lookback_days=lookback_days,
        as_of_ts=as_of_ts,
        limit=limit,
        **kwargs,
    )


def _map_signal_category(card: dict[str, Any]) -> str:
    group = str(card.get("group") or "")
    topic = str(card.get("topic") or "")
    tickers = set(card.get("tickers") or [])
    txt = f"{card.get('headline', '')} {card.get('takeaway', '')}".lower()

    if group == "加密与链上" or bool(tickers & {"BTC", "ETH", "SOL", "COIN", "MSTR"}):
        return "crypto"
    if any(k in txt for k in ("a股", "沪指", "科创板", "港股", "恒指", "baba", "阿里", "中芯")):
        return "ashare"
    if "AI" in topic or bool(tickers & {"NVDA", "TSM", "AMD", "AVGO", "MU", "SMCI", "ARM"}) or any(
        k in txt for k in ("openai", "anthropic", "claude", "算力", "芯片", "半导体", "blackwell", "hbm")
    ):
        return "ai"
    if group == "宏观与风控" or bool(tickers & {"GOLD", "WTI", "DOLLAR", "SP500"}) or any(
        k in txt for k in ("美联储", "fed", "fomc", "利率", "通胀", "cpi", "pce", "美债", "财政")
    ):
        return "macro"
    return "equities"


def build_kol_actionable_signals(
    *,
    kol_digest_items: list[dict[str, Any]] | None = None,
    scorecards: list[dict[str, Any]] | None = None,
    kol_dir: Path | str | None = None,
    min_reliability_score: float = 68.0,
    lookback_days: int = 5,
    as_of_ts: float | None = None,
    limit: int = 16,
) -> list[dict[str, Any]]:
    """Convert high-reliability directional KOL views into standard cockpit signals."""
    if kol_digest_items is None:
        kol_digest_items = build_kol_digest(
            kol_dir=kol_dir,
            scorecards=scorecards,
            lookback_days=lookback_days,
            as_of_ts=as_of_ts,
        )

    sc_map = {str(s["handle"]).lower(): s for s in (scorecards or [])}
    signals: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(kol_digest_items):
        rel_score = float(item.get("reliability_score") or sc_map.get(str(item.get("handle", "")).lower(), {}).get("reliability_score") or 0.0)
        if rel_score < min_reliability_score:
            continue

        # Entries without verifiable evidence, authentic timestamp, or confirmed URL MUST NOT enter wire/broadcast
        if "eligible_for_vote" in item and not item.get("eligible_for_vote"):
            continue
        t_prec = str(item.get("time_precision") or "")
        raw_time_bjt = str(item.get("time_bjt") or "").strip()
        raw_date = str(item.get("date") or "").strip()
        raw_pub = str(item.get("published_at") or "").strip()
        if t_prec == "missing" or (not raw_time_bjt and not raw_date and not raw_pub):
            continue

        raw_url = str(item.get("url") or "").strip()
        origin_pid, src_ok = canonical_kol_post_id(
            raw_url,
            handle=str(item.get("handle") or ""),
            published_at=raw_pub or raw_time_bjt or raw_date,
            text=str(item.get("headline") or ""),
        )
        if "source_verified" in item and not item.get("source_verified"):
            continue
        if not src_ok:
            continue

        stance = str(item.get("stance") or "")
        if stance not in ("偏多", "偏空"):
            continue
        # Only attach directional_tickers (never copy stance onto unexpressed co-mentioned tickers!)
        if item.get("rules_version") == KOL_STANCE_RULES_VERSION and isinstance(item.get("opinions"), list) and item["opinions"]:
            tickers = [
                str(op.get("symbol") or "")
                for op in item["opinions"]
                if isinstance(op, dict)
                and op.get("eligible_for_vote")
                and op.get("status") in ("bull", "bear")
                and str(op.get("symbol") or "") not in ("", "MACRO", "CRYPTO", "GENERAL")
            ]
            tickers = list(dict.fromkeys(tickers))
        else:
            tickers = list(item.get("directional_tickers") or item.get("tickers") or [])
        cat = _map_signal_category(item)
        if not tickers and cat not in ("macro", "crypto", "ai"):
            continue

        direction = "bullish" if stance == "偏多" else "bearish"
        is_longform = bool(item.get("is_longform") or item.get("article_file"))
        source = "X深度长文" if is_longform else "X核心观点"
        verified_calls = int(item.get("verified_calls") or 0)
        win_20d = item.get("win_rate_20d")
        importance = "高" if (rel_score >= 78.0 or (verified_calls >= MIN_VERIFIED_SAMPLE and (win_20d or 0.0) >= 60.0) or is_longform) else "中"

        handle = str(item.get("handle") or "")
        # Preserve authentic post time (e.g. 15:40); NEVER fabricate a fixed "09:00" clock!
        if raw_time_bjt:
            sig_time_bjt = raw_time_bjt
        elif re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", raw_pub):
            sig_time_bjt = raw_pub[:16].replace("T", " ")
        elif raw_date:
            sig_time_bjt = raw_date
        else:
            sig_time_bjt = ""

        date_tag = (raw_date or sig_time_bjt[:10] or "undated")
        sig_id = f"kol-{handle.lower()}-{date_tag}-{idx}"
        if sig_id in seen_ids:
            continue
        seen_ids.add(sig_id)

        badge = str(item.get("reliability_badge") or "")
        name = str(item.get("name") or handle)
        win_tag = f"20日胜率 {win_20d:.1f}%" if win_20d is not None else badge
        summary_txt = f"@{handle}（{name} · {win_tag}）：{item.get('takeaway') or item.get('headline')}"
        if len(summary_txt) > 220:
            summary_txt = summary_txt[:217].rstrip() + "..."

        signals.append(
            {
                "id": sig_id,
                "origin_post_id": str(item.get("post_id") or origin_pid),
                "published_at": raw_pub or sig_time_bjt,
                "time_precision": t_prec or ("minute" if len(sig_time_bjt) >= 16 else "date_only"),
                "source": source,
                "category": cat,
                "direction": direction,
                "importance": importance,
                "time_bjt": sig_time_bjt,
                "title": str(item.get("headline") or f"{name} 观点更新"),
                "summary": summary_txt,
                "why_it_matters": str(item.get("why_usable") or "高可靠度观察信源，建议结合盘面均线验证。"),
                "tickers": tickers,
                "url": raw_url,
                "topics": [str(item.get("topic") or "市场观点")],
            }
        )
        if len(signals) >= limit:
            break

    return sanitize_output(signals)


def kol_actionable_signals(
    *,
    kol_digest_items: list[dict[str, Any]] | None = None,
    scorecards: list[dict[str, Any]] | None = None,
    kol_dir: Path | str | None = None,
    min_reliability_score: float = 68.0,
    lookback_days: int = 5,
    as_of_ts: float | None = None,
    limit: int = 16,
) -> list[dict[str, Any]]:
    """Alias entry point converting high-reliability KOL digest views into signals."""
    return build_kol_actionable_signals(
        kol_digest_items=kol_digest_items,
        scorecards=scorecards,
        kol_dir=kol_dir,
        min_reliability_score=min_reliability_score,
        lookback_days=lookback_days,
        as_of_ts=as_of_ts,
        limit=limit,
    )


def select_quality_kol_articles(
    articles_dir: Path | str | None = None,
    *,
    kol_dir: Path | str | None = None,
    scorecards: list[dict[str, Any]] | None = None,
    as_of_ts: float | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Filter out media wire spam and keep high-quality KOL deep articles with Chinese summaries."""
    root = Path(kol_dir) if kol_dir is not None else DEFAULT_KOL_DIR
    art_root = Path(articles_dir) if articles_dir is not None else (root / "articles")
    if not art_root.exists():
        return []

    cfg = _read_json(root / "config.json", {}) or {}
    acct_map = {
        str(a["handle"]).strip().lower(): a
        for a in (cfg.get("accounts") or [])
        if isinstance(a, dict) and a.get("handle")
    }
    sc_map = {str(s["handle"]).lower(): s for s in (scorecards or [])}

    articles: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    files = sorted(art_root.glob("*.md"), key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    for p in files:
        if not safe_article_filename(p.name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if as_of_ts is not None and st.st_mtime > float(as_of_ts):
            continue

        m = re.match(r"^([A-Za-z0-9_.-]+)_(\d{4}-\d{2}-\d{2})_", p.name)
        handle = m.group(1) if m else p.stem.split("_")[0]
        h_low = handle.lower()
        acct_info = acct_map.get(h_low, {})

        if _is_media_wire(h_low, acct_info, allow_official_ai=True):
            continue

        try:
            raw = p.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
        except OSError:
            continue

        if has_private_article_content({"filename": p.name, "content": raw}):
            continue

        # Strip markdown metadata header to measure true substance length
        body_parts = raw.split("\n---\n", 1)
        body_content = body_parts[1].strip() if len(body_parts) == 2 else raw.strip()
        body_clean = _strip_tweet_noise(body_content)
        if len(body_clean) < 180 and h_low not in OFFICIAL_AI_RESEARCH_HANDLES:
            continue

        tickers = extract_tickers(body_content)
        is_official_ai = h_low in OFFICIAL_AI_RESEARCH_HANDLES
        if not is_official_ai and not _is_market_relevant(body_clean, tickers):
            continue
        if is_official_ai and len(body_clean) < 120:
            continue

        # Dedup by content prefix hash
        chash = hashlib.sha1(body_clean[:240].encode("utf-8", errors="ignore")).hexdigest()[:12]
        if chash in seen_hashes:
            continue
        seen_hashes.add(chash)

        url = ""
        mu = re.search(r"https?://(?:x|twitter)\.com/[A-Za-z0-9_]+/status/\d+", raw[:1500])
        if mu:
            url = mu.group(0)

        sc = sc_map.get(h_low, {})
        name = str(sc.get("name") or acct_info.get("name") or handle)
        category = "us-stocks" if is_official_ai else _infer_category(h_low, "", acct_info)
        role_label = "AI前沿实验室" if is_official_ai else str(sc.get("role_label") or _infer_role_label(category, acct_info))
        art_date_str = m.group(2) if m else ""
        art_claims = extract_kol_post_claims(
            raw_text=body_clean,
            handle=handle,
            published_at=art_date_str,
            time_precision="date_only" if art_date_str else "missing",
            url=url,
            category=category,
        )
        stance = art_claims["stance"] if get_kol_stance_mode() != "legacy" else _detect_stance(body_clean)[0]
        rel_score = int(sc.get("reliability_score") or max(60, int((acct_info.get("credibility") or 8) * 9)))
        rel_badge = str(sc.get("reliability_badge") or "定性观察")

        _, zh_takeaway, _ = distill_chinese_view(
            clean_text=body_clean,
            stance=stance,
            tickers=tickers,
            category=category,
            name=name,
            reliability_badge=rel_badge,
            win_rate_20d=sc.get("win_rate_20d"),
            verified_calls=int(sc.get("verified_calls") or 0),
            is_longform=True,
            stance_reason=str(art_claims.get("stance_reason") or ""),
        )

        # Preserve real H1 title or authentic first-line/first-sentence article lead
        m_h1 = re.search(r"^#\s+(.+)$", body_content, re.MULTILINE)
        if m_h1 and "X 长文" not in m_h1.group(1):
            art_title = scrub_forbidden(m_h1.group(1).strip())
            if len(art_title) > 68:
                art_title = art_title[:67].rstrip(" ,;，；：") + "…"
        else:
            first_para = next((ln.strip() for ln in body_content.splitlines() if ln.strip() and not ln.strip().startswith(("#", "-", "*"))), "")
            first_para = _strip_tweet_noise(first_para) if first_para else body_clean
            first_sent = re.split(r"(?<=[。！？.!?])\s+", first_para)[0].strip() if first_para else ""
            lead = first_sent if len(first_sent) >= 16 else _extract_best_core_sentence(body_clean, max_chars=54)
            lead = re.sub(r"^New\s+Anthropic(?:\s+Fellows)?\s+research[:：]\s*", "", lead, flags=re.IGNORECASE)
            if len(lead) > 54:
                cut = lead[:53].rstrip(" ,;，；：")
                if " " in cut and not _has_cjk(cut, min_chars=2) and len(cut) > 20:
                    cut = cut.rsplit(" ", 1)[0]
                lead = cut + "…"
            if _has_cjk(lead, min_chars=6):
                art_title = lead
            else:
                art_title = f"@{handle} · {lead}"
                if len(art_title) > 68:
                    art_title = art_title[:67].rstrip(" ,;，；：") + "…"
        art_title = scrub_forbidden(art_title)

        mtime_str = datetime.fromtimestamp(st.st_mtime, tz=BJT).strftime("%Y-%m-%d %H:%M")
        excerpt = zh_takeaway[:180].rstrip() + ("..." if len(zh_takeaway) > 180 else "")

        articles.append(
            {
                "filename": p.name,
                "title": art_title,
                "source": "KOL深度长文",
                "publisher": name,
                "handle": str(sc.get("handle") or acct_info.get("handle") or handle),
                "author_role": role_label,
                "tickers": tickers,
                "mtime": mtime_str,
                "excerpt": excerpt,
                "body_md": scrub_forbidden(raw, preserve_newlines=True),
                "url": url or f"https://x.com/{handle}",
                "score": rel_score,
            }
        )

    articles.sort(key=lambda a: (int(a.get("score") or 0), str(a.get("mtime") or "")), reverse=True)
    return sanitize_output(articles[:limit])


def generate_kol_intel(
    *,
    kol_dir: Path | str | None = None,
    stock_profiles_path: Path | str | None = None,
    fred_cache_path: Path | str | None = None,
    cache_path: Path | str | None = DEFAULT_SCORECARD_CACHE_PATH,
    lookback_days: int = 5,
    as_of_ts: float | None = None,
    digest_limit: int = 36,
    signal_limit: int = 16,
    article_limit: int = 40,
) -> dict[str, Any]:
    """Run full KOL evaluation, digest distillation, signal generation, and article filtering."""
    root = Path(kol_dir) if kol_dir is not None else DEFAULT_KOL_DIR
    dec_ts = float(as_of_ts if as_of_ts is not None else datetime.now(UTC).timestamp())

    corpus = _scan_corpus(kol_dir=root, as_of_ts=dec_ts)
    cards = build_kol_scorecards(
        kol_dir=root,
        stock_profiles_path=stock_profiles_path,
        fred_cache_path=fred_cache_path,
        cache_path=cache_path,
        as_of_ts=dec_ts,
        force_refresh=True,
        _scanned_corpus=corpus,
    )
    digest = build_kol_digest(
        kol_dir=root,
        scorecards=cards,
        lookback_days=lookback_days,
        as_of_ts=dec_ts,
        limit=digest_limit,
        _scanned_corpus=corpus,
    )
    signals = build_kol_actionable_signals(
        kol_digest_items=digest,
        scorecards=cards,
        min_reliability_score=68.0,
        limit=signal_limit,
    )
    articles = select_quality_kol_articles(
        root / "articles",
        kol_dir=root,
        scorecards=cards,
        as_of_ts=dec_ts,
        limit=article_limit,
    )
    stance_summary = build_kol_stance_summary(digest)
    return sanitize_output(
        {
            "kol_scorecards": cards,
            "kol_digest": digest,
            "kol_stance_summary": stance_summary,
            "kol_actionable_signals": signals,
            "quality_articles": articles,
            "stats": {
                "total_kols": len(cards),
                "verified_kols": sum(1 for s in cards if s["verified_calls"] >= MIN_VERIFIED_SAMPLE),
                "verified_kols_5d": sum(1 for s in cards if int(s.get("verified_calls_5d") or 0) >= MIN_VERIFIED_SAMPLE),
                "total_verified_calls": sum(int(s["verified_calls"]) for s in cards),
                "total_verified_calls_5d": sum(int(s.get("verified_calls_5d") or 0) for s in cards),
                "digest_count": len(digest),
                "effective_opinion_count": stance_summary["effective_total"],
                "signals_count": len(signals),
                "articles_count": len(articles),
            },
        }
    )


def build_kol_stance_summary(
    kol_digest_items: list[dict[str, Any]] | None,
    *,
    target_symbol: str | None = None,
) -> dict[str, Any]:
    """Build canonical denominator-explicit stance summary across KOL digest items."""
    mode = get_kol_stance_mode()
    ratio_on = mode != "legacy" and (os.environ.get("MACROCOCKPIT_KOL_NEW_RATIO_ENABLED") or "1").strip() not in ("0", "false", "no")
    expanded: list[dict[str, Any]] = []
    for item in kol_digest_items or []:
        if not isinstance(item, dict):
            continue
        win_ops = item.get("window_opinions")
        if isinstance(win_ops, list) and win_ops and item.get("rules_version") == KOL_STANCE_RULES_VERSION:
            clone = dict(item)
            clone["opinions"] = win_ops
            expanded.append(clone)
        else:
            expanded.append(item)
    summary = aggregate_kol_stance_views(
        expanded,
        target_symbol=target_symbol,
        ratio_enabled=ratio_on,
    )
    return sanitize_output(summary)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    bundle = generate_kol_intel()
    print(json.dumps(bundle["stats"], ensure_ascii=False, indent=2))
    print("\nTop 10 Scorecards:")
    for row in bundle["kol_scorecards"][:10]:
        print(
            f"  @{row['handle']:18s} | {row['reliability_score']:2d} | {row['reliability_badge']:4s} "
            f"| N={row['verified_calls']:2d} | 5d={row['win_rate_5d']} | 20d={row['win_rate_20d']} | {row['best_tickers']}"
        )
