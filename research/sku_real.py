"""真机 OCR 规格面板适配器（ADB + uiautomator/截图 OCR + 本地像素）。

本阶段仅离线开发/回归；以下真机行为标记为待 M0.2-B 验证：
- 固定布局假设：1080×2400 竖屏；其它分辨率/布局直接拒绝（不伪装通用适配）。
- “已选”回显真实文案格式与是否始终存在；规格面板真实滚动区域。
- 价格刷新时是否出现“加载中/刷新中”等可观察信号；无信号且价格未变时拒绝采信。
- 可售状态判定（有货/现货/缺货/到货提醒/找相似/底部按钮）的真实文案与像素灰显。
安全边界：
- 只点击规格区（布局比例带 900..2140/2400）内由 OCR 元素定位的选项；
  绝不点击底部操作区/加入购物车/找相似/购买/结算。
- 默认只接受明确的“选择规格/已选”入口；“加入购物车”兜底必须由 Owner 确认无写入后
  通过显式开关启用（默认关闭），启用时记录 entry_method；若未确认面板出现即停止。
"""
from __future__ import annotations

import re
import time
from io import BytesIO

import human
from . import parsing, sku, util

SPEC_ENTRY_RE = re.compile(r'^(?:选择规格|选择颜色|选择尺码|已选(?:\s*[:：]|\s)\S.*)$')
CART_ENTRY_RE = re.compile(r'^加入购物车$')
FORBIDDEN_ENTRY_RE = re.compile(r'领券购买|立即购买|结算|确认订单|提交订单|支付|去结算|领券')

# ---------------------------------------------------------------------------
# 布局假设（仅 1080×2400 竖屏淘宝 App；待 M0.2-B 真机确认）
# 像素区域均由下列比例带/布局档案导出，不宣称通用多设备适配。
# ---------------------------------------------------------------------------
LAYOUT_PROFILE = {
    'name': 'taobao_sku_panel_1080x2400',
    'width': 1080,
    'height': 2400,
    'panel_y': (900, 2140),
    'price_y': (430, 840),
    'stock_y': (700, 840),
    'action_y_min': 2100,
    'region': (0, 430, 1080, 2150),
    'qty_crop': (330, 640, 500, 830),
}
LAYOUT_WIDTH, LAYOUT_HEIGHT = LAYOUT_PROFILE['width'], LAYOUT_PROFILE['height']
PANEL_TOP, PANEL_BOTTOM = LAYOUT_PROFILE['panel_y']
PANEL_BAND = (PANEL_TOP / LAYOUT_HEIGHT, PANEL_BOTTOM / LAYOUT_HEIGHT)
PRICE_BAND = (LAYOUT_PROFILE['price_y'][0] / LAYOUT_HEIGHT, LAYOUT_PROFILE['price_y'][1] / LAYOUT_HEIGHT)
STOCK_BAND = (LAYOUT_PROFILE['stock_y'][0] / LAYOUT_HEIGHT, LAYOUT_PROFILE['stock_y'][1] / LAYOUT_HEIGHT)
ACTION_MIN_RATIO = LAYOUT_PROFILE['action_y_min'] / LAYOUT_HEIGHT
QTY_CROP_RATIO = (
    LAYOUT_PROFILE['qty_crop'][0] / LAYOUT_WIDTH,
    LAYOUT_PROFILE['qty_crop'][1] / LAYOUT_HEIGHT,
    LAYOUT_PROFILE['qty_crop'][2] / LAYOUT_WIDTH,
    LAYOUT_PROFILE['qty_crop'][3] / LAYOUT_HEIGHT,
)
REGION_BOUNDS = LAYOUT_PROFILE['region']
SCROLL_UP = (540, 1000, 540, 1850)
SCROLL_DOWN = (540, 1850, 540, 1000)

