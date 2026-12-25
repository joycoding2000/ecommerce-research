"""M0.2-A-FIX 离线回归：真实适配器解析逻辑（非 FakeSkuAdapter）+ 刷新/选中/可售/布局。

说明：这里的 ScriptedRealDevice 只模拟 OCR 帧与点击几何，不冒充真机；
真实商品上下文、加载信号与面板布局仍待 M0.2-B 真机验证。
"""
from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from io import BytesIO
from unittest import mock
from urllib.parse import quote

from ocr import OcrLine, OcrResult
from ui import AccessBlocked, hierarchy, node_xml, parse_ui

from research import cli, parsing, sku, util
from research.evidence import EvidenceStore, make_region_png
from research.sku_real import (LAYOUT_HEIGHT, LAYOUT_WIDTH, RealSkuPanelAdapter,
                               analyze_stock_state, layout_error)
from research.store import Store

AUTO = object()


def _money(cents: int) -> str:
    return str(cents // 100) if cents % 100 == 0 else f'{cents / 100:.2f}'


def _norm(s: str) -> str:
    return util.norm_label(s)


def _canon(s: str) -> str:
    # 面板清点使用 util.compact（NFKC），全角括号会规范为半角
    return util.compact(s)


class ScriptedRealDevice:
    """离线脚本化 OCR 设备：输出 1080×2400 帧，按点击更新选中态并生成高亮像素。"""

    def __init__(self, *, dims=None, default_active=None, prices=None,
                 default_price_cents=29900, price_texts=None,
                 item_id='7700001', width=LAYOUT_WIDTH, height=LAYOUT_HEIGHT,
                 loading_on_open=1, loading_after_select=1, stale_reads_after_select=0,
                 stock_mode='in_stock', action_mode='buy', stock_by_combo=None,
                 echo_override=AUTO, blank_image=False, extra_highlight=(),
                 fail_screenshot=False, context_mode='ok'):
        self.dims = dims or [('颜色', [('黑色', True), ('沙暴棕', True)]),
                             ('尺码', [('M', True), ('L', True)])]
        self.default_active = (default_active if default_active is not None
                               else {name: opts[0][0] for name, opts in self.dims})
        self.active = dict(self.default_active)
        self.item_id = str(item_id)
        self.width = int(width)
        self.height = int(height)
        self.prices = dict(prices or {})
        self.default_price_cents = int(default_price_cents)
        self.price_texts = dict(price_texts or {})
        self.loading_on_open = int(loading_on_open)
        self.loading_after_select = int(loading_after_select)
        self.stale_reads_after_select = int(stale_reads_after_select)
        self.stock_mode = stock_mode
        self.action_mode = action_mode
        self.stock_by_combo = dict(stock_by_combo or {})
        self.echo_override = echo_override
        self.blank_image = bool(blank_image)
        self.extra_highlight = set(extra_highlight)
        self.fail_screenshot = bool(fail_screenshot)
        self.context_mode = context_mode
        self.blocked = False
        self.panel_open = False
        self.taps: list[tuple[int, int]] = []
        self.outside_taps: list[tuple[int, int]] = []
        self.option_taps: list[tuple[str, str]] = []
        self.captures = 0
        self.swipes = 0
        self.backs = 0
        self.screenshot_calls = 0
        self.events: list[str] = []
        self.loading_remaining = 0
        self.stale_remaining = 0
        self._stale_price_text = ''
        self.entry_bounds = (560, 1500, 900, 1560)
        self.detail_ui = parse_ui(hierarchy(
            node_xml('龙牙离线脚本外套', bounds=(20, 20, 600, 70)),
            node_xml('选择规格', clickable=True, bounds=self.entry_bounds),
            node_xml('加入购物车', clickable=True, bounds=(60, 2180, 300, 2240)),
        ))
        self._headers: list[tuple[str, int, int]] = []
        self._option_layout: list[dict] = []
        y = 930
        for dim, opts in self.dims:
            y += 60
            self._headers.append((dim, y, len(opts)))
            for label, enabled in opts:
                y += 60
                w = max(80, 26 * len(label))
                self._option_layout.append({'dim': dim, 'label': label, 'enabled': bool(enabled),
                                            'bbox': (60, y, 60 + w, y + 34)})

    # ---- 设备接口（只实现适配器会用到的部分） ----
    def act_info(self) -> dict:
        short = 'TTDetailActivity'
        intent_id = self.item_id
        if self.context_mode == 'other_activity':
            return {'package': 'com.taobao.taobao', 'activity': 'com.taobao.taobao.HomeActivity',
                    'short': 'HomeActivity', 'intent': ''}
        if self.context_mode == 'verify':
            return {'package': 'com.taobao.taobao',
                    'activity': 'com.taobao.taobao.Ext2ContainerActivity',
                    'short': 'Ext2ContainerActivity', 'intent': ''}
        if self.context_mode == 'other_item':
            intent_id = '7999999'
        if self.context_mode == 'missing_id':
            return {'package': 'com.taobao.taobao',
                    'activity': 'com.taobao.taobao.detail.TTDetailActivity',
                    'short': 'TTDetailActivity',
                    'intent': 'Intent { cmp=com.taobao.taobao/.detail.TTDetailActivity (has extras) } '
                              'dat=https://item.taobao.com/item.htm?foo=bar'}
        url = (f'https://item.taobao.com/item.htm?id={intent_id}'
               f'&title={quote("龙牙离线脚本外套", safe="")}')
        intent = (f'Intent {{ cmp=com.taobao.taobao/.detail.TTDetailActivity (has extras) }} '
                  f'dat={url}')
        return {'package': 'com.taobao.taobao',
                'activity': 'com.taobao.taobao.detail.TTDetailActivity',
                'short': short, 'intent': intent}

    def tap(self, x: int, y: int) -> None:
        self.taps.append((int(x), int(y)))
        self.events.append('tap')
        if not self.panel_open:
            x1, y1, x2, y2 = self.entry_bounds
            if x1 <= x <= x2 and y1 <= y <= y2:
                self.panel_open = True
                self.loading_remaining = self.loading_on_open
                return
            self.outside_taps.append((int(x), int(y)))
            return
        for o in self._option_layout:
            x1, y1, x2, y2 = o['bbox']
            if x1 <= x <= x2 and y1 <= y <= y2:
                if not o['enabled']:
                    self.outside_taps.append((int(x), int(y)))
                    return
                self._stale_price_text = self._current_price_text()
                self.stale_remaining = self.stale_reads_after_select
                dim, label = o['dim'], o['label']
                order = [d for d, _ in self.dims]
                idx = order.index(dim)
                self.active[dim] = label
                for lower in order[idx + 1:]:
                    self.active.pop(lower, None)
                self.loading_remaining = self.loading_after_select
                self.option_taps.append((dim, label))
                return
        self.outside_taps.append((int(x), int(y)))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int = 420) -> None:
        self.swipes += 1
        self.events.append('swipe')

    def back(self) -> None:
        self.backs += 1
        self.events.append('back')
        self.panel_open = False

    def capture_region_png(self, kind: str, bounds):
        self.screenshot_calls += 1
        if self.fail_screenshot:
            return None
        return make_region_png(120, 60, (230, 235, 240))

    # ---- OCR 帧生成 ----
    def _combo(self):
        vals = tuple(self.active.get(name, '') for name, _ in self.dims)
        return vals if all(vals) else None

    def _current_price_text(self) -> str:
        combo = self._combo()
        if combo is None:
            return f'店铺优惠后¥{_money(self.default_price_cents)}起'
        if combo in self.price_texts:
            return self.price_texts[combo]
        cents = int(self.prices.get(combo, self.default_price_cents))
        return f'店铺优惠后¥{_money(cents)}'

    def _stock_mode_current(self) -> str:
        combo = self._combo()
        if combo in self.stock_by_combo:
            return self.stock_by_combo[combo]
        return self.stock_mode

    def _lines(self, *, loading: bool, stale_price: str | None) -> list[OcrLine]:
        lines: list[OcrLine] = []
        if loading:
            lines.append(OcrLine('加载中...', 60, 300, 220, 34))
        price_text = stale_price if stale_price is not None else self._current_price_text()
        lines.append(OcrLine(price_text, 60, 500, max(200, 26 * len(price_text)), 34))
        lines.append(OcrLine('优惠前¥399', 60, 560, 160, 34))
        lines.append(OcrLine('官方立减80元', 60, 620, 200, 34))
        lines.append(OcrLine('数量：1', 60, 680, 120, 34))
        sm = self._stock_mode_current()
        if sm == 'in_stock':
            lines.append(OcrLine('有货', 60, 720, 80, 34))
        elif sm == 'shortage':
            lines.append(OcrLine('缺货', 60, 720, 80, 34))
        # 已选回显
        if self.echo_override is AUTO:
            if self.active:
                echo = '已选：' + ' '.join(f'{d} {self.active[d]}'
                                           for d, _ in self.dims if d in self.active)
            else:
                echo = '已选：'
            lines.append(OcrLine(echo, 60, 860, max(120, 26 * len(echo)), 34))
        elif self.echo_override is not None:
            echo = str(self.echo_override)
            lines.append(OcrLine(echo, 60, 860, max(120, 26 * len(echo)), 34))
        for dim, hy, cnt in self._headers:
            lines.append(OcrLine(f'{dim}（{cnt}）', 40, hy, 200, 36))
        for o in self._option_layout:
            x1, y1, x2, y2 = o['bbox']
            lines.append(OcrLine(o['label'], x1, y1, x2 - x1, y2 - y1))
        am = self.action_mode
        if am in ('buy', 'similar_with_buy'):
            lines.append(OcrLine('加入购物车', 60, 2200, 240, 44))
            lines.append(OcrLine('立即购买', 330, 2200, 200, 44))
        if am in ('similar', 'similar_with_buy'):
            lines.append(OcrLine('找相似', 620, 2200, 140, 44))
        return lines

    def _image_png(self) -> bytes:
        from PIL import Image
        img = Image.new('RGB', (self.width, self.height), (255, 255, 255))
        if not self.blank_image:
            pix = img.load()
            for o in self._option_layout:
                x1, y1, x2, y2 = o['bbox']
                selected = _norm(self.active.get(o['dim'], '')) == _norm(o['label'])
                if (o['dim'], o['label']) in self.extra_highlight:
                    selected = True
                color = (245, 130, 40) if selected else ((140, 140, 140) if not o['enabled']
                                                         else (255, 255, 255))
                for yy in range(max(0, y1), min(self.height, y2)):
                    for xx in range(max(0, x1), min(self.width, x2)):
                        pix[xx, yy] = color
        bio = BytesIO()
        img.save(bio, format='PNG')
        return bio.getvalue()

    def capture_ocr(self) -> OcrResult:
        self.captures += 1
        self.events.append('capture')
        loading = False
        stale_price = None
        if self.loading_remaining > 0:
            loading = True
            self.loading_remaining -= 1
        elif self.stale_remaining > 0:
            stale_price = self._stale_price_text
            self.stale_remaining -= 1
        return OcrResult(width=self.width, height=self.height,
                         lines=self._lines(loading=loading, stale_price=stale_price),
                         image_png=self._image_png())


