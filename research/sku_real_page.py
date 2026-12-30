"""真机规格面板适配器（基于 2026-12-24 小米 12S / 淘宝 10.58.20 真机页面证据）。

与旧的 `sku_real.py`（M0.2-A 离线假设版）并存：本模块是按真机页面事实重写并接入
`research.runner` 的生产适配器。

真机事实（M0.2-B 实测，见 M0.2-B-RESULT.md）：
- 详情页通过底部“加入购物车”可打开 SKU 面板（只弹面板，不写入加购；Owner 已确认；
  面板内底部“加入购物车/找相似/领券购买”按钮从不点击）。
- 面板固定头部 y≈520..830：主价“店铺优惠后¥299 优惠前¥379”、数量“− 1 +”、
  库存“（限购10件）有货 / 即将售罄 / 无货 / 到货提醒”；无货时主价变“预估¥379”，
  底部动作区出现“找相似”。
- 规格区 y≈860..2190，默认双列大图卡片；点击右上“列表”切换紧凑列表模式后，
  选项按行排列、OCR 可稳定读取；选中态为橙色边框/文字（无“已选”文字回显）。
- 灰色卡片右上角带“缺货”角标；灰色“区别概览”卡片不是规格选项（噪声拒绝，
  但会占用标题计数，例如“颜色（15）”= 14 个颜色 + 1 张区别概览卡）。
- 切换规格时页面没有可 OCR 的“加载中”文案；异价/无货/库存文案变化即时出现。
  同价同库存切换时头部文本与像素不变，仅选项高亮移动——刷新确认需同时支持
  真实可观察变化（价格/库存/动作/头部像素/加载）与“选中已确认且头部稳定”。
- 主价区/库存/动作/数量位置与 `M0.2-A` 布局带基本一致（1080×2400）。
"""
from __future__ import annotations

import hashlib
import re
import time
from difflib import SequenceMatcher
from io import BytesIO

import panel_ocr
import human
from ocr import compact
from ui import AccessBlocked

from . import parsing, sku, util
from .sku_real import (ACTION_LINE_RE, BUY_ACTION_RE, CART_ENTRY_RE, FORBIDDEN_ENTRY_RE,
                       PROMO_LINE_RE, SPEC_ENTRY_RE, find_spec_entry, layout_error,
                       LAYOUT_PROFILE, LAYOUT_WIDTH, LAYOUT_HEIGHT)

PANEL_HEADER_Y0 = 520
PANEL_SCROLL_Y0 = 860
PANEL_SCROLL_Y1 = 2190
CLICK_Y_MIN = 900
CLICK_Y_MAX = 2140
ACTION_Y_MIN = 2100
REGION_BOUNDS = (0, 500, 1080, 2160)
PRICE_BAND = (520, 700)
STOCK_BAND = (700, 830)
PRICE_LINE_RE = re.compile(r'优惠后|补贴后|券后|到手|活动|预估|优惠前|¥|￥|销售价|售价')
STOCK_LINE_RE = re.compile(r'有货|无货|到货提醒|限购|缺货|现货|库存|仅剩|剩余|售罄|已下架|暂不销售')
LOADING_RE = re.compile(r'加载中|正在加载|刷新中|loading', re.I)
SHORTAGE_RE = re.compile(r'缺货|无货|到货提醒|已售罄|(?<!即将)售罄|已下架|暂不销售|库存不足|不支持配送')
IN_STOCK_RE = re.compile(r'(?<!没)有货|现货|库存紧张|即将售罄|仅剩\s*\d*\s*件|剩余\s*\d+\s*件|库存\s*\d+\s*件|少量库存')
NOISE_CARD_RE = re.compile(r'区别概览|区别速览')
SENSITIVE_LINE_RE = re.compile(r'驿站|收货|地址|手机号|电话|身份证|姓名|联系人')
SCROLL_UP = (540, 1000, 540, 1900, 380)
SCROLL_DOWN = (540, 1900, 540, 1000, 430)


def analyze_stock_state(lines, action_lines) -> dict:
    """三分可售状态（真机文案）：in_stock / out_of_stock / unknown。"""
    shortage: list[str] = []
    in_stock: list[str] = []
    for ln in lines or []:
        c = ln if isinstance(ln, str) else compact(getattr(ln, 'text', ''))
        c = compact(c)
        if not c or len(c) > 48:
            continue
        if SHORTAGE_RE.search(c):
            if c not in shortage:
                shortage.append(c)
        elif IN_STOCK_RE.search(c) and len(c) <= 24:
            if c not in in_stock:
                in_stock.append(c)
    acts = [compact(x) for x in (action_lines or [])]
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


def _joined(lines) -> str:
    return ''.join(compact(getattr(ln, 'text', '')) for ln in (lines or []))


def _extract_regions(lines, height: int):
    price_lines: list[str] = []
    stock_lines: list[str] = []
    promo_lines: list[str] = []
    action_lines: list[str] = []
    stock_raw = []
    for ln in lines or []:
        c = compact(ln.text)
        if not c:
            continue
        cy = ln.cy
        if PRICE_BAND[0] <= cy <= PRICE_BAND[1] and PRICE_LINE_RE.search(c):
            price_lines.append(c)
        if STOCK_BAND[0] <= cy <= STOCK_BAND[1]:
            if STOCK_LINE_RE.search(c):
                stock_lines.append(c)
            stock_raw.append(c)
        if PRICE_BAND[0] <= cy <= STOCK_BAND[1] and PROMO_LINE_RE.search(c):
            promo_lines.append(c)
        if height and cy >= ACTION_Y_MIN and ACTION_LINE_RE.search(c):
            action_lines.append(c)
    return price_lines, stock_lines, promo_lines, action_lines, stock_raw


def _region_sig(price_lines, stock_lines, promo_lines, action_lines) -> tuple:
    return (tuple(price_lines), tuple(stock_lines), tuple(promo_lines), tuple(action_lines))


def _open_image(png: bytes | None):
    if not png:
        return None
    try:
        from PIL import Image
        return Image.open(BytesIO(png)).convert('RGB')
    except Exception:
        return None


def _crop_png(png: bytes, bounds) -> bytes | None:
    image = _open_image(png)
    if image is None or not bounds or len(bounds) != 4:
        return None
    x1, y1, x2, y2 = [int(v) for v in bounds]
    w, h = image.size
    x1 = max(0, min(w - 1, x1)); y1 = max(0, min(h - 1, y1))
    x2 = max(x1 + 1, min(w, x2)); y2 = max(y1 + 1, min(h, y2))
    crop = image.crop((x1, y1, x2, y2))
    bio = BytesIO()
    crop.save(bio, format='PNG')
    data = bio.getvalue()
    if crop.width >= 1000 and crop.height >= 2000:
        raise ValueError('区域裁剪结果仍为整屏，拒绝保存')
    return data


def _px_digest(image, bounds) -> str:
    if image is None:
        return ''
    x1, y1, x2, y2 = bounds
    crop = image.crop((x1, y1, min(image.width, x2), min(image.height, y2)))
    return hashlib.sha1(crop.tobytes()).hexdigest()[:12]


