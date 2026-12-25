"""L2 代表性 SKU 采样引擎（默认 3–5 个，不做全量枚举）。

关键不变量：
- 先清点并校验维度/选项；营销噪声、OCR 变形、相邻尺码拼接、未确认维度一律拒绝。
- 采价计划在点击前写入数据库；只对计划内组合逐条选中、等待刷新、稳定复读并落库。
- 有效价必须同时满足：完整规格选中（高亮像素/界面回显，不把点击坐标当证据）、
  数量 1、主价区明确优惠后价（或无优惠时的明确正常销售价）、非起价/区间/冲突、
  非残留旧价（stale/loading 时继续等待）、选中规格+主价区域截图证据齐全。
- 同价/异价均按实测记录；不推算未采组合；不把缺货/灰显/尝试次数计入有效样本。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any

from . import parsing, util
from .store import Store
from .timing import NullTiming

PRICE_VALID = 'valid'
PRICE_OUT_OF_STOCK = 'out_of_stock'
PRICE_DISABLED = 'disabled'
PRICE_STARTING = 'starting'
PRICE_RANGE = 'range'
PRICE_CONFLICT = 'conflict'
PRICE_PRE_ONLY = 'pre_discount_only'
PRICE_INCOMPLETE = 'incomplete'
PRICE_CONTEXT_LOST = 'context_lost'

PRICE_RESULTS = (
    PRICE_VALID, PRICE_OUT_OF_STOCK, PRICE_DISABLED, PRICE_STARTING, PRICE_RANGE,
    PRICE_CONFLICT, PRICE_PRE_ONLY, PRICE_INCOMPLETE, PRICE_CONTEXT_LOST,
)

PRIORITY_DIMS = ('版型', '款式', '裤长', '套装', '包规', '材质', '颜色', '尺码')
GROUP_WORDS = ('直筒', '修身', '加绒', '加厚', '薄款', '加强', '普通', '云骑', '速干', '防风', '软壳', '抓绒')
MAX_FINITE_SPACE = 12
MAX_PLAN_RESERVE = 5


@dataclass
class SpecOption:
    label: str
    enabled: bool = True
    state: str = '可选'  # 可选 / 缺货 / 灰显禁选 / 未知
    selected: bool = False
    raw_label: str = ''
    stockout_badge: bool = False
    attr_id: str = ''
    evidence: dict = field(default_factory=dict)


@dataclass
class SpecDimension:
    name: str
    options: list[SpecOption] = field(default_factory=list)
    expected_count: int | None = None
    attr_id: str = ''


@dataclass
class SpecState:
    dimensions: list[SpecDimension] = field(default_factory=list)
    active: dict[str, str] = field(default_factory=dict)
    echo_text: str = ''
    echo_complete: bool = False
    selection_evidence: list[dict] = field(default_factory=list)
    price_text: str = ''
    price_label: str = ''
    price_cents: int | None = None
    price_type: str = ''
    price_starting: bool = False
    price_range: bool = False
    price_conflict: bool = False
    main_price_present: bool = True
    quantity: int | None = 1
    quantity_text: str = ''
    package_spec: str = ''
    condition_text: str = ''
    condition_observed: bool = False
    sku_id: str = ''
    loading: bool = False
    stale: bool = False
    # 真实适配器必须提供刷新完成证据；默认 False（fail-closed），仅确认价格/库存已对应当前选中规格时置 True
    refresh_confirmed: bool = False
    refresh_source: str = ''
    # 可售状态三分：in_stock / out_of_stock / unknown；未确认可售不得记为有效价格
    stock_state: str = 'unknown'
    item_match: bool = True
    out_of_stock: bool = False
    no_spec_confirmed: bool = False
    error: str = ''
    raw: dict = field(default_factory=dict)


@dataclass
class Inventory:
    dimensions: list[SpecDimension] = field(default_factory=list)
    expected_counts: dict[str, int] = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    noise_rejected: list[dict] = field(default_factory=list)
    raw_events: list[dict] = field(default_factory=list)
    no_spec_confirmed: bool = False
    raw: dict = field(default_factory=dict)


class SkuPanelAdapter:
    """规格面板适配器接口；离线桩与真机 OCR 适配器分别实现。"""

    entry_method: str = 'unconfirmed'
    blocked: bool = False

    def open_spec_panel(self) -> bool:
        raise NotImplementedError

    def inventory(self) -> Inventory:
        raise NotImplementedError

    def wait_refresh(self, timeout: float = 5.0) -> None:
        pass

    def read_state(self) -> SpecState:
        raise NotImplementedError

    def select(self, dim: str, value: str) -> None:
        raise NotImplementedError

    def close_panel(self) -> None:
        pass

    def capture_region_png(self, kind: str) -> bytes | None:
        return None

    def region_info(self, kind: str) -> dict:
        return {'type': kind}

    def take_extra_screenshots(self) -> list[dict]:
        """可选的补充区域截图（如其他维度选中项）；默认无。"""
        return []


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def _g(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _dict_dimensions(raw: Inventory | dict) -> tuple[list[dict], dict, list, list, bool, dict]:
    if isinstance(raw, Inventory):
        dims = []
        for d in raw.dimensions:
            opts = []
            for o in d.options:
                opts.append({
                    'label': _g(o, 'label', ''), 'raw_label': _g(o, 'raw_label', '') or _g(o, 'label', ''),
                    'enabled': bool(_g(o, 'enabled', True)), 'state': _g(o, 'state', '可选'),
                    'selected': bool(_g(o, 'selected', False)),
                    'stockout_badge': bool(_g(o, 'stockout_badge', False)),
                    'attr_id': _g(o, 'attr_id', ''), 'evidence': dict(_g(o, 'evidence', {}) or {})})
            dims.append({'name': _g(d, 'name', ''), 'expected_count': _g(d, 'expected_count'),
                         'options': opts})
        return dims, dict(raw.expected_counts), list(raw.issues), list(raw.noise_rejected), \
            bool(raw.no_spec_confirmed), dict(raw.raw)
    dims = list(raw.get('dimensions') or [])
    return (dims, dict(raw.get('expected_counts') or {}), list(raw.get('issues') or []),
            list(raw.get('noise_rejected') or []), bool(raw.get('no_spec_confirmed')),
            dict(raw.get('raw') or {}))


def prepare_inventory(raw: Inventory | dict) -> tuple[Inventory, dict[str, Any]]:
    """对适配器返回的维度/选项做严格清洗与校验（即使适配器漏检也拦截）。"""
    dims_in, expected_in, issues_in, noise_in, no_spec, raw_meta = _dict_dimensions(raw)
    issues: list[dict] = list(issues_in)
    noise_rejected: list[dict] = list(noise_in)
    merged: dict[str, dict] = {}
    dim_order: list[str] = []
    for d in dims_in:
        name = parsing.normalize_dim_name(str(d.get('name') or ''))
        if not name:
            issues.append({'code': 'unknown_dimension', 'dim': str(d.get('name') or ''),
                           'detail': '未确认的规格维度名，拒绝作为 SKU 维度'})
            continue
        if name not in merged:
            merged[name] = {}
            dim_order.append(name)
        exp = d.get('expected_count')
        if exp is not None:
            exp = int(exp)
            if name in expected_in and int(expected_in[name]) != exp:
                issues.append({'code': 'count_conflict', 'dim': name,
                               'detail': f'维度计数冲突：{expected_in[name]} vs {exp}'})
            expected_in.setdefault(name, exp)
        for o in d.get('options') or []:
            raw_label = str(o.get('raw_label') or o.get('label') or '')
            # 适配器给出的 label 是已完成布局解析/分组规范化的规范标签（raw_label 仅作原始证据保留）；
            # 严格校验针对规范标签，避免把已纠正的 OCR 变体（如 寒逄→寒锋）重新退回原文。
            proposed = str(o.get('label') or raw_label)
            label, reason, detail = parsing.validate_option_label(name, proposed)
            if not label:
                rec = {'dim': name, 'raw': raw_label[:80], 'reason': reason, 'detail': detail}
                if reason == 'noise_marketing':
                    noise_rejected.append(rec)
                else:
                    issues.append({'code': reason, 'dim': name, 'raw': raw_label[:80],
                                   'detail': detail, **rec})
                    noise_rejected.append(rec)
                continue
            key = util.norm_label(label)
            existing = merged[name].get(key)
            if existing is None:
                # 同一规范标签仅允许完全相同的紧凑原文；不同原文由 parsing 判定/这里复核
                prev_raws = {util.compact(label)}
                merged[name][key] = {
                    'label': label, 'raw_labels': [util.compact(raw_label)],
                    'enabled': bool(o.get('enabled', True)),
                    'state': str(o.get('state') or ('可选' if o.get('enabled', True) else '灰显禁选')),
                    'selected': bool(o.get('selected', False)),
                    'stockout_badge': bool(o.get('stockout_badge', False)),
                    'attr_id': str(o.get('attr_id') or ''),
                    'evidence': dict(o.get('evidence') or {}),
                    'bbox': o.get('bbox'), 'center': o.get('center'),
                }
            else:
                raw_c = util.compact(raw_label)
                if raw_c not in existing['raw_labels']:
                    existing['raw_labels'].append(raw_c)
                    issues.append({'code': 'ocr_conflict', 'dim': name, 'label': label,
                                   'raws': existing['raw_labels'][:5],
                                   'detail': '同一规范选项出现不同 OCR 原文，未静默归并'})
                existing['enabled'] = existing['enabled'] or bool(o.get('enabled', True))
                existing['selected'] = existing['selected'] or bool(o.get('selected', False))
                existing['stockout_badge'] = existing['stockout_badge'] or bool(
                    o.get('stockout_badge', False))
    dimensions: list[SpecDimension] = []
    for name in dim_order:
        opts_raw = merged[name]
        opts: list[SpecOption] = []
        for key, o in opts_raw.items():
            state = o['state']
            if not o['enabled'] and state not in ('缺货', '灰显禁选'):
                state = '缺货' if o['stockout_badge'] else '灰显禁选'
            opts.append(SpecOption(
                label=o['label'], enabled=o['enabled'], state=state,
                selected=o['selected'], raw_label=(o['raw_labels'][0] if o['raw_labels'] else o['label']),
                stockout_badge=o['stockout_badge'], attr_id=o['attr_id'],
                evidence=o.get('evidence') or {}))
        dimensions.append(SpecDimension(name=name, options=opts,
                                        expected_count=expected_in.get(name)))
        exp = expected_in.get(name)
        if exp is not None and exp != len(opts):
            issues.append({'code': 'count_mismatch', 'dim': name,
                           'detail': f'标题计数 {exp} 与合法选项数 {len(opts)} 不一致'})
        if not opts:
            issues.append({'code': 'empty_dimension', 'dim': name, 'detail': '维度无合法选项'})
    if not dimensions and not no_spec:
        issues.append({'code': 'no_dimensions', 'detail': '未读取到已确认规格维度且未证明无规格单品'})
    # 去重 issues（保留顺序）
    seen: set[tuple] = set()
    uniq: list[dict] = []
    for it in issues:
        key = (it.get('code'), it.get('dim'), it.get('detail'), str(it.get('raw', ''))[:40])
        if key not in seen:
            seen.add(key)
            uniq.append(it)
    inv = Inventory(dimensions=dimensions, expected_counts=dict(expected_in),
                    issues=uniq, noise_rejected=noise_rejected, raw_events=[],
                    no_spec_confirmed=no_spec, raw=raw_meta)
    validation = {
        'issues': uniq,
        'noise_rejected': noise_rejected,
        'fatal': bool(uniq),
        'dimensions': [{'name': d.name, 'expected_count': d.expected_count,
                        'options': [{'label': o.label, 'raw_label': o.raw_label,
                                     'enabled': o.enabled, 'state': o.state,
                                     'selected': o.selected,
                                     'stockout_badge': o.stockout_badge} for o in d.options]}
                       for d in dimensions],
        'no_spec_confirmed': no_spec,
    }
    return inv, validation


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------

def _option_selectable(o: SpecOption) -> bool:
    if not o.enabled and not o.stockout_badge:
        return False
    return o.state not in ('灰显禁选', 'disabled')


def _group_of(label: str) -> str:
    for w in GROUP_WORDS:
        if w in label:
            return w
    return ''


def _anchors_for_dim(dim: SpecDimension, k: int, default_value: str | None = None) -> list[str]:
    opts = [o.label for o in dim.options if _option_selectable(o)]
    if not opts:
        opts = [o.label for o in dim.options]
    if not opts:
        return []
    first = opts[0]
    last = opts[-1]
    middle = opts[len(opts) // 2]
    picks: list[str] = []

    def add(v: str) -> None:
        if v and v not in picks:
            picks.append(v)

    if default_value and default_value in opts:
        add(default_value)
    add(first)
    # 优先跨分组锚点
    first_group = _group_of(first)
    diff_group = next((x for x in opts if _group_of(x) and _group_of(x) != first_group), None)
    if diff_group:
        add(diff_group)
    add(last)
    add(middle)
    if k >= 4:
        add(opts[1] if len(opts) > 1 else first)
        add(opts[-2] if len(opts) > 1 else last)
    else:
        extra = []
        if len(opts) > 1:
            extra.append(opts[1])
        if len(opts) > 1:
            extra.append(opts[-2])
        for v in extra:
            if len(picks) < k:
                add(v)
    return picks[:max(1, k)]


def append_oos_probe_item(plan: dict, inventory: Inventory,
                          default_active: dict[str, str] | None = None) -> dict | None:
    """在代表性可售样本计划后附加 1 个真实缺货/灰显候选探针（不改变 planned_n）。"""
    default_active = default_active or {}
    dims = inventory.dimensions
    if not dims or plan.get('oos_probe'):
        return None
    items = list(plan.get('items') or [])
    existing_keys = {it.get('attrs_key') for it in items}
    target = None
    attrs = None
    for d in dims:
        for o in d.options:
            if o.enabled:
                continue
            cand = []
            for dd in dims:
                if dd.name == d.name:
                    val = o.label
                else:
                    val = default_active.get(dd.name) or next(
                        (x.label for x in dd.options if x.selected), dd.options[0].label)
                cand.append({'name': dd.name, 'value': val})
            key = util.attrs_key(cand)
            if key in existing_keys:
                existing = next(it for it in items if it.get('attrs_key') == key)
                if existing.get('is_primary') or existing.get('role') in ('default', 'anchor'):
                    continue
                existing['role'] = 'oos_probe'
                existing['is_primary'] = False
                item = existing
            else:
                item = {'seq': len(items) + 1, 'attrs': cand, 'attrs_key': key,
                        'is_primary': False, 'role': 'oos_probe'}
                items.append(item)
            target = (d.name, o.label)
            attrs = cand
            break
        if target:
            break
    if not target or attrs is None:
        return None
    plan['items'] = items
    plan['oos_probe'] = {'dim': target[0], 'value': target[1],
                         'note': '在可售样本之外额外验证 1 个缺货/灰显组合；不计入 planned_n 与有效价格'}
    return item


def build_selection_plan(inventory: Inventory, *, default_active: dict[str, str] | None = None,
                         target_min: int = 3, target_max: int = 5) -> dict[str, Any]:
    """确定性代表性采样计划：默认组合 + 锚点交叉组合 + 预留替换序列。"""
    default_active = default_active or {}
    if inventory.no_spec_confirmed and not inventory.dimensions:
        attrs = [{'name': '规格', 'value': '无规格（页面证明唯一可售单品）'}]
        item = {'seq': 1, 'attrs': attrs, 'attrs_key': util.attrs_key(attrs),
                'is_primary': True, 'role': 'no_spec'}
        return {'target_min': 1, 'target_max': 1, 'planned_n': 1, 'dims_priority': [],
                'anchors': {}, 'total_space': 1, 'no_spec_confirmed': True,
                'option_space_note': '无规格单品；唯一可售由页面明确证明',
                'items': [item]}
    dims = inventory.dimensions
    ordered = sorted(dims, key=lambda d: (
        PRIORITY_DIMS.index(d.name) if d.name in PRIORITY_DIMS else len(PRIORITY_DIMS), d.name))
    anchors: dict[str, list[str]] = {}
    for idx, d in enumerate(ordered):
        if len(ordered) == 1:
            k = 5
        elif idx == 0:
            k = 3
        elif idx == 1:
            k = 2
        else:
            k = 1
        anchors[d.name] = _anchors_for_dim(d, k, default_active.get(d.name))
    opts_map = {d.name: [o.label for o in d.options] for d in ordered}
    total_space = 1
    for d in ordered:
        total_space *= max(0, len(d.options))
    # 默认组合
    default_combo: tuple[str, ...] | None = None
    if all(default_active.get(d.name) in opts_map[d.name] for d in ordered):
        default_combo = tuple(default_active[d.name] for d in ordered)
    # 锚点交叉组合（按优先维度顺序，B 变化最快）
    anchor_cart = list(itertools.product(*(anchors[d.name] for d in ordered)))
    ordered_combos: list[tuple[tuple[str, ...], str]] = []
    seen: set[tuple[str, ...]] = set()
    if default_combo:
        ordered_combos.append((default_combo, 'default'))
        seen.add(default_combo)
    for combo in anchor_cart:
        if combo not in seen:
            seen.add(combo)
            ordered_combos.append((combo, 'anchor'))
    # 全组合补齐（小空间完整覆盖；大空间按确定性顺序补充预留）
    all_combos = list(itertools.product(*(opts_map[d.name] for d in ordered)))
    for combo in all_combos:
        if combo not in seen:
            seen.add(combo)
            ordered_combos.append((combo, 'reserve'))

    def to_attrs(combo: tuple[str, ...]) -> list[dict[str, str]]:
        by_name = {d.name: combo[i] for i, d in enumerate(ordered)}
        # attrs 按面板原始维度顺序展示，便于选择
        return [{'name': d.name, 'value': by_name[d.name]} for d in dims]

    n_primary = min(max(0, int(target_max)), len(all_combos))
    primary = ordered_combos[:n_primary]
    reserve = ordered_combos[n_primary:]
    if total_space <= MAX_FINITE_SPACE:
        reserve = reserve[:max(0, total_space - n_primary)]
    else:
        reserve = reserve[:min(MAX_PLAN_RESERVE, max(0, len(reserve)))]
    items: list[dict] = []
    seq = 0
    for combo, role in primary + reserve:
        seq += 1
        attrs = to_attrs(combo)
        items.append({'seq': seq, 'attrs': attrs, 'attrs_key': util.attrs_key(attrs),
                      'is_primary': seq <= n_primary, 'role': role})
    return {
        'target_min': int(target_min), 'target_max': int(target_max),
        'planned_n': n_primary,
        'dims_priority': [d.name for d in ordered],
        'anchors': anchors,
        'total_space': total_space,
        'option_space_note': '选项空间乘积仅用于计划/有限完成核对，不等于可售 SKU 数',
        'items': items,
    }


# ---------------------------------------------------------------------------
# 价格分类与稳定复读
# ---------------------------------------------------------------------------

def classify_sku_price(state: SpecState) -> tuple[str, bool, str, str]:
    if state.price_conflict:
        return PRICE_CONFLICT, False, '多个条件报价/主价区价格冲突，不写有效价', ''
    if state.price_range:
        return PRICE_RANGE, False, '仅显示价格区间，未定位完整组合价', ''
    label = str(state.price_label or '')
    text = str(state.price_text or '')
    if state.price_starting or label.endswith('起') or text.rstrip().endswith('起'):
        return PRICE_STARTING, False, '仅起价/未选定完整组合，不复制上一价', ''
    ptype = state.price_type or util.price_type_for_label(label)
    if ptype == 'pre' or '优惠前' in label or '原价' in label or '划线' in label:
        return PRICE_PRE_ONLY, False, '仅有优惠前/参考价，无优惠后或正常销售价', ptype
    if not state.main_price_present or state.price_cents is None or state.price_cents <= 0 or not label:
        return PRICE_INCOMPLETE, False, '主价区未读到明确标签与金额', ptype
    if ptype not in ('discount', 'normal'):
        return PRICE_INCOMPLETE, False, '价格标签不属于明确优惠后价或正常销售价', ptype
    if any(x in label for x in ('分期', '月供', '运费', '运费险', '合计', '推荐', '广告')):
        return PRICE_INCOMPLETE, False, '主价区出现分期/运费/推荐等非商品主价口径', ptype
    if not bool(getattr(state, 'refresh_confirmed', False)):
        return PRICE_INCOMPLETE, False, '无法确认价格已刷新并对应选中规格（缺少刷新完成证据）', ptype
    stock = str(getattr(state, 'stock_state', '') or '')
    if stock != 'in_stock':
        return PRICE_INCOMPLETE, False, f'可售状态未确认（stock_state={stock or "unknown"}），不记为有效价格', ptype
    return PRICE_VALID, True, '', ptype


def _state_fingerprint(st: SpecState) -> tuple:
    dim_key = tuple(
        (d.name, tuple((o.label, bool(o.enabled), o.state, bool(o.selected), bool(o.stockout_badge))
                       for o in d.options))
        for d in (st.dimensions or []))
    return (
        tuple((str(k), util.norm_label(str(v))) for k, v in sorted((st.active or {}).items())),
        util.compact(st.echo_text), bool(st.echo_complete), str(st.price_text),
        str(st.price_label), st.price_cents, str(st.price_type), st.quantity,
        str(st.package_spec), str(st.condition_text), bool(st.condition_observed),
        str(st.sku_id), bool(st.price_starting), bool(st.price_range), bool(st.price_conflict),
        bool(st.main_price_present), bool(st.out_of_stock), bool(st.no_spec_confirmed),
        bool(st.stale), bool(st.loading), bool(getattr(st, 'refresh_confirmed', False)),
        str(getattr(st, 'refresh_source', '') or ''), str(getattr(st, 'stock_state', '') or ''),
        dim_key,
    )


def stable_read(adapter: SkuPanelAdapter, *, max_reads: int = 10) -> tuple[SpecState | None, SpecState | None, str]:
    """稳定复读：忽略 loading/stale 读数，至少连续两次一致才返回。"""
    last_key = None
    last_state: SpecState | None = None
    for _ in range(max(2, max_reads)):
        adapter.wait_refresh()
        st = adapter.read_state()
        if not st.item_match:
            return None, st, '商品上下文不一致（详情页/商品ID改变），停止采价'
        if st.error:
            return None, st, '规格面板状态错误：' + st.error
        if st.loading or st.stale:
            last_key = None
            last_state = st
            continue
        key = _state_fingerprint(st)
        if last_key == key:
            return st, st, ''
        last_key = key
        last_state = st
    return None, last_state, '价格/选中回显未稳定（刷新延迟、残留旧价或页面未刷新）'


def _option_lookup(st: SpecState, dim: str, value: str) -> SpecOption | None:
    nv = util.norm_label(value)
    for d in st.dimensions or []:
        if d.name != dim:
            continue
        for o in d.options:
            if util.norm_label(o.label) == nv:
                return o
    return None


def _active_matches(st: SpecState, attrs: list[dict[str, str]]) -> bool:
    for a in attrs:
        dim, val = a['name'], a['value']
        if dim == '规格' and st.no_spec_confirmed:
            continue
        active = st.active or {}
        if dim not in active or util.norm_label(active.get(dim, '')) != util.norm_label(val):
            return False
    return True


def _selection_evidence(st: SpecState, attrs: list[dict[str, str]]) -> tuple[bool, list[dict], str]:
    """校验选中证据：高亮像素/界面回显文本；拒绝把点击坐标当选中证据。"""
    needed = [a for a in attrs if not (a['name'] == '规格' and st.no_spec_confirmed)]
    if not needed:
        return True, [], ''
    entries: list[dict] = []
    for e in st.selection_evidence or []:
        if not isinstance(e, dict):
            continue
        dim = str(e.get('dim') or e.get('name') or '')
        val = str(e.get('value') or e.get('label') or '')
        source = str(e.get('source') or '')
        if not bool(e.get('selected', False)):
            continue
        if 'click' in source.lower() or source.lower() in ('tap', 'tap_coord', 'click_coord'):
            continue
        entries.append({'dim': dim, 'value': val, 'source': source or 'unknown',
                        'selected': True,
                        'pixels': e.get('pixels'), 'bbox': e.get('bbox'),
                        'raw': e.get('raw')})
    out: list[dict] = []
    for a in needed:
        dim, val = a['name'], a['value']
        match = next((e for e in entries
                      if e['dim'] == dim and util.norm_label(e['value']) == util.norm_label(val)),
                     None)
        if match:
            out.append(match)
            continue
        # 兼容界面“已选 ...”文本回显：必须 echo_complete 且为显式 维度=值 完整配对（禁止子串包含）
        if st.echo_complete and st.echo_text:
            want_d, want_v = util.norm_label(dim), util.norm_label(val)
            paired = any(util.norm_label(d) == want_d and util.norm_label(v) == want_v
                         for d, v in parsing.parse_echo_pairs(st.echo_text))
            if paired:
                out.append({'dim': dim, 'value': val, 'source': 'echo_text',
                            'selected': True, 'raw': st.echo_text[:200]})
                continue
        return False, out, f'缺少选中状态证据：{dim}={val}（不把点击坐标当作选中证据）'
    return True, out, ''


# ---------------------------------------------------------------------------
# 采样引擎
# ---------------------------------------------------------------------------

class _AttemptError(Exception):
    def __init__(self, code: str, detail: str, state: SpecState | None = None,
                 context_lost: bool = False):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.state = state
        self.context_lost = context_lost


class SamplingEngine:
    def __init__(self, store: Store, evidence, *, campaign_id: int, run_id: int,
                 shop_id: int, product_id: int, adapter: SkuPanelAdapter,
                 timing=None, clock=util.monotonic, now_fn=util.now_iso,
                 unit_key: str = '', resume: bool = True, target_min: int = 3,
                 target_max: int = 5, max_reads: int = 10, max_attempts: int = 2,
                 probe_oos: bool = False):
        self.store = store
        self.evidence = evidence
        self.campaign_id = campaign_id
        self.run_id = run_id
        self.shop_id = shop_id
        self.product_id = product_id
        self.adapter = adapter
        self.timing = timing or NullTiming()
        self.clock = clock
        self.now_fn = now_fn
        self.unit_key = unit_key or f'product:{product_id}'
        self.resume = resume
        self.target_min = int(target_min)
        self.target_max = int(target_max)
        self.max_reads = max(2, int(max_reads))
        self.max_attempts = max(1, int(max_attempts))
        self.probe_oos = bool(probe_oos)
        self._context_lost_flag = False
        self._context_reason = ''

    def _ev(self, kind: str, payload: dict, *, note: str = '', source: str = 'sku_panel') -> int:
        return self.evidence.record_json(
            kind, payload, source=source, campaign_id=self.campaign_id, run_id=self.run_id,
            shop_id=self.shop_id, product_id=self.product_id, note=note,
            collected_at=self.now_fn())

    def _screenshot(self, kind: str, payload: dict, note: str = '') -> int | None:
        try:
            png = self.adapter.capture_region_png(kind)
        except Exception:
            png = None
        if not png:
            return None
        region = {}
        try:
            region = self.adapter.region_info(kind) or {'type': kind}
        except Exception:
            region = {'type': kind}
        return self.evidence.record_region_screenshot(
            'screenshot_' + kind, png, region=region, source='sku_panel_region',
            campaign_id=self.campaign_id, run_id=self.run_id, shop_id=self.shop_id,
            product_id=self.product_id, note=note, collected_at=self.now_fn(), payload=payload)

    def _counts(self, session_id: int) -> dict[str, Any]:
        obs = self.store.get_sku_observations(session_id=session_id)
        items = self.store.get_plan_items(session_id)
        valid = sum(1 for o in obs if int(o['price_valid']) == 1)
        oos = sum(1 for o in obs if o['price_result'] == PRICE_OUT_OF_STOCK)
        disabled = sum(1 for o in obs if o['price_result'] == PRICE_DISABLED)
        invalid = len(obs) - valid - oos - disabled
        return {'observations': len(obs), 'valid': valid, 'out_of_stock': oos,
                'disabled': disabled, 'invalid': invalid,
                'attempted': sum(1 for i in items if int(i['attempts'] or 0) > 0),
                'planned_n': len([i for i in items if int(i['is_primary']) == 1]),
                'total_items': len(items)}

    def _finite_complete(self, session: dict, items: list[dict], total_space: int) -> bool:
        if total_space <= 0 or total_space > MAX_FINITE_SPACE:
            return False
        if len(items) != total_space:
            return False
        allowed = {'valid', PRICE_OUT_OF_STOCK, PRICE_DISABLED}
        return all(i['status'] in allowed for i in items)

    def _finalize(self, session_id: int, *, status: str, completion: str, reason: str,
                  issues: list[dict], extra: dict | None = None, wall_ms: int | None = None,
                  started: float | None = None) -> dict[str, Any]:
        counts = self._counts(session_id)
        plan = self.store.get_plan_items(session_id)
        total_space = 0
        s = self.store.get_sku_session(session_id)
        if s:
            try:
                plan_json = json.loads(s.get('plan_json') or '{}')
                total_space = int(plan_json.get('total_space') or 0)
            except Exception:
                total_space = 0
        if completion not in ('complete', 'limited_complete'):
            completion = completion if completion in ('partial', 'failed') else (
                'partial' if counts['valid'] > 0 else 'failed')
        if completion == 'partial' and counts['valid'] == 0:
            completion = 'failed'
        payload = {'session_id': session_id, 'status': status, 'completion_status': completion,
                   'reason': reason, 'issues': issues, 'counts': counts,
                   'finite_all_resolved': self._finite_complete(s, plan, total_space),
                   'planned_n': counts['planned_n'], 'total_space_observed': total_space,
                   'note': 'L2 代表性样本；sellable_total 恒为 NULL，不宣称全量 SKU 完成'}
        payload.update(extra or {})
        ev_id = self._ev('sku_session_result', payload, note='SKU 会话最终结果/完成状态')
        elapsed = int(round((self.clock() - started) * 1000)) if started is not None else (wall_ms or 0)
        cov = self.store.finalize_sku_session(
            session_id, status=status, completion_status=completion, reason=reason,
            issues=issues, evidence_id=ev_id, wall_ms=elapsed, stats=counts)
        return {'session_id': session_id, 'status': status, 'completion_status': completion,
                'l2_status': completion, 'reason': reason, 'evidence_id': ev_id,
                'planned_n': counts['planned_n'], 'valid_n': counts['valid'],
                'out_of_stock_n': counts['out_of_stock'], 'disabled_n': counts['disabled'],
                'invalid_n': counts['invalid'], 'attempted_n': counts['attempted'],
                'finite_all_resolved': bool(payload['finite_all_resolved']),
                'coverage': cov}

    def run(self) -> dict[str, Any]:
        started = self.clock()
        # 先检查可恢复会话，但不提前点击
        resume_ctx = self.store.get_resumable_sku_context(self.campaign_id, self.product_id) \
            if self.resume else None
        try:
            with self.timing.phase('page_wait', 'sku panel open'):
                opened = bool(self.adapter.open_spec_panel())
        except Exception as exc:
            # AccessBlocked 等设备级异常必须向上传播；先记录面板失败证据再抛
            if self._is_access_blocked(exc):
                raise
            opened = False
            open_error = f'{type(exc).__name__}: {str(exc)[:160]}'
        else:
            open_error = ''
        entry_method = str(getattr(self.adapter, 'entry_method', 'unconfirmed') or 'unconfirmed')
        if not opened:
            reason = open_error or '规格面板未打开（入口未确认或面板加载失败），停止该商品 SKU 调查'
            payload = {'panel_opened': False, 'entry_method': entry_method, 'reason': reason}
            ev_id = self._ev('sku_panel_failed', payload, note='面板入口/打开失败证据')
            if resume_ctx:
                sid = resume_ctx['session']['id']
                completion = 'partial' if self._counts(sid)['valid'] > 0 else 'failed'
                self._finalize(sid, status='panel_failed', completion=completion,
                               reason=reason, issues=[{'code': 'panel_failed', 'detail': reason}],
                               extra={'entry_method': entry_method, 'panel_evidence_id': ev_id},
                               started=started)
            else:
                sid = self.store.create_sku_session(
                    campaign_id=self.campaign_id, run_id=self.run_id, shop_id=self.shop_id,
                    product_id=self.product_id, entry_method=entry_method, panel_opened=False,
                    target_min=self.target_min, target_max=self.target_max, now=self.now_fn())
                self._ev('sku_session_result', {
                    'session_id': sid, 'status': 'panel_failed', 'completion_status': 'failed',
                    'reason': reason, 'entry_method': entry_method}, note='面板失败会话结果')
                cov = self.store.finalize_sku_session(
                    sid, status='panel_failed', completion_status='failed', reason=reason,
                    issues=[{'code': 'panel_failed', 'detail': reason}], evidence_id=ev_id,
                    wall_ms=int(round((self.clock() - started) * 1000)))
            return {'session_id': sid, 'status': 'panel_failed', 'completion_status': 'failed',
                    'l2_status': 'failed', 'reason': reason, 'entry_method': entry_method,
                    'planned_n': 0, 'valid_n': 0, 'out_of_stock_n': 0, 'disabled_n': 0,
                    'invalid_n': 0, 'attempted_n': 0, 'finite_all_resolved': False,
                    'panel_evidence_id': ev_id}
        # 读取并严格校验维度/选项清点（一次）
        try:
            with self.timing.phase('ocr_panel', 'sku inventory'):
                raw_inv = self.adapter.inventory()
        except Exception as exc:
            if self._is_access_blocked(exc):
                raise
            raw_inv = Inventory(issues=[{'code': 'inventory_failed',
                                         'detail': f'{type(exc).__name__}: {str(exc)[:160]}'}])
            self.timing.counter('panel_inventory_failed')
        inv, validation = prepare_inventory(raw_inv)
        inv_payload = {
            'entry_method': entry_method,
            'dimensions': validation['dimensions'],
            'expected_counts': inv.expected_counts,
            'issues': validation['issues'],
            'noise_rejected': inv.noise_rejected,
            'raw_events': (inv.raw_events if inv.raw_events else raw_inv.raw_events)[:200],
            'no_spec_confirmed': inv.no_spec_confirmed,
            'note': '规格清点原文/选项状态；选项数不等于 SKU 数',
        }
        if validation['fatal']:
            shot_ids: list[int] = []
            has_conflict = any(i.get('code') in ('ocr_conflict', 'size_concat_or_deformed',
                                                 'count_conflict') for i in validation['issues'])
            shot = self._screenshot('sku_ocr_conflict' if has_conflict else 'sku_spec_anomaly',
                                    {'issues': validation['issues'],
                                     'noise_rejected': inv.noise_rejected[:20]},
                                    note='规格异常/OCR冲突区域截图')
            if shot:
                shot_ids.append(shot)
            inv_ev = self._ev('sku_panel_inventory', {**inv_payload, 'screenshots': shot_ids},
                              note='规格清点失败/异常证据')
            reason = '规格校验失败：' + '；'.join(
                str(i.get('detail') or i.get('code')) for i in validation['issues'][:5])
            if resume_ctx:
                sid = resume_ctx['session']['id']
                completion = 'partial' if self._counts(sid)['valid'] > 0 else 'failed'
                self._finalize(sid, status='incomplete', completion=completion, reason=reason,
                               issues=validation['issues'],
                               extra={'inventory_evidence_id': inv_ev, 'screenshots': shot_ids},
                               started=started)
            else:
                sid = self.store.create_sku_session(
                    campaign_id=self.campaign_id, run_id=self.run_id, shop_id=self.shop_id,
                    product_id=self.product_id, entry_method=entry_method, panel_opened=True,
                    target_min=self.target_min, target_max=self.target_max, now=self.now_fn())
                self.store.db.execute(
                    'UPDATE sku_sessions SET dimensions_json=?, validation_json=?, status=? WHERE id=?',
                    (json.dumps(validation['dimensions'], ensure_ascii=False),
                     json.dumps(validation, ensure_ascii=False), 'incomplete', sid))
                self.store.db.commit()
                self._finalize(sid, status='incomplete', completion='failed', reason=reason,
                               issues=validation['issues'],
                               extra={'inventory_evidence_id': inv_ev, 'screenshots': shot_ids},
                               started=started)
            self._safe_close()
            return {'session_id': sid, 'status': 'incomplete', 'completion_status': 'failed',
                    'l2_status': 'failed', 'reason': reason, 'entry_method': entry_method,
                    'planned_n': 0, 'valid_n': 0, 'out_of_stock_n': 0, 'disabled_n': 0,
                    'invalid_n': 0, 'attempted_n': 0, 'finite_all_resolved': False,
                    'inventory_evidence_id': inv_ev, 'issues': validation['issues']}
        inv_ev = self._ev('sku_panel_inventory', inv_payload, note='规格清点与合法性校验')
        dims_json = validation['dimensions']
        # 新建或恢复会话
        session: dict
        plan_items: list[dict]
        plan: dict
        if resume_ctx and resume_ctx.get('session'):
            session = resume_ctx['session']
            sid = int(session['id'])
            # 核对重进后的维度与上次计划一致（不做跨规格/换商品拼接）
            old_dims = json.loads(session.get('dimensions_json') or '[]')
            old_sig = [(d.get('name'), [o.get('label') for o in d.get('options') or []])
                       for d in old_dims]
            new_sig = [(d.get('name'), [o.get('label') for o in d.get('options') or []])
                       for d in dims_json]
            if old_dims and old_sig != new_sig:
                reason = '重进面板后规格维度/选项与上次不一致，停止续采'
                inv2 = self._ev('sku_spec_changed_on_resume',
                                {'old': old_dims, 'new': dims_json}, note='恢复时规格不一致')
                self._finalize(sid, status='incomplete',
                               completion='partial' if self._counts(sid)['valid'] > 0 else 'failed',
                               reason=reason, issues=[{'code': 'spec_changed_on_resume',
                                                       'detail': reason}],
                               extra={'inventory_evidence_id': inv_ev, 'spec_diff_evidence': inv2},
                               started=started)
                self._safe_close()
                return {'session_id': sid, 'status': 'incomplete',
                        'completion_status': 'failed' if self._counts(sid)['valid'] == 0 else 'partial',
                        'l2_status': 'failed', 'reason': reason, 'planned_n': 0,
                        'valid_n': self._counts(sid)['valid'], 'out_of_stock_n': 0,
                        'disabled_n': 0, 'invalid_n': 0, 'attempted_n': 0,
                        'finite_all_resolved': False}
            plan_items = self.store.get_plan_items(sid)
            plan = json.loads(session.get('plan_json') or '{}')
            if not plan_items:
                default_active = self._default_active_from_inventory(inv)
                plan = build_selection_plan(inv, default_active=default_active,
                                            target_min=self.target_min, target_max=self.target_max)
                if self.probe_oos:
                    append_oos_probe_item(plan, inv, default_active)
                self.store.set_sku_plan(sid, dimensions=dims_json,
                                        expected_counts=inv.expected_counts,
                                        validation=validation, plan=plan,
                                        plan_items=plan['items'],
                                        inventory_evidence_id=inv_ev)
                plan_items = self.store.get_plan_items(sid)
            else:
                self.store.touch_sku_session_resume(sid, run_id=self.run_id,
                                                    inventory_evidence_id=inv_ev,
                                                    validation=validation)
            self.timing.counter('sku_session_resumed')
        else:
            sid = self.store.create_sku_session(
                campaign_id=self.campaign_id, run_id=self.run_id, shop_id=self.shop_id,
                product_id=self.product_id, entry_method=entry_method, panel_opened=True,
                target_min=self.target_min, target_max=self.target_max, now=self.now_fn())
            default_active = self._default_active_from_inventory(inv)
            plan = build_selection_plan(inv, default_active=default_active,
                                        target_min=self.target_min, target_max=self.target_max)
            if self.probe_oos:
                append_oos_probe_item(plan, inv, default_active)
            # 计划必须在任何 select 之前写入并提交
            self.store.set_sku_plan(sid, dimensions=dims_json, expected_counts=inv.expected_counts,
                                    validation=validation, plan=plan, plan_items=plan['items'],
                                    inventory_evidence_id=inv_ev)
            plan_items = self.store.get_plan_items(sid)
            self.timing.counter('sku_session_started')
        planned_n = int(plan.get('planned_n') or 0)
        total_space = int(plan.get('total_space') or 0)
        issues_accum: list[dict] = []
        context_lost = False
        context_reason = ''
        blocked = False
        try:
            counts = self._counts(sid)
            # 只执行未解决的计划项（主计划在前，预留序列在后；达到计划有效样本数立即停）
            for item in plan_items:
                if self._counts(sid)['valid'] >= planned_n and planned_n > 0:
                    break
                status = item['status']
                attempts = int(item['attempts'] or 0)
                if status in ('valid', PRICE_OUT_OF_STOCK, PRICE_DISABLED, 'invalid'):
                    continue
                if status == 'failed':
                    continue
                if status in ('pending', 'retry', 'attempting'):
                    if attempts >= self.max_attempts:
                        self.store.update_plan_item(item['id'], status='failed',
                                                    reason=item.get('reason') or '达到最大尝试次数')
                        continue
                    self._execute_item_with_retry(sid, item, plan, issues_accum)
                    if self._context_lost_flag:
                        context_lost = True
                        context_reason = self._context_reason
                        self._context_lost_flag = False
                        break
            # 真实缺货探针：仅真机适配器显式启用；可售计划完成后额外验证 1 个灰显/缺货组合，
            # 结果记为 out_of_stock（不计入 valid/planned_n，不写价格）
            if (self.probe_oos and not context_lost
                    and self._counts(sid).get('out_of_stock', 0) == 0):
                for item in plan_items:
                    if item.get('role') != 'oos_probe':
                        continue
                    if item['status'] in ('valid', PRICE_OUT_OF_STOCK, PRICE_DISABLED, 'invalid', 'failed'):
                        continue
                    attempts = int(item['attempts'] or 0)
                    if attempts < self.max_attempts:
                        self._execute_item_with_retry(sid, item, plan, issues_accum)
                    if self._context_lost_flag:
                        context_lost = True
                        context_reason = self._context_reason
                        self._context_lost_flag = False
                    break
            # 重新读取最终计数与计划状态
            stats = self._counts(sid)
            final_items = self.store.get_plan_items(sid)
            valid_n = stats['valid']
            if context_lost:
                completion = 'partial' if valid_n > 0 else 'failed'
                status = 'context_lost'
                reason = context_reason or '采价上下文丢失'
            elif valid_n >= planned_n and planned_n > 0:
                completion = 'complete'
                status = 'sampled'
                reason = ''
            elif valid_n > 0 and self._finite_complete(self.store.get_sku_session(sid),
                                                       final_items, total_space):
                completion = 'limited_complete'
                status = 'limited_sellable'
                reason = '可售组合少于计划数量且已全部观察（有限完成）'
            elif valid_n > 0:
                completion = 'partial'
                status = 'partial'
                reason = '已获得部分有效价格但未达到计划有效样本数量'
            else:
                completion = 'failed'
                status = 'failed'
                reason = '未获得有效价格'
            if issues_accum and completion in ('complete', 'limited_complete'):
                # 计划完成本身有效；异常只作为附注保留，不影响 completion 口径
                pass
            result = self._finalize(sid, status=status, completion=completion, reason=reason,
                                    issues=issues_accum, started=started,
                                    extra={'entry_method': entry_method,
                                           'inventory_evidence_id': inv_ev})
            self._safe_close()
            self.timing.counter('sku_sessions_' + completion)
            return result
        except Exception as exc:
            if self._is_access_blocked(exc):
                # 阻断后不再执行任何设备动作（不 close_panel），仅落库结算当前状态
                stats = self._counts(sid)
                valid_n = stats['valid']
                completion = 'complete' if valid_n >= planned_n and planned_n > 0 else (
                    'partial' if valid_n > 0 else 'failed')
                # 不静默吞掉落库异常；若结算写入失败会显式抛出数据库异常
                self._finalize(sid, status='blocked_verify', completion=completion,
                               reason='安全验证/访问限制触发，立即停止设备操作',
                               issues=issues_accum + [{'code': 'blocked_verify',
                                                       'detail': str(exc)[:200]}],
                               started=started)
                raise
            raise
        finally:
            self._context_lost_flag = False

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _is_access_blocked(exc: Exception) -> bool:
        return type(exc).__name__ == 'AccessBlocked' or 'AccessBlocked' in type(exc).__mro__[0].__name__

    def _safe_close(self) -> None:
        if getattr(self.adapter, 'blocked', False):
            return
        try:
            with self.timing.phase('navigation', 'close sku panel'):
                self.adapter.close_panel()
        except Exception as exc:
            # 面板关闭失败不改变已落库结果；但阻断类异常必须上抛，不能吞掉
            if self._is_access_blocked(exc):
                raise

    @staticmethod
    def _default_active_from_inventory(inv: Inventory) -> dict[str, str]:
        out: dict[str, str] = {}
        for d in inv.dimensions:
            sel = [o.label for o in d.options if o.selected]
            if len(sel) == 1:
                out[d.name] = sel[0]
        return out

    def _execute_item_with_retry(self, session_id: int, item: dict, plan: dict,
                                 issues_accum: list[dict]) -> None:
        attrs = json.loads(item['attrs_json'])
        for _ in range(self.max_attempts):
            fresh = self.store.db.execute('SELECT * FROM sku_plan_items WHERE id=?',
                                          (item['id'],)).fetchone()
            if fresh is None:
                return
            fresh = dict(fresh)
            if fresh['status'] in ('valid', PRICE_OUT_OF_STOCK, PRICE_DISABLED, 'invalid', 'failed'):
                return
            if int(fresh['attempts'] or 0) >= self.max_attempts:
                self.store.update_plan_item(item['id'], status='failed',
                                            reason=fresh.get('reason') or '达到最大尝试次数')
                return
            attempt_no = self.store.start_plan_attempt(item['id'])
            self.timing.counter('sku_plan_attempts')
            try:
                outcome = self._attempt_combo(item, attrs)
            except _AttemptError as exc:
                self.timing.counter('sku_attempt_failed')
                ev = self._ev('sku_attempt_failed', {
                    'session_id': session_id, 'plan_seq': item['seq'], 'attrs': attrs,
                    'attempt': attempt_no, 'code': exc.code, 'detail': exc.detail,
                    'state_raw': (exc.state.raw if exc.state is not None else {}),
                    'note': '未解析为有效/无货/灰显观察；不写正式价格'}, note='组合尝试失败证据')
                issues_accum.append({'code': exc.code, 'detail': exc.detail,
                                     'attrs': attrs, 'evidence_id': ev})
                if exc.context_lost:
                    self.store.update_plan_item(item['id'], status='failed',
                                                reason=exc.detail, last_price_result=PRICE_CONTEXT_LOST)
                    self._context_lost_flag = True
                    self._context_reason = exc.detail
                    return
                status = 'retry' if attempt_no < self.max_attempts else 'failed'
                self.store.update_plan_item(item['id'], status=status, reason=exc.detail,
                                            last_price_result=PRICE_INCOMPLETE)
                if status == 'retry':
                    continue
                return
            except Exception as exc:
                if self._is_access_blocked(exc):
                    raise
                # 设备/适配器异常：有界重试后标失败并留证
                self.timing.counter('sku_attempt_exception')
                ev = self._ev('sku_attempt_exception', {
                    'session_id': session_id, 'plan_seq': item['seq'], 'attrs': attrs,
                    'attempt': attempt_no, 'error': f'{type(exc).__name__}: {str(exc)[:200]}'},
                    note='组合尝试异常（非阻断）')
                issues_accum.append({'code': 'attempt_exception',
                                     'detail': f'{type(exc).__name__}: {str(exc)[:160]}',
                                     'attrs': attrs, 'evidence_id': ev})
                status = 'retry' if attempt_no < self.max_attempts else 'failed'
                self.store.update_plan_item(item['id'], status=status,
                                            reason=f'{type(exc).__name__}: {str(exc)[:160]}')
                if status == 'retry':
                    continue
                return
            # 已写入观察（或解析失败）→ 退出重试循环
            return

    def _attempt_combo(self, item: dict, attrs: list[dict[str, str]]) -> dict[str, Any]:
        deps = [a for a in attrs if not (a['name'] == '规格')]
        # 读取当前状态并逐维确认/选择。
        # 初始稳定读 + 每次选择后的稳定复读已是各阶段最新状态；循环结束后不再重复最终复读。
        st, last, err = self._read_stable()
        if st is None:
            if last is not None and not last.item_match:
                raise _AttemptError('context_lost', err or '商品上下文不一致', last,
                                    context_lost=True)
            raise _AttemptError('unstable_read', err or '初始状态未稳定', last)
        if getattr(st, 'no_spec_confirmed', False) and not deps:
            pass
        else:
            is_oos_probe = item.get('role') == 'oos_probe'
            # 规格可售性是跨维度的（如“灰卡其”在尺码 190/108C 下灰显缺货，但在 160/78B 下有货）：
            # 每轮优先选择“当前状态下可点”的目标维度；若另一维度目标当前被禁用，先切该维度解锁；
            # 切换上级维度可能清空下级选中（列表模式/大图模式不同），因此每轮重新核对全部维度；
            # 只有当所有未匹配维度的目标在当前约束下均不可点时，才判定该组合灰显禁选（fail-closed）。
            settled = False
            for _round in range(8):
                pending = []
                for a in deps:
                    dim0, val0 = a['name'], a['value']
                    opt0 = _option_lookup(st, dim0, val0)
                    if opt0 is None:
                        raise _AttemptError('option_missing', f'当前面板未找到选项：{dim0}={val0}', st)
                    if _active_matches(st, [a]) and val0 == (st.active or {}).get(dim0):
                        if (not opt0.enabled and not opt0.stockout_badge) and not is_oos_probe:
                            return self._record_special(item, attrs, st, PRICE_DISABLED,
                                                        '选项不可点（灰显禁选）', 'sku_spec_anomaly')
                        continue
                    pending.append((a, opt0))
                if not pending:
                    settled = True
                    break
                target_attr = next(
                    (a for a, opt0 in pending
                     if is_oos_probe or opt0.enabled or opt0.stockout_badge), None)
                if target_attr is None:
                    a = pending[0][0]
                    return self._record_special(item, attrs, st, PRICE_DISABLED,
                                                f'当前约束下选项灰显禁选：{a["name"]}={a["value"]}',
                                                'sku_spec_anomaly')
                dim, val = target_attr['name'], target_attr['value']
                with self.timing.phase('sku_select', f'{dim}={val}'):
                    self.adapter.select(dim, val)
                self.timing.counter('sku_select')
                st2, last2, err2 = self._read_stable()
                if st2 is None:
                    if last2 is not None and not last2.item_match:
                        raise _AttemptError('context_lost',
                                            f'选择 {dim}={val} 后详情/商品上下文丢失：{err2}',
                                            last2, context_lost=True)
                    raise _AttemptError('unstable_after_select',
                                        f'选择 {dim}={val} 后状态未稳定：{err2}', last2 or st)
                if not util.norm_label((st2.active or {}).get(dim, '')) == util.norm_label(val):
                    raise _AttemptError('selection_mismatch',
                                        f'选择 {dim}={val} 后选中回显不一致：active={st2.active}', st2)
                if not st2.refresh_confirmed:
                    # 稳定状态但缺少刷新完成证据：不得继续当作有效价格（fail-closed）
                    return self._record_observation_with_evidence(
                        item, attrs, st2, PRICE_INCOMPLETE, False,
                        '无法确认价格已刷新并对应选中规格（缺少刷新完成证据）',
                        st2.price_type or util.price_type_for_label(st2.price_label),
                        screenshot_kind='sku_state_unconfirmed')
                st = st2
            if not settled:
                raise _AttemptError('selection_not_converged',
                                    f'多次切换后仍未稳定选中完整组合：active={st.active}', st)
        # 此处 st 为最终状态：无选择动作时为初始稳定读；有选择时为最后一次选择后的稳定复读
        if not st.item_match:
            raise _AttemptError('context_lost', '详情页/商品ID上下文不一致', st, context_lost=True)
        if st.out_of_stock or st.stock_state == 'out_of_stock':
            if not st.refresh_confirmed:
                return self._record_observation_with_evidence(
                    item, attrs, st, PRICE_INCOMPLETE, False,
                    '无货/缺货状态未确认刷新（缺少刷新完成证据），不记为已解决',
                    st.price_type or '', screenshot_kind='sku_state_unconfirmed')
            if not _active_matches(st, attrs):
                raise _AttemptError('out_of_stock_selection_mismatch',
                                    f'无货状态与计划组合不一致：active={st.active}', st)
            return self._record_special(item, attrs, st, PRICE_OUT_OF_STOCK,
                                        '完整组合当前无货（底部按钮/无货提示证据），不记价格',
                                        'sku_out_of_stock')
        result, valid, reason, ptype = classify_sku_price(st)
        shot_kind = None
        if (result == PRICE_INCOMPLETE
                and (not st.refresh_confirmed or st.stock_state != 'in_stock')):
            shot_kind = 'sku_state_unconfirmed'
        if result == PRICE_VALID:
            if st.quantity != 1:
                result, valid = PRICE_INCOMPLETE, False
                reason = f"数量非1或未确认（quantity={st.quantity}）"
            elif not st.echo_complete:
                result, valid = PRICE_INCOMPLETE, False
                reason = '规格选中回显不完整'
            elif not _active_matches(st, attrs):
                result, valid = PRICE_INCOMPLETE, False
                reason = '实际选中规格与计划组合不一致'
            else:
                ev_ok, ev_list, ev_reason = _selection_evidence(st, attrs)
                if not ev_ok:
                    result, valid = PRICE_INCOMPLETE, False
                    reason = ev_reason
        # 规格检查（无规格单品需页面明确证明）
        if result == PRICE_VALID and deps and st.no_spec_confirmed and not st.dimensions:
            result, valid = PRICE_INCOMPLETE, False
            reason = '页面声明无规格但计划为多规格组合'
        return self._record_observation_with_evidence(
            item, attrs, st, result, valid, reason, ptype, screenshot_kind=shot_kind)

    def _read_stable(self) -> tuple[SpecState | None, SpecState | None, str]:
        with self.timing.phase('sku_read', 'stable read'):
            st, last, err = stable_read(self.adapter, max_reads=self.max_reads)
        self.timing.counter('sku_reads')
        return st, last, err

    def _record_special(self, item: dict, attrs: list[dict], st: SpecState,
                        result: str, reason: str, screenshot_kind: str) -> dict[str, Any]:
        valid = False
        ptype = st.price_type or util.price_type_for_label(st.price_label)
        return self._record_observation_with_evidence(
            item, attrs, st, result, valid, reason, ptype, screenshot_kind=screenshot_kind)

    def _record_observation_with_evidence(self, item: dict, attrs: list[dict], st: SpecState,
                                          result: str, valid: bool, reason: str, ptype: str,
                                          screenshot_kind: str | None = None) -> dict[str, Any]:
        # 选中证据（不使用点击坐标）
        if result == PRICE_VALID:
            ev_ok, sel_ev, ev_reason = _selection_evidence(st, attrs)
            if not ev_ok:
                result, valid, reason = PRICE_INCOMPLETE, False, ev_reason
        else:
            _, sel_ev, _ = _selection_evidence(st, attrs)
        kind = screenshot_kind or ('sku_selected_price' if result == PRICE_VALID
                                   else 'sku_spec_anomaly')
        shot = None
        shot_attempted = False
        if result == PRICE_VALID or result == PRICE_OUT_OF_STOCK:
            shot_attempted = True
            shot = self._screenshot(kind, {'attrs': attrs, 'price_text': st.price_text,
                                           'price_label': st.price_label,
                                           'selected_echo': st.echo_text,
                                           'result': result}, note='SKU 选中规格与主价区域截图')
        if result == PRICE_VALID and not shot:
            # 没有选中规格+主价区域截图证据 → 不能成为正式有效价（不重复尝试截图）
            result, valid = PRICE_INCOMPLETE, False
            reason = '缺少选中规格及主价区域截图证据'
        if result != PRICE_VALID:
            # 非有效结果保留异常/状态未确认区域截图（可选）；每个观察最多一次截图尝试
            if shot is None and not shot_attempted:
                shot = self._screenshot(
                    kind, {'attrs': attrs, 'price_text': st.price_text, 'reason': reason,
                           'result': result}, note='异常/SKU 状态区域截图')
        shots: list[int] = [shot] if shot else []
        extra_note = ''
        if result in (PRICE_VALID, PRICE_OUT_OF_STOCK):
            try:
                extras = self.adapter.take_extra_screenshots() or []
            except Exception as exc:
                extras = []
                extra_note = f'{type(exc).__name__}: {exc}'[:120]
            for ex in extras[:2]:
                try:
                    png = ex.get('png') if isinstance(ex, dict) else None
                    if not png:
                        continue
                    ex_kind = str((ex or {}).get('kind') or 'sku_selected_option')
                    ex_region = dict(ex.get('region') or {'type': ex_kind})
                    ex_region.setdefault('type', ex_kind)
                    ex_payload = dict(ex.get('payload') or {}) if isinstance(ex, dict) else {}
                    ex_payload.update({'attrs': attrs, 'price_text': st.price_text,
                                       'price_label': st.price_label, 'result': result})
                    sid = self.evidence.record_region_screenshot(
                        'screenshot_' + ex_kind, png, region=ex_region,
                        source='sku_panel_region',
                        campaign_id=self.campaign_id, run_id=self.run_id,
                        shop_id=self.shop_id, product_id=self.product_id,
                        note=str((ex or {}).get('note') or '选中规格补充区域截图')[:200],
                        collected_at=self.now_fn(), payload=ex_payload)
                    shots.append(sid)
                except Exception as exc:
                    extra_note = (extra_note + '; ' if extra_note else '') + \
                        f'{type(exc).__name__}: {exc}'[:120]
        # 规范价格字段：只有 valid 才保留 price_cents；非 valid 不写价格（无货/异常不伪装价格）
        price_cents = st.price_cents if valid else None
        price_label = st.price_label if valid else ''
        price_text_raw = st.price_text or ''
        selection_evidence = sel_ev
        screenshots = shots
        ev_payload = {
            'session_id': None,  # 由下方补齐
            'plan_seq': item['seq'],
            'attrs': attrs,
            'attrs_key': item['attrs_key'],
            'selected_echo': st.echo_text,
            'active': st.active,
            'selection_evidence': selection_evidence,
            'quantity': st.quantity,
            'quantity_text': st.quantity_text,
            'package_spec': st.package_spec,
            'price_text_raw': price_text_raw,
            'price_label': price_label,
            'price_cents': price_cents,
            'price_type': ptype,
            'price_result': result,
            'price_valid': bool(valid),
            'condition_text': st.condition_text,
            'condition_observed': bool(st.condition_observed),
            'reason': reason,
            'screenshot_evidence_ids': screenshots,
            'extra_screenshot_note': extra_note,
            'out_of_stock': bool(st.out_of_stock),
            'sku_id': st.sku_id,
            'state_raw': st.raw,
        }
        # 关联 session_id：从 plan item 查
        row = self.store.db.execute('SELECT session_id FROM sku_plan_items WHERE id=?',
                                    (item['id'],)).fetchone()
        session_id = int(row[0]) if row else None
        ev_payload['session_id'] = session_id
        ev_id = self._ev('sku_combination', ev_payload, note='完整组合选中证据、主价原文及截图引用')
        obs_id = self.store.record_sku_observation(
            session_id=session_id, plan_item_id=item['id'], campaign_id=self.campaign_id,
            run_id=self.run_id, shop_id=self.shop_id, product_id=self.product_id,
            attrs=attrs, attrs_key=item['attrs_key'], selected_echo=st.echo_text,
            selection_evidence=selection_evidence, quantity=st.quantity,
            package_spec=st.package_spec, price_text_raw=price_text_raw,
            price_label=price_label, price_cents=price_cents, price_type=ptype,
            price_result=result, price_valid=valid, reason=reason,
            condition_text=st.condition_text,
            condition_observed=bool(st.condition_observed), screenshots=screenshots,
            evidence_id=ev_id, sku_id=st.sku_id)
        self.timing.counter(f'sku_result_{result}')
        if valid:
            self.timing.counter('sku_valid_observations')
        else:
            self.timing.counter('sku_nonvalid_observations')
        return {'observation_id': obs_id, 'result': result, 'valid': valid}