@contextlib.contextmanager
def no_real_sleep():
    with mock.patch('research.sku_real.time.sleep', lambda _s: None):
        yield


def open_adapter(sim: ScriptedRealDevice) -> RealSkuPanelAdapter:
    adapter = RealSkuPanelAdapter(sim, sim.detail_ui, {'name': '示例旗舰店'}, sim.item_id)
    with no_real_sleep():
        assert adapter.open_spec_panel()
        inv = adapter.inventory()
        assert not inv.issues, inv.issues
    return adapter


def make_real_engine_env(sim: ScriptedRealDevice):
    store = Store.connect(':memory:')
    cid = store.create_campaign('真实适配器离线测试')
    store.upsert_shop(0, '示例旗舰店', 'https://longya.tmall.com/',
                      '龙牙', relation='owner_specified_official', brand_policy='official',
                      shop_id='700001', seller_id='900001')
    shop = store.get_shop(0)
    run_id = store.create_run(cid, shop['id'])
    pid = store.upsert_product(shop['id'], item_id=sim.item_id, identity_status='verified',
                               brand_state='target', seller_id='900001',
                               title_display='龙牙离线脚本外套', title_source='intent_title')
    evidence = EvidenceStore(store, tempfile.mkdtemp(prefix='m02-real-'))
    adapter = RealSkuPanelAdapter(sim, sim.detail_ui, {'name': '示例旗舰店'}, sim.item_id)
    engine = sku.SamplingEngine(store, evidence, campaign_id=cid, run_id=run_id,
                                shop_id=shop['id'], product_id=pid, adapter=adapter,
                                clock=lambda: 1000.0, now_fn=lambda: '2026-01-01T10:00:00+08:00',
                                resume=True)
    return {'store': store, 'evidence': evidence, 'adapter': adapter, 'engine': engine,
            'cid': cid, 'pid': pid, 'sim': sim}