LOADING_RE = re.compile(r'加载中|正在加载|刷新中|loading', re.I)
PRICE_LINE_RE = re.compile(r'优惠后|补贴后|券后|到手|活动|预估|优惠前|¥|￥|销售价|售价')
STOCK_LINE_RE = re.compile(r'有货|无货|到货提醒|限购|缺货|现货|库存|仅剩|剩余|已售罄|售罄|已下架|暂不销售')
PROMO_LINE_RE = re.compile(r'立减|满\s*\d+\s*减|优惠券|补贴|折扣|淘金币|红包')
ACTION_LINE_RE = re.compile(r'加入购物车|找相似|领券购买|立即购买|结算|缺货|到货提醒')
SHORTAGE_RE = re.compile(r'缺货|无货|到货提醒|已售罄|售罄|已下架|暂不销售|库存不足|不支持配送')
IN_STOCK_RE = re.compile(r'(?<!没)有货|现货|库存紧张|仅剩\s*\d*\s*件|剩余\s*\d+\s*件|库存\s*\d+\s*件|少量库存')
BUY_ACTION_RE = re.compile(r'加入购物车|立即购买|领券购买')


def find_spec_entry(ui, *, allow_cart_fallback: bool = False):
    """返回 (center, label, entry_method) 或 (None, '', '')。"""
    best = None
    cart = None
    for n in getattr(ui, 'taobao', []):
        if not getattr(n, 'bounds', None):
            continue
        for raw in (getattr(n, 'text', ''), getattr(n, 'desc', '')):
            line = util.compact(raw)
            if not line or len(line) > 60:
                continue
            if FORBIDDEN_ENTRY_RE.search(line):
                continue
            center = n.center()
            if not center:
                continue
            if SPEC_ENTRY_RE.match(line):
                score = 3 if line.startswith(('选择规格', '选择颜色', '选择尺码')) else 2
                if best is None or score > best[0]:
                    best = (score, center, line, 'spec_entry')
            elif CART_ENTRY_RE.match(line):
                if cart is None:
                    cart = (1, center, line, 'cart_fallback')
    if best:
        return best[1], best[2], best[3]
    if allow_cart_fallback and cart:
        return cart[1], cart[2], cart[3]
    return None, '', ''


def _open_image(png: bytes | None):
    if not png:
        return None
    try:
        from PIL import Image
        return Image.open(BytesIO(png)).convert('RGB')
    except Exception:
        return None


def _pixel_state(image, bbox) -> dict:
    out = {'selected': False, 'enabled': True}
    if image is None or not bbox:
        return out
    try:
        import panel_ocr
        return panel_ocr._bbox_pixel_class(image, tuple(bbox))
    except Exception:
        return out


def layout_error(res) -> str:
    """严格校验布局档案：仅支持 1080×2400；其它分辨率拒绝继续判定。"""
    w = int(getattr(res, 'width', 0) or 0)
    h = int(getattr(res, 'height', 0) or 0)
    if (w, h) != (LAYOUT_WIDTH, LAYOUT_HEIGHT):
        return (f'设备分辨率/布局不符：{w}x{h}；本适配器仅支持 {LAYOUT_WIDTH}x{LAYOUT_HEIGHT} '
                f'固定布局假设（{LAYOUT_PROFILE["name"]}，待真机验证）')
    return ''


def _in_band(cy: float, height: int, band: tuple[float, float]) -> bool:
    if not height:
        return False
    return band[0] * height <= cy <= band[1] * height


def _joined(lines) -> str:
    return ''.join(util.compact(ln.text) for ln in (lines or []))


def _panel_lines(lines, height: int) -> list:
    out = []
    for ln in lines or []:
        c = util.compact(ln.text)
        if not c or LOADING_RE.search(c) or c.startswith('已选'):
            continue
        if _in_band(ln.cy, height, PANEL_BAND):
            out.append(ln)
    return out


def _extract_regions(lines, height: int) -> tuple[list[str], list[str], list[str], list[str]]:
    """按布局比例带提取主价/库存/优惠/底部动作 OCR 原文（不依赖单个固定像素点）。"""
    price_lines: list[str] = []
    stock_lines: list[str] = []
    promo_lines: list[str] = []
    action_lines: list[str] = []
    for ln in lines or []:
        c = util.compact(ln.text)
        if not c:
            continue
        cy = ln.cy
        if _in_band(cy, height, PRICE_BAND) and PRICE_LINE_RE.search(c):
            price_lines.append(c)
        if _in_band(cy, height, STOCK_BAND) and STOCK_LINE_RE.search(c):
            stock_lines.append(c)
        if _in_band(cy, height, PRICE_BAND) and PROMO_LINE_RE.search(c):
            promo_lines.append(c)
        if height and cy >= ACTION_MIN_RATIO * height and ACTION_LINE_RE.search(c):
            action_lines.append(c)
    return price_lines, stock_lines, promo_lines, action_lines


