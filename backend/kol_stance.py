"""Evidence-based KOL stance classification, provenance deduplication, and shadow evaluation."""
from __future__ import annotations

import hashlib
import os
import re
from datetime import date, datetime
from typing import Any

from backend.guardrails import scrub_forbidden
from backend.runtime import BJT, UTC, parse_iso_dt
from backend.signal_text import canon_ticker_sym, extract_tickers, norm_dup_key, normalize_url

KOL_STANCE_RULES_VERSION = "kol-stance-v2"
KOL_BACKTEST_RULES_VERSION = "kol-backtest-v2"
MIN_EFFECTIVE_STANCE_SAMPLE = 3

HORIZON_LABELS: dict[str, str] = {
    "short": "短期",
    "medium": "中期",
    "long": "长期",
    "unspecified": "未定期限",
}

_X_STATUS_RE = re.compile(
    r"https?://(?:www\.)?(?:x|twitter)\.com/(?P<user>[A-Za-z0-9_]+)/status/(?P<sid>\d+)",
    re.IGNORECASE,
)
_X_PROFILE_ONLY_RE = re.compile(
    r"^https?://(?:www\.)?(?:x|twitter)\.com/[A-Za-z0-9_]+/?$",
    re.IGNORECASE,
)

# Header timestamps: ONLY explicit post dates/times count; never substitute file/scrape timestamps.
_HDR_CN_MIN_RE = re.compile(r"\[(\d{1,2})月(\d{1,2})日\s+(\d{2}:\d{2})\]")
_HDR_MD_MIN_RE = re.compile(r"\[(\d{2})-(\d{2})\s+(\d{2}:\d{2})\]")
_HDR_ISO_MIN_RE = re.compile(r"(?:^|\[)(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?:\]|\b)")
_HDR_ISO_DATE_RE = re.compile(r"(?:^|\[)(\d{4}-\d{2}-\d{2})(?:\]|\b)")
_HDR_CN_DATE_RE = re.compile(r"\[(\d{1,2})月(\d{1,2})日\]")
_HDR_MD_DATE_RE = re.compile(r"\[(\d{2})-(\d{2})\]")