class TestStrictEchoParsing(unittest.TestCase):
    def test_l_xl_xxl_complete_value_no_substring(self):
        dims = [('颜色', ['黑色', '白色']), ('尺码', ['S', 'M', 'L', 'XL', 'XXL'])]
        r = parsing.parse_echo_selection(['已选：颜色 黑色 尺码 XL'], dims)
        self.assertTrue(r['found'])
        self.assertTrue(r['complete'])
        self.assertEqual(r['active'], {'颜色': '黑色', '尺码': 'XL'})
        self.assertEqual(r['problems'], [])
        self.assertEqual([e['value'] for e in r['evidence']], ['黑色', 'XL'])
        for raw, size in [('已选：黑色 L', 'L'), ('已选：黑色 S', 'S'),
                          ('已选：黑色 XXL', 'XXL'), ('已选：颜色：黑色；尺码：M', 'M')]:
            rr = parsing.parse_echo_selection([raw], dims)
            self.assertTrue(rr['complete'], (raw, rr['problems']))
            self.assertEqual(rr['active']['尺码'], size, raw)
        # 包含关系不得误配：L 不会命中 XL/XXL；未知附加 token 直接判不完整
        bad = parsing.parse_echo_selection(['已选：黑色 XL 加厚'], dims)
        self.assertFalse(bad['complete'])
        self.assertTrue(any(p['code'] == 'unknown_echo_token' and p['token'] == '加厚'
                            for p in bad['problems']))
        self.assertNotIn('尺码', [d for d, v in bad['active'].items() if v == 'L'])

    def test_similar_colors_exact_and_ambiguous_values(self):
        dims = [('颜色', ['黑色', '黑色加绒', '沙暴棕', '沙暴棕（直筒款）']), ('尺码', ['M', 'L'])]
        r1 = parsing.parse_echo_selection(['已选：沙暴棕（直筒款） M'], dims)
        self.assertTrue(r1['complete'])
        self.assertEqual(r1['active'], {'颜色': '沙暴棕（直筒款）', '尺码': 'M'})
        r2 = parsing.parse_echo_selection(['已选：沙暴棕 M'], dims)
        self.assertTrue(r2['complete'])
        self.assertEqual(r2['active']['颜色'], '沙暴棕')
        r3 = parsing.parse_echo_selection(['已选：黑色加绒 L'], dims)
        self.assertTrue(r3['complete'])
        self.assertEqual(r3['active'], {'颜色': '黑色加绒', '尺码': 'L'})
        # 片段不是完整值（“沙暴”不等于“沙暴棕”）
        r4 = parsing.parse_echo_selection(['已选：沙暴 M'], dims)
        self.assertFalse(r4['complete'])
        self.assertTrue(any(p['code'] == 'unknown_echo_token' for p in r4['problems']))

        # 同一 token 命中多个维度选项 → 歧义，不确认
        amb_dims = [('颜色', ['黑色', '白色']), ('款式', ['黑色', '白色']), ('尺码', ['M', 'L'])]
        amb = parsing.parse_echo_selection(['已选：黑色 M'], amb_dims)
        self.assertFalse(amb['complete'])
        self.assertTrue(any(p['code'] == 'ambiguous_echo_token' and p['token'] == '黑色'
                            for p in amb['problems']))
        self.assertNotIn('颜色', amb['active'])
        self.assertNotIn('款式', amb['active'])

        # 显式维度限定但值不属于该维度 → 不确认
        wrong = parsing.parse_echo_selection(['已选：颜色 XL'], dims)
        self.assertFalse(wrong['complete'])
        self.assertTrue(any(p['code'] == 'dimension_value_mismatch' and p['dim'] == '颜色'
                            for p in wrong['problems']))
        self.assertEqual(wrong['active'], {})

        # 同一维度冲突值 / 多条不同“已选”行 → 有问题，不完整
        conf = parsing.parse_echo_selection(['已选：颜色 黑色 颜色 沙暴棕 尺码 M'], dims)
        self.assertFalse(conf['complete'])
        self.assertTrue(any(p['code'] == 'conflicting_echo_value' for p in conf['problems']))
        multi = parsing.parse_echo_selection(['已选：黑色 M', '已选：白色 L'], dims)
        self.assertFalse(multi['complete'])
        self.assertTrue(any(p['code'] == 'multiple_echo_lines' for p in multi['problems']))
        # 未出现“已选”行
        none = parsing.parse_echo_selection(['黑色', 'M'], dims)
        self.assertFalse(none['found'])
        self.assertFalse(none['complete'])
        self.assertEqual(none['active'], {})

    def test_parse_echo_pairs_requires_explicit_pair(self):
        self.assertEqual(parsing.parse_echo_pairs('橙色高亮选中：颜色=黑色；尺码=M'),
                         [('颜色', '黑色'), ('尺码', 'M')])
        self.assertEqual(parsing.parse_echo_pairs('已选：尺码=L；颜色：黑色'),
                         [('尺码', 'L'), ('颜色', '黑色')])
        self.assertEqual(parsing.parse_echo_pairs('已选：尺码 XL'), [])
        self.assertEqual(parsing.parse_echo_pairs('黑色 XL'), [])