class RealPageSkuAdapter(sku.SkuPanelAdapter):
    """真机页面验证版 SKU 面板适配器（列表模式 + 像素高亮 + 严格计数对账）。"""

    REFINE = True  # 清点时行级高分辨率复核（M0.2-B 基线；可切换优化模式）
    REFINE_ADAPTIVE = True  # 自适应：仅非尺码屏幕做行级复核，减少重复 OCR
    supports_oos_probe = True  # 真机灰显/缺货选项可点选以确认无货状态（不点底部按钮）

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
        self._list_mode = False
        self._last_res = None
        # 规范化清点结果
        self._dims: list[dict] = []
        self._canon: dict[str, dict[str, str]] = {}
        self._all_lookup: dict[str, list[tuple[str, str]]] = {}
        self._active: dict[str, str] = {}
        self._active_evidence: dict[str, dict] = {}
        self._sel_conflict_dims: set[str] = set()
        self._dim_shots: dict[str, dict] = {}
        # 刷新确认状态
        self._initial_pending = True
        self._pending_select: tuple[str, str] | None = None
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig: tuple | None = None
        self._pre_select_px = ''
        self._pre_select_at = 0.0
        self._settle_first_sig: tuple | None = None
        self._settle_first_at = 0.0
        self._refresh_detail: dict = {}
        self._select_count = 0
        self._read_count = 0
        self._inv_meta: dict = {}
        self._top_dim = ''
        self._select_trace: list = []
        self._last_visible_dims: set = set()

    @property
    def blocked(self) -> bool:
        return bool(getattr(self.device, 'blocked', False))

    # ------------------------------------------------------------------ 上下文/布局
    def _context_status(self, info: dict | None = None) -> tuple[bool, str, dict]:
        info = info if info is not None else (self.device.act_info() or {})
        short = str(info.get('short') or '')
        from .device import is_verify_activity
        if is_verify_activity(short):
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

    @staticmethod
    def _loading(res) -> bool:
        return bool(LOADING_RE.search(_joined(getattr(res, 'lines', None) or [])))

    def _note_loading(self, res) -> bool:
        loading = self._loading(res)
        if loading and (self._initial_pending or self._pending_select is not None):
            self._refresh_seen_loading = True
        return loading

    @staticmethod
    def _panel_visible(res) -> bool:
        lines = getattr(res, 'lines', None) or []
        if any(panel_ocr.header_from_text(ln.text) for ln in lines):
            return True
        joined = _joined(lines)
        return bool(re.search(r'店铺优惠后|优惠后|预估|到手价', joined) and
                    re.search(r'颜色|尺码|款式|规格|列表|大图', joined))

    # ------------------------------------------------------------------ 入口/滚动/清点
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
        human.pause(1.0, 1.7)
        res = self.device.capture_ocr()
        self._last_res = res
        err = layout_error(res)
        if err:
            raise ValueError(err)
        if not self._panel_visible(res):
            human.pause(0.6, 1.1)
            res = self.device.capture_ocr()
            self._last_res = res
            if not self._panel_visible(res):
                return False
        self.opened = True
        self._initial_pending = True
        self._pending_select = None
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig = None
        self._pre_select_px = ''
        self._refresh_detail = {}
        self._note_loading(res)
        res = self._scroll_to_top(res)
        res = self._ensure_list_mode(res)
        res = self._scroll_to_top(res)
        self._last_res = res
        return True

    def _scroll_to_top(self, initial_res=None):
        res = initial_res
        prev_sig = None
        for _ in range(10):
            if res is None:
                res = self.device.capture_ocr()
            self._last_res = res
            err = layout_error(res)
            if err:
                raise ValueError(err)
            loading = self._note_loading(res)
            hits = []
            for ln in (res.lines or []):
                h = panel_ocr.header_from_text(ln.text)
                if h and getattr(ln, 'cy', 0) >= PANEL_SCROLL_Y0 - 60:
                    hits.append((h, getattr(ln, 'cy', 0)))
            hits.sort(key=lambda x: x[1])
            headers = [h for h, _cy in hits]
            # 顶部维度应取非“尺码”的首个维度标题；面板背后详情页/底部可能残留“尺码”等字样，
            # 若误把“尺码”当作顶部维度，后续 _scroll_to_top 会将尺码屏误判为已在顶部。
            non_size = [h for h in headers if h.get('dim') and h.get('dim') != '尺码']
            if not self._top_dim and headers:
                self._top_dim = (non_size[0] if non_size else headers[0])['dim']
            elif self._top_dim == '尺码' and non_size:
                self._top_dim = non_size[0]['dim']
            if self._top_dim and any(h.get('dim') == self._top_dim for h in headers):
                return res
            if not self._top_dim and headers and headers[0]['dim'] != '尺码':
                self._top_dim = headers[0]['dim']
                return res
            if loading:
                human.pause(0.3, 0.6)
                res = None
                continue
            sig = tuple((compact(getattr(ln, 'text', '')), ln.x, ln.y) for ln in (res.lines or []))
            if prev_sig is not None and sig == prev_sig:
                return res
            prev_sig = sig
            self.device.swipe(*SCROLL_UP)
            human.pause(0.35, 0.75)
            res = None
        return self._last_res

    def _ensure_list_mode(self, res):
        joined = _joined(getattr(res, 'lines', None) or [])
        if '列表' not in joined and '大图' in joined:
            self._list_mode = True
            return res
        toggle = None
        for ln in res.lines or []:
            c = compact(ln.text)
            if '列表' in c and ln.cx > 650 and 780 <= ln.cy <= 1100:
                toggle = ln
                break
        if toggle is not None:
            self.device.tap(toggle.cx, toggle.cy)
            human.pause(0.8, 1.4)
            res = self.device.capture_ocr()
            self._last_res = res
            self._inv_meta['list_mode_toggle'] = {'x': toggle.cx, 'y': toggle.cy,
                                                  'from': compact(toggle.text)}
            human.pause(0.15, 0.35)
        joined = _joined(getattr(res, 'lines', None) or [])
        self._list_mode = bool('大图' in joined)
        return res

    def _save_dim_shot(self, res, dim: str, label: str, bbox, pixels=None):
        """从当前帧内存截图裁剪选中选项的真实区域（不额外截图）。"""
        png_src = getattr(res, 'image_png', b'') if res is not None else b''
        if not png_src or not bbox:
            return
        x1, y1, x2, y2 = [int(v) for v in bbox]
        crop_bounds = (0, max(PANEL_SCROLL_Y0 - 40, y1 - 300), LAYOUT_WIDTH,
                       min(PANEL_SCROLL_Y1, y2 + 360))
        try:
            png = _crop_png(png_src, crop_bounds)
        except Exception:
            png = None
        if png:
            self._dim_shots[dim] = {
                'kind': 'sku_selected_option', 'png': png, 'dim': dim, 'value': label,
                'region': {'x1': crop_bounds[0], 'y1': crop_bounds[1],
                           'x2': crop_bounds[2], 'y2': crop_bounds[3]},
                'collected_at': util.now_iso(), 'bbox': [x1, y1, x2, y2],
                'pixels': pixels or {},
            }

    def _fast_cells(self, res, image, cur_dim: str) -> tuple[list[dict], list[dict], str]:
        """只用一次截图 OCR 的可见单元格解析（不额外 OCR）。"""
        lines = list(getattr(res, 'lines', None) or [])
        rows = panel_ocr.parse_cells(lines, y_min=PANEL_SCROLL_Y0, y_max=PANEL_SCROLL_Y1,
                                     source='full')
        has_card_row = any(panel_ocr.CARD_PRICE_RE.search(compact(c.raw))
                           for r in rows for c in (r.get('cells') or {}).values())
        headers: list[dict] = []
        cells: list[dict] = []
        cur = cur_dim
        cur_group = ''
        for row in rows:
            header = None
            for col in sorted((row.get('cells') or {}).keys()):
                cell = row['cells'].get(col)
                if cell is None:
                    continue
                h = panel_ocr.header_from_text(cell.raw)
                if h:
                    header = h
                    break
            if header:
                cur = header['dim'] or cur
                cur_group = ''
                headers.append({'dim': cur, 'count': header.get('count'), 'y': row['y']})
                continue
            ghead = None
            for col in sorted((row.get('cells') or {}).keys()):
                cell = row['cells'].get(col)
                if cell is None:
                    continue
                g = panel_ocr.group_header_from_text(cell.raw)
                if g:
                    ghead = g
                    break
            if ghead:
                cur_group = ghead.get('group') or ''
                continue
            is_card = any(panel_ocr.CARD_PRICE_RE.search(compact(c.raw))
                          for c in (row.get('cells') or {}).values())
            if is_card:
                card = panel_ocr.card_row_from_cells(row.get('cells') or {}, cur or '')
                if card is None:
                    continue
                label = card['label']
                if cur_group:
                    label = panel_ocr.normalize_group_label(label, cur_group)
                dim = cur
                if not dim:
                    hit = self._lookup_norm(label)
                    if hit:
                        dim, label = hit
                elif dim:
                    canon = (self._canon.get(dim, {}).get(util.norm_label(label))
                             or self._canonical_label(dim, label))
                    if canon:
                        label = canon
                if not label or not dim:
                    continue
                x1, y1, x2, y2 = card['bbox']
                cls = panel_ocr._bbox_pixel_class(image, card['bbox'])
                cells.append({
                    'dim': dim, 'label': label, 'raw_label': card['raw_label'][:60],
                    'bbox': (x1, y1, x2, y2),
                    'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                    'enabled': bool(cls['enabled']), 'selected': bool(cls['selected']),
                    'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
                })
                continue
            if has_card_row and cur and cur != '尺码':
                continue
            for col, cell in sorted(row['cells'].items()):
                raw_c = compact(cell.raw)
                if not raw_c or len(raw_c) < 2:
                    continue
                if NOISE_CARD_RE.search(raw_c):
                    continue
                dim = cur
                label = None
                size_like = bool(panel_ocr.SIZE_CODE_RE.match(raw_c))
                # 1) 尝试按当前维度清洗（尺码码型始终按“尺码”解析，避免标题滚出后误归入非尺码维度）
                if size_like:
                    dim = '尺码'
                    parsed = panel_ocr.clean_option_label(cell.raw, '尺码')
                elif cur:
                    parsed = panel_ocr.clean_option_label(cell.raw, cur)
                else:
                    parsed = None
                if parsed:
                    label, raw_label = parsed
                    norm = util.norm_label(label)
                    canon = self._canon.get(dim, {}).get(norm) or self._canonical_label(dim, label)
                    if canon:
                        label = canon
                    elif not size_like:
                        # 可能是被 OCR 漏括号的规范选项：严格整串归一化相等
                        hit = self._lookup_norm(raw_c)
                        if hit and hit[0] == dim:
                            label = hit[1]
                # 2) 维度未知或当前维度未命中：按规范索引严格匹配
                if not label:
                    hit = self._lookup_norm(raw_c)
                    if hit:
                        dim, label = hit
                if not label:
                    # 尺码兜底（标题被滚出屏幕时）
                    parsed = panel_ocr.clean_option_label(cell.raw, '尺码')
                    if parsed and self._canon.get('尺码', {}).get(util.norm_label(parsed[0])):
                        dim = '尺码'
                        label = self._canon['尺码'][util.norm_label(parsed[0])]
                x1, y1, x2, y2 = cell.bbox
                cls = panel_ocr._bbox_pixel_class(image, cell.bbox)
                if not label or not dim:
                    # 未命中的单元格保留原始文本与像素态；若高亮可做行级复核
                    cells.append({
                        'dim': dim or '', 'label': None, 'raw_label': raw_c[:60],
                        'bbox': (x1, y1, x2, y2),
                        'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                        'enabled': bool(cls['enabled']), 'selected': bool(cls['selected']),
                        'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
                    })
                    continue
                cells.append({
                    'dim': dim, 'label': label, 'raw_label': raw_c[:60], 'bbox': (x1, y1, x2, y2),
                    'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                    'enabled': bool(cls['enabled']), 'selected': bool(cls['selected']),
                    'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
                })
        return cells, headers, cur

    def _lookup_norm(self, text: str):
        key = util.norm_label(text)
        if not key:
            return None
        cands = self._all_lookup.get(key) or []
        if len(cands) == 1:
            return cands[0]
        return None

    def _canonical_label(self, dim: str, label: str) -> str | None:
        """把 OCR 变体标签映射回清点时的规范选项（严格限制，避免把不同颜色/版本误合并）。"""
        cmap = getattr(self, '_canon', {}).get(dim) or {}
        if not cmap:
            return None
        key = util.norm_label(label)
        if not key:
            return None
        if key in cmap:
            return cmap[key]

        def split(raw: str) -> tuple[str, str]:
            c = util.compact(raw)
            base, _, rest = c.partition('(')
            return base, rest.rstrip(')')

        base, suffix = split(label)
        nb, ns = util.norm_label(base), util.norm_label(suffix)
        # 按基础名分组（如 颜色主体 / 款式名），避免跨基础名误配
        groups: dict[str, dict] = {}
        for cl in cmap.values():
            cb, cs = split(cl)
            ncb = util.norm_label(cb)
            g = groups.setdefault(ncb, {'base': cb, 'items': []})
            g['items'].append((cl, util.norm_label(cs), cs))
        if not groups:
            return None

        def pick_suffix(items):
            if len(items) == 1:
                return items[0][0]
            if not ns:
                return None
            scored = sorted(((SequenceMatcher(None, ns, ncs).ratio(), cl) for cl, ncs, _ in items),
                            reverse=True)
            if scored[0][0] >= 0.80 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.15):
                return scored[0][1]
            return None

        # 1) 基础名精确匹配
        g = groups.get(nb)
        if g:
            if not ns:
                return g['items'][0][0] if len(g['items']) == 1 else None
            return pick_suffix(g['items'])
        # 2) 基础名模糊匹配（仅唯一明显最优，如“深渊监”→“深渊蓝”）
        if len(nb) < 2:
            return None
        scored = sorted(((SequenceMatcher(None, nb, ncb).ratio(), ncb) for ncb in groups),
                        reverse=True)
        if not scored or scored[0][0] < 0.6:
            return None
        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.25:
            return None
        g = groups[scored[0][1]]
        if len(g['items']) == 1:
            return g['items'][0][0]
        return pick_suffix(g['items'])

    def inventory(self) -> sku.Inventory:
        res = self._scroll_to_top(self._last_res)
        dims: dict[str, dict] = {}
        dim_order: list[str] = []
        expected: dict[str, int] = {}
        rejected_cards: dict[str, int] = {}
        issues: list[dict] = []
        noise: list[dict] = []
        raw_events: list[dict] = []
        cur = ''
        cur_group = ''
        group_order: list[str] = []
        group_counts: dict[str, int] = {}
        screens = 0
        refined_screens = 0
        repair_passes = 0
        last_res = res
        pass_no = 0
        step = SCROLL_DOWN
        # 卡片式分组列表：分组标题自带计数；若某组因整帧 OCR 漏读少行，允许回到顶部以更小步长
        # 复扫（最多 2 轮）补齐，避免误报 count_mismatch 或漏掉可售异价项。
        while True:
            prev_sig = None
            empty = 0
            for _ in range(20):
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
                screen_i = screens
                screens += 1
                cur_before = cur
                # 自适应行级复核：仅在包含非尺码维度（颜色/款式等）的屏幕执行 row5 高分辨率复核；
                # 纯尺码屏幕的全屏 OCR 标签/码型稳定，直接用常规+对比度行解析（像素分类仍用真实帧）。
                need_refine = bool(self.REFINE)
                head_dims: set[str] = set()
                if need_refine and self.REFINE_ADAPTIVE:
                    heads = [h for h in (panel_ocr.header_from_text(ln.text) for ln in (res.lines or [])) if h]
                    head_dims = {h.get('dim') for h in heads if h.get('dim')}
                    # 仅当本屏从始至终是纯尺码屏时才跳过行级复核；从颜色/款式过渡到尺码的混合屏
                    # 上方仍有非尺码选项（可能被全屏 OCR 漏读/误读），必须继续复核。
                    if cur_before == '尺码' or (not cur_before and head_dims == {'尺码'}):
                        need_refine = False
                if need_refine:
                    refined_screens += 1
                parsed = panel_ocr.parse_screen(res, current_dim=cur, refine=need_refine,
                                                current_group=cur_group)
                cur = parsed.get('current_dim') or cur
                events_here = list(parsed.get('events') or [])
                header_groups = [e.get('group') for e in events_here
                                 if e.get('kind') == 'group_header' and e.get('group')]
                first_g = header_groups[0] if header_groups else ''
                g_here = panel_ocr.resolve_top_group(first_g, cur_group, group_order)
                screen_sig = []
                repair_stop = False
                for ev in events_here:
                    kind = ev.get('kind')
                    if kind == 'group_header':
                        g = ev.get('group') or ''
                        if g:
                            if g not in group_order:
                                group_order.append(g)
                            g_here = g
                            cnt = ev.get('count')
                            if cnt is not None:
                                if g in group_counts and group_counts[g] != int(cnt):
                                    issues.append({'code': 'count_conflict', 'dim': 'group:' + g,
                                                   'detail': f'分组计数冲突 {group_counts[g]} vs {cnt}'})
                                group_counts[g] = int(cnt)
                        ev2 = dict(ev)
                        ev2['screen'] = screen_i
                        ev2['pass'] = pass_no
                        raw_events.append(ev2)
                        continue
                    if kind == 'header':
                        g_here = ''
                        dim = ev.get('dim') or ''
                        # 复扫只需补齐分组卡片区；遇到尺码等后续维度标题即停止，避免重复扫描尺码区
                        if pass_no > 0 and group_counts and dim != '' and dim not in dims:
                            repair_stop = True
                            break
                        if pass_no > 0 and group_counts and dim == '尺码':
                            repair_stop = True
                            break
                        count = ev.get('count')
                        if dim and count is not None:
                            if dim in expected and expected[dim] != count:
                                issues.append({'code': 'count_conflict', 'dim': dim,
                                               'detail': f'维度计数冲突 {expected[dim]} vs {count}'})
                            expected[dim] = int(count)
                        ev2 = dict(ev)
                        ev2['screen'] = screen_i
                        ev2['pass'] = pass_no
                        raw_events.append(ev2)
                        continue
                    dim = ev.get('dim') or ''
                    label = ev.get('label') or ''
                    if not dim or not label:
                        continue
                    ev2 = dict(ev)
                    if ev2.get('card_layout') or kind == 'option' and ev.get('group') is not None:
                        ev2['group'] = g_here
                        if g_here:
                            ev2['label'] = panel_ocr.normalize_group_label(
                                ev2.get('raw_label') or label, g_here)
                    ev2['screen'] = screen_i
                    ev2['pass'] = pass_no
                    raw_events.append(ev2)
                    label = ev2.get('label') or label
                    if dim not in dims:
                        dims[dim] = {}
                        dim_order.append(dim)
                    key = util.norm_label(label)
                    rec = dims[dim].get(key)
                    if rec is None:
                        rec = {'label': util.compact(label), 'raw_label': ev2.get('raw_label') or label,
                               'group': ev2.get('group') or '',
                               'enabled': False, 'selected': False, 'badge': False,
                               'first_bbox': ev.get('bbox'), 'first_pixels': ev.get('pixels') or {},
                               'first_screen': screen_i}
                        dims[dim][key] = rec
                    rec['enabled'] = rec['enabled'] or bool(ev.get('enabled', True))
                    rec['badge'] = rec['badge'] or bool(ev.get('stockout_badge', False))
                    if ev.get('selected') and not rec['selected']:
                        rec['selected'] = True
                        rec['sel_bbox'] = ev.get('bbox')
                        rec['sel_pixels'] = ev.get('pixels') or {}
                        rec['sel_screen'] = screen_i
                        rec['sel_center'] = ev.get('center')
                        if dim and not self._dim_shots.get(dim):
                            self._save_dim_shot(res, dim, util.compact(label), ev.get('bbox'),
                                                ev.get('pixels'))
                    screen_sig.append((dim, label, bool(ev.get('enabled', True)),
                                       bool(ev.get('selected', False))))
                # 记录被拒绝的“缺货”说明卡（如 龙牙保暖裤区别概览），用于标题计数对账（仅首轮）
                if pass_no == 0:
                    def _dim_at(y):
                        d_here = cur_before
                        for ev in events_here:
                            if ev.get('y') is not None and ev.get('y') <= y and ev.get('dim'):
                                d_here = ev.get('dim')
                            elif ev.get('kind') == 'option' and ev.get('y') is not None and ev.get('y') <= y:
                                d_here = ev.get('dim') or d_here
                        return d_here
                    for ln in res.lines or []:
                        c = compact(ln.text)
                        if c and NOISE_CARD_RE.search(c) and PANEL_SCROLL_Y0 <= ln.cy <= PANEL_SCROLL_Y1:
                            dim_hint = _dim_at(ln.cy) or (dim_order[-1] if dim_order else '')
                            rejected_cards[dim_hint] = rejected_cards.get(dim_hint, 0) + 1
                            noise.append({'dim': dim_hint, 'raw': c[:60], 'reason': 'noise_card',
                                          'detail': '图片说明卡（缺货），非规格选项；计入标题计数对账',
                                          'y': ln.cy, 'screen': screen_i})
                screen_sig = tuple(screen_sig)
                if repair_stop:
                    break
                if not screen_sig:
                    empty += 1
                else:
                    empty = 0
                if prev_sig is not None and screen_sig == prev_sig:
                    break
                if empty >= 2:
                    break
                prev_sig = screen_sig
                self.device.swipe(*step)
                human.pause(0.4, 0.85)
                res = None
            cur_group = g_here
            missing: dict[str, list[int]] = {}
            if group_counts:
                actual: dict[str, int] = {}
                for dim in dim_order:
                    for rec in dims[dim].values():
                        g = rec.get('group') or ''
                        if g:
                            actual[g] = actual.get(g, 0) + 1
                missing = {g: [n, actual.get(g, 0)] for g, n in group_counts.items()
                           if n is not None and actual.get(g, 0) < n}
            if not missing or repair_passes >= 2:
                break
            repair_passes += 1
            pass_no += 1
            raw_events.append({'kind': 'repair_pass', 'pass': pass_no, 'missing': missing,
                               'detail': '分组计数缺项，回到面板顶部以更小步长复扫补齐'})
            cur = ''
            cur_group = ''
            step = (540, 1900, 540, 1180, 430) if repair_passes == 1 else (540, 1900, 540, 1300, 430)
            try:
                res = self._scroll_to_top(last_res)
            except AccessBlocked:
                raise
            except Exception:
                res = None
        # 卡片式列表：末尾附加括号（如“（烈锋）”）OCR 变体按同主版本多数票归一；
        # 名称主体偶发单字误读（如 深渊监→深渊蓝）按跨选项多数票保守纠正；归一后合并重复项
        for dim in dim_order:
            recs = list(dims[dim].values())
            fix_tok = panel_ocr.reconcile_trailing_tokens([r['label'] for r in recs])
            if fix_tok:
                for rec in recs:
                    if rec['label'] in fix_tok:
                        rec['label'] = fix_tok[rec['label']]
            fix_base = panel_ocr.reconcile_base_tokens([r['label'] for r in recs])
            if fix_base:
                for rec in recs:
                    if rec['label'] in fix_base:
                        rec['label'] = fix_base[rec['label']]
            if fix_tok or fix_base:
                merged: dict[str, dict] = {}
                for rec in recs:
                    key = util.norm_label(rec['label'])
                    old = merged.get(key)
                    if old is None:
                        merged[key] = rec
                        continue
                    old['enabled'] = old['enabled'] or rec['enabled']
                    old['badge'] = old['badge'] or rec['badge']
                    if rec.get('selected') and not old.get('selected'):
                        for k in ('selected', 'sel_bbox', 'sel_pixels', 'sel_screen', 'sel_center'):
                            if k in rec:
                                old[k] = rec[k]
                dims[dim] = merged
        # 组合规范化维度
        out_dims: list[sku.SpecDimension] = []
        effective_expected: dict[str, int] = {}
        self._canon = {}
        self._all_lookup = {}
        self._active = {}
        self._active_evidence = {}
        self._sel_conflict_dims = set()
        for dim in dim_order:
            opts_raw = list(dims[dim].values())
            opts = []
            sel_labels = []
            for rec in opts_raw:
                enabled = bool(rec['enabled'] or rec['selected'])
                badge = bool(rec['badge'])
                state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
                opt = sku.SpecOption(label=rec['label'], raw_label=rec['raw_label'],
                                     enabled=enabled, state=state, selected=bool(rec['selected']),
                                     stockout_badge=badge, evidence={
                                         'screen': rec.get('first_screen'),
                                         'bbox': rec.get('first_bbox'),
                                         'pixels': rec.get('first_pixels')})
                opts.append(opt)
                if rec['selected']:
                    sel_labels.append(rec)
            exp = expected.get(dim)
            rej = rejected_cards.get(dim, 0)
            if exp is not None:
                if exp == len(opts):
                    effective_expected[dim] = exp
                elif rej and len(opts) + rej == exp:
                    effective_expected[dim] = len(opts)
                    raw_events.append({'kind': 'count_reconciliation', 'dim': dim,
                                       'header_count': exp, 'valid_options': len(opts),
                                       'rejected_cards': rej,
                                       'detail': '标题计数包含被拒绝的缺货说明卡/非卖品卡片，合法选项数+拒绝卡数=标题计数'})
                else:
                    effective_expected[dim] = exp
            out_dims.append(sku.SpecDimension(name=dim, options=opts,
                                              expected_count=effective_expected.get(dim)))
            self._canon[dim] = {util.norm_label(o.label): o.label for o in opts}
            for o in opts:
                self._all_lookup.setdefault(util.norm_label(o.label), []).append((dim, o.label))
            if len(sel_labels) == 1:
                r = sel_labels[0]
                self._active[dim] = r['label']
                self._active_evidence[dim] = {
                    'dim': dim, 'value': r['label'], 'source': 'highlight_pixel', 'selected': True,
                    'bbox': r.get('sel_bbox'), 'pixels': r.get('sel_pixels') or {},
                    'frame': 'inventory_screen_%s' % r.get('sel_screen'),
                    'collected_at': util.now_iso(),
                }
            elif len(sel_labels) > 1:
                self._sel_conflict_dims.add(dim)
                issues.append({'code': 'pixel_multiple_selected', 'dim': dim,
                               'values': [x['label'] for x in sel_labels],
                               'detail': '清点时同一维度出现多个橙色高亮选项'})
        self._dims = [{'name': d.name, 'options': [{'label': o.label, 'raw_label': o.raw_label,
                                                     'enabled': o.enabled, 'state': o.state,
                                                     'selected': o.selected,
                                                     'stockout_badge': o.stockout_badge}
                                                    for o in d.options]} for d in out_dims]
        self._inv_meta.update({
            'screens': screens, 'refined_screens': refined_screens,
            'repair_passes': repair_passes, 'group_counts': group_counts,
            'refine': bool(self.REFINE), 'adaptive_refine': bool(self.REFINE_ADAPTIVE),
            'list_mode': self._list_mode,
            'layout': LAYOUT_PROFILE['name'],
            'header_counts': expected, 'effective_expected': effective_expected,
            'rejected_cards': rejected_cards,
        })
        # 回到面板顶部，便于按颜色顺序开始选择
        try:
            self._scroll_to_top(None)
        except AccessBlocked:
            raise
        except Exception:
            pass
        return sku.Inventory(
            dimensions=out_dims, expected_counts=effective_expected, issues=issues,
            noise_rejected=noise, raw_events=raw_events[:400],
            raw={'inventory': dict(self._inv_meta)},
        )

    def wait_refresh(self, timeout: float = 5.0) -> None:
        if human.scale() > 0:
            human.pause(0.15, 0.35)
        else:
            time.sleep(0.12)

    def _quantity_one(self, image, width: int, height: int) -> int | None:
        if image is None:
            return None
        try:
            from .sku_real import QTY_CROP_RATIO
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
    def _resolve_selected_cell(self, res, image, cell: dict) -> dict:
        """高亮单元格 OCR 标签未命中规范选项时，只对该行做一次高分辨率复核。"""
        if cell.get('label'):
            return cell
        cx, cy = cell['center']
        try:
            lines = panel_ocr.row_ocr_lines(image, cy, half=60, scale=5)
        except Exception:
            return cell
        if not lines:
            return cell
        rows = panel_ocr.parse_cells(lines, y_min=max(0, cy - 70), y_max=cy + 70, source='row5')
        for row in rows:
            for col, c in sorted(row['cells'].items()):
                raw = compact(c.raw)
                if not raw:
                    continue
                h = panel_ocr.header_from_text(raw)
                if h:
                    continue
                hit = self._lookup_norm(raw)
                if hit:
                    return {**cell, 'dim': hit[0], 'label': hit[1], 'raw_label': raw[:60],
                            'refined': True}
                for dim, cmap in self._canon.items():
                    parsed = panel_ocr.clean_option_label(c.raw, dim)
                    if parsed:
                        canon = cmap.get(util.norm_label(parsed[0])) or self._canonical_label(dim, parsed[0])
                        if canon:
                            return {**cell, 'dim': dim, 'label': canon, 'raw_label': raw[:60],
                                    'refined': True}
        return cell

    def read_state(self) -> sku.SpecState:
        self._read_count += 1
        ok, reason, info = self._context_status()
        if not ok:
            return sku.SpecState(item_match=False, error=reason, stock_state='unknown',
                                 refresh_confirmed=False,
                                 raw={'context_error': reason,
                                      'activity': str(info.get('short') or '')})
        res = self.device.capture_ocr()
        now = util.now_iso()
        self._last_res = res
        err = layout_error(res)
        if err:
            return sku.SpecState(item_match=True, error=err, stock_state='unknown',
                                 refresh_confirmed=False, raw={'layout_error': err})
        loading = self._note_loading(res)
        image = _open_image(getattr(res, 'image_png', b''))
        lines = res.lines or []
        height = int(res.height or 0)
        # 1) 可见选项与高亮像素
        cells, headers, _cur = self._fast_cells(res, image, self._top_dim or '')
        for c in cells:
            if not c.get('label'):
                c2 = self._resolve_selected_cell(res, image, c)
                if c2 is not c:
                    c.update(c2)
        cells = [c for c in cells if c.get('label') and c.get('dim')]
        sel_by_dim: dict[str, list[dict]] = {}
        visible_dims = set()
        for c in cells:
            visible_dims.add(c['dim'])
            if c['selected']:
                sel_by_dim.setdefault(c['dim'], []).append(c)
        selection_problems: list[dict] = []
        for dim, cands in sel_by_dim.items():
            if len(cands) == 1:
                c = cands[0]
                if util.norm_label(self._active.get(dim, '')) != util.norm_label(c['label']):
                    self._settle_first_sig = None
                self._active[dim] = c['label']
                self._active_evidence[dim] = {
                    'dim': dim, 'value': c['label'], 'source': 'highlight_pixel', 'selected': True,
                    'bbox': list(c['bbox']), 'pixels': c['pixels'], 'collected_at': now,
                    'ocr_raw': c.get('raw_label', ''),
                }
                # 保存该维度选中态的真实区域截图（取自同一帧内存截图，不额外截图）
                self._save_dim_shot(res, dim, c['label'], c['bbox'], c.get('pixels'))
            else:
                selection_problems.append({'code': 'pixel_multiple_selected', 'dim': dim,
                                           'values': [c['label'] for c in cands]})
        conflict_dims = {p['dim'] for p in selection_problems if 'dim' in p}
        self._last_visible_dims = set(visible_dims)
        # 2) 主价/库存/优惠/底部动作
        price_lines, stock_lines, promo_lines, action_lines, stock_raw = _extract_regions(lines, height)
        entries = util.extract_price_entries(price_lines)
        nonpre = [e for e in entries if e.get('price_type') in ('discount', 'normal')]
        main = util.candidate_main_price(entries)
        price_label, price_cents, ptype = '', None, ''
        price_text = ' '.join(price_lines)[:200] or ' / '.join(stock_raw)[:200]
        conflict = len({(e['label'], e['cents']) for e in nonpre}) > 1
        starting = range_ = False
        if main:
            price_label = main['label']
            price_cents = int(main['cents'])
            ptype = main['price_type']
            starting = bool(main.get('starting') or re.search(r'[¥￥]\s*\d+(?:\.\d+)?\s*起', price_text))
            range_ = bool(main.get('range') or
                          re.search(r'[¥￥]\s*[\d.]+\s*(?:至|[-~～—])\s*[¥￥]?\s*[\d.]+', price_text))
        elif entries:
            pre = entries[0]
            price_label = pre['label']
            price_cents = int(pre['cents'])
            ptype = pre.get('price_type') or 'pre'
        stock = analyze_stock_state(stock_lines, action_lines)
        stock_state = stock['state']
        out_of_stock = stock_state == 'out_of_stock'
        if out_of_stock:
            price_label, price_cents, ptype = '', None, ''
        action_text = '；'.join(action_lines)[:160]
        has_similar = bool(stock.get('has_similar'))
        joined = _joined(lines)
        qty = None
        mq = re.search(r'数量\s*[:：]?\s*(\d+)', joined)
        if mq:
            qty = int(mq.group(1))
        if qty is None:
            qty = self._quantity_one(image, res.width, res.height)
        # 3) 刷新确认
        condition_text = '；'.join(promo_lines)[:200]
        cur_sig = _region_sig(price_lines, stock_lines, promo_lines, action_lines)
        header_px = _px_digest(image, (40, 520, 1080, 830))
        header_present = bool(price_lines) or out_of_stock
        refresh_confirmed = False
        refresh_source = ''
        if loading:
            refresh_confirmed = False
        else:
            if self._pending_select is not None:
                dim_t, val_t = self._pending_select
                target_ok = (dim_t not in conflict_dims and
                             util.norm_label(self._active.get(dim_t, '')) == util.norm_label(val_t))
                if target_ok:
                    text_changed = (self._pre_select_sig is not None and cur_sig != self._pre_select_sig)
                    px_changed = bool(self._pre_select_px and header_px != self._pre_select_px)
                    if self._refresh_seen_loading or text_changed or px_changed:
                        self._refresh_confirmed = True
                        self._refresh_source = ('loading_cycle' if self._refresh_seen_loading
                                                else ('header_text_changed' if text_changed
                                                      else 'header_pixel_changed'))
                        self._refresh_detail = {
                            'pre_sig': [list(x) for x in (self._pre_select_sig or ())],
                            'post_sig': [list(x) for x in cur_sig],
                            'text_changed': text_changed, 'pixel_changed': px_changed,
                            'loading_seen': self._refresh_seen_loading,
                            'pre_px': self._pre_select_px, 'post_px': header_px,
                            'settled_seconds': round(time.monotonic() - self._pre_select_at, 2),
                        }
                        self._pending_select = None
                        self._settle_first_sig = None
                    else:
                        # 同价同库存：真机头部文本/像素不变，仅高亮移动；要求目标高亮确认 +
                        # 头部在观察窗口内保持稳定（>=0.35s 两次读数）才确认。
                        if self._settle_first_sig is None or self._settle_first_sig != cur_sig:
                            self._settle_first_sig = cur_sig
                            self._settle_first_at = time.monotonic()
                        settled = (cur_sig == self._settle_first_sig
                                   and (time.monotonic() - self._settle_first_at) >= 0.30)
                        if settled:
                            self._refresh_confirmed = True
                            self._refresh_source = 'selection_settled'
                            self._refresh_detail = {
                                'pre_sig': [list(x) for x in (self._pre_select_sig or ())],
                                'post_sig': [list(x) for x in cur_sig],
                                'text_changed': False, 'pixel_changed': False,
                                'loading_seen': self._refresh_seen_loading,
                                'note': '真机同价同库存切换：头部文本/像素不变，目标高亮已在选择后确认，头部读数在窗口内稳定',
                                'settled_seconds': round(time.monotonic() - self._pre_select_at, 2),
                            }
                            self._pending_select = None
                            self._settle_first_sig = None
                        else:
                            self._refresh_confirmed = False
                            self._refresh_source = ''
                else:
                    self._refresh_confirmed = False
                    self._refresh_source = ''
                    self._settle_first_sig = None
            elif self._initial_pending:
                if header_present and self._active:
                    self._refresh_confirmed = True
                    self._refresh_source = 'panel_open_render'
                    self._refresh_detail = {
                        'note': '面板打开后的首个稳定渲染帧（面板打开本身即一次新渲染）',
                        'loading_seen': self._refresh_seen_loading,
                        'sig': [list(x) for x in cur_sig],
                    }
                    self._initial_pending = False
                else:
                    self._refresh_confirmed = False
                    self._refresh_source = ''
            if self._refresh_confirmed:
                refresh_confirmed = True
                refresh_source = self._refresh_source
        pending_unconfirmed = ((self._pending_select is not None or self._initial_pending)
                               and not refresh_confirmed)
        stale_flag = bool(pending_unconfirmed and not loading)
        # 4) 输出状态
        echo_summary = '；'.join(f'{d} = {self._active[d]}' for d in self._canon if d in self._active)
        selection_all_confirmed = bool(self._dims) and all(d in self._active for d in self._canon) \
            and not conflict_dims and not self._sel_conflict_dims
        echo_complete = bool(selection_all_confirmed)
        echo_text = ('高亮选中（界面无“已选”文字回显，由橙色高亮像素确认）：' + echo_summary) \
            if echo_summary else ''
        sel_evidence = []
        for d in self._canon:
            ev = self._active_evidence.get(d)
            if ev and util.norm_label(self._active.get(d, '')) == util.norm_label(ev.get('value', '')):
                sel_evidence.append(dict(ev))
        # 维度状态：以清点为基础，叠加当前屏可见选项的实时启用/选中态
        cell_enabled = {(c['dim'], util.norm_label(c['label'])): c['enabled']
                        for c in cells if c.get('label') and c.get('dim')}
        state_dims: list[sku.SpecDimension] = []
        for d in self._dims:
            opts = []
            for o in d['options']:
                en = cell_enabled.get((d['name'], util.norm_label(o['label'])))
                enabled = en if en is not None else o['enabled']
                selected = (util.norm_label(self._active.get(d['name'], '')) ==
                            util.norm_label(o['label']))
                badge = o.get('stockout_badge', False)
                state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
                opts.append(sku.SpecOption(label=o['label'], enabled=enabled, state=state,
                                           selected=selected, raw_label=o.get('raw_label') or o['label'],
                                           stockout_badge=badge))
            state_dims.append(sku.SpecDimension(name=d['name'], options=opts,
                                                expected_count=len(opts)))
        active = {d: self._active[d] for d in self._canon if d in self._active}
        # 只保存面板相关 OCR 行，过滤物流/地址类底层页面文本
        frame_lines = []
        for ln in sorted(lines, key=lambda n: (n.y, n.x)):
            c = compact(ln.text)
            if not c or ln.cy < PANEL_HEADER_Y0 or ln.cy > 2320:
                continue
            if SENSITIVE_LINE_RE.search(c):
                continue
            frame_lines.append({'text': c[:120], 'x': ln.x, 'y': ln.y, 'w': ln.w, 'h': ln.h})
        raw = {
            'ocr_lines': len(lines), 'price_text': price_text,
            'stock_text': '；'.join(stock_lines)[:160],
            'stock_state': stock_state, 'stock_evidence': stock,
            'stock_band_lines': stock_raw[:10],
            'action_text': action_text, 'has_similar': has_similar,
            'echo_line': echo_text, 'echo_summary': echo_summary,
            'echo_parsed': {'active': dict(active), 'complete': echo_complete, 'problems': [],
                            'found': False, 'source': 'highlight_pixel_not_ui_text'},
            'selection_problems': selection_problems,
            'selection_confirmed': selection_all_confirmed, 'active': active,
            'selection_evidence_inline': sel_evidence,
            'refresh_confirmed': refresh_confirmed, 'refresh_source': refresh_source,
            'refresh_detail': self._refresh_detail,
            'refresh_pending': pending_unconfirmed, 'loading': loading,
            'layout': LAYOUT_PROFILE['name'], 'selected_source': 'highlight_pixel',
            'entry_method': self.entry_method, 'entry_label': self._entry_label,
            'list_mode': self._list_mode,
            'condition_text': condition_text, 'condition_observed': bool(condition_text),
            'quantity_source': 'ocr' if mq else 'pixel_glyph',
            'frame_ocr_lines': frame_lines[:120],
            'select_count': self._select_count, 'read_count': self._read_count,
            'inventory_meta': dict(self._inv_meta),
        }
        st = sku.SpecState(
            dimensions=state_dims, active=active, echo_text=echo_text, echo_complete=echo_complete,
            selection_evidence=sel_evidence, price_text=price_text, price_label=price_label,
            price_cents=price_cents, price_type=ptype, price_starting=starting, price_range=range_,
            price_conflict=conflict, main_price_present=bool(price_lines) and not out_of_stock,
            quantity=qty, quantity_text=('数量 ' + str(qty)) if qty is not None else '数量未识别',
            package_spec=active.get('包规') or active.get('套装') or '',
            condition_text=condition_text, condition_observed=bool(condition_text),
            sku_id='', loading=loading, stale=stale_flag,
            refresh_confirmed=refresh_confirmed, refresh_source=refresh_source,
            stock_state=stock_state, item_match=True, out_of_stock=out_of_stock,
            no_spec_confirmed=False, raw=raw)
        return st

    # ------------------------------------------------------------------ 选择/截图
    def _visible_target(self, res, image, dim: str, target: str):
        cells, _h, _c = self._fast_cells(res, image, self._top_dim or '')
        for c in cells:
            if c['dim'] == dim and util.norm_label(c['label']) == util.norm_label(target):
                return c, cells
            if c['dim'] == dim and c['selected'] and not c.get('label'):
                pass
        return None, cells

    def select(self, dim: str, value: str) -> None:
        self._check_context()
        target = util.norm_label(value)
        if dim not in self._canon:
            raise ValueError(f'规格面板未找到维度：{dim}')
        canon_label = self._canon[dim].get(target)
        if not canon_label:
            raise ValueError(f'规格面板未找到选项：{dim}={value}')
        dim_order = [d['name'] for d in self._dims]
        dim_idx = dim_order.index(dim)
        res = self._last_res
        if res is not None and self._loading(res):
            res = None
        prev_sig = None
        found = None
        self._select_trace = []
        refined_ids: set[int] = set()
        for step in range(14):
            if res is None:
                res = self.device.capture_ocr()
                self._last_res = res
                self._note_loading(res)
            err = layout_error(res)
            if err:
                raise ValueError(err)
            if self._loading(res):
                human.pause(0.3, 0.6)
                res = None
                continue
            self._check_context()
            image = _open_image(getattr(res, 'image_png', b''))
            cell, cells = self._visible_target(res, image, dim, canon_label)
            if cell is not None:
                x1, y1, x2, y2 = cell['bbox']
                if y1 >= PANEL_SCROLL_Y0 - 5 and y2 <= PANEL_SCROLL_Y1 and \
                        CLICK_Y_MIN <= cell['center'][1] <= CLICK_Y_MAX:
                    found = cell
                    self._select_trace.append({'step': step, 'found': True, 'cell': cell['center']})
                    break
            # 决定滚动方向
            options = [o['label'] for o in next(d for d in self._dims if d['name'] == dim)['options']]
            target_idx = next((i for i, o in enumerate(options)
                               if util.norm_label(o) == target), 0)
            visible_idxs = []
            for c in cells:
                if c['dim'] != dim or not c.get('label'):
                    continue
                for i, o in enumerate(options):
                    if util.norm_label(o) == util.norm_label(c['label']):
                        visible_idxs.append(i)
                        break
            # 快速全屏 OCR 对灰显低对比度选项/3列网格个别字可能误读（如“深渊蓝”读成“深渊监”）：
            # 目标未命中但当前屏确有同维度选项时，对该屏做一次行级高分辨率复核兜底（每帧至多一次）。
            if cell is None and visible_idxs and id(res) not in refined_ids:
                refined_ids.add(id(res))
                try:
                    refined = panel_ocr.parse_screen(res, current_dim=self._top_dim, refine=True)
                    for ev in refined.get('events') or []:
                        ev_label = ev.get('label') or ''
                        if ev.get('kind') == 'option' and ev.get('group'):
                            ev_label = panel_ocr.normalize_group_label(ev_label, ev.get('group'))
                        if (ev.get('kind') == 'option' and ev.get('dim') == dim
                                and (util.norm_label(ev_label) == target
                                     or self._canonical_label(dim, ev_label) == canon_label)):
                            cell = {'dim': dim, 'label': canon_label,
                                    'bbox': ev.get('bbox'), 'center': ev.get('center'),
                                    'enabled': bool(ev.get('enabled', True)),
                                    'selected': bool(ev.get('selected', False)),
                                    'pixels': ev.get('pixels') or {}}
                            break
                except Exception:
                    cell = None
            if cell is not None and found is None:
                x1, y1, x2, y2 = cell['bbox']
                if y1 >= PANEL_SCROLL_Y0 - 5 and y2 <= PANEL_SCROLL_Y1 and \
                        CLICK_Y_MIN <= cell['center'][1] <= CLICK_Y_MAX:
                    found = cell
                    self._select_trace.append({'step': step, 'found': True, 'cell': cell['center'],
                                               'via_refine': True})
                    break
            direction = 0
            if visible_idxs:
                if target_idx > max(visible_idxs):
                    direction = 1
                elif target_idx < min(visible_idxs):
                    direction = -1
                else:
                    direction = 1 if cell is not None and cell['center'][1] > CLICK_Y_MAX else -1
            else:
                other_dims = {c['dim'] for c in cells if c.get('dim')}
                if other_dims:
                    other_idx = [dim_order.index(x) for x in other_dims if x in dim_order]
                    if other_idx and max(other_idx) > dim_idx:
                        direction = -1
                    elif other_idx and min(other_idx) < dim_idx:
                        direction = 1
                if direction == 0:
                    direction = 1 if step % 2 == 0 else -1
            self._select_trace.append({'step': step, 'found': False, 'target_idx': target_idx,
                                       'visible_idxs': visible_idxs[:8], 'dir': direction,
                                       'n_cells': len(cells),
                                       'dims': sorted({c['dim'] for c in cells if c.get('dim')})})
            if direction > 0:
                self.device.swipe(*SCROLL_DOWN)
            else:
                self.device.swipe(*SCROLL_UP)
            human.pause(0.4, 0.85)
            sig = tuple((c['dim'], util.norm_label(c.get('label', '')), c['center'])
                        for c in cells)
            res = None
            if prev_sig is not None and sig == prev_sig:
                break
            prev_sig = sig
        if found is None:
            raise ValueError(f'规格面板未定位选项：{dim}={canon_label}')
        cx, cy = found['center']
        if not (CLICK_Y_MIN <= cy <= CLICK_Y_MAX):
            raise ValueError('拒绝点击规格区外/底部操作区')
        # 选择前头部签名（文本 + 像素摘要）
        price_lines, stock_lines, promo_lines, action_lines, _sr = _extract_regions(
            res.lines or [], int(res.height or 0))
        pre_sig = _region_sig(price_lines, stock_lines, promo_lines, action_lines)
        image = _open_image(getattr(res, 'image_png', b''))
        pre_px = _px_digest(image, (40, 520, 1080, 830))
        self._check_context()
        self.device.tap(cx, cy)
        self._select_count += 1
        human.pause(0.35, 0.75)
        self._pending_select = (dim, canon_label)
        self._initial_pending = False
        self._refresh_confirmed = False
        self._refresh_source = ''
        self._refresh_seen_loading = False
        self._pre_select_sig = pre_sig
        self._pre_select_px = pre_px
        self._pre_select_at = time.monotonic()
        self._settle_first_sig = None
        self._refresh_detail = {}
        self._last_res = None

    def close_panel(self) -> None:
        if self.opened:
            self.device.back()
            human.pause(0.45, 0.90)
            self.opened = False
            self._last_res = None

    def capture_region_png(self, kind: str):
        info = self._check_context()
        if info.get('short') != 'TTDetailActivity':
            return None
        res = self._last_res
        png = getattr(res, 'image_png', b'') if res is not None else b''
        if png:
            try:
                return _crop_png(png, REGION_BOUNDS)
            except Exception:
                return None
        return self.device.capture_region_png(kind, REGION_BOUNDS)

    def region_info(self, kind: str) -> dict:
        x1, y1, x2, y2 = REGION_BOUNDS
        return {'type': kind, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2,
                'layout': LAYOUT_PROFILE['name'], 'source': 'cached_panel_frame'}

    def take_extra_screenshots(self) -> list[dict]:
        """补充各维度选中项的真实区域截图（来自选中期真实帧裁剪，不额外截图）。

        主截图取最终读数帧；若选中项滚出视口（或最终帧裁掉了高亮），仅凭主截图无法
        复核该维度与价格的对应关系，因此对每个仍有缓存选中帧的维度都补充一张。
        """
        out = []
        for dim, rec in list(self._dim_shots.items()):
            if not rec.get('png'):
                continue
            if util.norm_label(self._active.get(dim, '')) != util.norm_label(rec.get('value', '')):
                continue
            out.append({
                'kind': 'sku_selected_option', 'png': rec['png'],
                'region': rec['region'],
                'payload': {'dim': dim, 'value': rec['value'], 'bbox': rec.get('bbox'),
                            'pixels': rec.get('pixels') or {},
                            'collected_at': rec.get('collected_at')},
                'note': '选中规格组合的补充区域截图（%s=%s，来自选中期真实帧裁剪）' % (dim, rec['value']),
            })
        return out[:2]