_QUOTE_MARKER_RE = re.compile(
    r"(?im)(?:^|[\s.。！？；;])(?:QT\s+@[A-Za-z0-9_]+\s*[:：]?|Quote\s+@[A-Za-z0-9_]+\s*[:：]?|"
    r"转发评\s*[:：]|引用\s*@[A-Za-z0-9_]+\s*[:：]?|RT\s+@[A-Za-z0-9_]+\s*[:：]|Repost\s+@[A-Za-z0-9_]+\s*[:：]|转\s*[:：])"
)
_LEADING_RT_RE = re.compile(
    r"^\s*(?:RT|Repost)\s+@(?P<who>[A-Za-z0-9_]+)\s*[:：]\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_LEADING_ZH_REPOST_RE = re.compile(r"^\s*(?:转发|转)\s*[:：]\s*(?P<rest>.*)$", re.DOTALL)

# Retrospective recall of past remarks vs explicit current reaffirmation
_RETROSPECTIVE_RE = re.compile(
    r"(?i)(?:当我在[^。！？\n]{0,20}说|我当时就觉得|当时我就说|这还是[^。！？\n]{0,12}(?:\d{1,2}月|去年|年初)|"
    r"(?:今年|去年)\s*\d{1,2}\s*月[^。！？\n]{0,16}(?:说|提过|讲过|预警|判断)|"
    r"几个月前我(?:说|提过|警告)|上次我(?:说|发帖)|回顾一下|"
    r"\b(?:back\s+in\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|\d{4})|"
    r"(?:weeks|months|days)\s+ago\s+I\s+(?:said|warned|wrote|called|noted)|"
    r"when\s+I\s+(?:said|warned|posted)\s+(?:on\s+stage|back|in)|"
    r"it\s+has\s+been\s+\d+\s+(?:hours|days|weeks)\s+since\s+the\b.*?\(repost\)))"
)
_CURRENT_REAFFIRM_RE = re.compile(
    r"(?i)(?:现在(?:依然|仍然|还是|继续)|目前(?:依然|仍|维持|继续)|今天(?:继续|依然|再次)|重申|"
    r"\b(?:still\s+(?:bullish|bearish|long|short|expect|buying|selling)|"
    r"remain\s+(?:bullish|bearish|long|short|overweight|underweight)|"
    r"reiterate\s+(?:our\s+|my\s+)?(?:buy|sell|bullish|bearish|long|short)|"
    r"continue\s+to\s+(?:buy|sell|accumulate|short|hold\s+long)))"
)

# Clause-level third-party attribution vs author agreement / disagreement / unformed / ambiguity
_CLAUSE_THIRD_PARTY_RE = re.compile(
    r"(?i)^(?:据报道|外媒称|消息称|市场传闻|市场认为|市场普遍|华尔街(?:认为|预计|看多|看空)?|"
    r"(?:有|不少|很多|部分|一些|少数)?(?:人|大V|博主|机构|卖方|分析师)(?:认为|预计|指出|说|称|看多|看空|做空|做多)?|"
    r"某(?:机构|分析师|基金|博主)(?:认为|预计|指出|看多|看空)?|"
    r"(?:高盛|摩根士丹利|摩根大通|美银|花旗|巴克莱|瑞银|大摩|小摩)(?:认为|预计|表示|下调|上调|看多|看空)|"
    r"有观点(?:认为|称)|坊间(?:传闻|认为)|听说|据说|"
    r"(?:according\s+to\b|analysts?\s+(?:say|expect|warn|note|are\s+(?:bullish|bearish))|report(?:s|ed)?\s+that\b|"
    r"(?:some|many|several|most)\s+(?:people|traders|investors|analysts|funds|institutions|observers)\s+(?:are|say|think|expect|warn|see|turn)\b|"
    r"someone\s+(?:is|says?|thinks?)|a\s+(?:firm|bank|fund|report|note)\s+(?:is|says?|expects?|warns?)|"
    r"(?:wall\s+street|the\s+market|consensus|goldman|jpmorgan|morgan\s+stanley|bofa|citi|ubs|barclays)\s+"
    r"(?:is|are|says?|expects?|warns?|sees?|remains?|cut|downgraded|upgraded)\b))"
)
_AUTHOR_AGREE_RE = re.compile(
    r"(?i)(?:(?:我|本人|个人)(?:也)?(?:赞同|同意|认同|认可|支持)(?:这个|这一|该|他们|其|上述)?(?:判断|观点|看法|结论)?|"
    r"确实如此|深以为然|\b(?:I|we)\s+(?:also\s+)?(?:agree|concur|endorse|second|share)"
    r"(?:\s+with)?(?:\s+(?:that|this|their|his|her|the))?(?:\s+(?:call|view|thesis|judgment|take))?\b)"
)
_AUTHOR_DISAGREE_RE = re.compile(
    r"(?i)(?:(?:我|本人|个人)?(?:并不|并没|不)(?:赞同|同意|认同|认可)|"
    r"\b(?:I|we)\s+(?:disagree|don't\s+agree|do\s+not\s+agree)\b)"
)
_AUTHOR_UNFORMED_RE = re.compile(
    r"(?i)(?:(?:我|本人|个人)?(?:还|尚)?(?:没|未)(?:形成|得出|有)(?:明确)?(?:判断|看法|观点|结论|立场)|"
    r"暂无(?:判断|看法|观点|立场)|还没想好|暂未表态|不好说|说不好|看不清|"
    r"\b(?:haven't|have\s+not|not\s+yet)\s+(?:formed|reached|made)\s+(?:a\s+)?(?:view|judgment|opinion|call|conclusion)\b|"
    r"\bno\s+(?:view|opinion|call|stance)\s+yet\b|\bdon't\s+have\s+a\s+view\b|\bnot\s+sure\s+yet\b)"
)
_AMBIGUOUS_ATTRIBUTION_RE = re.compile(
    r"(?i)(?:归属不明|未知来源|来源不明|谁说的|无法确认(?:作者|归属)|"
    r"^[「“\"][^」”\"]+[」”\"]\s*(?:——|--|-)\s*(?:$|[（(]))"
)
_MACRO_SECTOR_TARGET_RE = re.compile(
    r"(?i)(?:宏观|美联储|通胀|利率|美债|降息|加息|流动性|经济|美元|CPI|PCE|FOMC|"
    r"\b(?:fed|yields?|rates?|inflation|liquidity|recession|treasury|dollar)\b)"
)
_CRYPTO_SECTOR_TARGET_RE = re.compile(
    r"(?i)(?:加密|币圈|山寨|链上|稳定币|\b(?:crypto|altcoins?|defi|on[- ]chain|stablecoins?)\b)"
)

# Non-price / non-allocation topics (cybersecurity/custody/partnership praise/product demo)
_NON_PRICE_TOPIC_RE = re.compile(
    r"(?i)(?:\b(?:cybersecurity|bad\s+actors|exploit\s+vulnerabilities|custody\s+arrangements|"
    r"adequate\s+safeguards|secure\s+custody|incredible\s+partner|great\s+partner|"
    r"on\s+stage\s+at\b.*?love\s+to\s+see\s+it|congrats\s+to\s+the\s+team|proud\s+to\s+partner)\b|"
    r"合作伙伴|战略合作|同台亮相|网络安全威胁|私钥托管安全|防盗安全)"
)

# Past price action / factual tape reporting without forward projection
_PAST_PRICE_FACT_RE = re.compile(
    r"(?i)(?:\b(?:in\s+that\s+time\s+period\b.*?\bis\s+(?:down|up)\b|"
    r"is\s+(?:down|up)\s+(?:nearly\s+|almost\s+|over\s+|more\s+than\s+)?\d+(?:\.\d+)?%|"
    r"traded\s+(?:under|above|at)\s+\$[\d,.]+|"
    r"all-time\s+high\s+was\s+\$[\d,.]+|"
    r"(?:fell|dropped|rose|gained|slid|jumped|closed\s+up|closed\s+down)\s+\d+(?:\.\d+)?%\s*(?:today|yesterday|this\s+week|in\s+that\s+time)?)\b|"
    r"(?:过去\s*\d+\s*(?:小时|天)|盘中|昨日|今日收盘)[^。！？\n]{0,16}(?:跌了|涨了|下跌|上涨|跌幅|涨幅)\s*\d+(?:\.\d+)?%|"
    r"较历史高点(?:回撤|下跌)\s*\d+(?:\.\d+)?%)"
)

# Explicit forward / allocation conviction markers
_EXPLICIT_BULL_STANCE_RE = re.compile(
    r"(?i)(?:\b(?:bullish(?:\s+on)?|strong\s+buy|conviction\s+buy|buy\s+rating|"
    r"(?:will\s+|would\s+|to\s+)?buy(?:\s+(?:aggressively|\$[A-Z]{2,5}|dips|on\s+dips|here))?|"
    r"buying|bought|adding\b[^.!?\n]{0,24}\blong|go(?:ing)?\s+long|long\s+\$?[A-Z]{2,5}\b|"
    r"accumulate|accumulating|overweight|outperform|top\s+pick|load(?:ing)?\s+up|"
    r"undervalued|upside\s+to\s+\$?\d+|rebound\s+setup|breakout\s+setup|"
    r"supply\s+remains\s+constrained|purchase\s+commitments\s+surged|raise\s+guidance|upgraded\s+to\s+buy)\b|"
    r"看多|看好|看涨|做多|追多|买入|加仓|建仓|重仓|满仓|抄底|梭哈|逢低(?:买入|吸纳|布局|加仓)|"
    r"超配|增持|上看|目标价上调|估值低估|被低估|供不应求|上修指引|"
    r"比不过[^，。！？\n]{1,12}股票涨幅|跑赢大盘)"
)
_EXPLICIT_BEAR_STANCE_RE = re.compile(
    r"(?i)(?:\b(?:bearish(?:\s+on)?|strong\s+sell|conviction\s+sell|sell\s+rating|selling|sold|"
    r"go(?:ing)?\s+short|short\s+\$?[A-Z]{2,5}\b|shorting|trimming|"
    r"underweight|underperform|overvalued|valuation\s+bubble|stay\s+away|avoid|"
    r"downside\s+to\s+\$?\d+|warning\s+on\s+pullback|cut\s+guidance|downgraded\s+to\s+sell|"
    r"loses\s+market\s+share\s+and\s+faces\s+downside)\b|"
    r"看空|看跌|做空|追空|卖出|减仓|清仓|止损离场|逢高(?:减仓|减持|兑现|派发)|"
    r"低配|下看|估值泡沫|严重高估|高估风险|见顶回落|规避追高|下修指引)"
)
_EXPLICIT_NEUTRAL_STANCE_RE = re.compile(
    r"(?i)(?:\b(?:stay(?:ing)?\s+neutral|remain(?:s|ing)?\s+neutral|neutral\s+stance|neutral\s+on\b|"
    r"(?:temporarily|currently|for\s+now)\s+(?:on|sitting\s+on|staying\s+on)\s+the\s+sidelines|"
    r"(?:sitting|staying)\s+on\s+the\s+sidelines|neutral\s+for\s+now|"
    r"on\s+the\s+sidelines|wait\s+and\s+see|wait-and-see|range[- ]bound|"
    r"neither\s+bullish\s+nor\s+bearish|market[- ]weight|equal[- ]weight|hold\s+steady|no\s+position)\b|"
    r"保持观望|维持观望|空仓观望|先观望|暂时观望|暂且观望|决定(?:先)?观望|目前观望|选择观望|短期观望|先看一看|观望为主|维持中性|保持中性|中性配置|多空均衡|"
    r"区间震荡|箱体震荡|横盘整理|暂不操作|按兵不动|不追高也不做空|等(?:财报|数据|决议|落地)[^，。！？\n]{0,8}(?:再定|再看|再动)?)"
)

_FALSE_BEAR_CLEAN_RE = re.compile(
    r"(?i)\b(?:short\s+squeeze|short[- ]term|shortage|short\s+supply|short\s+interest|"
    r"in\s+short|sell\s+out|sold\s+out|drop\s+in\s+yields|positioning\s+is\s+underweight)\b"
)
_FALSE_BULL_CLEAN_RE = re.compile(
    r"(?i)\b(?:long[- ]term|long\s+run|long\s+way|long\s+ago|before\s+long|bull\s+trap|"
    r"buy\s+time|bought\s+time)\b"
)

_NEGATION_WINDOW_RE = re.compile(
    r"(?i)(?:\b(?:not|never|no|hardly|unlikely\s+to|don't|do\s+not|isn't|aren't|won't|neither|nor|stop)\s+$|"
    r"(?:并非|不是|并不|不要|别|切勿|尚未|难以|不|没|未)$)"
)
_WAIT_CUE_RE = re.compile(
    r"(?i)(?:等(?:财报|数据|回调|企稳|确认|落地)|观望|暂不|先看|\b(?:wait|waiting|until|sidelines|hold\s+off)\b)"
)

_CONDITIONAL_RE = re.compile(
    r"(?i)(?:如果|假如|倘若|除非|只有(?:在|当)?|(?<!倘)若(?=[^。！？\n]{1,42}(?:才|则|就|将|看多|看空|做多|做空|追多|追空|买入|卖出))|"
    r"\b(?:if\b|unless\b|provided\s+that\b|only\s+(?:bullish|bearish|buy|sell|long|short)\s+if\b|"
    r"in\s+case\s+of\b))"
)
_CONDITIONAL_CONSEQUENT_RE = re.compile(
    r"(?i)(?:才(?:会|能|考虑|看多|看空|做多|做空|追多|追空|买入|卖出|介入|加仓|减仓|进场)|"
    r"就(?:会|将|可能)?(?:看多|看空|做多|做空|买入|卖出|加仓|减仓|清仓|止损)|则(?:看多|看空|做多|做空|转为)|"
    r"\b(?:then\s+(?:I\s+|we\s+)?(?:will\s+|would\s+)?(?:buy|sell|long|short|turn\s+bullish|turn\s+bearish)|"
    r"only\s+if|unless)\b)"
)
_INVALIDATION_GUARD_RE = re.compile(
    r"(?i)(?:(?:失效|止损|证伪|撤销|撤回)|invalidat(?:e|ed|es|ion)|stop[- ]loss|thesis\s+breaks)"
)

_CLAUSE_SPLIT_RE = re.compile(
    r"[；;。！？\n]+|[.!?]+(?=\s|$)"
    r"|[，,]\s*(?=(?:但(?:是)?|不过|然而|而|反之|另一方面|同时(?=[^。！？\n]{0,18}(?:看多|看空|做多|做空|买入|卖出|清仓|加仓|减仓))|"
    r"(?:我|本人|个人)(?:也)?(?:赞同|同意|认同|认可|支持|不同意|不赞同|不认同|看多|看空|做多|做空|买入|卖出|保持|暂时|维持|还没|尚未|未)|"
    r"(?:I|we)\s+(?:also\s+)?(?:agree|concur|endorse|disagree|don't|do\s+not|haven't|have\s+not|am\b|are\b|stay\b|remain\b|keep\b|hold\b)|"
    r"短期|短线|中期|长期|长线|short[- ]term|medium[- ]term|long[- ]term|but\b|however\b|whereas\b|while\b|conversely\b))"
    r"|\s+(?=\b(?:whereas|however|conversely|while\s+(?:short|long|bullish|bearish)|and\s+(?:I|we)\s+(?:also\s+)?(?:agree|concur|endorse|disagree|don't|do\s+not|haven't|have\s+not|am|are|remain|stay|hold|keep|still|think|believe|expect|not\s+sure))\b)",
    re.IGNORECASE,
)
_CAUSE_CONNECTOR_RE = re.compile(
    r"(?i)(?:因为|由于|鉴于|\b(?:because|since|as\s+[A-Za-z0-9_$]+\s+(?:loses|gains|misses|beats)|due\s+to)\b)"
)

_SHORT_HORIZON_RE = re.compile(
    r"(?i)(?:短期|短线|日内|今明两天|本周|下周|未来\s*(?:[1-9]|[12]\d|30)\s*(?:天|日|交易日)|"
    r"未来\s*[1-4]\s*周|\b(?:short[- ]term|near[- ]term|intraday|tactical|this\s+week|next\s+week|"
    r"next\s+(?:[1-9]|[12]\d|30)\s*(?:days?|trading\s+days?)|next\s+[1-4]\s*weeks?)\b)"
)
_MEDIUM_HORIZON_RE = re.compile(
    r"(?i)(?:中期|中线|本季(?:度)?|下个?季度|年内|年底前|未来\s*[1-6]\s*个月|"
    r"\b(?:medium[- ]term|intermediate[- ]term|this\s+quarter|next\s+quarter|Q[1-4]\b|"
    r"into\s+year[- ]end|next\s+[1-6]\s*months?)\b)"
)
_LONG_HORIZON_RE = re.compile(
    r"(?i)(?:长期|长线|\d+\s*年(?:下来|内|周期|维度|视角)?|跨年|明年|后年|202[7-9]|203\d|"
    r"\b(?:long[- ]term|secular|multi[- ]year|next\s+\d+\s*years?|through\s+202[7-9])\b)"
)

_QUESTION_ONLY_RE = re.compile(
    r"(?i)(?:[？?]\s*$|怎么看|如何看待|大家觉得|你怎么看|\b(?:what\s+do\s+you\s+think|thoughts\s+on|anyone\s+buying|is\s+it\s+time\s+to)\b)"
)
_REVERSAL_CUE_RE = re.compile(
    r"(?i)(?:转多|转空|翻多|翻空|平空|平多|反手(?:做多|做空)|改为(?:看多|看空|观望)|"
    r"\b(?:turn(?:ed|ing)?\s+(?:bullish|bearish|neutral)|flip(?:ped|ping)?\s+(?:long|short|bullish|bearish)|"
    r"closed\s+(?:my\s+)?(?:short|long)s?\s+and\s+(?:went|going))\b)"
)


def is_explicit_reversal_text(text: str) -> bool:
    return bool(_REVERSAL_CUE_RE.search(str(text or "")))


def get_kol_stance_mode() -> str:
    mode = (os.environ.get("MACROCOCKPIT_KOL_STANCE_MODE") or "v2").strip().lower()
    return "legacy" if mode == "legacy" else "v2"


def is_kol_broadcast_v2_enabled() -> bool:
    return (os.environ.get("MACROCOCKPIT_KOL_BROADCAST_V2_STATS") or "0").strip() in ("1", "true", "yes")


def canonical_kol_post_id(
    url: Any,
    *,
    handle: str = "",
    published_at: str = "",
    text: str = "",
    archive_verified: bool = False,
) -> tuple[str, bool]:
    """Return (canonical_provenance_id, has_verifiable_source)."""
    raw_u = str(url or "").strip()
    if raw_u:
        m_x = _X_STATUS_RE.search(raw_u)
        if m_x:
            return (f"x:status:{m_x.group('sid')}", True)
        if not _X_PROFILE_ONLY_RE.match(raw_u):
            norm_u = normalize_url(raw_u)
            if norm_u:
                return (f"url:{norm_u}", True)
    h_norm = handle.strip().lstrip("@").lower()
    seed = f"{h_norm}|{published_at.strip()}|{norm_dup_key(text)[:120]}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    if archive_verified and h_norm and published_at.strip() and not raw_u:
        return (f"archive:x:{h_norm}:{digest}", True)
    return (f"unlinked:{digest}", False)


def parse_kol_header_timestamp(header: str, *, ref_date: date | None = None) -> dict[str, str]:
    """Extract authentic post timestamp from a note block header without fabricating missing clocks."""
    hdr = re.sub(r"^\d+\.\s*", "", str(header or "").strip())
    anchor_year = ref_date.year if ref_date is not None else datetime.now(BJT).year
    anchor_month = ref_date.month if ref_date is not None else 12

    m_iso_min = _HDR_ISO_MIN_RE.search(hdr)
    if m_iso_min:
        d_str, hhmm = m_iso_min.group(1), m_iso_min.group(2)
        try:
            d_obj = date.fromisoformat(d_str)
            datetime.strptime(hhmm, "%H:%M")
            return {
                "date": d_obj.isoformat(),
                "time_bjt": f"{d_obj.isoformat()} {hhmm}",
                "published_at": f"{d_obj.isoformat()}T{hhmm}+08:00",
                "time_precision": "minute",
            }
        except ValueError:
            pass

    for rx in (_HDR_CN_MIN_RE, _HDR_MD_MIN_RE):
        m = rx.search(hdr)
        if m:
            mm, dd, hhmm = int(m.group(1)), int(m.group(2)), m.group(3)
            yr = anchor_year - 1 if (anchor_month == 1 and mm == 12) else anchor_year
            try:
                d_obj = date(yr, mm, dd)
                if ref_date is not None and d_obj > ref_date:
                    d_obj = date(yr - 1, mm, dd)
                datetime.strptime(hhmm, "%H:%M")
                return {
                    "date": d_obj.isoformat(),
                    "time_bjt": f"{d_obj.isoformat()} {hhmm}",
                    "published_at": f"{d_obj.isoformat()}T{hhmm}+08:00",
                    "time_precision": "minute",
                }
            except ValueError:
                pass

    m_iso_d = _HDR_ISO_DATE_RE.search(hdr)
    if m_iso_d:
        try:
            d_obj = date.fromisoformat(m_iso_d.group(1))
            return {
                "date": d_obj.isoformat(),
                "time_bjt": "",
                "published_at": d_obj.isoformat(),
                "time_precision": "date_only",
            }
        except ValueError:
            pass

    for rx in (_HDR_CN_DATE_RE, _HDR_MD_DATE_RE):
        m = rx.search(hdr)
        if m:
            mm, dd = int(m.group(1)), int(m.group(2))
            yr = anchor_year - 1 if (anchor_month == 1 and mm == 12) else anchor_year
            try:
                d_obj = date(yr, mm, dd)
                if ref_date is not None and d_obj > ref_date:
                    d_obj = date(yr - 1, mm, dd)
                return {
                    "date": d_obj.isoformat(),
                    "time_bjt": "",
                    "published_at": d_obj.isoformat(),
                    "time_precision": "date_only",
                }
            except ValueError:
                pass

    return {
        "date": "",
        "time_bjt": "",
        "published_at": "",
        "time_precision": "missing",
    }


def detect_horizon_bucket(text: str) -> str:
    has_s = bool(_SHORT_HORIZON_RE.search(text))
    has_m = bool(_MEDIUM_HORIZON_RE.search(text))
    has_l = bool(_LONG_HORIZON_RE.search(text))
    if has_s and not has_l and not has_m:
        return "short"
    if has_l and not has_s and not has_m:
        return "long"
    if has_m and not has_s and not has_l:
        return "medium"
    if has_s:
        return "short"
    if has_l:
        return "long"
    if has_m:
        return "medium"
    return "unspecified"


def _split_author_and_quoted(raw_text: str, handle: str) -> tuple[str, str, str]:
    """Return (own_text, quoted_text, repost_kind: 'none'|'third_party_rt'|'self_rt'|'quote')."""
    s = str(raw_text or "").strip()
    h_low = handle.strip().lstrip("@").lower()

    m_rt = _LEADING_RT_RE.match(s)
    if m_rt:
        who = m_rt.group("who").lower()
        rest = m_rt.group("rest").strip()
        if h_low and who == h_low:
            return (rest, "", "self_rt")
        return ("", s, "third_party_rt")

    if _LEADING_ZH_REPOST_RE.match(s):
        return ("", s, "third_party_rt")

    m_qt = _QUOTE_MARKER_RE.search(s)
    if m_qt:
        own = s[: m_qt.start()].strip()
        quoted = s[m_qt.start() :].strip()
        return (own, quoted, "quote")

    return (s, "", "none")


def _clause_polarity(clause: str) -> dict[str, Any]:
    """Analyze one clause for explicit bull / bear / neutral / conditional signals."""
    cleaned = _FALSE_BEAR_CLEAN_RE.sub(" ", clause)
    cleaned = _FALSE_BULL_CLEAN_RE.sub(" ", cleaned)

    bull_pos = 0
    bull_neg = 0
    for m in _EXPLICIT_BULL_STANCE_RE.finditer(cleaned):
        prefix = cleaned[max(0, m.start() - 22) : m.start()]
        if _NEGATION_WINDOW_RE.search(prefix):
            bull_neg += 1
        else:
            bull_pos += 1

    bear_pos = 0
    bear_neg = 0
    for m in _EXPLICIT_BEAR_STANCE_RE.finditer(cleaned):
        prefix = cleaned[max(0, m.start() - 22) : m.start()]
        if _NEGATION_WINDOW_RE.search(prefix):
            bear_neg += 1
        else:
            bear_pos += 1

    neutral_pos = len(_EXPLICIT_NEUTRAL_STANCE_RE.findall(cleaned))

    # Negated bull/bear with wait/sideline cue or double negation ("不看多也不看空") => explicit neutral
    if (bull_neg > 0 and bear_neg > 0 and bull_pos == 0 and bear_pos == 0) or (
        (bull_neg > 0 or bear_neg > 0) and bull_pos == 0 and bear_pos == 0 and _WAIT_CUE_RE.search(cleaned)
    ):
        neutral_pos += 1

    # Conditional check: pure conditional ("若 CPI 超预期才看空" / "如果跌破100才买入"),
    # NOT risk-invalidation clauses attached to an active thesis ("若毛利率跌破50%则观点失效").
    has_cond = bool(_CONDITIONAL_RE.search(clause))
    is_invalidation = bool(_INVALIDATION_GUARD_RE.search(clause))
    is_pure_conditional = False
    if has_cond and not is_invalidation and (bull_pos > 0 or bear_pos > 0):
        cond_m = _CONDITIONAL_RE.search(clause)
        first_dir_pos = min(
            [m.start() for m in _EXPLICIT_BULL_STANCE_RE.finditer(cleaned)]
            + [m.start() for m in _EXPLICIT_BEAR_STANCE_RE.finditer(cleaned)]
            or [len(cleaned)]
        )
        if (cond_m and cond_m.start() <= first_dir_pos) or _CONDITIONAL_CONSEQUENT_RE.search(clause):
            is_pure_conditional = True

    return {
        "bull_pos": bull_pos,
        "bear_pos": bear_pos,
        "bull_neg": bull_neg,
        "bear_neg": bear_neg,
        "neutral_pos": neutral_pos,
        "is_pure_conditional": is_pure_conditional,
        "is_invalidation": is_invalidation,
    }


def _short_evidence_quote(text: str, max_len: int = 96) -> str:
    clean = scrub_forbidden(re.sub(r"\s+", " ", str(text or "")).strip())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip(" ,;，；：") + "…"


def extract_kol_post_claims(
    *,
    raw_text: str,
    handle: str,
    published_at: str = "",
    time_precision: str = "missing",
    url: str = "",
    category: str = "",
    archive_verified: bool = False,
) -> dict[str, Any]:
    """Extract evidence-backed (author x target x horizon) claims and post-level summary."""
    raw = str(raw_text or "").strip()
    stripped_urls = re.sub(r"https?://\S+", " ", raw)
    stripped_urls = re.sub(r"\s+", " ", stripped_urls).strip()

    post_id, source_verified = canonical_kol_post_id(
        url,
        handle=handle,
        published_at=published_at,
        text=stripped_urls,
        archive_verified=archive_verified,
    )
    time_ok = time_precision in ("minute", "date_only") and bool(published_at)

    # 1. Truncated / corrupted / empty body => 待核实 (never silently map to neutral)
    core_alpha_cjk = re.findall(r"[A-Za-z\u4e00-\u9fff]", stripped_urls)
    if len(core_alpha_cjk) < 6 or stripped_urls.endswith(("...", "…")) and len(core_alpha_cjk) < 14:
        return {
            "stance": "待核实",
            "stance_label": "待核实",
            "stance_status": "unverified",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": "原文残缺或正文过短，无法核实完整立场",
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": extract_tickers(stripped_urls, source="kol"),
            "opinions": [],
        }

    own_text, quoted_text, repost_kind = _split_author_and_quoted(stripped_urls, handle)
    own_clean = re.sub(r"^(?:@[A-Za-z0-9_]+\s+)+", "", own_text).strip()
    all_tickers = [canon_ticker_sym(t) for t in extract_tickers(own_clean or stripped_urls, source="kol")]

    # 2. Pure third-party repost or quote without own directional stance => 未表态
    if repost_kind == "third_party_rt":
        return {
            "stance": "未表态",
            "stance_label": "未表态",
            "stance_status": "unexpressed",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": "第三方纯转发，无原作者独立表态",
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": all_tickers,
            "opinions": [
                {
                    "symbol": sym,
                    "horizon": "unspecified",
                    "direction": "未表态",
                    "status": "unexpressed",
                    "eligible_for_vote": False,
                    "evidence_quote": _short_evidence_quote(stripped_urls),
                    "condition_text": "",
                    "published_at": published_at,
                    "time_precision": time_precision,
                    "url": url if source_verified else "",
                    "post_id": post_id,
                    "reason": "第三方纯转发，无原作者独立表态",
                    "rules_version": KOL_STANCE_RULES_VERSION,
                }
                for sym in all_tickers
            ],
        }

    if repost_kind == "quote" and not own_clean:
        return {
            "stance": "未表态",
            "stance_label": "未表态",
            "stance_status": "unexpressed",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": "引用转发未附作者表态",
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": all_tickers,
            "opinions": [],
        }

    # 3. Retrospective recall without current reaffirmation => 未表态
    if _RETROSPECTIVE_RE.search(own_clean) and not _CURRENT_REAFFIRM_RE.search(own_clean):
        reason = "回顾既往发言，未重申当前方向立场"
        return {
            "stance": "未表态",
            "stance_label": "未表态",
            "stance_status": "unexpressed",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": reason,
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": all_tickers,
            "opinions": [
                {
                    "symbol": sym,
                    "horizon": "unspecified",
                    "direction": "未表态",
                    "status": "unexpressed",
                    "eligible_for_vote": False,
                    "evidence_quote": _short_evidence_quote(own_clean),
                    "condition_text": "",
                    "published_at": published_at,
                    "time_precision": time_precision,
                    "url": url if source_verified else "",
                    "post_id": post_id,
                    "reason": reason,
                    "rules_version": KOL_STANCE_RULES_VERSION,
                }
                for sym in all_tickers
            ],
        }

    # 4. Ambiguous / broken speaker attribution => 待核实 (preserve text, never guess stance)
    if _AMBIGUOUS_ATTRIBUTION_RE.search(own_clean):
        reason = "引述残缺或发言归属不明，保留原文待核实，不计票"
        targets = all_tickers or ["GENERAL"]
        return {
            "stance": "待核实",
            "stance_label": "待核实",
            "stance_status": "unverified",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": reason,
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": all_tickers,
            "opinions": [
                {
                    "symbol": sym,
                    "horizon": "unspecified",
                    "horizon_label": "未定期限",
                    "direction": "待核实",
                    "status": "unverified",
                    "eligible_for_vote": False,
                    "evidence_quote": _short_evidence_quote(own_clean),
                    "condition_text": "",
                    "published_at": published_at,
                    "time_precision": time_precision,
                    "url": url if source_verified else "",
                    "post_id": post_id,
                    "reason": reason,
                    "rules_version": KOL_STANCE_RULES_VERSION,
                }
                for sym in targets
            ],
        }

    # 5. Clause-level extraction: resolve speaker attribution FIRST, then bind (target x horizon) strictly per clause
    # Keep conditional antecedent + consequent together across internal commas ("若 CPI 超预期，才看空 QQQ"),
    # while still splitting on contrast markers ("，但我目前看多 AAPL") so mixed posts don't swallow active views.
    if _CONDITIONAL_RE.search(own_clean) and not _INVALIDATION_GUARD_RE.search(own_clean) and _CONDITIONAL_CONSEQUENT_RE.search(own_clean):
        raw_clauses = [
            c.strip()
            for c in re.split(
                r"[；;。！？\n]+|[.!?]+(?=\s|$)|[，,]\s*(?=(?:但(?:是)?|不过|然而|反之|另一方面|\b(?:but|however|whereas|conversely)\b))",
                own_clean,
                flags=re.IGNORECASE,
            )
            if c and c.strip()
        ]
    else:
        raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(own_clean) if c and c.strip()]
    clause_records: list[dict[str, Any]] = []
    whole_own_tickers = [canon_ticker_sym(t) for t in extract_tickers(own_clean, source="kol")]
    single_post_target = whole_own_tickers[0] if len(whole_own_tickers) == 1 else ""

    last_clause_targets: list[str] = []
    last_third_party_rec: dict[str, Any] | None = None
    saw_third_party = False
    author_unformed = False

    for cl in raw_clauses:
        # Exclude causal-rationale secondary symbols from inheriting the main clause's stance
        # e.g. "Long NVDA because Intel loses market share" -> target is NVDA only.
        cause_m = _CAUSE_CONNECTOR_RE.search(cl)
        head_part = cl[: cause_m.start()].strip() if cause_m else cl
        head_pol = _clause_polarity(head_part) if cause_m else None
        if cause_m and head_pol and (head_pol["bull_pos"] or head_pol["bear_pos"] or head_pol["neutral_pos"]):
            target_part = head_part
        else:
            target_part = cl

        cl_tickers = [canon_ticker_sym(t) for t in extract_tickers(target_part, source="kol")]
        if not cl_tickers:
            if single_post_target:
                cl_tickers = [single_post_target]
            elif last_clause_targets and not _CAUSE_CONNECTOR_RE.match(cl):
                cl_tickers = list(last_clause_targets)
        else:
            last_clause_targets = list(cl_tickers)

        pol = _clause_polarity(cl)
        horizon = detect_horizon_bucket(cl)

        # Strip leading Chinese/English conjunctions and common temporal/adverbial openers before speaker attribution check
        cl_attr_head = cl.strip()
        while True:
            stripped_h = re.sub(
                r"^(?:但是|但|不过|然而|而且|并且|同时|而|也|还|同样|另外|目前|现在|今天|近期|最近|其实|实际上|"
                r"but|however|meanwhile|and|also|currently|today|recently|still)\s*[，,]?\s*",
                "",
                cl_attr_head,
                flags=re.IGNORECASE,
            ).strip()
            if stripped_h == cl_attr_head:
                break
            cl_attr_head = stripped_h

        # Third-party attribution clause: store as quoted view; ONLY enters author claims if explicitly endorsed later!
        if _CLAUSE_THIRD_PARTY_RE.search(cl_attr_head):
            saw_third_party = True
            last_third_party_rec = {
                "clause": cl,
                "tickers": cl_tickers,
                "horizon": horizon,
                "pol": pol,
            }
            continue

        # Author explicitly states they have not formed a judgment yet -> no vote (not neutral either)
        if _AUTHOR_UNFORMED_RE.search(cl_attr_head):
            author_unformed = True
            last_third_party_rec = None
            continue

        # Author explicitly disagrees without stating an opposite own call -> clears prior third-party view, no vote
        if _AUTHOR_DISAGREE_RE.search(cl_attr_head):
            last_third_party_rec = None
            if not (pol["bull_pos"] or pol["bear_pos"] or pol["neutral_pos"] or pol["is_pure_conditional"]):
                continue

        # Author explicitly endorses: either preceding third-party clause OR an inline "我同意高盛看空 NVDA" clause!
        if _AUTHOR_AGREE_RE.search(cl_attr_head) and not _AUTHOR_DISAGREE_RE.search(cl_attr_head):
            if last_third_party_rec is not None:
                tp_pol = last_third_party_rec["pol"]
                tp_has_sig = bool(tp_pol["bull_pos"] or tp_pol["bear_pos"] or tp_pol["neutral_pos"] or tp_pol["is_pure_conditional"])
                tp_targets = cl_tickers or last_third_party_rec["tickers"]
                if tp_has_sig and tp_targets:
                    clause_records.append(
                        {
                            "clause": f"{last_third_party_rec['clause']}，{cl}",
                            "tickers": tp_targets,
                            "horizon": horizon if horizon != "unspecified" else last_third_party_rec["horizon"],
                            "pol": tp_pol,
                        }
                    )
            elif cl_tickers and (pol["bull_pos"] or pol["bear_pos"] or pol["neutral_pos"] or pol["is_pure_conditional"]):
                clause_records.append(
                    {
                        "clause": cl,
                        "tickers": cl_tickers,
                        "horizon": horizon,
                        "pol": pol,
                    }
                )
            last_third_party_rec = None
            continue

        last_third_party_rec = None
        clause_records.append(
            {
                "clause": cl,
                "tickers": cl_tickers,
                "horizon": horizon,
                "pol": pol,
            }
        )

    # Group evidence by (target, horizon); require explicit macro/crypto subject before sector fallback (no targetless neutral votes!)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    post_default_horizon = detect_horizon_bucket(own_clean)
    for rec in clause_records:
        pol = rec["pol"]
        has_any_signal = bool(
            pol["bull_pos"] or pol["bear_pos"] or pol["neutral_pos"] or pol["is_pure_conditional"]
        )
        targets = rec["tickers"]
        if not targets and has_any_signal:
            if category == "macro" and _MACRO_SECTOR_TARGET_RE.search(rec["clause"]):
                targets = ["MACRO"]
            elif category == "crypto" and _CRYPTO_SECTOR_TARGET_RE.search(rec["clause"]):
                targets = ["CRYPTO"]
        if not targets:
            continue
        hz = rec["horizon"]
        if hz == "unspecified" and post_default_horizon != "unspecified":
            # Only inherit post-level horizon when the post doesn't contrast multiple horizons
            distinct_cl_hz = {r["horizon"] for r in clause_records if r["horizon"] != "unspecified"}
            if len(distinct_cl_hz) == 1:
                hz = post_default_horizon
        for sym in targets:
            grouped.setdefault((sym, hz), []).append(rec)

    opinions: list[dict[str, Any]] = []
    for (sym, hz), recs in grouped.items():
        # Filter out pure invalidation clauses ("若跌破50%则失效") when active stance clauses exist
        active_recs = [r for r in recs if not r["pol"]["is_invalidation"]] or recs
        bull_sum = sum(r["pol"]["bull_pos"] for r in active_recs if not r["pol"]["is_pure_conditional"])
        bear_sum = sum(r["pol"]["bear_pos"] for r in active_recs if not r["pol"]["is_pure_conditional"])
        neu_sum = sum(r["pol"]["neutral_pos"] for r in active_recs if not r["pol"]["is_pure_conditional"])
        cond_recs = [r for r in active_recs if r["pol"]["is_pure_conditional"]]

        quote_src = "；".join(r["clause"] for r in active_recs)
        ev_quote = _short_evidence_quote(quote_src)

        if bull_sum > 0 and bear_sum > 0:
            status = "unverified"
            direction = "待核实"
            reason = f"同帖对 {sym}（{HORIZON_LABELS[hz]}）同时出现看多与看空表述，存在未消解冲突"
            cond_txt = ""
        elif bull_sum > 0:
            status = "bull"
            direction = "看多"
            reason = f"明确表达对 {sym} 的上行预期或买入配置倾向"
            cond_txt = ""
        elif bear_sum > 0:
            status = "bear"
            direction = "看空"
            reason = f"明确表达对 {sym} 的下行风险或减仓做空倾向"
            cond_txt = ""
        elif neu_sum > 0:
            status = "neutral"
            direction = "中性"
            reason = f"明确表态对 {sym} 观望、区间震荡或维持中性配置"
            cond_txt = ""
        elif cond_recs:
            status = "conditional"
            direction = "条件未满足"
            cond_txt = _short_evidence_quote(cond_recs[0]["clause"], max_len=110)
            reason = "条件式观点，触发前提尚未验明"
        else:
            continue

        # Eligibility gate: must be bull/bear/neutral AND have verifiable source URL + authentic timestamp
        vote_ok = status in ("bull", "bear", "neutral") and source_verified and time_ok
        if status in ("bull", "bear", "neutral") and not source_verified:
            reason = f"{reason}（缺可核对原帖链接，不计票）"
        elif status in ("bull", "bear", "neutral") and not time_ok:
            reason = f"{reason}（缺原帖发布时间，不计票）"

        opinions.append(
            {
                "symbol": sym,
                "horizon": hz,
                "horizon_label": HORIZON_LABELS.get(hz, "未定期限"),
                "direction": direction,
                "status": status,
                "eligible_for_vote": vote_ok,
                "evidence_quote": ev_quote,
                "condition_text": cond_txt,
                "published_at": published_at,
                "time_precision": time_precision,
                "url": url if source_verified else "",
                "post_id": post_id,
                "reason": reason,
                "rules_version": KOL_STANCE_RULES_VERSION,
            }
        )

    # 6. If no directional/neutral/conditional claim was expressed, classify exact unexpressed reason
    if not opinions:
        if author_unformed:
            reason = "作者明确表示尚未形成判断，不计入方向或中性票"
        elif saw_third_party:
            reason = "转述外部机构或他人观点，无作者自身立场"
        elif _PAST_PRICE_FACT_RE.search(own_clean):
            reason = "客观行情涨跌事实陈述，非后续方向预测"
        elif _NON_PRICE_TOPIC_RE.search(own_clean):
            reason = "讨论技术、安全或商业合作评价，无价格或配置立场"
        elif _QUESTION_ONLY_RE.search(own_clean):
            reason = "提问或讨论互动，未给出明确方向结论"
        elif repost_kind == "quote":
            reason = "引用外部内容评论，未明确价格或配置方向"
        else:
            reason = "仅行业观察或事实信息，未表达明确价格方向或配置立场"

        unexp_opinions = [
            {
                "symbol": sym,
                "horizon": "unspecified",
                "horizon_label": "未定期限",
                "direction": "未表态",
                "status": "unexpressed",
                "eligible_for_vote": False,
                "evidence_quote": _short_evidence_quote(own_clean),
                "condition_text": "",
                "published_at": published_at,
                "time_precision": time_precision,
                "url": url if source_verified else "",
                "post_id": post_id,
                "reason": reason,
                "rules_version": KOL_STANCE_RULES_VERSION,
            }
            for sym in all_tickers
        ]
        return {
            "stance": "未表态",
            "stance_label": "未表态",
            "stance_status": "unexpressed",
            "score": None,
            "eligible_for_vote": False,
            "stance_reason": reason,
            "post_id": post_id,
            "source_verified": source_verified,
            "published_at": published_at,
            "time_precision": time_precision,
            "rules_version": KOL_STANCE_RULES_VERSION,
            "tickers": all_tickers,
            "opinions": unexp_opinions,
        }

    # 7. Derive post-level display label without collapsing multi-horizon or multi-target opposites into neutral!
    # Also emit explicit unexpressed records for any mentioned ticker that had NO directional/conditional claim,
    # so "看多 $GOOG；顺带提 $NVDA 合作" NEVER copies bullish onto NVDA!
    covered_syms = {op["symbol"] for op in opinions}
    for rem_sym in all_tickers:
        if rem_sym not in covered_syms:
            opinions.append(
                {
                    "symbol": rem_sym,
                    "horizon": "unspecified",
                    "horizon_label": "未定期限",
                    "direction": "未表态",
                    "status": "unexpressed",
                    "eligible_for_vote": False,
                    "evidence_quote": _short_evidence_quote(own_clean),
                    "condition_text": "",
                    "published_at": published_at,
                    "time_precision": time_precision,
                    "url": url if source_verified else "",
                    "post_id": post_id,
                    "reason": "仅客观提及该标的，未对其价格或仓位表态",
                    "rules_version": KOL_STANCE_RULES_VERSION,
                }
            )
            covered_syms.add(rem_sym)

    statuses = {op["status"] for op in opinions}
    directional_ops = [op for op in opinions if op["status"] in ("bull", "bear", "neutral")]
    directional_tickers = list(
        dict.fromkeys(op["symbol"] for op in directional_ops if op["symbol"] not in ("MACRO", "CRYPTO", "GENERAL"))
    )
    claim_tickers = list(
        dict.fromkeys(
            directional_tickers
            + [op["symbol"] for op in opinions if op["symbol"] not in ("MACRO", "CRYPTO", "GENERAL")]
            + all_tickers
        )
    )

    if "unverified" in statuses and not directional_ops:
        stance_out = "待核实"
        stance_lbl = "待核实"
        stance_st = "unverified"
        score_out = None
        reason_out = opinions[0]["reason"]
    elif not directional_ops and "conditional" in statuses:
        stance_out = "条件未满足"
        stance_lbl = "条件未满足"
        stance_st = "conditional"
        score_out = None
        reason_out = opinions[0]["reason"]
    else:
        dir_set = {op["status"] for op in directional_ops}
        symbols_with_dir = {op["symbol"] for op in directional_ops}
        if dir_set == {"bull"}:
            stance_out = "偏多"
            stance_lbl = "看多"
            stance_st = "bull"
            score_out = 0.75
            reason_out = directional_ops[0]["reason"]
        elif dir_set == {"bear"}:
            stance_out = "偏空"
            stance_lbl = "看空"
            stance_st = "bear"
            score_out = -0.75
            reason_out = directional_ops[0]["reason"]
        elif dir_set == {"neutral"}:
            stance_out = "中性"
            stance_lbl = "中性"
            stance_st = "neutral"
            score_out = 0.0
            reason_out = directional_ops[0]["reason"]
        elif len(symbols_with_dir) == 1:
            # Same symbol, different horizons (e.g. short-term bear, long-term bull) -> keep separate!
            by_hz = {op["horizon"]: op["status"] for op in directional_ops}
            if by_hz.get("short") == "bear" and by_hz.get("long") == "bull":
                stance_out = "短空·长多"
                stance_lbl = "短空·长多"
            elif by_hz.get("short") == "bull" and by_hz.get("long") == "bear":
                stance_out = "短多·长空"
                stance_lbl = "短多·长空"
            else:
                parts = [f"{HORIZON_LABELS.get(op['horizon'], '')}{op['direction']}" for op in directional_ops]
                stance_out = "·".join(parts)[:12]
                stance_lbl = stance_out
            stance_st = "mixed_horizon"
            score_out = None
            reason_out = "；".join(f"{HORIZON_LABELS.get(op['horizon'], '')}{op['direction']}" for op in directional_ops)
        else:
            # Different symbols with opposite/mixed directions (e.g. long NVDA, short INTC)
            stance_out = "多标的分化"
            stance_lbl = "多标的分化"
            stance_st = "multi_target"
            score_out = None
            reason_out = "；".join(f"{op['symbol']}{op['direction']}" for op in directional_ops[:3])

    any_vote_ok = any(op["eligible_for_vote"] for op in opinions)
    return {
        "stance": stance_out,
        "stance_label": stance_lbl,
        "stance_status": stance_st,
        "score": score_out,
        "eligible_for_vote": any_vote_ok,
        "stance_reason": reason_out,
        "post_id": post_id,
        "source_verified": source_verified,
        "published_at": published_at,
        "time_precision": time_precision,
        "rules_version": KOL_STANCE_RULES_VERSION,
        "tickers": claim_tickers[:6],
        "directional_tickers": directional_tickers[:6],
        "opinions": opinions,
    }