class TestRealAdapterParsing(unittest.TestCase):
    def test_echo_and_pixel_selection_real_adapter(self):
        sim = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('黑色加绒', True), ('沙暴棕', True),
                            ('沙暴棕（直筒款）', True)]),
                  ('尺码', [('S', True), ('M', True), ('L', True), ('XL', True), ('XXL', True)])],
            default_active={'颜色': '黑色', '尺码': 'L'}, blank_image=True,
            echo_override='已选：黑色 L', loading_on_open=1)
        adapter = open_adapter(sim)
        st = adapter.read_state()
        self.assertTrue(st.item_match)
        self.assertEqual(st.active, {'颜色': '黑色', '尺码': 'L'})
        self.assertTrue(st.echo_complete)
        self.assertTrue(st.refresh_confirmed)
        self.assertEqual({e['source'] for e in st.selection_evidence}, {'echo_text'})
        self.assertTrue(all(e['value'] in ('黑色', 'L') for e in st.selection_evidence))
        # L 绝不能被解释为 XL/XXL
        sim.echo_override = '已选：黑色 XL'
        st2 = adapter.read_state()
        self.assertEqual(st2.active, {'颜色': '黑色', '尺码': 'XL'})
        self.assertTrue(st2.echo_complete)
        sim.echo_override = '已选：沙暴棕（直筒款） XXL'
        st3 = adapter.read_state()
        self.assertEqual(st3.active, {'颜色': _canon('沙暴棕（直筒款）'), '尺码': 'XXL'})
        self.assertTrue(st3.echo_complete)
        # 非完整/歧义回显不得确认
        sim.echo_override = '已选：沙暴棕 XL'
        st4 = adapter.read_state()
        self.assertEqual(st4.active, {'颜色': '沙暴棕', '尺码': 'XL'})  # 精确匹配“沙暴棕”，非“沙暴棕（直筒款）”
        sim.echo_override = '已选：颜色 XL'
        st5 = adapter.read_state()
        self.assertEqual(st5.active, {})
        self.assertFalse(st5.echo_complete)
        self.assertTrue(any(p['code'] == 'dimension_value_mismatch'
                            for p in st5.raw['selection_problems']))
        sim.echo_override = '已选：黑色 L 加厚'
        st6 = adapter.read_state()
        self.assertFalse(st6.echo_complete)
        self.assertTrue(any(p['code'] == 'unknown_echo_token'
                            for p in st6.raw['selection_problems']))

    def test_pixel_highlight_and_pixel_echo_conflict(self):
        sim = ScriptedRealDevice(default_active={'颜色': '黑色', '尺码': 'M'})
        adapter = open_adapter(sim)
        st = adapter.read_state()
        self.assertTrue(st.echo_complete)
        self.assertEqual(st.active, {'颜色': '黑色', '尺码': 'M'})
        self.assertTrue(all(e['source'] == 'highlight_pixel' for e in st.selection_evidence))
        self.assertEqual(st.raw['selection_problems'], [])
        # 像素高亮黑色/M，但“已选”文字回显写沙暴棕 → 冲突，该维度不得确认
        sim.echo_override = '已选：颜色 沙暴棕 尺码 M'
        st_conf = adapter.read_state()
        self.assertNotIn('颜色', st_conf.active)
        self.assertFalse(st_conf.echo_complete)
        self.assertTrue(any(p['code'] == 'pixel_echo_conflict' and p['dim'] == '颜色'
                            for p in st_conf.raw['selection_problems']))
        # 同一维度两个高亮像素候选 → 多候选歧义，即使文字回显黑色也不确认该维度
        sim.echo_override = AUTO
        sim.extra_highlight = {('颜色', '沙暴棕')}
        st_multi = adapter.read_state()
        self.assertNotIn('颜色', st_multi.active)
        self.assertFalse(st_multi.echo_complete)
        self.assertTrue(any(p['code'] == 'pixel_multiple_selected' and p['dim'] == '颜色'
                            for p in st_multi.raw['selection_problems']))

    def test_ambiguous_echo_between_dimensions_not_confirmed(self):
        sim = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('白色', True)]),
                  ('款式', [('黑色', True), ('白色', True)]),
                  ('尺码', [('M', True), ('L', True)])],
            default_active={'颜色': '黑色', '款式': '黑色', '尺码': 'M'},
            blank_image=True, echo_override='已选：黑色 M')
        adapter = open_adapter(sim)
        st = adapter.read_state()
        self.assertNotIn('颜色', st.active)
        self.assertNotIn('款式', st.active)
        self.assertFalse(st.echo_complete)
        self.assertTrue(any(p['code'] == 'ambiguous_echo_token'
                            for p in st.raw['selection_problems']))

    def test_stock_states_shortage_unknown_and_positive(self):
        # 缺货文案（此前遗漏“缺货”）→ out_of_stock，清空价格标签/金额
        sim = ScriptedRealDevice(stock_mode='shortage', action_mode='buy')
        adapter = open_adapter(sim)
        st = adapter.read_state()
        self.assertEqual(st.stock_state, 'out_of_stock')
        self.assertTrue(st.out_of_stock)
        self.assertIsNone(st.price_cents)
        self.assertEqual(st.price_label, '')
        self.assertFalse(st.main_price_present)
        self.assertTrue(any('缺货' in x for x in st.raw['stock_evidence']['shortage_texts']))
        # 无缺货文案但也没有任何在售正面证据 → unknown（不能仅凭未发现缺货就确认可售）
        sim_unknown = ScriptedRealDevice(stock_mode='none', action_mode='none')
        adapter_u = open_adapter(sim_unknown)
        stu = adapter_u.read_state()
        self.assertEqual(stu.stock_state, 'unknown')
        self.assertFalse(stu.out_of_stock)
        self.assertEqual(stu.price_cents, 29900)  # 原文仍解析，但不得作为有效可售价格
        self.assertFalse(stu.out_of_stock)
        # 明确“有货” → in_stock；底部购买动作且无找相似 → in_stock
        sim_yes = ScriptedRealDevice(stock_mode='in_stock', action_mode='none')
        self.assertEqual(open_adapter(sim_yes).read_state().stock_state, 'in_stock')
        sim_buy = ScriptedRealDevice(stock_mode='none', action_mode='buy')
        self.assertEqual(open_adapter(sim_buy).read_state().stock_state, 'in_stock')
        # 仅“找相似”无购买动作 → out_of_stock；同时出现购买动作与找相似 → unknown
        sim_similar = ScriptedRealDevice(stock_mode='none', action_mode='similar')
        sts = open_adapter(sim_similar).read_state()
        self.assertEqual(sts.stock_state, 'out_of_stock')
        self.assertTrue(sts.out_of_stock)
        self.assertIsNone(sts.price_cents)
        sim_both = ScriptedRealDevice(stock_mode='none', action_mode='similar_with_buy')
        stb = open_adapter(sim_both).read_state()
        self.assertEqual(stb.stock_state, 'unknown')
        # 纯函数三分口径
        def lines(*texts):
            return [OcrLine(t, 10, 100 + i * 10, 80, 12) for i, t in enumerate(texts)]
        self.assertEqual(analyze_stock_state(lines('该商品暂时缺货'), [])['state'], 'out_of_stock')
        self.assertEqual(analyze_stock_state(lines('库存紧张，仅剩2件'), [])['state'], 'in_stock')
        self.assertEqual(analyze_stock_state(lines('¥299'), [])['state'], 'unknown')
        self.assertEqual(analyze_stock_state(lines('¥299'), ['找相似'])['state'], 'out_of_stock')

    def test_context_loss_verify_activity_and_layout_guard(self):
        sim = ScriptedRealDevice(context_mode='ok')
        adapter = open_adapter(sim)
        self.assertTrue(adapter.read_state().item_match)
        sim.context_mode = 'other_item'
        st = adapter.read_state()
        self.assertFalse(st.item_match)
        self.assertIn('不一致', st.error)
        taps_before = len(sim.taps)
        with self.assertRaises(ValueError):
            adapter.select('颜色', '沙暴棕')
        self.assertEqual(len(sim.taps), taps_before)  # 上下文丢失不得点击
        sim.context_mode = 'other_activity'
        st2 = adapter.read_state()
        self.assertFalse(st2.item_match)
        self.assertIn('不在商品详情页', st2.error)
        sim.context_mode = 'missing_id'
        st3 = adapter.read_state()
        self.assertFalse(st3.item_match)
        self.assertIn('缺少商品ID', st3.error)
        sim.context_mode = 'verify'
        with self.assertRaises(AccessBlocked):
            adapter.read_state()
        # 分辨率/布局不符（720×1600）严格拒绝，不套用 1080×2400 坐标
        sim_bad = ScriptedRealDevice(width=720, height=1600, loading_on_open=0)
        bad_adapter = RealSkuPanelAdapter(sim_bad, sim_bad.detail_ui, {}, sim_bad.item_id)
        self.assertIn('720x1600', layout_error(OcrResult(width=720, height=1600)))
        self.assertEqual(layout_error(OcrResult(width=1080, height=2400)), '')
        with no_real_sleep():
            with self.assertRaises(ValueError):
                bad_adapter.open_spec_panel()
        st_bad = bad_adapter.read_state()
        self.assertTrue(st_bad.item_match)
        self.assertIn('设备分辨率/布局不符', st_bad.error)
        self.assertFalse(st_bad.refresh_confirmed)
        self.assertEqual(st_bad.stock_state, 'unknown')

    def test_select_uses_exact_option_and_reuses_cached_ocr(self):
        sim = ScriptedRealDevice(default_active={'颜色': '黑色', '尺码': 'L'})
        adapter = open_adapter(sim)
        st = adapter.read_state()
        self.assertEqual(st.active, {'颜色': '黑色', '尺码': 'L'})
        captures_before = sim.captures
        adapter.select('尺码', 'M')
        self.assertEqual(sim.option_taps[-1], ('尺码', 'M'))
        self.assertEqual(sim.captures, captures_before)  # 复用最近一次 read_state 的 OCR，不再额外截图
        self.assertEqual(len(sim.taps), 2)  # 1 次入口 + 1 次选项
        # 只点击规格区内的选项元素（不是固定坐标，也不点底部）
        tx, ty = sim.taps[-1]
        self.assertGreaterEqual(ty, 900)
        self.assertLessEqual(ty, 2140)
        self.assertEqual(sim.outside_taps, [])

    def test_tap_geometry_no_bottom_forbidden(self):
        # 适配器选中态读取到“立即购买/加入购物车”在底部，但选择/点击均不触碰
        sim = ScriptedRealDevice(action_mode='buy')
        adapter = open_adapter(sim)
        adapter.read_state()
        adapter.select('颜色', '沙暴棕')
        for _, y in sim.taps:
            self.assertLess(y, 2140)
        self.assertEqual(sim.outside_taps, [])


