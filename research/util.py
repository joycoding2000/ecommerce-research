"""通用工具：时间、哈希、文本归一化、价格解析（仅标准库）。"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

TZ = timezone(timedelta(hours=8))


def now_iso(ts: float | None = None) -> str:
    """UTC+8 ISO 时间（秒精度）。"""
    dt = datetime.now(TZ) if ts is None else datetime.fromtimestamp(ts, TZ)
    return dt.isoformat(timespec='seconds')


def parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def sha256_json(obj: Any) -> str:
    return sha256_text(stable_json(obj))


def stable_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def nfkc(s: Any) -> str:
    return unicodedata.normalize('NFKC', str(s or ''))


def compact(s: Any) -> str:
    """去掉空白（含全角空格），保留原文其他字符。"""
    return re.sub(r'[\s\u3000]+', '', nfkc(s))


def norm_label(s: Any) -> str:
    """仅用于比较的归一化：小写、去空白/标点/括号；不作为展示原文。"""
    return re.sub(r'[\s\u3000·•,，。.!！?？:：;；\-_/\\|()（）\[\]【】〖〗〈〉<>《》\"\'“”‘’]+',
                  '', str(s or '')).lower()


def truncate_text(s: str, limit: int = 300) -> tuple[str, bool]:
    s = str(s or '')
    if len(s) <= limit:
        return s, False
    return s[:limit], True


def monotonic() -> float:
    return time.monotonic()


def attrs_key(attrs: list[dict[str, str]]) -> str:
    """完整规格的确定性本地键字符串（不冒充平台 SKU ID）。"""
    parts = []
    for a in attrs:
        parts.append(f"{norm_label(a.get('name', ''))}={norm_label(a.get('value', ''))}")
    return '|'.join(parts)


def attrs_to_text(attrs: list[dict[str, str]]) -> str:
    return '；'.join(f"{a.get('name', '')}：{a.get('value', '')}" for a in attrs)


# ---------------------------------------------------------------------------
# 价格原文解析（所有金额以分为单位，不猜测、不跨口径比较）
# ---------------------------------------------------------------------------

DISCOUNT_LABELS = ('限时补贴后', '补贴后', '预估到手价', '预计到手价', '券后价', '券后',
                   '到手价', '活动价', '折后价', '特价', '秒杀价', '优惠后', '折后')
NORMAL_LABELS = ('正常销售价', '销售价', '售价')
CONDITIONAL_LABELS = ('店铺入会后', '入会后价', '入会后', '入会价', '店铺会员价',
                      '会员专享价', '会员价', '新人专享价', '新人价')
PRE_LABELS = ('优惠前起', '优惠前', '原价', '划线价', '参考价')
ALL_LABELS = tuple(sorted(set(DISCOUNT_LABELS + NORMAL_LABELS + CONDITIONAL_LABELS + PRE_LABELS),
                          key=len, reverse=True))

PRICE_ENTRY_RE = re.compile(
    r'(?P<label>' + '|'.join(re.escape(x) for x in ALL_LABELS) + r')'
    r'\s*[:：]?\s*(?P<cur>[¥￥])?\s*(?P<num>[0-9]{1,7}(?:\.[0-9]{1,2})?)'
    r'(?P<tail>\s*(?:起|至|到|[-~～—]\s*[¥￥]?\s*[0-9]{0,4}|[折%][0-9.]{0,4}))?'
)
RANGE_TAIL_RE = re.compile(r'^\s*(?:起|至|[-~～—]|到)\s*[¥￥]?\s*[0-9]')
START_TAIL_RE = re.compile(r'^\s*起')
RANGE_TEXT_RE = re.compile(r'[¥￥]\s*[0-9.]+\s*(?:至|[-~～—]|到)\s*[¥￥]?\s*[0-9.]+')


def price_type_for_label(label: str) -> str:
    lab = str(label or '')
    if any(lab.startswith(x) for x in PRE_LABELS) or '优惠前' in lab or '原价' in lab:
        return 'pre'
    if any(x in lab for x in CONDITIONAL_LABELS):
        return 'conditional'
    if any(x in lab for x in DISCOUNT_LABELS):
        return 'discount'
    if any(x in lab for x in NORMAL_LABELS):
        return 'normal'
    return ''


def extract_price_entries(texts: list[str] | str, *, include_zero: bool = False) -> list[dict[str, Any]]:
    """从页面原文行中提取价格条目（保留标签、原文、是否起价/区间）。

    include_zero=True 时显式保留 0 元候选（zero=True），以便把“页面明确 0 元”与
    “缺失/未知”分开；默认 False 保持旧 SKU/面板解析行为不变。
    """
    lines = [texts] if isinstance(texts, str) else list(texts or [])
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for raw in lines:
        if not raw:
            continue
        norm = nfkc(raw)
        for m in PRICE_ENTRY_RE.finditer(norm):
            num = m.group('num')
            try:
                cents = round(float(num) * 100)
            except ValueError:
                continue
            if cents <= 0 and not include_zero:
                continue
            label = m.group('label')
            tail = m.group('tail') or ''
            # 起价/区间/折扣/分期等非完整单价，保留条目但明确标记
            before = norm[max(0, m.start() - 6):m.start()]
            after = norm[m.end():m.end() + 10]
            starting = bool(tail.startswith('起') or re.match(r'^\s*起', after)
                            or label.endswith('起'))
            range_ = bool(RANGE_TAIL_RE.match(after) or RANGE_TEXT_RE.search(norm)
                          or re.search(r'(?:区间|至)\s*[¥￥]?\s*[0-9]', after))
            if re.match(r'^\s*[折%]', after) or re.search(r'\d\s*折', after):
                # 折扣率不是金额
                continue
            if re.match(r'^\s*(?:满|减|元无门槛)', after):
                continue
            ptype = price_type_for_label(label)
            entry = {
                'label': label,
                'price_type': ptype,
                'conditional': bool(ptype == 'conditional'),
                'cents': cents,
                'text': raw,
                'starting': starting,
                'range': range_,
                'discount_suffix': bool(re.match(r'^\s*[折%]', after)),
                'currency': 'CNY',
                'zero': bool(cents == 0),
            }
            key = (entry['label'], entry['cents'], entry['starting'], entry['range'])
            if key not in seen:
                seen.add(key)
                out.append(entry)
    return out


def parse_list_price_line(text: str) -> dict[str, Any] | None:
    """列表卡价格行：取第一个 ¥/￥ 金额。"""
    norm = nfkc(text)
    m = re.search(r'[¥￥]\s*([0-9０-９]{1,7}(?:[.．][0-9０-９]{1,2})?)', norm)
    if not m:
        return None
    num = m.group(1).replace('．', '.')
    try:
        cents = round(float(num) * 100)
    except ValueError:
        return None
    if cents <= 0:
        return None
    c = compact(norm)
    if '入会' in c:
        label = '入会价'
    elif '会员价' in c or '会员专享' in c:
        label = '会员价'
    elif '券后' in c:
        label = '券后价'
    elif '到手' in c or '预估' in c or '预计' in c:
        label = '到手价'
    elif '优惠后' in c:
        label = '优惠后价'
    elif '活动' in c:
        label = '活动价'
    else:
        label = '列表价'
    return {'label': label, 'cents': cents, 'text': compact(text)}


def candidate_main_price(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从一组价格条目中选择主价候选：优先优惠后，其次正常销售价；排除优惠前。"""
    usable = [e for e in entries if e.get('price_type') in ('discount', 'normal')
              and not e.get('starting') and not e.get('range')]
    if not usable:
        return None
    for e in usable:
        if e.get('price_type') == 'discount':
            return e
    return usable[0]
