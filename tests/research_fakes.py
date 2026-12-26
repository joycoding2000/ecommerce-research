"""M0.2-A 离线模拟设备/适配器与测试夹具（只用于 tests，不进入正式研究库）。"""
from __future__ import annotations

import copy
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote

from ocr import OcrLine, OcrResult
from ui import AccessBlocked, hierarchy, node_xml

from research import evidence as ev_mod
from research import parsing, sku, util
from research.sku_real import find_spec_entry


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


# ---------------------------------------------------------------------------
# 商品/SKU 规格夹具
# ---------------------------------------------------------------------------

@dataclass
class FakeSkuOption:
    label: str
    enabled: bool = True
    state: str = '可选'
    stockout_badge: bool = False


@dataclass
class FakeSkuDimension:
    name: str
    options: list[FakeSkuOption]
    expected_count: int | None = None


@dataclass
class FakeSkuSpec:
    dimensions: list[FakeSkuDimension]
    default_active: dict[str, str] = field(default_factory=dict)
    default_price_cents: int = 29900
    prices: dict[tuple, int] = field(default_factory=dict)
    price_fn: Callable | None = None
    out_of_stock_combos: set[tuple] = field(default_factory=set)
    conflict_combos: set[tuple] = field(default_factory=set)
    starting_combos: set[tuple] = field(default_factory=set)
    range_combos: set[tuple] = field(default_factory=set)
    pre_only_combos: set[tuple] = field(default_factory=set)
    normal_price_combos: set[tuple] = field(default_factory=set)
    condition_text: str = ''
    quantity: int | None = 1
    quantity_overrides: dict[tuple, int | None] = field(default_factory=dict)
    stale_reads_after_select: int = 0
    stale_forever: bool = False
    loading_reads_after_select: int = 0
    # 刷新确认/可售状态夹具：refresh_confirmed=False 模拟“稳定但无法确认已刷新对应当前SKU”
    refresh_confirmed: bool = True
    refresh_source: str = 'fixture'
    stock_state_override: str = ''  # 非空则覆盖派生 stock_state（如 unknown）
    ignore_select: set[tuple[str, str]] = field(default_factory=set)
    context_lost_after_selects: int | None = None
    error_on_read: str = ''
    no_spec_confirmed: bool = False
    noise_options: list[tuple[str, str]] = field(default_factory=list)
    expected_counts: dict[str, int] = field(default_factory=dict)
    extra_issues: list[dict] = field(default_factory=list)
    evidence_mode: str = 'highlight_pixel'  # highlight_pixel / echo_text / click_only / none
    fail_screenshot: bool = False
    entry_mode: str = 'spec_entry'  # spec_entry / cart_fallback / no_entry
    crash_after_selects: int | None = None  # 模拟硬崩溃：KeyboardInterrupt（不被 except Exception 吞掉）


def dims_simple(colors=('黑色', '沙暴棕', '深渊蓝'), sizes=('S', 'M', 'L'),
                disabled_colors=(), stockout_colors=(), stockout_sizes=()) -> list[FakeSkuDimension]:
    out = [FakeSkuDimension('颜色', [
        FakeSkuOption(c, enabled=c not in disabled_colors,
                      state=('灰显禁选' if c in disabled_colors else
                             ('缺货' if c in stockout_colors else '可选')),
                      stockout_badge=(c in stockout_colors)) for c in colors])]
    if sizes:
        out.append(FakeSkuDimension('尺码', [
            FakeSkuOption(s, enabled=True,
                          state=('缺货' if s in stockout_sizes else '可选'),
                          stockout_badge=(s in stockout_sizes)) for s in sizes]))
    return out