class TestRealAdapterSampling(unittest.TestCase):
    def test_full_sampling_same_price_and_diff_price(self):
        # 同价：所有组合 299.00；通过加载信号确认刷新（不要求价格数值变化）
        sim_same = ScriptedRealDevice(
            prices={('黑色', 'M'): 29900, ('黑色', 'L'): 29900,
                    ('沙暴棕', 'M'): 29900, ('沙暴棕', 'L'): 29900},
            loading_on_open=1, loading_after_select=1)
        env = make_real_engine_env(sim_same)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['status'], 'sampled')
            self.assertEqual(res['completion_status'], 'complete')
            self.assertEqual(res['valid_n'], 4)
            obs = env['store'].get_sku_observations(session_id=res['session_id'])
            self.assertEqual(len(obs), 4)
            self.assertTrue(all(o['price_cents'] == 29900 and o['price_valid'] == 1 for o in obs))
            self.assertEqual(sim_same.stale_remaining, 0)
            self.assertEqual(sim_same.outside_taps, [])
            self.assertEqual(sim_same.screenshot_calls, 4)
            self.assertEqual(cli.verify_store(env['store'], env['evidence']), [])
        finally:
            env['store'].close()

        # 异价：按组合对应不同价格
        prices = {('黑色', 'M'): 29900, ('黑色', 'L'): 30900,
                  ('沙暴棕', 'M'): 31900, ('沙暴棕', 'L'): 32900}
        sim_diff = ScriptedRealDevice(prices=prices, loading_on_open=1, loading_after_select=1)
        env2 = make_real_engine_env(sim_diff)
        try:
            with no_real_sleep():
                res2 = env2['engine'].run()
            self.assertEqual(res2['completion_status'], 'complete')
            self.assertEqual(res2['valid_n'], 4)
            obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
            got = {o['attrs_key']: o['price_cents'] for o in obs2 if o['price_valid'] == 1}
            expected = {util.attrs_key([{'name': '颜色', 'value': c}, {'name': '尺码', 'value': s}]): p
                        for (c, s), p in prices.items()}
            self.assertEqual(got, expected)
            self.assertEqual(sim_diff.screenshot_calls, 4)
            self.assertEqual(cli.verify_store(env2['store'], env2['evidence']), [])
        finally:
            env2['store'].close()

    def test_delayed_refresh_stale_price_rejected_and_new_price_accepted(self):
        # 单维度 颜色：异价，选择后前 2 次 OCR 仍是旧价（stale），无加载文案；之后主价区变化
        sim = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('沙暴棕', True)])],
            default_active={'颜色': '黑色'},
            prices={('黑色',): 29900, ('沙暴棕',): 32900},
            loading_on_open=1, loading_after_select=0, stale_reads_after_select=2)
        env = make_real_engine_env(sim)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['completion_status'], 'complete')
            self.assertEqual(res['valid_n'], 2)
            obs = env['store'].get_sku_observations(session_id=res['session_id'])
            got = {json.loads(o['attrs_json'])[0]['value']: o['price_cents'] for o in obs}
            self.assertEqual(got, {'黑色': 29900, '沙暴棕': 32900})
            self.assertEqual(sim.stale_remaining, 0)
        finally:
            env['store'].close()

    def test_same_price_without_observable_refresh_not_accepted(self):
        # 同价但选择后既无加载信号也无主价区变化 → 无法确认刷新，不得接受为有效价
        sim = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('沙暴棕', True)])],
            default_active={'颜色': '黑色'},
            prices={('黑色',): 29900, ('沙暴棕',): 29900},
            loading_on_open=1, loading_after_select=0, stale_reads_after_select=0)
        env = make_real_engine_env(sim)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['valid_n'], 1)  # 仅初始默认组合（打开面板时观察到加载信号）
            self.assertEqual(res['completion_status'], 'partial')
            self.assertEqual(res['status'], 'partial')
            obs = env['store'].get_sku_observations(session_id=res['session_id'])
            valid_vals = [json.loads(o['attrs_json'])[0]['value'] for o in obs if o['price_valid'] == 1]
            self.assertEqual(valid_vals, ['黑色'])
            failed = [e for e in env['store'].list_evidence(env['cid'])
                      if e['kind'] == 'sku_attempt_failed']
            self.assertTrue(any('未稳定' in e['payload_json'] for e in failed))
            self.assertEqual(cli.verify_store(env['store'], env['evidence']), [])
        finally:
            env['store'].close()

    def test_stock_unknown_and_out_of_stock_full_flow_not_valid(self):
        # 可售状态未知：有价格、选中正确，但无正面在售证据 → 不得有效，也不得算缺货
        sim = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('白色', True)])],
            default_active={'颜色': '黑色'},
            prices={('黑色',): 29900, ('白色',): 29900},
            loading_on_open=1, loading_after_select=1,
            stock_mode='none', action_mode='none')
        env = make_real_engine_env(sim)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['valid_n'], 0)
            self.assertEqual(res['out_of_stock_n'], 0)
            self.assertEqual(res['completion_status'], 'failed')
            obs = env['store'].get_sku_observations(session_id=res['session_id'])
            self.assertTrue(obs)
            self.assertTrue(all(o['price_result'] == 'incomplete' for o in obs))
            self.assertTrue(all(o['price_valid'] == 0 and o['price_cents'] is None for o in obs))
            self.assertTrue(any('可售状态未确认' in (o['reason'] or '') for o in obs))
            kinds = {e['kind'] for e in env['store'].list_evidence(env['cid'])}
            self.assertIn('screenshot_sku_state_unconfirmed', kinds)
            self.assertIsNone(env['store'].get_sku_coverage(env['cid'], env['pid'])['sellable_total'])
            self.assertEqual(env['store'].get_sku_coverage(env['cid'], env['pid'])['complete_claim'], 0)
        finally:
            env['store'].close()

        # 缺货：明确“缺货”文案 → out_of_stock（非有效价格、不点底部）
        sim_oos = ScriptedRealDevice(
            dims=[('颜色', [('黑色', True), ('白色', True)])],
            default_active={'颜色': '黑色'},
            stock_mode='shortage', action_mode='buy',
            loading_on_open=1, loading_after_select=1)
        env2 = make_real_engine_env(sim_oos)
        try:
            with no_real_sleep():
                res2 = env2['engine'].run()
            self.assertEqual(res2['valid_n'], 0)
            self.assertEqual(res2['out_of_stock_n'], 2)
            self.assertEqual(res2['completion_status'], 'failed')
            obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
            self.assertTrue(all(o['price_result'] == 'out_of_stock' and o['price_cents'] is None
                                for o in obs2))
            kinds2 = {e['kind'] for e in env2['store'].list_evidence(env2['cid'])}
            self.assertIn('screenshot_sku_out_of_stock', kinds2)
            self.assertEqual(sim_oos.outside_taps, [])
        finally:
            env2['store'].close()

    def test_context_loss_during_real_engine_not_valid(self):
        # 面板打开后商品上下文变为其他商品：不得继续选中/采价
        class FlipSim(ScriptedRealDevice):
            def capture_ocr(self):
                r = super().capture_ocr()
                if self.captures >= 4:  # 打开/清点后，状态读取时上下文已变化
                    self.context_mode = 'other_item'
                return r
        sim = FlipSim(loading_on_open=1, loading_after_select=1)
        env = make_real_engine_env(sim)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['valid_n'], 0)
            self.assertEqual(res['completion_status'], 'failed')
            self.assertEqual(res['status'], 'context_lost')
            self.assertEqual(sim.option_taps, [])
            self.assertTrue(sim.outside_taps == [])
            failed = [e for e in env['store'].list_evidence(env['cid'])
                      if e['kind'] == 'sku_attempt_failed']
            self.assertTrue(any('context_lost' in e['payload_json'] for e in failed))
        finally:
            env['store'].close()

    def test_real_adapter_inventory_reuses_top_frame_and_screenshot_once(self):
        sim = ScriptedRealDevice(loading_on_open=1, loading_after_select=1)
        adapter = RealSkuPanelAdapter(sim, sim.detail_ui, {}, sim.item_id)
        with no_real_sleep():
            self.assertTrue(adapter.open_spec_panel())
            self.assertEqual(sim.captures, 1)  # 打开面板仅一次 OCR（滚动到顶复用当帧）
            sim.events.clear()
            inv = adapter.inventory()
        self.assertFalse(inv.issues)
        # 清点第一步复用顶帧（事件以 swipe 开始，没有重复 capture）
        self.assertEqual(sim.events[0], 'swipe')
        self.assertNotEqual(sim.events[1], 'swipe')
        # 一次观察只截取一次必要区域（成功/失败均不重复截图）
        sim_ok = ScriptedRealDevice(fail_screenshot=True, dims=[('颜色', [('黑色', True)])],
                                    default_active={'颜色': '黑色'},
                                    prices={('黑色',): 29900})
        env = make_real_engine_env(sim_ok)
        try:
            with no_real_sleep():
                res = env['engine'].run()
            self.assertEqual(res['valid_n'], 0)
            obs = env['store'].get_sku_observations(session_id=res['session_id'])
            self.assertEqual(len(obs), 1)
            self.assertEqual(obs[0]['price_result'], 'incomplete')
            self.assertIn('缺少选中规格及主价区域截图证据', obs[0]['reason'])
            self.assertEqual(sim_ok.screenshot_calls, 1)
        finally:
            env['store'].close()


if __name__ == '__main__':
    unittest.main()