def _region_sig(price_lines, stock_lines, promo_lines, action_lines) -> tuple:
    return (tuple(sorted(price_lines)), tuple(sorted(stock_lines)),
            tuple(sorted(promo_lines)), tuple(sorted(action_lines)))


def analyze_stock_state(lines, action_lines) -> dict:
    """区分可售 / 不可售 / 状态未知。

    - 出现缺货/无货/到货提醒/售罄/下架等明确不可售文案，或仅出现“找相似”而无购买动作 → out_of_stock。
    - 出现明确在售文案（有货/现货/库存紧张/仅剩…）或底部存在可购买动作且无“找相似” → in_stock。
    - 其余（包括“没有读到缺货文案”但没有任何正面在售证据）→ unknown。
    状态未知不会被当作有效可售价格；真实文案与按钮灰态待 M0.2-B 真机验证。
    """
    shortage: list[str] = []
    in_stock: list[str] = []
    for ln in lines or []:
        c = util.compact(ln.text)
        if not c or len(c) > 48:
            continue
        if SHORTAGE_RE.search(c):
            if c not in shortage:
                shortage.append(c)
        elif IN_STOCK_RE.search(c) and len(c) <= 24:
            if c not in in_stock:
                in_stock.append(c)
    acts = list(action_lines or [])
    has_buy = any(BUY_ACTION_RE.search(x) for x in acts)
    has_similar = any('找相似' in x for x in acts)
    if shortage or (has_similar and not has_buy):
        state = 'out_of_stock'
    elif in_stock or (has_buy and not has_similar):
        state = 'in_stock'
    else:
        state = 'unknown'
    return {'state': state, 'shortage_texts': shortage[:5], 'in_stock_texts': in_stock[:5],
            'has_buy_action': has_buy, 'has_similar': has_similar}