def parse_published_sort_key(published_at: str) -> datetime:
    dt = parse_iso_dt(published_at)
    if dt is not None:
        return dt.astimezone(UTC)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(published_at or "").strip()):
        return datetime.fromisoformat(f"{published_at.strip()}T00:00:00+08:00").astimezone(UTC)
    return datetime.min.replace(tzinfo=UTC)


def extract_item_atomic_opinions(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Read v2 atomic opinions from a digest card without silently mapping legacy neutral labels."""
    if not isinstance(item, dict):
        return []
    rules_ver = str(item.get("rules_version") or "")
    raw_ops = item.get("opinions")
    if rules_ver == KOL_STANCE_RULES_VERSION and isinstance(raw_ops, list) and raw_ops:
        return [op for op in raw_ops if isinstance(op, dict)]

    # Legacy item without v2 evidence metadata:
    # NEVER silently map legacy "中性" to explicit v2 "中性" (PR #9 section 4).
    raw_stance = str(item.get("stance") or "").strip()
    handle = str(item.get("handle") or "").strip().lstrip("@").lower()
    url = str(item.get("url") or "").strip()
    pub = str(item.get("published_at") or item.get("date") or "").strip()
    t_prec = str(item.get("time_precision") or ("date_only" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub) else "missing"))
    post_id, src_ok = canonical_kol_post_id(
        url, handle=handle, published_at=pub, text=str(item.get("headline") or item.get("takeaway") or "")
    )
    tickers = [canon_ticker_sym(str(t)) for t in (item.get("tickers") or []) if t]
    if raw_stance in ("偏多", "看多", "bullish", "bull"):
        st, d_lbl = "bull", "看多"
    elif raw_stance in ("偏空", "看空", "bearish", "bear"):
        st, d_lbl = "bear", "看空"
    else:
        # Legacy "中性" or missing is treated as legacy_unverified, NOT explicit neutral vote!
        st, d_lbl = "unverified", "待核实"

    vote_ok = st in ("bull", "bear") and src_ok and t_prec in ("minute", "date_only") and bool(pub)
    targets = tickers or ["GENERAL"]
    return [
        {
            "symbol": sym,
            "horizon": "unspecified",
            "horizon_label": "未定期限",
            "direction": d_lbl,
            "status": st,
            "eligible_for_vote": vote_ok,
            "evidence_quote": _short_evidence_quote(str(item.get("headline") or item.get("takeaway") or "")),
            "condition_text": "",
            "published_at": pub,
            "time_precision": t_prec,
            "url": url if src_ok else "",
            "post_id": post_id,
            "reason": "历史旧版记录（未静默映射为显式中性）" if st == "unverified" else "历史方向记录",
            "rules_version": rules_ver or "legacy-unverified",
        }
        for sym in targets
    ]


def aggregate_kol_stance_views(
    items: list[dict[str, Any]],
    *,
    target_symbol: str | None = None,
    min_sample: int = MIN_EFFECTIVE_STANCE_SAMPLE,
    ratio_enabled: bool = True,
) -> dict[str, Any]:
    """Aggregate (author x symbol x horizon) newest votes with provenance/translation dedup and explicit denominator."""
    sym_filter = canon_ticker_sym(target_symbol) if target_symbol else None

    unexpressed_n = 0
    unverified_n = 0
    conditional_n = 0
    missing_meta_n = 0
    duplicate_collapsed_n = 0

    # Collect candidate directional/explicit-neutral opinions
    candidates: list[tuple[datetime, str, dict[str, Any], str]] = []
    covered_handles: set[str] = set()
    covered_platforms: set[str] = set()

    for idx, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        handle = str(item.get("handle") or item.get("author_handle") or "").strip().lstrip("@").lower()
        group = str(item.get("group") or "AI与美股").strip()
        platform = str(item.get("platform") or "x").strip().lower()
        if handle:
            covered_handles.add(handle)
        if platform:
            covered_platforms.add(platform)

        ops = extract_item_atomic_opinions(item)
        if not ops:
            st_card = str(item.get("stance_status") or "")
            if st_card == "unexpressed":
                unexpressed_n += 1
            elif st_card == "conditional":
                conditional_n += 1
            else:
                unverified_n += 1
            continue

        matched_ops = [
            op for op in ops
            if sym_filter is None or canon_ticker_sym(str(op.get("symbol") or "")) == sym_filter
        ]
        if not matched_ops:
            continue

        # Count non-voting categories once per post in the filtered scope
        op_statuses = {str(op.get("status") or "") for op in matched_ops}
        voting_ops = [op for op in matched_ops if op.get("status") in ("bull", "bear", "neutral")]
        if not voting_ops:
            if "conditional" in op_statuses:
                conditional_n += 1
            elif "unverified" in op_statuses:
                unverified_n += 1
            else:
                unexpressed_n += 1
            continue

        for op in voting_ops:
            if not op.get("eligible_for_vote"):
                missing_meta_n += 1
                continue
            pub_dt = parse_published_sort_key(str(op.get("published_at") or ""))
            candidates.append((pub_dt, f"{idx:06d}", op, f"{handle}|{group}"))

    # Sort newest first so latest view replaces older view (including reversals) for same (author, symbol, horizon)
    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)

    seen_author_sym_hz: set[tuple[str, str, str]] = set()
    author_sym_horizons: dict[tuple[str, str], set[str]] = {}
    author_sym_reversed: set[tuple[str, str]] = set()
    seen_post_sym_hz: set[tuple[str, str, str]] = set()
    seen_quote_fp: set[tuple[str, str, str]] = set()
    accepted: list[tuple[dict[str, Any], str, str]] = []

    for _dt, _seq, op, handle_grp in candidates:
        handle, group = handle_grp.split("|", 1)
        sym = canon_ticker_sym(str(op.get("symbol") or "GENERAL"))
        hz = str(op.get("horizon") or "unspecified")
        post_id = str(op.get("post_id") or "")
        ev_q = str(op.get("evidence_quote") or "")
        q_fp = norm_dup_key(ev_q)[:64]

        # Same-source reprint / translation dedup
        if (post_id and (post_id, sym, hz) in seen_post_sym_hz) or (
            q_fp and len(q_fp) >= 16 and (op["status"], sym, q_fp) in seen_quote_fp
        ):
            duplicate_collapsed_n += 1
            continue

        # Same author + same symbol:
        # Keep ONLY latest explicit view per horizon; an explicit reversal or unspecified update supersedes older stances,
        # while distinct explicit horizons (e.g. short vs long) remain separate!
        a_key = (handle, sym, hz)
        if handle:
            existing_hzs = author_sym_horizons.get((handle, sym), set())
            if (
                a_key in seen_author_sym_hz
                or (handle, sym) in author_sym_reversed
                or "unspecified" in existing_hzs
                or (hz == "unspecified" and bool(existing_hzs))
            ):
                duplicate_collapsed_n += 1
                continue
            seen_author_sym_hz.add(a_key)
            author_sym_horizons.setdefault((handle, sym), set()).add(hz)
            if is_explicit_reversal_text(ev_q):
                author_sym_reversed.add((handle, sym))
        if post_id:
            seen_post_sym_hz.add((post_id, sym, hz))
        if q_fp and len(q_fp) >= 16:
            seen_quote_fp.add((op["status"], sym, q_fp))
        accepted.append((op, handle, group))

    # Build sector breakdown & per-(symbol, horizon) breakdown (never sum cross-asset votes into one market ratio)
    by_group: dict[str, dict[str, int]] = {}
    by_symbol_horizon: dict[str, dict[str, Any]] = {}
    unique_bull_authors: set[str] = set()
    unique_bear_authors: set[str] = set()
    unique_neutral_authors: set[str] = set()

    for op, handle, group in accepted:
        st = str(op["status"])
        sym = canon_ticker_sym(str(op.get("symbol") or "GENERAL"))
        hz = str(op.get("horizon") or "unspecified")

        g_slot = by_group.setdefault(group, {"bull": 0, "bear": 0, "neutral": 0, "effective_total": 0})
        g_slot[st] += 1
        g_slot["effective_total"] += 1

        sh_key = f"{sym}:{hz}"
        sh_slot = by_symbol_horizon.setdefault(
            sh_key,
            {
                "symbol": sym,
                "horizon": hz,
                "horizon_label": HORIZON_LABELS.get(hz, "未定期限"),
                "bull": 0,
                "bear": 0,
                "neutral": 0,
                "effective_total": 0,
            },
        )
        sh_slot[st] += 1
        sh_slot["effective_total"] += 1

        if st == "bull":
            unique_bull_authors.add(handle or sh_key)
        elif st == "bear":
            unique_bear_authors.add(handle or sh_key)
        elif st == "neutral":
            unique_neutral_authors.add(handle or sh_key)

    # Compute explicit ratios ONLY within single-(symbol, horizon) buckets meeting min_sample
    for sh_slot in by_symbol_horizon.values():
        eff = sh_slot["effective_total"]
        if ratio_enabled and eff >= min_sample:
            sh_slot["bull_pct"] = round(sh_slot["bull"] / eff * 100.0, 1)
            sh_slot["bear_pct"] = round(sh_slot["bear"] / eff * 100.0, 1)
            sh_slot["neutral_pct"] = round(sh_slot["neutral"] / eff * 100.0, 1)
            if sh_slot["bull"] > sh_slot["bear"] and sh_slot["bull"] / eff >= 0.6:
                sh_slot["verdict"] = "偏多占优"
            elif sh_slot["bear"] > sh_slot["bull"] and sh_slot["bear"] / eff >= 0.6:
                sh_slot["verdict"] = "偏空占优"
            else:
                sh_slot["verdict"] = "多空分歧"
        else:
            sh_slot["bull_pct"] = None
            sh_slot["bear_pct"] = None
            sh_slot["neutral_pct"] = None
            sh_slot["verdict"] = "样本不足"

    bull_n = sum(x["bull"] for x in by_group.values())
    bear_n = sum(x["bear"] for x in by_group.values())
    neu_n = sum(x["neutral"] for x in by_group.values())
    eff_total = bull_n + bear_n + neu_n

    # Single-target verdict only when target_symbol is specified and single-horizon sample is sufficient
    target_verdict = "按板块并列展示（跨标的不合并定调）"
    if sym_filter:
        if len(by_symbol_horizon) > 1:
            target_verdict = "按期限并列展示（不同期限不合并定调）"
        elif ratio_enabled and eff_total >= min_sample:
            if bull_n > bear_n and bull_n / eff_total >= 0.6:
                target_verdict = "看多占优"
            elif bear_n > bull_n and bear_n / eff_total >= 0.6:
                target_verdict = "看空占优"
            else:
                target_verdict = "观点分歧"
        else:
            target_verdict = "样本不足，暂不定调"

    return {
        "rules_version": KOL_STANCE_RULES_VERSION,
        "ratio_enabled": bool(ratio_enabled),
        "raw_digest_count": len(items or []),
        "bull_count": bull_n,
        "bear_count": bear_n,
        "neutral_count": neu_n,
        "effective_total": eff_total,
        "unexpressed_count": unexpressed_n,
        "unverified_count": unverified_n,
        "conditional_count": conditional_n,
        "missing_source_or_time_count": missing_meta_n,
        "duplicate_collapsed_count": duplicate_collapsed_n,
        "verdict": target_verdict,
        "sources_coverage": {
            "authors_count": len(covered_handles),
            "effective_bull_authors": len(unique_bull_authors),
            "effective_bear_authors": len(unique_bear_authors),
            "effective_neutral_authors": len(unique_neutral_authors),
            "platforms": sorted(covered_platforms),
        },
        "by_sector": by_group,
        "by_symbol_horizon": sorted(
            by_symbol_horizon.values(),
            key=lambda r: (r["effective_total"], r["bull"] + r["bear"]),
            reverse=True,
        ),
    }


def evaluate_kol_stance_benchmark(
    samples: list[dict[str, Any]],
    *,
    legacy_detector: Any | None = None,
) -> dict[str, Any]:
    """Evaluate confusion matrix, directional precision, cross-target pollution, and shadow gate on frozen samples."""
    classes = ("bull", "bear", "neutral", "unexpressed", "conditional", "unverified")
    matrix: dict[str, dict[str, int]] = {g: {p: 0 for p in classes} for g in classes}
    legacy_false_neutral_on_unexpressed = 0
    legacy_mislabeled = 0
    v2_cross_target_pollution = 0
    legacy_cross_target_pollution = 0

    for row in samples:
        gold_status = str(row["expected_status"])
        gold_symbol_stances: dict[str, str] = dict(row.get("expected_symbol_stances") or {})
        res = extract_kol_post_claims(
            raw_text=str(row["text"]),
            handle=str(row.get("handle") or "analyst"),
            published_at=str(row.get("published_at") or "2026-12-05T10:00+08:00"),
            time_precision=str(row.get("time_precision") or "minute"),
            url=str(row.get("url") or "https://x.com/analyst/status/100001"),
            category=str(row.get("category") or "us-stocks"),
        )
        pred_st = res["stance_status"]
        if pred_st in ("mixed_horizon", "multi_target"):
            # Evaluate per-claim accuracy for multi-target / multi-horizon fixtures
            pred_map = {
                f"{op['symbol']}:{op['horizon']}" if ":" in next(iter(gold_symbol_stances or {"": ""})) else op["symbol"]: op["status"]
                for op in res["opinions"]
            }
            if gold_symbol_stances and pred_map == gold_symbol_stances:
                pred_bucket = gold_status if gold_status in classes else "bull"
            else:
                pred_bucket = "unverified"
                v2_cross_target_pollution += 1
        else:
            pred_bucket = pred_st if pred_st in classes else "unverified"
            if gold_symbol_stances:
                pred_syms = {op["symbol"]: op["status"] for op in res["opinions"] if op["status"] in ("bull", "bear", "neutral")}
                for extra_s in set(pred_syms) - set(gold_symbol_stances):
                    v2_cross_target_pollution += 1

        if gold_status in classes:
            matrix[gold_status][pred_bucket] += 1

        if legacy_detector is not None:
            leg_label, _ = legacy_detector(str(row["text"]))
            leg_st = "bull" if leg_label == "偏多" else ("bear" if leg_label == "偏空" else "neutral")
            if gold_status == "unexpressed" and leg_st == "neutral":
                legacy_false_neutral_on_unexpressed += 1
            if leg_st != gold_status:
                legacy_mislabeled += 1
            all_tks = extract_tickers(str(row["text"]), source="kol")
            if leg_st in ("bull", "bear") and len(all_tks) > 1 and gold_symbol_stances and len(set(gold_symbol_stances.values())) > 1:
                legacy_cross_target_pollution += 1

    pred_bull_denom = sum(matrix[g]["bull"] for g in classes)
    pred_bear_denom = sum(matrix[g]["bear"] for g in classes)
    pred_neu_denom = sum(matrix[g]["neutral"] for g in classes)

    bull_prec = round(matrix["bull"]["bull"] / pred_bull_denom, 4) if pred_bull_denom else None
    bear_prec = round(matrix["bear"]["bear"] / pred_bear_denom, 4) if pred_bear_denom else None
    neu_prec = round(matrix["neutral"]["neutral"] / pred_neu_denom, 4) if pred_neu_denom else None

    total_n = len(samples)
    abstain_n = sum(
        sum(matrix[g][p] for p in ("unexpressed", "conditional", "unverified"))
        for g in classes
    )
    voting_pred_n = pred_bull_denom + pred_bear_denom + pred_neu_denom
    v2_false_neutral_on_unexpressed = matrix["unexpressed"]["neutral"]

    passes_gate = bool(
        total_n >= 80
        and pred_bull_denom > 0
        and pred_bear_denom > 0
        and (bull_prec is not None and bull_prec >= 0.90)
        and (bear_prec is not None and bear_prec >= 0.90)
        and v2_cross_target_pollution == 0
    )

    return {
        "rules_version": KOL_STANCE_RULES_VERSION,
        "sample_count": total_n,
        "confusion_matrix": matrix,
        "class_counts": {g: sum(matrix[g].values()) for g in classes},
        "bull_precision": bull_prec,
        "bull_predicted_denominator": pred_bull_denom,
        "bear_precision": bear_prec,
        "bear_predicted_denominator": pred_bear_denom,
        "neutral_precision": neu_prec,
        "neutral_predicted_denominator": pred_neu_denom,
        "effective_vote_coverage": round(voting_pred_n / total_n, 4) if total_n else 0.0,
        "abstention_rate": round(abstain_n / total_n, 4) if total_n else 0.0,
        "v2_unexpressed_as_neutral": v2_false_neutral_on_unexpressed,
        "v2_cross_target_pollution": v2_cross_target_pollution,
        "legacy_mislabeled": legacy_mislabeled,
        "legacy_unexpressed_as_neutral": legacy_false_neutral_on_unexpressed,
        "legacy_cross_target_pollution": legacy_cross_target_pollution,
        "passes_acceptance_gate": passes_gate,
    }
