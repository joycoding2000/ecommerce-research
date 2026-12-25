"""SKU 全组合采价引擎（离线可测，不依赖真实设备）。

与设备交互全部通过 SkuPanelAdapter；引擎严格遵守：
- 不点加入购物车/领券/购买/结算（入口由调用方确认为无写入规格入口）；
- 逐个上级选项重新读取下级可用项，不把颜色×尺码相乘推断可售数；
- 每个可售组合必须有完整选中回显、数量 1、稳定主价区读数才记合格价；
- 起价/区间/冲突/残留旧价/无回显/仅优惠前一律不填正式价格并记录原因。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import walk

# 价格状态常量与 skuv2 保持一致（避免导入循环，用字面量对齐）
PRICE_VALID = 'valid'
PRICE_STARTING = 'invalid_starting'
PRICE_RANGE = 'range'
PRICE_CONFLICT = 'conflict'
PRICE_INCOMPLETE = 'incomplete'
PRICE_ECHO_MISMATCH = 'echo_mismatch'
PRICE_STALE = 'stale'
PRICE_NO_PRICE = 'no_price'
ENUM_COMPLETE = '完整'
ENUM_INCOMPLETE = '不完整'
ENUM_NO_SPEC = '无规格单品已确认'
ENUM_PANEL_FAIL = '面板加载失败'
ENUM_RUNNING = '枚举中'
REFERENCE_LABELS = ('优惠前', '优惠前起')


@dataclass
class SpecOption:
    label: str
    enabled: bool = True
    state: str = '可选'       # 可选 / 灰显禁选 / 无货 / 未知
    attr_id: str = ''
    selected: bool = False
    raw_label: str = ''       # 界面原文（如尺码附带的身高体重提示），仅作证据
    stockout_badge: bool = False  # 右上角“缺货”角标：仍可点选，选中后按底部“找相似”判断缺货


@dataclass
class SpecDimension:
    name: str
    options: list[SpecOption] = field(default_factory=list)
    attr_id: str = ''


@dataclass
class SpecState:
    dimensions: list[SpecDimension] = field(default_factory=list)
    active: dict[str, str] = field(default_factory=dict)
    echo_text: str = ''
    echo_complete: bool = True
    price_text: str = ''
    price_label: str = ''
    price_cents: int | None = None
    price_starting: bool = False
    price_range: bool = False
    price_conflict: bool = False
    price_sources: list[dict] = field(default_factory=list)
    quantity: int | None = 1
    quantity_text: str = ''
    package_spec: str = ''
    discount_condition: str = ''
    sku_id: str = ''
    loading: bool = False
    stale: bool = False
    item_match: bool = True
    main_price_present: bool = True
    out_of_stock: bool = False
    no_spec_confirmed: bool = False
    error: str = ''
    raw: dict = field(default_factory=dict)


class SkuPanelAdapter:
    """规格面板适配器接口；测试用桩实现，真机用 OCR/节点适配器实现。"""

    def open_spec_panel(self) -> bool:
        raise NotImplementedError

    def close_panel(self) -> None:
        pass

    def wait_refresh(self, timeout: float = 5.0) -> None:
        pass

    def read_state(self) -> SpecState:
        raise NotImplementedError


def _norm_label(s: str) -> str:
    return re.sub(r'[\s\u3000·•,，。.!！?？:：;；\-_/\\|()（）\[\]【】]+', '', str(s or '')).lower()


def option_clickable(opt: SpecOption) -> bool:
    """缺货角标选项仍可点选（选中后由底部按钮/无货提示判断），纯灰显无角标才跳过。"""
    return bool(getattr(opt, 'enabled', False) or getattr(opt, 'stockout_badge', False))


def _norm_attrs(attrs: Any) -> list[dict]:
    out = []
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except Exception:
            attrs = []
    if isinstance(attrs, dict):
        attrs = [{'name': k, 'value': v} for k, v in attrs.items()]
    for a in attrs or []:
        if isinstance(a, (list, tuple)) and len(a) == 2:
            out.append({'name': str(a[0]), 'value': str(a[1])})
        elif isinstance(a, dict):
            out.append({'name': str(a.get('name') or ''), 'value': str(a.get('value') or '')})
    return [a for a in out if a['name'] and a['value']]


def _attrs_match(state: SpecState, intended: list[tuple[str, str]]) -> bool:
    active = {str(k): str(v) for k, v in (state.active or {}).items()}
    for dim, val in intended:
        if dim not in active:
            return False
        if _norm_label(active[dim]) != _norm_label(val):
            return False
    return True


def classify_price(state: SpecState) -> tuple[str, bool, str]:
    """根据当前稳定状态判断是否可记正式价；返回 (price_status, price_valid, reason)。"""
    if state.price_conflict:
        return PRICE_CONFLICT, False, '多个条件报价/主价区价格冲突，适用口径未确认'
    if state.price_range:
        return PRICE_RANGE, False, '仅显示区间价，未定位完整组合价'
    label = str(state.price_label or '')
    text = str(state.price_text or '')
    if state.price_starting or '起' in label or re.search(r'(?:起|至|[-~～—])\s*$', text):
        return PRICE_STARTING, False, '仅起价/未选定完整组合，不复制上一价'
    if '优惠前' in label or '原价' in label or '划线' in label or (not label and re.search(r'优惠前', text)):
        return PRICE_NO_PRICE, False, '仅有优惠前/参考价，无优惠后主价'
    if not state.main_price_present or state.price_cents is None or not label:
        return PRICE_NO_PRICE, False, '主价区未读到明确标签与金额'
    if state.price_cents <= 0:
        return PRICE_NO_PRICE, False, '金额非正'
    if re.search(r'分期|月供|运费|运费险|合计|推荐|广告|划线', label + text[:40]):
        return PRICE_NO_PRICE, False, '主价区出现分期/运费/推荐/参考口径，不能当商品主价'
    return PRICE_VALID, True, ''


def _stable_read(adapter: SkuPanelAdapter, max_reads: int = 10) -> tuple[SpecState | None, str]:
    last_key = None
    last_state: SpecState | None = None
    for _ in range(max_reads):
        adapter.wait_refresh()
        st = adapter.read_state()
        if not st.item_match:
            return None, '商品上下文不一致（详情/商品ID改变），停止采价'
        if st.error:
            return None, st.error
        if st.loading or st.stale:
            last_key = None
            last_state = None
            continue
        dims_key = tuple((d.name, tuple((o.label, bool(o.enabled), o.state) for o in d.options))
                         for d in (st.dimensions or []))
        key = (
            tuple((str(k), _norm_label(str(v))) for k, v in sorted((st.active or {}).items())),
            _norm_label(st.echo_text), str(st.price_text), str(st.price_label), st.price_cents,
            st.quantity, str(st.package_spec), str(st.discount_condition), str(st.sku_id),
            bool(st.price_starting), bool(st.price_range), bool(st.price_conflict),
            st.echo_complete, dims_key,
        )
        if last_key == key:
            return st, ''
        last_key = key
        last_state = st
    return None, '价格/选中回显未稳定（加载延迟、残留旧价或页面未刷新）'


class SkuRecorder:
    """记录器接口：引擎只通过它落库/取证。"""

    def start_enumeration(self, dimensions: list[SpecDimension], entry_method: str, panel_opened: bool) -> None:
        pass

    def record_state(self, intended: list[tuple[str, str]], state_name: str, path: str,
                     evidence: dict | None = None) -> None:
        pass

    def record_combination(self, intended: list[tuple[str, str]], state: SpecState,
                           price_status: str, price_valid: bool, reason: str,
                           evidence: dict | None = None) -> None:
        pass

    def finish_enumeration(self, status: str, reason: str, dimensions: list[SpecDimension],
                           evidence: dict | None = None) -> None:
        pass


class MemoryRecorder(SkuRecorder):
    """测试/回放用记录器（不落库）。"""

    def __init__(self):
        self.dimensions: list[dict] = []
        self.states: list[dict] = []
        self.combos: list[dict] = []
        self.enumeration: dict = {}

    def start_enumeration(self, dimensions, entry_method, panel_opened):
        self.dimensions = [{'name': d.name, 'options': [
            {'label': o.label, 'enabled': o.enabled, 'state': o.state, 'attr_id': o.attr_id,
             'raw_label': getattr(o, 'raw_label', '') or o.label,
             'stockout_badge': bool(getattr(o, 'stockout_badge', False))}
            for o in d.options]} for d in dimensions]
        self.enumeration = {'entry_method': entry_method, 'panel_opened': panel_opened, 'status': ENUM_RUNNING}

    def record_state(self, intended, state_name, path, evidence=None):
        self.states.append({'attrs': [{'name': k, 'value': v} for k, v in intended],
                            'state': state_name, 'path': path,
                            'evidence': evidence or {}})

    def record_combination(self, intended, state, price_status, price_valid, reason, evidence=None):
        self.combos.append({
            'attrs': [{'name': k, 'value': v} for k, v in intended],
            'attrs_text': '；'.join(f'{k}：{v}' for k, v in intended),
            'selected_echo': state.echo_text, 'price_text': state.price_text,
            'price_label': state.price_label, 'price_cents': state.price_cents,
            'price_status': price_status, 'price_valid': price_valid, 'reason': reason,
            'quantity': state.quantity, 'quantity_text': state.quantity_text,
            'package_spec': state.package_spec, 'discount_condition': state.discount_condition,
            'sku_id': state.sku_id, 'evidence': evidence or {},
        })

    def finish_enumeration(self, status, reason, dimensions, evidence=None):
        if dimensions:
            self.dimensions = [{'name': d.name, 'options': [
                {'label': o.label, 'enabled': o.enabled, 'state': o.state, 'attr_id': o.attr_id,
                 'raw_label': getattr(o, 'raw_label', '') or o.label,
                 'stockout_badge': bool(getattr(o, 'stockout_badge', False))}
                for o in d.options]} for d in dimensions]
        self.enumeration.update({'status': status, 'reason': reason, 'evidence': evidence or {}})


class DBRecorder(SkuRecorder):
    """把引擎事件写入 skuv2 表：每条组合独立提交、幂等、带证据引用。"""

    def __init__(self, db, survey_id: int, task_id: int, *, batch_id: int | None = None,
                 session_key: str = 'session', entry_method: str = '', account_batch: str = '未记录',
                 login_state: str = '未记录', shop: str = '', item_id: str = '',
                 temp_key: str = '', condition_key: str = ''):
        import skuv2
        self.skuv2 = skuv2
        self.db = db
        self.survey_id = survey_id
        self.task_id = task_id
        self.batch_id = batch_id
        self.session_key = session_key
        self.entry_method = entry_method
        self.account_batch = account_batch
        self.login_state = login_state
        self.shop = shop
        self.item_id = item_id
        self.temp_key = temp_key
        self.condition_key = condition_key
        self.enum_id: int | None = None
        self.combination_count = 0
        self.valid_count = 0
        self.states_count = 0
        self.dimensions: list[SpecDimension] = []
        self._started_at = None

    def _evidence(self, source: str, payload: dict, note: str = '') -> int | None:
        try:
            return self.skuv2.insert_raw_evidence(
                self.db, self.survey_id, self.task_id, self.shop, self.item_id, self.temp_key,
                self.batch_id, source, payload, note=note)
        except Exception:
            return None

    def start_enumeration(self, dimensions, entry_method, panel_opened):
        self.dimensions = dimensions
        self.entry_method = entry_method or self.entry_method
        dims_json = [{'name': d.name, 'attr_id': d.attr_id, 'options': [
            {'label': o.label, 'enabled': o.enabled, 'state': o.state, 'attr_id': o.attr_id,
             'raw_label': getattr(o, 'raw_label', '') or o.label,
             'stockout_badge': bool(getattr(o, 'stockout_badge', False))}
            for o in d.options]} for d in dimensions]
        ev_id = self._evidence('sku_panel_dimensions',
                               {'dimensions': dims_json, 'entry_method': self.entry_method,
                                'panel_opened': bool(panel_opened)},
                               '规格面板枚举初始维度（原始证据；不是可售 SKU 数）')
        from core import now_iso
        self._started_at = now_iso()
        self.enum_id = self.skuv2.record_enumeration(
            self.db, self.survey_id, self.task_id, self.batch_id, self.session_key,
            entry_method=self.entry_method, panel_opened=panel_opened, dimensions=dims_json,
            status=ENUM_RUNNING, reason='', evidence_id=ev_id, started_at=self._started_at)

    def record_state(self, intended, state_name, path, evidence=None):
        self.states_count += 1
        ref = ''
        if evidence:
            ev_id = self._evidence('sku_state', {'attrs': [{'name': k, 'value': v} for k, v in intended],
                                                 'state': state_name, 'path': path, 'evidence': evidence},
                                   f'组合状态证据：{path}')
            ref = f'raw_evidence:{ev_id}' if ev_id else ''
        self.skuv2.record_combination_state(
            self.db, self.survey_id, self.task_id, enumeration_id=self.enum_id,
            attrs=[{'name': k, 'value': v} for k, v in intended], state=state_name,
            evidence_ref=ref, note=path)

    def record_combination(self, intended, state, price_status, price_valid, reason, evidence=None):
        self.combination_count += 1
        if price_valid:
            self.valid_count += 1
        attrs = [{'name': k, 'value': v} for k, v in intended]
        ref = ''
        if evidence:
            ev_id = self._evidence('sku_combination', {'attrs': attrs, 'selected_echo': state.echo_text,
                                                       'price_text': state.price_text,
                                                       'price_label': state.price_label,
                                                       'price_cents': state.price_cents,
                                                       'quantity': state.quantity,
                                                       'package_spec': state.package_spec,
                                                       'sku_id': state.sku_id, 'reason': reason,
                                                       'evidence': evidence},
                                   '单组合选中回显与主价区证据')
            ref = f'raw_evidence:{ev_id}' if ev_id else ''
        self.skuv2.record_sku_observation(
            self.db, self.survey_id, self.task_id, batch_id=self.batch_id,
            enumeration_id=self.enum_id, sku_id=state.sku_id, attrs=attrs,
            selected_echo=state.echo_text, quantity=state.quantity,
            quantity_text=state.quantity_text, package_spec=state.package_spec,
            price_text=state.price_text, price_label=state.price_label,
            price_cents=state.price_cents, is_starting=price_status == PRICE_STARTING,
            price_status=price_status, price_valid=price_valid,
            discount_condition=state.discount_condition,
            evidence_ref=ref, account_batch=self.account_batch, login_state=self.login_state,
            condition_key=self.condition_key, notes=reason, source='new_sku_measurement')

    def finish_enumeration(self, status, reason, dimensions, evidence=None):
        if dimensions:
            self.dimensions = dimensions
        dims_json = [{'name': d.name, 'attr_id': d.attr_id, 'options': [
            {'label': o.label, 'enabled': o.enabled, 'state': o.state, 'attr_id': o.attr_id,
             'raw_label': getattr(o, 'raw_label', '') or o.label,
             'stockout_badge': bool(getattr(o, 'stockout_badge', False))}
            for o in d.options]} for d in dimensions]
        ev_id = self._evidence('sku_enumeration_result',
                               {'status': status, 'reason': reason, 'dimensions': dims_json},
                               '枚举结束状态与原因') if evidence is not None else None
        from core import now_iso
        self.skuv2.record_enumeration(
            self.db, self.survey_id, self.task_id, self.batch_id, self.session_key,
            entry_method=self.entry_method, panel_opened=bool(self.enum_id and status != ENUM_PANEL_FAIL),
            dimensions=dims_json, status=status, reason=reason,
            evidence_id=ev_id or None, started_at=self._started_at, finished_at=now_iso())


def _distinct_dims(dims: list[SpecDimension]) -> list[SpecDimension]:
    out: list[SpecDimension] = []
    seen: set[str] = set()
    for d in dims:
        if not d.name or d.name in seen:
            continue
        seen.add(d.name)
        out.append(d)
    return out


def enumerate_sku_panel(adapter: SkuPanelAdapter, recorder: SkuRecorder, *,
                        max_combos: int = 500, max_depth: int = 10,
                        max_reads: int = 10) -> dict:
    """完整遍历规格面板，逐组合取证并记录。返回汇总（状态、组合计数、选项等）。"""
    stats = {'status': ENUM_INCOMPLETE, 'reason': '', 'combos_seen': 0, 'valid_combos': 0,
             'states': 0, 'panel_opened': False, 'entry_method': adapter.__class__.__name__}
    panel_opened = False
    try:
        panel_opened = bool(adapter.open_spec_panel())
    except Exception as exc:  # 面板打开失败不视为单一规格
        stats['status'] = ENUM_PANEL_FAIL
        stats['reason'] = f'无写入规格入口/面板未打开：{type(exc).__name__}: {str(exc)[:120]}'
        recorder.finish_enumeration(ENUM_PANEL_FAIL, stats['reason'], [], {'error': stats['reason']})
        return stats
    stats['panel_opened'] = panel_opened
    if not panel_opened:
        stats['status'] = ENUM_PANEL_FAIL
        stats['reason'] = '未找到明确无写入规格入口或规格面板未打开；未点击加入购物车/购买等按钮'
        recorder.finish_enumeration(ENUM_PANEL_FAIL, stats['reason'], [], {'reason': stats['reason']})
        return stats
    try:
        st, err = _stable_read(adapter, max_reads=max_reads)
        if st is None:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = err
            recorder.finish_enumeration(ENUM_INCOMPLETE, err, [], {'reason': err})
            return stats
        dims = _distinct_dims(st.dimensions)
        recorder.start_enumeration(dims, stats['entry_method'], True)
        no_dims = not dims or all(not d.options for d in dims)
        if st.no_spec_confirmed and no_dims:
            # 无规格单品：必须有页面明确证明唯一可售、数量 1 与合格主价
            price_status, pvalid, reason = classify_price(st)
            reason_parts = []
            if not pvalid:
                reason_parts.append(reason or '主价不合格')
            if st.quantity is None:
                reason_parts.append('数量未确认')
                pvalid = False
            elif st.quantity != 1:
                reason_parts.append(f'数量非1（{st.quantity}）')
                pvalid = False
            if reason_parts:
                if price_status == PRICE_VALID:
                    price_status = PRICE_INCOMPLETE
                reason = '；'.join(x for x in reason_parts if x)
            intended = [('规格', '无规格（页面证明唯一可售单品）')]
            recorder.record_combination(intended, st, price_status, pvalid, reason or '无规格唯一可售单品',
                                        {'no_spec_confirmed': True, **st.raw})
            stats['combos_seen'] = 1
            stats['valid_combos'] = 1 if pvalid else 0
            if pvalid:
                stats['status'] = ENUM_NO_SPEC
                stats['reason'] = ''
            else:
                stats['status'] = ENUM_INCOMPLETE
                stats['reason'] = reason
            recorder.finish_enumeration(stats['status'], stats['reason'], dims,
                                        {'no_spec_confirmed': True})
            return stats
        if no_dims:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = '未读到规格维度，且页面未证明唯一可售单品（面板读取失败不能当单一规格）'
            recorder.finish_enumeration(ENUM_INCOMPLETE, stats['reason'], dims, {'dimensions': []})
            return stats

        visited_nodes: set[tuple] = set()
        bad_price_reasons: list[str] = []
        unresolved_gaps = 0
        hit_limit = False
        context_lost = ''
        seen_dims: dict[str, SpecDimension] = {}

        def merge_dims(dims_in: list[SpecDimension]) -> None:
            """并集记录所有实际读到过的维度/选项（含不同上级条件下才出现的选项）。"""
            for d in dims_in or []:
                cur = seen_dims.get(d.name)
                if cur is None:
                    seen_dims[d.name] = SpecDimension(
                        name=d.name, attr_id=d.attr_id,
                        options=[SpecOption(label=o.label, enabled=o.enabled, state=o.state,
                                            attr_id=o.attr_id, selected=o.selected, raw_label=o.raw_label,
                                            stockout_badge=bool(getattr(o, 'stockout_badge', False)))
                                 for o in d.options])
                else:
                    have = {o.label for o in cur.options}
                    for o in d.options:
                        if o.label not in have:
                            have.add(o.label)
                            cur.options.append(SpecOption(label=o.label, enabled=o.enabled,
                                                          state=o.state, attr_id=o.attr_id,
                                                          selected=o.selected, raw_label=o.raw_label,
                                                          stockout_badge=bool(getattr(o, 'stockout_badge', False))))

        def path_str(intended: list[tuple[str, str]]) -> str:
            return ' > '.join(f'{k}={v}' for k, v in intended) or '(默认)'

        def current_dims(state: SpecState) -> list[SpecDimension]:
            return _distinct_dims(state.dimensions)

        def dim_by_name(state: SpecState, name: str) -> SpecDimension | None:
            for d in state.dimensions:
                if d.name == name:
                    return d
            return None

        def explore(intended: list[tuple[str, str]], state: SpecState, depth: int):
            nonlocal stats, bad_price_reasons, unresolved_gaps, hit_limit, context_lost
            if hit_limit or context_lost:
                return
            if depth > max_depth:
                unresolved_gaps += 1
                recorder.record_state(intended, '枚举不明', path_str(intended) + ' 超过最大层数')
                return
            key = (tuple((k, _norm_label(v)) for k, v in intended),
                   tuple((d.name, tuple(o.label for o in d.options)) for d in state.dimensions))
            if key in visited_nodes:
                return
            visited_nodes.add(key)
            dims_now = current_dims(state)
            merge_dims(state.dimensions)
            selected_names = [k for k, _ in intended]
            if not _attrs_match(state, intended):
                unresolved_gaps += 1
                recorder.record_state(intended, '回显不一致',
                                      path_str(intended) + f'；实际回显={state.echo_text}；上级改变可能重置下级',
                                      state.raw)
                return
            # 找下一个未选择维度
            next_dim = None
            for d in dims_now:
                if d.name not in selected_names:
                    next_dim = d
                    break
            if next_dim is None:
                # 所有当前维度都已选择 → 先判断组合是否显示无货（不当作可售 SKU 报价）
                if getattr(state, 'out_of_stock', False):
                    stats['states'] += 1
                    recorder.record_state(
                        intended, '无货',
                        path_str(intended) + f'；当前组合缺货（底部按钮变为“加入购物车/找相似”或主价区显示无货/到货提醒；{state.price_text[:80]}），不记录价格',
                        {'out_of_stock': True, **state.raw})
                    return
                # 所有当前维度都已选择 → 完整组合
                if stats['combos_seen'] >= max_combos:
                    hit_limit = True
                    return
                stats['combos_seen'] += 1
                price_status, pvalid, reason = classify_price(state)
                qty_ok = True
                if state.quantity != 1:
                    qty_ok = False
                    reason = (reason + '；' if reason else '') + (
                        '数量未确认' if state.quantity is None else f'数量非1（{state.quantity}）')
                if not state.echo_complete:
                    qty_ok = False
                    reason = (reason + '；' if reason else '') + '选中回显不完整'
                if not qty_ok:
                    pvalid = False
                    if price_status == PRICE_VALID:
                        price_status = PRICE_INCOMPLETE
                if not pvalid:
                    bad_price_reasons.append(f'{path_str(intended)}: {reason}')
                else:
                    stats['valid_combos'] += 1
                recorder.record_combination(intended, state, price_status, pvalid, reason,
                                            {'path': path_str(intended), **state.raw})
                return
            # 对未选择维度：记录灰显/无货路径，逐个选择可用项
            dname = next_dim.name
            any_enabled = False
            dims_now_names = [d.name for d in dims_now]
            k_now = dims_now_names.index(dname)
            after_dims = dims_now_names[k_now + 1:]
            options_iter = list(next_dim.options)
            # 真机：面板扫描结束停在底部，最后维度逆序逐项点选可少滚动且在默认/顶部值结束，
            # 便于回到上级切换选项。离线桩不启用，保持原有顺序。
            if getattr(adapter, 'prefer_reverse_last_options', False) and k_now == len(dims_now_names) - 1:
                options_iter.reverse()
            attempt_all = bool(getattr(adapter, 'attempt_all_spec_options', False))
            for opt in options_iter:
                if not option_clickable(opt) and not attempt_all:
                    stname = '无货' if opt.state == '无货' else '灰显禁选'
                    stats['states'] += 1
                    recorder.record_state(intended + [(dname, opt.label)], stname,
                                          path_str(intended + [(dname, opt.label)]) +
                                          f'（当前上级条件下 {dname} 不可选；单次灰显不等于全局缺货）',
                                          {'option_state': opt.state, 'attr_id': opt.attr_id,
                                           'stockout_badge': bool(getattr(opt, 'stockout_badge', False))})
                    continue
                any_enabled = True
                prefix2 = intended + [(dname, opt.label)]
                if state.active.get(dname) and _norm_label(state.active.get(dname, '')) == _norm_label(opt.label):
                    st2 = state
                else:
                    # 真机面板中切换同级选项前，先把更深维度恢复到当前节点回显值，
                    # 避免上一分支停留的深层选择把目标选项灰显（不点击灰显项）。
                    restore = getattr(adapter, 'restore_active_values', None)
                    if callable(restore) and after_dims:
                        targets = {d: st.active.get(d) for d in after_dims
                                   if st.active.get(d)}
                        if targets and not restore(targets):
                            stats['states'] += 1
                            unresolved_gaps += 1
                            recorder.record_state(prefix2, '上级回显恢复失败',
                                                  path_str(prefix2) + '：切换前无法把深层选中恢复到当前节点回显')
                            continue
                    try:
                        adapter.select(dname, opt.label)
                    except Exception as exc:
                        emsg = str(exc)
                        if '灰显/缺货，不点击' in emsg or '不可点' in emsg or '灰显不可点' in emsg:
                            # 适配器点击前复核为真灰显（无缺货角标）或已下架：记为灰显状态，不计枚举缺口
                            stats['states'] += 1
                            recorder.record_state(prefix2, '灰显禁选',
                                                  path_str(prefix2) + f'（点击前复核不可点：{emsg[:80]}）',
                                                  {'option_state': '灰显禁选', 'attr_id': opt.attr_id,
                                                   'stockout_badge': bool(getattr(opt, 'stockout_badge', False))})
                            continue
                        stats['states'] += 1
                        unresolved_gaps += 1
                        recorder.record_state(prefix2, '点击失败',
                                              path_str(prefix2) + f'：{type(exc).__name__}: {emsg[:80]}')
                        continue
                    st2, err2 = _stable_read(adapter, max_reads=max_reads)
                    if st2 is None:
                        stats['states'] += 1
                        unresolved_gaps += 1
                        recorder.record_state(prefix2, '回显未稳定/点击无回显',
                                              path_str(prefix2) + f'：{err2}（不复制上一价格）')
                        continue
                # 选择后重新读取下级可用项（动态联动）；核对回显包含本层与所有上级
                if not _attrs_match(st2, prefix2):
                    stats['states'] += 1
                    if attempt_all and not option_clickable(opt):
                        # 真机尝试点选灰显选项但页面未选中它：按灰显不可选记录（不误报缺口）
                        recorder.record_state(prefix2, '灰显禁选',
                                              path_str(prefix2) + f'（点击后未选中，按灰显禁选处理；回显={st2.echo_text}）',
                                              {'attempted_all': True,
                                               'stockout_badge': bool(getattr(opt, 'stockout_badge', False)),
                                               **st2.raw})
                        continue
                    unresolved_gaps += 1
                    recorder.record_state(prefix2, '点击无回显/回显不一致',
                                          path_str(prefix2) + f'；实际回显={st2.echo_text}',
                                          st2.raw)
                    # 上级变化后重启下级：不记录此组合价格
                    continue
                # 再次核对同一商品/数量 1/无加载；并入本次读到的动态维度/选项
                merge_dims(st2.dimensions)
                explore(prefix2, st2, depth + 1)
                if hit_limit or context_lost:
                    return
            if not any_enabled:
                # 此上级组合下无可选下级；记录路径（不等于全局缺货）
                stats['states'] += 1
                recorder.record_state(intended, '不可组合', path_str(intended) + '：当前条件下下级无可用选项')
            return

        merge_dims(st.dimensions)
        explore([], st, 0)
        dims_final = _distinct_dims(list(seen_dims.values())) or _distinct_dims(st.dimensions)
        if context_lost:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = context_lost
        elif hit_limit:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = f'达到本次枚举上限 max_combos={max_combos}，已保留已测组合，未完成不报成功'
        elif bad_price_reasons:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = f'{len(bad_price_reasons)} 个组合无合格主价：' + '；'.join(bad_price_reasons[:4])
        elif unresolved_gaps:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = f'存在 {unresolved_gaps} 个点击无回显/回显不一致/未稳定路径，不能认定完整'
        elif stats['valid_combos'] == 0 and stats['states'] == 0:
            stats['status'] = ENUM_INCOMPLETE
            stats['reason'] = '未发现可售组合或灰显/无货证据不足'
        elif stats['valid_combos'] == 0:
            stats['status'] = ENUM_COMPLETE
            stats['reason'] = '完整枚举后无可售组合（已记录灰显/无货条件路径）'
        else:
            stats['status'] = ENUM_COMPLETE
            stats['reason'] = ''
        stats['status'] = stats['status']
        recorder.finish_enumeration(stats['status'], stats['reason'], dims_final,
                                    {'combos_seen': stats['combos_seen'],
                                     'valid_combos': stats['valid_combos'],
                                     'states': stats['states']})
        return stats
    except Exception as exc:
        stats['status'] = ENUM_INCOMPLETE
        stats['reason'] = f'枚举异常：{type(exc).__name__}: {str(exc)[:160]}'
        recorder.finish_enumeration(stats['status'], stats['reason'], [], {'error': stats['reason']})
        raise
    finally:
        try:
            adapter.close_panel()
        except Exception:
            pass


def options_from_dimensions(dimensions: list[SpecDimension]) -> list[str]:
    out: list[str] = []
    for d in dimensions:
        for o in d.options:
            item = f'{d.name}：{o.label}'
            if item not in out:
                out.append(item)
    return out