class RealSkuPanelAdapter(sku.SkuPanelAdapter):
    def __init__(self, device, detail_ui, shop: dict, item_id: str, *,
                 allow_cart_fallback: bool = False):
        self.device = device
        self.detail_ui = detail_ui
        self.shop = shop
        self.item_id = str(item_id)
        self.allow_cart_fallback = allow_cart_fallback
        self.entry_method = 'unconfirmed'
        self._entry = None
        self._entry_label = ''
        self.opened = False
        self._dims: list[sku.SpecDimension] = []
        self._expected: dict[str, int] = {}
        self._issues: list[dict] = []
        self._noise: list[dict] = []
        self._raw_events: list[dict] = []
        self._last_res = None
        self._last_state: sku.SpecState | None = None
        self._region_bounds = REGION_BOUNDS
        self._at_panel_top = False
        # 刷新确认状态（fail-closed：未确认前返回 stale/refresh_confirmed=False）
        self._initial_pending = True
        self._pending_select: tuple[str, str] | None = None
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig: tuple | None = None

    @property
    def blocked(self) -> bool:
        return bool(getattr(self.device, 'blocked', False))

    # ------------------------------------------------------------------ 上下文/布局
    def _context_status(self, info: dict | None = None) -> tuple[bool, str, dict]:
        info = info if info is not None else (self.device.act_info() or {})
        short = str(info.get('short') or '')
        from .device import is_verify_activity
        if is_verify_activity(short):
            from ui import AccessBlocked
            raise AccessBlocked('安全验证页面：' + short)
        if short != 'TTDetailActivity':
            return False, f'当前不在商品详情页：{short or "未知"}', info
        intent = parsing.parse_detail_intent(str(info.get('intent') or ''))
        page_id = str(intent.get('item_id') or '')
        if not page_id:
            return False, '详情页 Intent 缺少商品ID，无法确认商品上下文', info
        if page_id != self.item_id:
            return False, f'详情页商品ID({page_id})与当前任务({self.item_id})不一致', info
        return True, '', info

    def _check_context(self) -> dict:
        ok, reason, info = self._context_status()
        if not ok:
            raise ValueError(reason)
        return info

    def _loading(self, res) -> bool:
        return bool(LOADING_RE.search(_joined(getattr(res, 'lines', None) or [])))

    def _note_loading(self, res) -> bool:
        loading = self._loading(res)
        if loading and (self._initial_pending or self._pending_select is not None):
            self._refresh_seen_loading = True
        return loading

    # ------------------------------------------------------------------ 入口/清点
    def open_spec_panel(self) -> bool:
        if self.opened:
            return True
        center, label, method = find_spec_entry(
            self.detail_ui, allow_cart_fallback=self.allow_cart_fallback)
        if not center:
            self.entry_method = 'unconfirmed'
            return False
        self._entry = center
        self._entry_label = label
        self.entry_method = method
        self._check_context()
        self.device.tap(center[0], center[1])
        human.pause(0.95, 1.55)
        res = self.device.capture_ocr()
        self._last_res = res
        err = layout_error(res)
        if err:
            raise ValueError(err)
        if not self._panel_visible(res):
            return False
        self.opened = True
        self._at_panel_top = False
        self._initial_pending = True
        self._pending_select = None
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig = None
        self._note_loading(res)
        self._scroll_to_top(initial_res=res)
        return True

    @staticmethod
    def _panel_visible(res) -> bool:
        if any(parsing.parse_dim_header(ln.text) for ln in (getattr(res, 'lines', None) or [])):
            return True
        joined = _joined(getattr(res, 'lines', None) or [])
        return bool(re.search(r'店铺优惠后|优惠后|优惠前|预估|到手价', joined) and
                    re.search(r'颜色|尺码|款式|规格', joined))

    def _scroll_to_top(self, initial_res=None) -> None:
        res = initial_res
        prev = None
        self._at_panel_top = False
        for _ in range(8):
            if res is None:
                res = self.device.capture_ocr()
            self._last_res = res
            err = layout_error(res)
            if err:
                raise ValueError(err)
            loading = self._note_loading(res)
            lines = res.lines or []
            if any(parsing.parse_dim_header(ln.text) for ln in lines):
                self._at_panel_top = True
                return
            if loading:
                human.pause(0.3, 0.6)
                res = None
                continue
            sig = res.signature()
            if sig == prev:
                self._at_panel_top = True
                return
            prev = sig
            self.device.swipe(*SCROLL_UP)
            human.pause(0.35, 0.75)
            res = None

    def inventory(self) -> sku.Inventory:
        if not self._at_panel_top:
            self._scroll_to_top()
        res = self._last_res if self._at_panel_top else None
        dims: dict[str, dict] = {}
        order: list[str] = []
        expected: dict[str, int] = {}
        issues: list[dict] = []
        noise: list[dict] = []
        raw_events: list[dict] = []
        current_dim = ''
        prev_sig = None
        empty = 0
        last_res = res
        for _ in range(12):
            if res is None:
                res = self.device.capture_ocr()
            self._last_res = res
            last_res = res
            err = layout_error(res)
            if err:
                return sku.Inventory(dimensions=[], expected_counts={},
                                     issues=[{'code': 'unsupported_layout', 'detail': err}],
                                     noise_rejected=[], raw_events=[], raw={'layout_error': err})
            self._note_loading(res)
            panel_lines = _panel_lines(res.lines or [], int(res.height or 0))
            parsed = parsing.parse_panel_inventory(panel_lines, current_dim=current_dim)
            current_dim = parsed.get('current_dim') or current_dim
            for d in parsed['dimensions']:
                name = d['name']
                if name not in dims:
                    dims[name] = {}
                    order.append(name)
                for o in d['options']:
                    key = util.norm_label(o['label'])
                    rec = dims[name].get(key)
                    if rec is None:
                        dims[name][key] = {'label': o['label'],
                                           'raw_labels': [o.get('raw_label') or o['label']]}
                    elif o.get('raw_label') and o['raw_label'] not in rec['raw_labels']:
                        rec['raw_labels'].append(o['raw_label'])
            for k, v in (parsed.get('expected_counts') or {}).items():
                if k in expected and expected[k] != v:
                    issues.append({'code': 'count_conflict', 'dim': k,
                                   'detail': f'维度计数冲突 {expected[k]} vs {v}'})
                expected[k] = v
            issues.extend(parsed.get('issues') or [])
            noise.extend(parsed.get('noise_rejected') or [])
            raw_events.extend(parsed.get('raw_events') or [])
            opts_here = len(parsed.get('dimensions') or [])
            # 进度签名只取规格面板区域行（忽略加载文案/价格区），避免加载消失被误判为新内容
            sig = '\x1f'.join(f'{util.compact(ln.text)}@{ln.x},{ln.y}'
                               for ln in sorted(panel_lines, key=lambda n: (n.y, n.x)))
            empty = empty + 1 if opts_here == 0 else 0
            if (prev_sig is not None and sig == prev_sig) or empty >= 2:
                break
            prev_sig = sig
            self.device.swipe(*SCROLL_DOWN)
            human.pause(0.35, 0.75)
            res = None
        self._at_panel_top = False
        out_dims: list[sku.SpecDimension] = []
        for name in order:
            opts = [sku.SpecOption(label=v['label'], raw_label=v['raw_labels'][0],
                                   enabled=True, state='可选')
                    for v in dims[name].values()]
            out_dims.append(sku.SpecDimension(name=name, options=opts,
                                              expected_count=expected.get(name)))
        self._dims = out_dims
        self._expected = expected
        self._issues = issues
        self._noise = noise
        self._raw_events = raw_events
        return sku.Inventory(dimensions=out_dims, expected_counts=expected, issues=issues,
                             noise_rejected=noise, raw_events=raw_events[:200],
                             no_spec_confirmed=False,
                             raw={'panel_ocr_lines': len(getattr(last_res, 'lines', []) or []),
                                  'layout': LAYOUT_PROFILE['name']})

    def wait_refresh(self, timeout: float = 5.0) -> None:
        human.pause(0.15, 0.35)

    def _quantity_one(self, image, width: int, height: int) -> int | None:
        if image is None:
            return None
        try:
            w, h = image.size
            r0, r1, r2, r3 = QTY_CROP_RATIO
            crop = image.crop((int(w * r0), int(h * r1), int(w * r2), int(h * r3)))
            getter = getattr(crop, 'get_flattened_data', None)
            px = list(getter() if callable(getter) else crop.getdata())
            cw = crop.width
            xs, ys = [], []
            for idx, (r, g, b) in enumerate(px):
                if r < 110 and g < 110 and b < 110:
                    xs.append(idx % cw)
                    ys.append(idx // cw)
            if len(xs) < 20:
                return None
            bw = max(xs) - min(xs) + 1
            bh = max(ys) - min(ys) + 1
            if 20 <= bh <= 130 and bw <= max(12, int(bh * 0.55)):
                return 1
        except Exception:
            return None
        return None

    # ------------------------------------------------------------------ 状态读取
    def read_state(self) -> sku.SpecState:
        ok, reason, info = self._context_status()
        if not ok:
            return sku.SpecState(item_match=False, error=reason, stock_state='unknown',
                                 refresh_confirmed=False,
                                 raw={'context_error': reason,
                                      'activity': str(info.get('short') or '')})
        res = self.device.capture_ocr()
        self._last_res = res
        err = layout_error(res)
        if err:
            return sku.SpecState(item_match=True, error=err, stock_state='unknown',
                                 refresh_confirmed=False, raw={'layout_error': err})
        loading = self._note_loading(res)
        image = _open_image(getattr(res, 'image_png', b''))
        lines = res.lines or []
        height = int(res.height or 0)

        # 1) 选中状态：高亮像素候选 + 严格“已选”回显；多候选/文字与像素冲突不确认
        parsed = parsing.parse_panel_inventory(_panel_lines(lines, height))
        canonical_by_dim = {d.name: {util.norm_label(o.label): o for o in d.options}
                            for d in self._dims}
        pixel_candidates: dict[str, list[tuple[str, dict]]] = {}
        for d in parsed.get('dimensions') or []:
            name = d['name']
            canon_map = canonical_by_dim.get(name)
            if not canon_map:
                continue
            for o in d['options']:
                canon = canon_map.get(util.norm_label(o['label']))
                if canon is None:
                    continue
                cls = _pixel_state(image, o.get('bbox'))
                if cls.get('selected'):
                    bucket = pixel_candidates.setdefault(name, [])
                    if all(util.norm_label(x[0]) != util.norm_label(canon.label) for x in bucket):
                        bucket.append((canon.label, {
                            'bbox': o.get('bbox'),
                            'pixels': {k: round(float(cls.get(k, 0)), 3)
                                       for k in ('orange', 'dark', 'gray')}}))
        selection_problems: list[dict] = []
        pixel_active: dict[str, str] = {}
        pixel_evidence: dict[str, dict] = {}
        pixel_conflict_dims: set[str] = set()
        for name, cands in pixel_candidates.items():
            if len(cands) == 1:
                pixel_active[name] = cands[0][0]
                pixel_evidence[name] = cands[0][1]
            else:
                pixel_conflict_dims.add(name)
                selection_problems.append({'code': 'pixel_multiple_selected', 'dim': name,
                                           'values': [c[0] for c in cands]})
        echo_dims = [(d.name, [o.label for o in d.options]) for d in self._dims]
        echo_parsed = parsing.parse_echo_selection(lines, echo_dims)
        selection_problems.extend(echo_parsed.get('problems') or [])
        echo_active = echo_parsed.get('active') or {}
        active: dict[str, str] = {}
        sel_evidence: list[dict] = []
        for d in self._dims:
            name = d.name
            if name in pixel_conflict_dims:
                continue
            pv = pixel_active.get(name)
            ev = echo_active.get(name)
            if pv and ev and util.norm_label(pv) != util.norm_label(ev):
                selection_problems.append({'code': 'pixel_echo_conflict', 'dim': name,
                                           'pixel': pv, 'echo': ev})
                continue
            val = pv or ev
            if not val:
                continue
            active[name] = val
            if pv:
                info_px = pixel_evidence[name]
                sel_evidence.append({'dim': name, 'value': val, 'source': 'highlight_pixel',
                                     'selected': True, 'bbox': info_px['bbox'],
                                     'pixels': info_px['pixels']})
            else:
                sel_evidence.append({'dim': name, 'value': val, 'source': 'echo_text',
                                     'selected': True,
                                     'raw': str(echo_parsed.get('echo_text') or '')[:160]})
        conflict_codes = {'pixel_multiple_selected', 'pixel_echo_conflict',
                          'conflicting_echo_value', 'ambiguous_echo_token',
                          'dimension_value_mismatch', 'unknown_echo_token',
                          'multiple_echo_lines', 'dimension_without_value'}
        has_selection_conflict = any(p.get('code') in conflict_codes for p in selection_problems)
        selection_all_confirmed = (bool(self._dims) and len(active) == len(self._dims)
                                   and not has_selection_conflict)
        echo_text = str(echo_parsed.get('echo_text') or '')

        # 2) 主价/库存/优惠/底部动作
        price_lines, stock_lines, promo_lines, action_lines = _extract_regions(lines, height)
        entries = util.extract_price_entries(price_lines)
        nonpre = [e for e in entries if e.get('price_type') in ('discount', 'normal')]
        main = util.candidate_main_price(entries)
        price_label, price_cents, ptype = '', None, ''
        price_text = ' '.join(price_lines)[:200]
        conflict = len({(e['label'], e['cents']) for e in nonpre}) > 1
        starting = range_ = False
        if main:
            price_label = main['label']
            price_cents = int(main['cents'])
            ptype = main['price_type']
            starting = bool(main.get('starting')
                            or re.search(r'[¥￥]\s*\d+(?:\.\d+)?\s*起', price_text))
            range_ = bool(main.get('range')
                          or re.search(r'[¥￥]\s*[\d.]+\s*(?:至|[-~～—])\s*[¥￥]?\s*[\d.]+', price_text))
        elif entries:
            pre = entries[0]
            price_label = pre['label']
            price_cents = int(pre['cents'])
            ptype = pre.get('price_type') or 'pre'
        else:
            m = re.search(r'^[¥￥]\s*(\d{1,7}(?:\.\d{1,2})?)$', price_text)
            if m and not re.search(r'优惠前|原价|划线', price_text):
                price_label = '销售价'
                price_cents = round(float(m.group(1)) * 100)
                ptype = 'normal'
        stock = analyze_stock_state(lines, action_lines)
        stock_state = stock['state']
        out_of_stock = stock_state == 'out_of_stock'
        if out_of_stock:
            price_label, price_cents, ptype = '', None, ''
        action_text = '；'.join(action_lines)[:160]
        has_similar = bool(stock.get('has_similar'))

        # 3) 数量（OCR 文案或像素字形，来自同一帧截图）
        joined = _joined(lines)
        qty: int | None = None
        mq = re.search(r'数量\s*[:：]?\s*(\d+)', joined)
        if mq:
            qty = int(mq.group(1))
        if qty is None:
            qty = self._quantity_one(image, res.width, res.height)

        # 4) 刷新完成确认：同价也可确认（要求观察到加载周期或主价/库存区域变化，且选中态已对应目标）
        condition_text = '；'.join(promo_lines)[:200]
        cur_sig = _region_sig(price_lines, stock_lines, promo_lines, action_lines)
        refresh_confirmed = False
        refresh_source = ''
        if loading:
            refresh_confirmed = False
        else:
            if self._pending_select is not None:
                dim_t, val_t = self._pending_select
                target_ok = (not has_selection_conflict
                             and util.norm_label(active.get(dim_t, '')) == util.norm_label(val_t))
                price_changed = (self._pre_select_sig is not None
                                 and cur_sig != self._pre_select_sig)
                if target_ok and (self._refresh_seen_loading or price_changed):
                    self._refresh_confirmed = True
                    self._refresh_source = ('loading_cycle' if self._refresh_seen_loading
                                            else 'price_changed')
                    self._pending_select = None
                    self._pre_select_sig = None
                    self._refresh_seen_loading = False
                else:
                    self._refresh_confirmed = False
                    self._refresh_source = ''
            elif self._initial_pending:
                if self._refresh_seen_loading:
                    self._refresh_confirmed = True
                    self._refresh_source = 'loading_cycle'
                    self._initial_pending = False
                    self._refresh_seen_loading = False
                else:
                    self._refresh_confirmed = False
                    self._refresh_source = ''
            if self._refresh_confirmed:
                refresh_confirmed = True
                refresh_source = self._refresh_source
        pending_unconfirmed = ((self._pending_select is not None or self._initial_pending)
                               and not refresh_confirmed)
        stale_flag = bool(pending_unconfirmed and not loading)
        echo_summary = '；'.join(f'{d.name}={active[d.name]}' for d in self._dims if d.name in active)
        echo_complete = bool(selection_all_confirmed)
        raw = {
            'ocr_lines': len(lines), 'price_text': price_text,
            'stock_text': '；'.join(stock_lines)[:120],
            'stock_state': stock_state, 'stock_evidence': stock,
            'action_text': action_text, 'has_similar': has_similar,
            'echo_line': echo_text, 'echo_summary': echo_summary,
            'echo_parsed': {'active': echo_active,
                            'complete': bool(echo_parsed.get('complete', False)),
                            'problems': echo_parsed.get('problems', []),
                            'found': bool(echo_parsed.get('found', False))},
            'selection_problems': selection_problems,
            'selection_confirmed': selection_all_confirmed, 'active': dict(active),
            'refresh_confirmed': refresh_confirmed, 'refresh_source': refresh_source,
            'refresh_pending': pending_unconfirmed, 'loading': loading,
            'layout': LAYOUT_PROFILE['name'], 'selected_source': 'highlight_pixel+strict_echo',
            'entry_method': self.entry_method, 'entry_label': self._entry_label,
            'condition_text': condition_text, 'condition_observed': bool(condition_text),
            'quantity_source': 'ocr' if mq else 'pixel_glyph',
        }
        st = sku.SpecState(
            dimensions=[sku.SpecDimension(d.name, [sku.SpecOption(
                label=o.label, enabled=o.enabled, state=o.state,
                selected=(active.get(d.name) == o.label),
                raw_label=o.raw_label, stockout_badge=o.stockout_badge) for o in d.options],
                d.expected_count) for d in self._dims],
            active=active, echo_text=echo_text or echo_summary, echo_complete=echo_complete,
            selection_evidence=sel_evidence, price_text=price_text,
            price_label=price_label, price_cents=price_cents, price_type=ptype,
            price_starting=starting, price_range=range_, price_conflict=conflict,
            main_price_present=bool(price_lines) and not out_of_stock,
            quantity=qty, quantity_text=('数量 ' + str(qty)) if qty is not None else '数量未识别',
            package_spec=active.get('包规') or active.get('套装') or '',
            condition_text=condition_text, condition_observed=bool(condition_text),
            sku_id='', loading=loading, stale=stale_flag,
            refresh_confirmed=refresh_confirmed, refresh_source=refresh_source,
            stock_state=stock_state, item_match=True,
            out_of_stock=out_of_stock, no_spec_confirmed=False, raw=raw)
        self._last_state = st
        return st

    # ------------------------------------------------------------------ 选择/关闭/截图
    def _locate_option(self, res, dim: str, target_norm: str) -> tuple[int, int] | None:
        parsed = parsing.parse_panel_inventory(
            _panel_lines(res.lines or [], int(res.height or 0)))
        for d in parsed.get('dimensions') or []:
            if d['name'] != dim:
                continue
            for o in d['options']:
                if util.norm_label(o['label']) != target_norm:
                    continue
                c = o.get('center')
                if not c and o.get('bbox'):
                    b = o['bbox']
                    c = [(int(b[0]) + int(b[2])) // 2, (int(b[1]) + int(b[3])) // 2]
                if c:
                    return int(c[0]), int(c[1])
        return None

    def select(self, dim: str, value: str) -> None:
        self._check_context()
        target = util.norm_label(value)
        # 复用最近一次状态读取的 OCR；仅当选项不在当前画面时才重新截图/滚动
        res = self._last_res
        if res is not None and self._loading(res):
            res = None
        need_capture = res is None
        found = None
        for attempt in range(8):
            if need_capture:
                res = self.device.capture_ocr()
                self._last_res = res
                self._note_loading(res)
            err = layout_error(res)
            if err:
                raise ValueError(err)
            if self._loading(res):
                # 加载中不点击任何选项，等待后重试
                human.pause(0.3, 0.6)
                need_capture = True
                res = None
                continue
            self._check_context()
            found = self._locate_option(res, dim, target)
            if found is not None:
                break
            self.device.swipe(*(SCROLL_DOWN if attempt % 2 == 0 else SCROLL_UP))
            human.pause(0.35, 0.75)
            need_capture = True
            res = None
        if found is None or res is None:
            raise ValueError(f'规格面板未定位选项：{dim}={value}')
        cx, cy = found
        height = int(res.height or 0)
        if not _in_band(cy, height, PANEL_BAND):
            raise ValueError('拒绝点击规格区外/底部操作区')
        price_lines, stock_lines, promo_lines, action_lines = _extract_regions(
            res.lines or [], height)
        pre_sig = _region_sig(price_lines, stock_lines, promo_lines, action_lines)
        self._check_context()
        self.device.tap(cx, cy)
        human.pause(0.35, 0.75)
        self._pending_select = (dim, value)
        self._initial_pending = False
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig = pre_sig
        self._last_res = None  # 画面已变化，下次必须重新读取

    def close_panel(self) -> None:
        if self.opened:
            self.device.back()
            human.pause(0.4, 0.85)
            self.opened = False

    def capture_region_png(self, kind: str):
        info = self._check_context()
        if info.get('short') != 'TTDetailActivity':
            return None
        return self.device.capture_region_png(kind, self._region_bounds)

    def region_info(self, kind: str) -> dict:
        x1, y1, x2, y2 = self._region_bounds
        return {'type': kind, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2,
                'layout': LAYOUT_PROFILE['name']}