def _money(cents: int) -> str:
    if cents % 100 == 0:
        return str(cents // 100)
    return f'{cents / 100:.2f}'


@dataclass
class FakeProduct:
    item_id: str
    title_full: str
    list_title: str | None = None
    item_id_short: str = ''
    seller_id: str = ''
    title_ui: str | None = None
    list_price_text: str = '¥399'
    list_sales: str = '已售 30件'
    list_extras: list[str] = field(default_factory=list)
    detail_prices: list[str] = field(default_factory=lambda: ['店铺优惠后¥299', '优惠前¥399'])
    sales: str = '已售 120件'
    discounts: list[str] = field(default_factory=lambda: ['官方立减80元', '满300减30'])
    attributes: list[str] = field(default_factory=lambda: ['货号: LY-001', '材质: 锦纶', '功能: 防风'])
    review_entry: str = '评价·128'
    image_ref: str | None = None
    detail_page_ids: list[str] | None = None  # None=只出现 item_id
    detail_fail_times: int = 0
    detail_fail_always: bool = False
    sku: FakeSkuSpec | None = None
    block_on_open: str = ''  # '' / 'detail_tap' / 'detail_ui'

    def __post_init__(self):
        if self.list_title is None:
            self.list_title = self.title_full[:14]


@dataclass
class FakeShop:
    name: str = '示例旗舰店'
    url: str = 'https://longya.tmall.com/?shop_id=700001'
    brand_target: str = '龙牙'
    shop_id: str = '700001'
    seller_id: str = '900001'
    relation: str = 'owner_specified_official'
    brand_policy: str = 'official'
    url_match: bool = True


# ---------------------------------------------------------------------------
# 模拟设备
# ---------------------------------------------------------------------------

SHOP_ALL_BOUNDS = (280, 200, 460, 250)


class FakeDevice:
    def __init__(self, shop: FakeShop, products: list[FakeProduct], *, per_screen: int = 2,
                 stall_swipe: bool = False, hide_end_marker: bool = False,
                 clock: FakeClock | None = None, block_on: set[str] | None = None,
                 block_keyword_next: bool = False):
        self.shop = shop
        self.products = products
        self.per_screen = max(1, int(per_screen))
        self.stall_swipe = stall_swipe
        self.hide_end_marker = hide_end_marker
        self.clock = clock or FakeClock()
        self.block_on = set(block_on or set())
        self.block_keyword_next = block_keyword_next
        self.state = 'closed'
        self.page = 0
        self.current: int | None = None
        self.panel_open = False
        self.panel_selects = 0
        self.detail_enters = 0
        self.panel_opens = 0
        self.panel_closes = 0
        self.swipes = 0
        self.list_ocr_calls = 0
        self.detail_visits: dict[str, int] = {}
        self.forbidden_taps: list[str] = []
        self.wrong_taps: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.region_requests: list[tuple[str, tuple | None]] = []
        self.panel_bottom_taps: list[str] = []
        self._fail_remaining = {p.item_id: p.detail_fail_times for p in products}
        self.last_detection: str = ''
        self.crash_fired: set[str] = set()

    # ---- 工具 ----
    @property
    def total_calls(self) -> int:
        return len(self.calls)

    def _clock_tick(self, sec: float = 0.02) -> None:
        self.clock.advance(sec)

    def _rec(self, name: str, detail: str = '') -> None:
        self.calls.append((name, detail))
        self._clock_tick()

    def _maybe_block_after(self, event: str) -> bool:
        if event in self.block_on:
            self.block_on.discard(event)
            self.state = 'blocked'
            return True
        return False

    def _blocked_error(self) -> AccessBlocked:
        self.last_detection = 'Ext2ContainerActivity'
        return AccessBlocked('安全验证页面：Ext2ContainerActivity')

    def _current_product(self) -> FakeProduct | None:
        if self.current is None:
            return None
        return self.products[self.current]

    # ---- 设备接口 ----
    def preflight_check(self) -> dict:
        self._rec('preflight_check')
        if self.state == 'blocked':
            raise self._blocked_error()
        if 'preflight' in self.block_on:
            self.block_on.discard('preflight')
            self.state = 'blocked'
            raise self._blocked_error()
        return self.act_info()

    def act_info(self) -> dict:
        self._rec('act_info', self.state)
        if self.state == 'blocked':
            raise self._blocked_error()
        if self.state in ('shop', 'list'):
            intent = (f'Intent {{ cmp=com.taobao.taobao/.shop.ShopActivity (has extras) }} '
                      f'shopId={self.shop.shop_id} sellerId={self.shop.seller_id}')
            return {'package': 'com.taobao.taobao', 'activity': 'com.taobao.taobao.shop.ShopActivity',
                    'short': 'ShopActivity', 'intent': intent}
        if self.state == 'detail':
            p = self._current_product()
            if p is None:
                return {'package': 'com.taobao.taobao', 'short': 'HomeActivity', 'intent': ''}
            title = p.title_full
            pic = p.image_ref or f'https://img.alicdn.com/imgextra/i1/O1CN01abc/{p.seller_id or self.shop.seller_id}/!!{p.item_id}-0-item_pic.jpg'
            url = (f'https://item.taobao.com/item.htm?id={p.item_id}'
                   f'&title={quote(title, safe="")}&price=299'
                   f'&pic_path={quote(pic, safe="")}')
            intent = (f'Intent {{ cmp=com.taobao.taobao/.detail.TTDetailActivity (has extras) }} '
                      f'dat={url}')
            return {'package': 'com.taobao.taobao', 'activity': 'com.taobao.taobao.detail.TTDetailActivity',
                    'short': 'TTDetailActivity', 'intent': intent}
        return {'package': '', 'activity': '', 'short': '', 'intent': ''}

    def current_activity_short(self) -> str:
        return self.act_info().get('short', '')

    def start_url(self, url: str) -> None:
        self._rec('start_url', url)
        m = re.search(r'[?&]id=(\d{5,24})', str(url or ''))
        if m:
            idx = next((i for i, p in enumerate(self.products)
                        if str(p.item_id) == m.group(1)), None)
            if idx is not None:
                self.page = 0
                self.current = idx
                self.panel_open = False
                self.state = 'detail'
                return
        self.page = 0
        self.current = None
        self.panel_open = False
        self.state = 'shop'

    def dump_ui(self):
        self._rec('dump_ui', self.state)
        if self.state == 'blocked':
            raise self._blocked_error()
        if self.state == 'shop':
            return _parse_xml(hierarchy(
                node_xml(self.shop.name, bounds=(20, 20, 500, 70)),
                node_xml('全部宝贝', clickable=True, bounds=SHOP_ALL_BOUNDS),
                node_xml('关注', clickable=True, bounds=(600, 200, 700, 250)),
            ))
        if self.state == 'detail':
            p = self._current_product()
            if p is None:
                raise ValueError('详情状态无商品')
            if 'detail_ui' in self.block_on or p.block_on_open == 'detail_ui':
                self.block_on.discard('detail_ui')
                self.state = 'blocked'
                self.last_detection = 'dump_ui_block'
                return _parse_xml(hierarchy(
                    node_xml('安全验证', bounds=(0, 0, 1080, 200)),
                    node_xml('请拖动滑块完成验证', bounds=(0, 220, 1080, 300)),
                ))
            return _parse_xml(self._detail_xml(p))
        return _parse_xml(hierarchy(node_xml(self.shop.name, bounds=(20, 20, 500, 70))))

    def _detail_xml(self, p: FakeProduct) -> bytes:
        y = 90
        parts = [
            node_xml(self.shop.name, bounds=(20, 20, 500, 70)),
            node_xml(p.title_ui if p.title_ui is not None else p.title_full,
                     bounds=(20, y, 1060, y + 110)),
        ]
        y = 230
        for line in p.detail_prices:
            parts.append(node_xml(line, bounds=(20, y, 900, y + 40)))
            y += 46
        if p.sales:
            parts.append(node_xml(p.sales, bounds=(20, y, 500, y + 36)))
            y += 42
        for d in p.discounts:
            parts.append(node_xml(d, bounds=(20, y, 700, y + 34)))
            y += 38
        for a in p.attributes:
            parts.append(node_xml(a, bounds=(20, y, 700, y + 34)))
            y += 38
        if p.review_entry:
            parts.append(node_xml(p.review_entry, clickable=True,
                                  bounds=(20, y + 10, 260, y + 60)))
        ids = p.detail_page_ids if p.detail_page_ids is not None else [p.item_id]
        for pid in ids:
            parts.append(node_xml(f'商品ID: {pid}', bounds=(20, y + 120, 500, y + 160)))
        entry_mode = p.sku.entry_mode if p.sku else 'no_entry'
        if entry_mode == 'spec_entry':
            parts.append(node_xml('选择规格', clickable=True, bounds=(40, 900, 360, 960)))
        parts += [
            node_xml('加入购物车', clickable=True,
                     bounds=(600, 2180, 900, 2240) if entry_mode == 'cart_fallback' else (560, 1500, 900, 1560)),
            node_xml('立即购买', clickable=True, bounds=(920, 2180, 1060, 2240)),
            node_xml('领券购买', clickable=True, bounds=(300, 1500, 520, 1560)),
            node_xml('结算', clickable=True, bounds=(300, 1600, 520, 1660)),
        ]
        return hierarchy(*parts)

    def _shop_ocr(self) -> list[OcrLine]:
        return [
            OcrLine(self.shop.name, 20, 20, 460, 50),
            OcrLine('首页', 40, 200, 100, 44),
            OcrLine('全部宝贝', 280, 200, 180, 50),
            OcrLine('新品', 500, 200, 100, 44),
            OcrLine('关注', 620, 200, 100, 44),
            OcrLine('龙牙推荐外套', 60, 700, 300, 44),
            OcrLine('¥399', 60, 760, 180, 40),
            OcrLine('已售 99件', 300, 760, 180, 40),
        ]

    def _page_indices(self) -> list[int]:
        start = self.page * self.per_screen
        return list(range(start, min(len(self.products), start + self.per_screen)))

    def _last_page(self) -> int:
        if not self.products:
            return 0
        return max(0, (len(self.products) + self.per_screen - 1) // self.per_screen - 1)

    def _list_ocr(self) -> list[OcrLine]:
        lines = [
            OcrLine(f'全部宝贝 ({len(self.products)})', 20, 40, 320, 44),
            OcrLine('综合', 30, 120, 80, 36),
            OcrLine('销量', 140, 120, 80, 36),
            OcrLine('价格', 250, 120, 80, 36),
            OcrLine('筛选', 360, 120, 80, 36),
        ]
        for pos, idx in enumerate(self._page_indices()):
            p = self.products[idx]
            row = pos // 2
            col = pos % 2
            x0 = 20 if col == 0 else 560
            y0 = 270 + row * 520
            lines.append(OcrLine(p.list_title or p.title_full[:14], x0 + 20, y0, 420, 56))
            lines.append(OcrLine(p.list_price_text, x0 + 20, y0 + 110, 200, 38))
            lines.append(OcrLine(p.list_sales, x0 + 250, y0 + 110, 200, 38))
            for k, ex in enumerate(p.list_extras[:3]):
                lines.append(OcrLine(ex, x0 + 20, y0 + 165 + k * 40, 360, 34))
        if self.page >= self._last_page() and not self.hide_end_marker:
            lines.append(OcrLine('没有更多了', 40, 2200, 320, 44))
        return lines

    def capture_ocr(self) -> OcrResult:
        self._rec('capture_ocr', self.state)
        if self.state == 'blocked':
            raise self._blocked_error()
        if self.block_keyword_next:
            self.block_keyword_next = False
            self.last_detection = 'ocr_keyword'
            self._rec('capture_ocr', 'blocked_keyword')
            return OcrResult(1080, 2400, [
                OcrLine('安全验证', 200, 600, 300, 50),
                OcrLine('请拖动滑块完成验证', 150, 700, 500, 50),
            ])
        if 'list_ocr' in self.block_on and self.state == 'list':
            self.block_on.discard('list_ocr')
            self.state = 'blocked'
            self.last_detection = 'list_ocr_blocked'
            return OcrResult(1080, 2400, [
                OcrLine('安全验证', 200, 600, 300, 50),
                OcrLine('请拖动滑块完成验证', 150, 700, 500, 50),
            ])
        if self.state == 'shop':
            return OcrResult(1080, 2400, self._shop_ocr())
        if self.state == 'list':
            self.list_ocr_calls += 1
            return OcrResult(1080, 2400, self._list_ocr())
        if self.state == 'detail':
            p = self._current_product()
            if p is not None and self.panel_open:
                return OcrResult(1080, 2400, self._panel_ocr(p))
            return OcrResult(1080, 2400, [
                OcrLine(self.shop.name, 20, 20, 460, 50),
                OcrLine(p.title_ui if p and p.title_ui is not None else (p.title_full if p else ''),
                        20, 90, 1000, 100),
            ])
        return OcrResult(1080, 2400, [])

    def capture_ocr_fast(self) -> OcrResult:
        """离线夹具的快速路径：与 capture_ocr 同数据源，仅记录调用名（不改变夹具语义）。"""
        self._rec('capture_ocr_fast', self.state)
        return self.capture_ocr()

    def _panel_ocr(self, p: FakeProduct) -> list[OcrLine]:
        lines = [OcrLine('店铺优惠后¥299', 40, 520, 500, 44)]
        if p.sku:
            y = 920
            for d in p.sku.dimensions:
                lines.append(OcrLine(f'{d.name}（{len(d.options)}）', 40, y, 260, 40))
                y += 70
                for o in d.options:
                    lines.append(OcrLine(o.label, 80, y, 260, 36))
                    y += 50
        lines.append(OcrLine('加入购物车', 120, 2250, 300, 50))
        return lines

    def tap(self, x: int, y: int) -> None:
        self._rec('tap', f'{x},{y}')
        self._clock_tick(0.02)
        if self.state == 'shop':
            if SHOP_ALL_BOUNDS[0] <= x <= SHOP_ALL_BOUNDS[2] and SHOP_ALL_BOUNDS[1] <= y <= SHOP_ALL_BOUNDS[3]:
                self.state = 'list'
                self.page = 0
            elif 600 <= x <= 700 and 200 <= y <= 250:
                self.forbidden_taps.append('关注')
            return
        if self.state == 'list':
            row = max(0, (y - 270) // 520)
            col = 0 if x < 540 else 1
            pos = row * 2 + col
            if pos >= self.per_screen:
                return
            idx = self.page * self.per_screen + pos
            if idx >= len(self.products):
                return
            p = self.products[idx]
            if p.detail_fail_always:
                return
            if self._fail_remaining.get(p.item_id, 0) > 0:
                self._fail_remaining[p.item_id] -= 1
                return
            self.state = 'detail'
            self.current = idx
            self.panel_open = False
            self.detail_enters += 1
            self.detail_visits[p.item_id] = self.detail_visits.get(p.item_id, 0) + 1
            if p.block_on_open == 'detail_tap' or self._maybe_block_after('detail_tap'):
                self.state = 'blocked'
            return
        if self.state == 'detail':
            p = self._current_product()
            if p is None:
                return
            if self.panel_open:
                if y >= 2150:
                    self.panel_bottom_taps.append(f'{x},{y}')
                return
            entry_mode = p.sku.entry_mode if p.sku else 'no_entry'
            if entry_mode == 'spec_entry' and 40 <= x <= 360 and 900 <= y <= 960:
                self.panel_open = True
                self.panel_opens += 1
                if self._maybe_block_after('panel_open'):
                    self.panel_open = False
                return
            if 600 <= x <= 900 and 2180 <= y <= 2240:
                if entry_mode == 'cart_fallback':
                    self.panel_open = True
                    self.panel_opens += 1
                    if self._maybe_block_after('panel_open'):
                        self.panel_open = False
                else:
                    self.forbidden_taps.append('加入购物车')
                return
            if 920 <= x <= 1060 and 2180 <= y <= 2240:
                self.forbidden_taps.append('立即购买')
            elif 300 <= x <= 520 and 1500 <= y <= 1660:
                self.forbidden_taps.append('领券购买/结算')
            return
        if self.state == 'blocked':
            return
        self.wrong_taps.append(f'{x},{y}')

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int = 420) -> None:
        self._rec('swipe', f'{x1},{y1}->{x2},{y2}')
        self._clock_tick(0.05)
        if self.state == 'list' and not self.stall_swipe:
            if self.page < self._last_page():
                self.page += 1
            self.swipes += 1
        if self._maybe_block_after('list_swipe_after'):
            pass
        if 'list_swipe_after' in self.block_on:
            self.block_on.discard('list_swipe_after')
            self.state = 'blocked'

    def drag_scroll(self, x: int = 540, y1: int = 1900, y2: int = 800) -> None:
        """离线夹具的稳定滚动：与 swipe 同样翻页，但记录为 drag_scroll。"""
        self._rec('drag_scroll', f'{x},{y1}->{y2}')
        self._clock_tick(0.05)
        if self.state == 'list' and not self.stall_swipe:
            if self.page < self._last_page():
                self.page += 1
            self.swipes += 1
        if self._maybe_block_after('drag_scroll_after'):
            pass
        self._maybe_block_after('list_swipe_after')

    def back(self) -> None:
        self._rec('back', self.state)
        if self.state == 'detail':
            if self.panel_open:
                self.panel_open = False
                self.panel_closes += 1
            else:
                self.state = 'list'
                self.current = None
        elif self.state == 'list':
            self.state = 'shop'
        elif self.state == 'shop':
            self.state = 'closed'

    def capture_region_png(self, kind: str, bounds) -> bytes:
        self._rec('capture_region_png', kind)
        if self.state == 'blocked':
            raise self._blocked_error()
        self.region_requests.append((kind, tuple(bounds) if bounds else None))
        # 仅返回小区域合成图，绝不返回整屏图
        return ev_mod.make_region_png(160, 40, (230, 240, 250))

    # ---- SKU 适配器 ----
    def open_sku_adapter(self, detail_ui, shop, item_id: str, gate=None, *,
                         allow_cart_fallback: bool = False):
        self._rec('open_sku_adapter', item_id)
        p = None
        for item in self.products:
            if item.item_id == item_id:
                p = item
                break
        if p is None:
            raise ValueError('模拟设备中未找到商品：' + str(item_id))
        return FakeSkuAdapter(self, p, detail_ui, gate,
                              allow_cart_fallback=allow_cart_fallback)


def _parse_xml(raw: bytes):
    from ui import parse_ui
    return parse_ui(raw)


# ---------------------------------------------------------------------------
# 模拟规格面板适配器
# ---------------------------------------------------------------------------

class FakeSkuAdapter(sku.SkuPanelAdapter):
    def __init__(self, device: FakeDevice, product: FakeProduct, detail_ui, gate=None, *,
                 allow_cart_fallback: bool = False):
        self.allow_cart_fallback = bool(allow_cart_fallback)
        self.device = device
        self.product = product
        self.detail_ui = detail_ui
        self.gate = gate or device
        self.entry_method = 'unconfirmed'
        self.spec = product.sku
        self.panel_open = False
        self.active: dict[str, str] = {}
        self.select_count = 0
        self.select_calls: list[tuple[str, str]] = []
        self.read_count = 0
        self.screenshot_calls = 0
        self.stale_remaining = 0
        self.loading_remaining = 0
        self.stale_snapshot: sku.SpecState | None = None
        self.error_open = ''
        if self.spec is not None:
            self.active = dict(self.spec.default_active)

    @property
    def blocked(self) -> bool:
        return bool(getattr(self.gate, 'blocked', False)) or self.device.state == 'blocked'

    def open_spec_panel(self) -> bool:
        if self.spec is None:
            return False
        if self.device.state == 'blocked':
            self.gate.act_info()  # 触发 AccessBlocked
        if self.panel_open:
            return True
        center, label, method = find_spec_entry(self.detail_ui,
                                                allow_cart_fallback=self.allow_cart_fallback)
        if not center:
            self.entry_method = 'unconfirmed'
            return False
        self.entry_method = method
        self.gate.tap(center[0], center[1])
        if self.device.state == 'blocked' or not self.device.panel_open:
            if self.device.state == 'blocked':
                self.gate.act_info()
            return False
        self.panel_open = True
        return True

    def inventory(self) -> sku.Inventory:
        spec = self.spec
        dims: list[sku.SpecDimension] = []
        expected: dict[str, int] = {}
        # 噪声项按产品配置附加到对应维度（用于验证引擎拒绝）
        noise_by_dim: dict[str, list[str]] = {}
        for dname, lbl in spec.noise_options:
            noise_by_dim.setdefault(dname, []).append(lbl)
        for d in spec.dimensions:
            opts = []
            for o in d.options:
                opts.append(sku.SpecOption(
                    label=o.label, enabled=o.enabled, state=o.state, selected=False,
                    raw_label=o.label, stockout_badge=o.stockout_badge))
            for n in noise_by_dim.get(d.name, []):
                opts.append(sku.SpecOption(label=n, enabled=True, state='可选', raw_label=n))
            exp = spec.expected_counts.get(d.name, d.expected_count)
            dims.append(sku.SpecDimension(d.name, opts, expected_count=exp))
            if exp is not None:
                expected[d.name] = exp
        if spec.expected_counts:
            expected = dict(spec.expected_counts)
        return sku.Inventory(dimensions=dims, expected_counts=expected,
                             issues=list(spec.extra_issues), noise_rejected=[],
                             raw_events=[{'kind': 'fixture', 'dims': [d.name for d in spec.dimensions]}],
                             no_spec_confirmed=spec.no_spec_confirmed,
                             raw={'fixture': 'FakeSkuAdapter', 'dimensions': [d.name for d in spec.dimensions]})

    def wait_refresh(self, timeout: float = 5.0) -> None:
        return None

    def _combo_key(self) -> tuple:
        return tuple(self.active.get(d.name, '') for d in self.spec.dimensions)

    def _complete(self) -> bool:
        if not self.spec.dimensions:
            return bool(self.spec.no_spec_confirmed)
        return all(d.name in self.active for d in self.spec.dimensions)

    def _price_for(self) -> dict[str, Any]:
        spec = self.spec
        complete = self._complete()
        key = self._combo_key()
        out: dict[str, Any] = {
            'price_text': '', 'price_label': '', 'price_cents': None, 'price_type': '',
            'price_starting': False, 'price_range': False, 'price_conflict': False,
            'main_price_present': True, 'out_of_stock': False,
            'condition_text': spec.condition_text,
            'condition_observed': bool(spec.condition_text),
            'quantity': spec.quantity_overrides.get(key, spec.quantity),
        }
        if spec.price_fn is not None:
            res = spec.price_fn(dict(self.active), complete, spec) or {}
            out.update(res)
            if 'condition_observed' not in res:
                out['condition_observed'] = bool(out.get('condition_text'))
            return out
        if not complete:
            out.update({'price_text': '¥299起', 'price_label': '优惠后起', 'price_cents': 29900,
                        'price_type': 'discount', 'price_starting': True})
            return out
        if key in spec.out_of_stock_combos:
            out.update({'price_text': '无货 到货提醒 加入购物车 找相似', 'price_label': '',
                        'price_cents': None, 'price_type': '', 'main_price_present': False,
                        'out_of_stock': True})
            return out
        if key in spec.conflict_combos:
            out.update({'price_text': '店铺优惠后¥299 限时补贴后¥319', 'price_label': '优惠后',
                        'price_cents': 29900, 'price_type': 'discount', 'price_conflict': True})
            return out
        if key in spec.pre_only_combos:
            out.update({'price_text': '优惠前¥399', 'price_label': '优惠前', 'price_cents': 39900,
                        'price_type': 'pre'})
            return out
        if key in spec.starting_combos:
            out.update({'price_text': '优惠后 ¥299起', 'price_label': '优惠后起',
                        'price_cents': 29900, 'price_type': 'discount', 'price_starting': True})
            return out
        if key in spec.range_combos:
            out.update({'price_text': '店铺优惠后¥299至¥399', 'price_label': '优惠后',
                        'price_cents': 29900, 'price_type': 'discount', 'price_range': True})
            return out
        cents = int(spec.prices.get(key, spec.default_price_cents))
        if key in spec.normal_price_combos:
            out.update({'price_text': f'¥{_money(cents)}', 'price_label': '销售价',
                        'price_cents': cents, 'price_type': 'normal'})
        else:
            out.update({'price_text': f'店铺优惠后¥{_money(cents)}', 'price_label': '优惠后',
                        'price_cents': cents, 'price_type': 'discount'})
        return out

    def _build_state(self, *, force_item_match: bool = True) -> sku.SpecState:
        spec = self.spec
        dims_out: list[sku.SpecDimension] = []
        for d in spec.dimensions:
            opts = []
            for o in d.options:
                sel = util.norm_label(self.active.get(d.name, '')) == util.norm_label(o.label)
                opts.append(sku.SpecOption(label=o.label, enabled=o.enabled, state=o.state,
                                           selected=sel, raw_label=o.label,
                                           stockout_badge=o.stockout_badge))
            dims_out.append(sku.SpecDimension(d.name, opts, d.expected_count))
        # 噪声项不影响选中态/回显完整性
        active = {k: v for k, v in self.active.items()
                  if any(d.name == k for d in spec.dimensions)}
        echo_parts = [f'{d.name}={active[d.name]}' for d in spec.dimensions if d.name in active]
        echo = '橙色高亮选中：' + '；'.join(echo_parts)
        complete = self._complete()
        mode = spec.evidence_mode
        sel_ev: list[dict] = []
        if mode == 'highlight_pixel':
            for d in spec.dimensions:
                if d.name in active:
                    sel_ev.append({'dim': d.name, 'value': active[d.name],
                                   'source': 'highlight_pixel', 'selected': True,
                                   'pixels': {'orange': 0.12, 'dark': 0.02, 'gray': 0.01},
                                   'bbox': [100, 1000, 240, 1040]})
        elif mode == 'echo_text':
            sel_ev = []
        elif mode == 'click_only':
            sel_ev = [{'dim': d.name, 'value': active[d.name], 'source': 'click_coord',
                       'selected': True} for d in spec.dimensions if d.name in active]
            echo = ''
        elif mode == 'none':
            sel_ev = []
            echo = ''
            complete = False
        price = self._price_for()
        out_of_stock = bool(price.get('out_of_stock'))
        stock_state = (spec.stock_state_override
                       or ('out_of_stock' if out_of_stock else 'in_stock'))
        raw = {
            'fixture': 'FakeSkuAdapter', 'item_id': self.product.item_id,
            'active': dict(active), 'price_text': price['price_text'],
            'price_label': price['price_label'], 'price_cents': price['price_cents'],
            'price_type': price['price_type'], 'echo_text': echo,
            'entry_method': self.entry_method,
            'selection_source': mode,
        }
        return sku.SpecState(
            dimensions=dims_out, active=active, echo_text=echo,
            echo_complete=bool(complete), selection_evidence=sel_ev,
            price_text=price['price_text'], price_label=price['price_label'],
            price_cents=price['price_cents'], price_type=price.get('price_type', ''),
            price_starting=bool(price.get('price_starting')),
            price_range=bool(price.get('price_range')),
            price_conflict=bool(price.get('price_conflict')),
            main_price_present=bool(price.get('main_price_present', True)),
            quantity=price.get('quantity'), quantity_text=f"数量 {price.get('quantity')}",
            package_spec='', condition_text=price.get('condition_text', ''),
            condition_observed=bool(price.get('condition_observed')),
            sku_id='', loading=False, stale=False,
            refresh_confirmed=bool(spec.refresh_confirmed),
            refresh_source=str(spec.refresh_source or ''),
            stock_state=stock_state,
            item_match=bool(force_item_match), out_of_stock=out_of_stock,
            no_spec_confirmed=bool(spec.no_spec_confirmed), error='', raw=raw)

    def read_state(self) -> sku.SpecState:
        self.read_count += 1
        self.device._clock_tick(0.01)
        if self.device.state == 'blocked' or getattr(self.gate, 'blocked', False):
            self.gate.act_info()  # 触发 AccessBlocked，闸门锁死
        if self.spec is None:
            return sku.SpecState(error='无规格配置', item_match=True)
        if self.spec.error_on_read:
            return sku.SpecState(error=self.spec.error_on_read, item_match=True)
        key = self.device.state
        if key != 'detail' or self.device.current is None or self.device.products[self.device.current] is not self.product:
            return sku.SpecState(item_match=False, error='context_lost')
        if not self.device.panel_open:
            return sku.SpecState(item_match=False, error='panel_closed')
        if self.spec.context_lost_after_selects is not None and self.select_count >= self.spec.context_lost_after_selects:
            return self._build_state(force_item_match=False)
        if self.loading_remaining > 0:
            self.loading_remaining -= 1
            st = self._build_state()
            st.loading = True
            return st
        if self.stale_remaining > 0 and self.stale_snapshot is not None:
            self.stale_remaining -= 1
            st = copy.deepcopy(self.stale_snapshot)
            st.stale = True
            return st
        return self._build_state()

    def select(self, dim: str, value: str) -> None:
        if self.device.state == 'blocked' or getattr(self.gate, 'blocked', False):
            self.gate.act_info()
        spec = self.spec
        if spec is None:
            raise ValueError('无规格配置')
        dim_obj = next((d for d in spec.dimensions if d.name == dim), None)
        if dim_obj is None:
            raise ValueError('未找到维度：' + dim)
        target = next((o for o in dim_obj.options
                       if util.norm_label(o.label) == util.norm_label(value)), None)
        if target is None:
            raise ValueError('未找到选项：' + dim + '=' + value)
        if not target.enabled and not target.stockout_badge:
            raise ValueError('选项灰显/缺货，不点击：' + dim + '=' + value)
        self.device.panel_selects += 1
        self.select_count += 1
        self.select_calls.append((dim, target.label))
        self.device._clock_tick(0.03)
        if 'panel_select' in self.device.block_on:
            self.device.block_on.discard('panel_select')
            self.device.state = 'blocked'
            self.gate.act_info()  # raises AccessBlocked
        old_state = self._build_state()
        # 记录旧状态作为残留旧价/延迟刷新快照
        self.stale_snapshot = old_state
        if (dim, target.label) in spec.ignore_select:
            return  # 选中未生效（用于选中回显不一致测试）
        order = [d.name for d in spec.dimensions]
        idx = order.index(dim)
        self.active[dim] = target.label
        # 切换上级/同级维度时清空更深维度选中，模拟真实联动
        for lower in order[idx + 1:]:
            self.active.pop(lower, None)
        if spec.stale_forever:
            self.stale_remaining = 10 ** 9
        elif spec.stale_reads_after_select > 0:
            self.stale_remaining = int(spec.stale_reads_after_select)
        if spec.loading_reads_after_select > 0:
            self.loading_remaining = int(spec.loading_reads_after_select)
        if (spec.crash_after_selects is not None
                and self.select_count >= int(spec.crash_after_selects)
                and self.product.item_id not in self.device.crash_fired):
            self.device.crash_fired.add(self.product.item_id)
            raise KeyboardInterrupt('simulated hard crash during sku select')

    def close_panel(self) -> None:
        if self.device.state == 'blocked':
            return
        if self.panel_open:
            self.gate.back()
            self.panel_open = False

    def capture_region_png(self, kind: str):
        self.screenshot_calls += 1
        if self.spec is None or self.spec.fail_screenshot:
            return None
        if self.device.state == 'blocked' or getattr(self.gate, 'blocked', False):
            self.gate.act_info()
        self.device._clock_tick(0.01)
        color = {'sku_selected_price': (240, 230, 220), 'sku_out_of_stock': (220, 220, 220),
                 'sku_spec_anomaly': (250, 230, 230), 'sku_ocr_conflict': (255, 220, 220)}.get(
            kind, (235, 235, 235))
        return ev_mod.make_region_png(120, 60, color)

    def region_info(self, kind: str) -> dict:
        return {'type': kind, 'x1': 0, 'y1': 430, 'x2': 1080, 'y2': 2150,
                'note': 'fake 区域元数据（实际合成小图 120x60）'}
