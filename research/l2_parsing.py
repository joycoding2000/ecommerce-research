"""L2 评价与商品参数最小数据合同（离线候选；合成逻辑测试用，未验证真机 UI）。

边界：
- 仅确定性解析页面明确展示的原文；不凭标题/常识补全，不臆断未显示的标签。
- 评价日期原文与规范值分离；规范值可空；相对日期必须有有效采集锚点才规范化。
- 评价正文/规格仅保存脱敏文本；不定义、不接受、不保存评价者昵称/头像/账号等标识字段。
- 商品参数仅在显式“键：值”页面行出现时保存原文与规范化键；不包含优惠/评价噪声。
- 字段状态区分 present / unknown / none / not_collected / not_applicable。
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Iterable

from . import util

FIELD_PRESENT = 'present'
FIELD_UNKNOWN = 'unknown'
FIELD_NONE = 'none'
FIELD_NOT_COLLECTED = 'not_collected'
FIELD_NOT_APPLICABLE = 'not_applicable'
VALID_FIELD_STATES = frozenset({
    FIELD_PRESENT, FIELD_UNKNOWN, FIELD_NONE, FIELD_NOT_COLLECTED, FIELD_NOT_APPLICABLE,
})

REVIEW_KIND_NORMAL = 'normal'
REVIEW_KIND_FOLLOW_UP = 'follow_up'
REVIEW_KIND_NEGATIVE = 'negative'
REVIEW_KIND_NEUTRAL = 'neutral'
REVIEW_KIND_POSITIVE = 'positive'
REVIEW_KIND_OTHER = 'other'
REVIEW_KIND_UNKNOWN = 'unknown'
VALID_REVIEW_KINDS = frozenset({
    REVIEW_KIND_NORMAL, REVIEW_KIND_FOLLOW_UP, REVIEW_KIND_NEGATIVE, REVIEW_KIND_NEUTRAL,
    REVIEW_KIND_POSITIVE, REVIEW_KIND_OTHER, REVIEW_KIND_UNKNOWN,
})

# 仅精确匹配页面明确展示的标签原文；缺省/未见标签一律 unknown，不默认 normal。
REVIEW_LABEL_ALIASES = {
    '常规': REVIEW_KIND_NORMAL,
    '常规评价': REVIEW_KIND_NORMAL,
    '普通': REVIEW_KIND_NORMAL,
    '普通评价': REVIEW_KIND_NORMAL,
    '追评': REVIEW_KIND_FOLLOW_UP,
    '追评评价': REVIEW_KIND_FOLLOW_UP,
    '差评': REVIEW_KIND_NEGATIVE,
    '中评': REVIEW_KIND_NEUTRAL,
    '好评': REVIEW_KIND_POSITIVE,
}

# 商品参数仅接受页面显式“键：值”行中的这些键；保留原文，规范键仅用于检索。
PARAM_KEY_ALIASES = {
    '品牌': 'brand',
    '货号': 'article_no',
    '款号': 'article_no',
    '货号/款号': 'article_no',
    '型号': 'model',
    '系列': 'series',
    '面料': 'fabric',
    '材质': 'material',
    '成分': 'composition',
    '面料成分': 'composition',
    '功能': 'function',
    '适用季节': 'season',
    '适用场景': 'scene',
    '上市年份': 'launch_year',
    '产地': 'origin',
    '版型': 'fit',
    '厚度': 'thickness',
    '工艺': 'craft',
    '洗涤方式': 'care',
    '里料': 'lining',
    '填充物': 'filling',
    '充绒量': 'down_fill_weight',
    '蓬松度': 'fill_power',
    '含绒量': 'down_content',
    '防水': 'waterproof',
    '透湿': 'breathability',
    '防风': 'windproof',
    '面料克重': 'fabric_weight',
    '克重': 'fabric_weight',
    '尺码': 'size',
    '颜色': 'color',
}
PARAM_KEY_CODES = frozenset(PARAM_KEY_ALIASES.values())
VALID_DATE_STATES = frozenset({
    FIELD_PRESENT, FIELD_UNKNOWN, FIELD_NONE, FIELD_NOT_COLLECTED, FIELD_NOT_APPLICABLE,
})

_ABS_FULL_DATE_RE = re.compile(r'(?<!\d)(\d{4})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?')
_ABS_MONTH_RE = re.compile(r'(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月')
_ABS_ISO_MONTH_RE = re.compile(r'(?<!\d)(\d{4})[-/.](\d{1,2})(?![\d./\-])')
_REL_MINUTES_RE = re.compile(r'(\d+)\s*分钟前')
_REL_HOURS_RE = re.compile(r'(\d+)\s*小时前')
_REL_DAYS_RE = re.compile(r'(\d+)\s*天前')
_REL_WEEKS_RE = re.compile(r'(\d+)\s*周前')
_REL_MONTHS_YEARS_RE = re.compile(r'(\d+)\s*(?:个?\s*月|年)\s*前')
_REL_DAY_WORD_RE = re.compile(r'今天|昨天|前天')
_PARAM_LINE_RE = re.compile(r'^(?P<key>[^:：]{1,16})\s*[:：]\s*(?P<val>.{1,120})$')


_INTERACTION_ICONS = '凸凹曰日口回'
_TRAILING_INTERACTION_RE = re.compile(
    r'(?P<suffix>(?:[' + _INTERACTION_ICONS + r']\s*\d+){2,})\s*$'
)


def strip_trailing_interaction_suffix(text: Any, *, max_suffix_len: int = 16,
                                      min_body_len: int = 4) -> str:
    """确定性剥离评价末尾粘连的互动行图标后缀（如“凸17曰6”）。

    仅剥离：NFKC 规范化后位于末尾、由封闭白名单图标字形 [凸凹曰日口回]+数字
    组成且至少 2 组、后缀总长 <= max_suffix_len、剩余正文 >= min_body_len 的粘连后缀。
    不匹配 175/96A、120g、90% 等合法规格/数值；单组歧义保留。
    """
    raw = str(text or '')
    s = util.nfkc(raw)
    m = _TRAILING_INTERACTION_RE.search(s)
    if m:
        suffix = re.sub(r'\s+', '', m.group('suffix'))
        body = s[:m.start()].rstrip()
        if len(suffix) <= int(max_suffix_len) and len(body) >= int(min_body_len):
            return body
    return raw.strip()


def mask_review_text(text: Any, *, max_len: int = 500) -> str:
    """评价文本脱敏：先剥离末尾互动行后缀，再去除链接/邮箱/手机号/@提及/长数字/收货信息；不解析昵称。"""
    s = strip_trailing_interaction_suffix(text)
    s = re.sub(r'https?://\S+|www\.\S+', '[链接已脱敏]', s)
    s = re.sub(r'[\w.+-]+@[\w-]+\.[\w.-]+', '[邮箱已脱敏]', s)
    s = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[手机号已脱敏]', s)
    s = re.sub(r'@[\w\u4e00-\u9fff.-]{2,30}', '@***', s)
    s = re.sub(r'(?<!\d)\d{7,}(?!\d)', '[长数字已脱敏]', s)
    s = re.sub(r'(?:收货人|收货地址|详细地址|手机号|联系电话)\s*[:：]?\s*\S+',
               '[收货信息已脱敏]', s)
    return s.strip()[:max_len]


def normalize_param_key(key_raw: Any) -> str:
    c = util.compact(util.nfkc(key_raw))
    c = c.replace('／', '/')
    return PARAM_KEY_ALIASES.get(c, '')


def parse_review_date(raw_text: Any, captured_at: str | None = None, *,
                      collected: bool = True, applicable: bool = True) -> dict[str, Any]:
    """解析评价日期原文并生成可空规范值。

    返回 date_state：
    - not_applicable：非评价记录；
    - not_collected：未采集日期字段（不是“无日期”）；
    - unknown：已采集但原文为空/无法可靠规范化（含无有效锚点的相对日期）；
    - present：已取得可追溯规范值；date_kind 区分 absolute / relative。
    """
    raw = re.sub(r'\s+', ' ', str(raw_text or '')).strip()[:80]
    anchor_iso = str(captured_at or '').strip()
    anchor_dt = util.parse_iso(anchor_iso) if anchor_iso else None
    out: dict[str, Any] = {
        'date_raw': raw,
        'date_value': None,
        'date_precision': '',
        'date_kind': '',
        'date_state': FIELD_UNKNOWN,
        'anchor_at': anchor_iso,
        'note': '',
    }
    if not applicable:
        out.update(date_state=FIELD_NOT_APPLICABLE, note='not_a_review_record')
        return out
    if not collected:
        out.update(date_state=FIELD_NOT_COLLECTED, note='date_field_not_collected')
        return out
    if not raw:
        out.update(date_state=FIELD_UNKNOWN, note='date_text_absent_on_collected_page')
        return out
    norm = util.nfkc(raw)
    m = _ABS_FULL_DATE_RE.search(norm)
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            from datetime import date as _date
            val = _date(y, mo, d).isoformat()
        except ValueError:
            out.update(date_state=FIELD_UNKNOWN, date_kind='absolute',
                       note='invalid_calendar_date')
            return out
        out.update(date_value=val, date_precision='day', date_kind='absolute',
                   date_state=FIELD_PRESENT, note='absolute_date_from_page_text')
        return out
    m = _ABS_MONTH_RE.search(norm) or _ABS_ISO_MONTH_RE.search(norm)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            out.update(date_value=f'{y:04d}-{mo:02d}', date_precision='month',
                       date_kind='absolute', date_state=FIELD_PRESENT,
                       note='absolute_month_from_page_text')
            return out
    rel_kind = ''
    delta = None
    rel_day_offset = None
    if '刚刚' in norm:
        rel_kind = 'just_now'; delta = timedelta(0)
    for pattern, kw in ((_REL_MINUTES_RE, 'minutes'), (_REL_HOURS_RE, 'hours'),
                        (_REL_DAYS_RE, 'days'), (_REL_WEEKS_RE, 'weeks')):
        mr = pattern.search(norm)
        if mr:
            n = int(mr.group(1))
            rel_kind = f'{n}_{kw}_ago'
            delta = timedelta(**{kw: n})
            break
    if not rel_kind and _REL_MONTHS_YEARS_RE.search(norm):
        out.update(date_kind='relative', date_state=FIELD_UNKNOWN,
                   note='relative_month_or_year_not_normalized_without_calendar_rule')
        return out
    if not rel_kind:
        mr = _REL_DAY_WORD_RE.search(norm)
        if mr:
            rel_kind = {'今天': 'today', '昨天': 'yesterday', '前天': 'day_before_yesterday'}[mr.group(0)]
            rel_day_offset = {'今天': 0, '昨天': 1, '前天': 2}[mr.group(0)]
    if rel_kind:
        if anchor_dt is None:
            out.update(date_kind='relative', date_state=FIELD_UNKNOWN,
                       note='relative_date_requires_valid_capture_anchor')
            return out
        if rel_day_offset is not None:
            val_dt = anchor_dt - timedelta(days=rel_day_offset)
        else:
            val_dt = anchor_dt - (delta or timedelta(0))
        value = val_dt.astimezone(util.TZ).date().isoformat()
        out.update(date_value=value, date_precision='day', date_kind='relative',
                   date_state=FIELD_PRESENT,
                   note=f'relative_date_resolved_from_anchor:{rel_kind}')
        return out
    out.update(date_state=FIELD_UNKNOWN, note='unrecognized_date_text')
    return out


def parse_review_labels(label_texts: Iterable[Any] | None, *, collected: bool = True) -> dict[str, Any]:
    """仅根据页面明确展示的标签原文分类；未见标签 = unknown，不默认 normal。"""
    if not collected:
        return {'labels_raw': [], 'review_kind': REVIEW_KIND_UNKNOWN,
                'review_kind_state': FIELD_NOT_COLLECTED}
    labels: list[str] = []
    for raw in label_texts or []:
        t = re.sub(r'\s+', ' ', str(raw or '')).strip().strip('[]【】()（）')
        if not t or len(t) > 40:
            continue
        if t not in labels:
            labels.append(t)
    if not labels:
        return {'labels_raw': [], 'review_kind': REVIEW_KIND_UNKNOWN,
                'review_kind_state': FIELD_UNKNOWN}
    mapped = None
    for lab in labels:
        key = util.compact(util.nfkc(lab))
        if key in REVIEW_LABEL_ALIASES:
            mapped = REVIEW_LABEL_ALIASES[key]
            break
    if mapped is None:
        return {'labels_raw': labels[:8], 'review_kind': REVIEW_KIND_OTHER,
                'review_kind_state': FIELD_PRESENT}
    return {'labels_raw': labels[:8], 'review_kind': mapped,
            'review_kind_state': FIELD_PRESENT}


def normalize_review_card(*, text: Any, spec: Any = '', date_raw: Any = '',
                          label_texts: Iterable[Any] | None = None,
                          captured_at: str | None = None,
                          date_collected: bool = True, labels_collected: bool = True,
                          date_applicable: bool = True) -> dict[str, Any]:
    """把单张评价卡片输入规范化为可入库行；不接受评价者标识字段。"""
    text_masked = mask_review_text(text)
    spec_masked = mask_review_text(spec, max_len=160)
    date = parse_review_date(date_raw, captured_at, collected=date_collected,
                             applicable=date_applicable)
    labels = parse_review_labels(label_texts, collected=labels_collected)
    return {
        'text_masked': text_masked,
        'spec_masked': spec_masked,
        'capture_anchor_at': str(captured_at or ''),
        'review_date_raw': date['date_raw'],
        'review_date_value': date['date_value'],
        'review_date_precision': date['date_precision'],
        'review_date_kind': date['date_kind'],
        'review_date_state': date['date_state'],
        'review_date_note': date['note'],
        'labels_json': labels['labels_raw'],
        'review_kind': labels['review_kind'],
        'review_kind_state': labels['review_kind_state'],
        'dedup_key': util.sha256_text(text_masked),
    }


def parse_product_parameters(lines: Iterable[Any] | None, *,
                             evidence_anchor: str = '',
                             collected: bool = True) -> dict[str, Any]:
    """仅从显式“键：值”行解析商品参数；不凭标题填补，不猜测缺省值。"""
    if not collected:
        return {'state': FIELD_NOT_COLLECTED, 'items': [], 'article_no': '',
                'article_no_state': FIELD_NOT_COLLECTED, 'evidence_anchor': evidence_anchor}
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw_line in lines or []:
        line = re.sub(r'\s+', ' ', str(raw_line or '')).strip()
        if not line or len(line) > 120:
            continue
        m = _PARAM_LINE_RE.match(line)
        if not m:
            continue
        key_raw = m.group('key').strip()
        val_raw = m.group('val').strip()
        key_code = normalize_param_key(key_raw)
        if not key_code or not val_raw:
            continue
        sig = (key_code, val_raw)
        if sig in seen:
            continue
        seen.add(sig)
        items.append({
            'key_raw': key_raw,
            'key_norm': key_code,
            'value_raw': val_raw,
            'value_norm': val_raw,
            'source': 'product_params_panel_explicit_kv',
            'evidence_anchor': evidence_anchor,
        })
        if len(items) >= 60:
            break
    article_no = next((it['value_raw'] for it in items if it['key_norm'] == 'article_no'), '')
    state = FIELD_PRESENT if items else FIELD_UNKNOWN
    return {
        'state': state,
        'items': items,
        'article_no': article_no,
        'article_no_state': FIELD_PRESENT if article_no else state,
        'evidence_anchor': evidence_anchor,
    }
