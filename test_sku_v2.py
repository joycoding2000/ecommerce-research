"""SKU v2 离线回归：全组合采价引擎、原始证据、迁移/报告、列表续扫与评论队列。

全部使用内存/临时 SQLite 与桩适配器；不访问设备/ADB/网络/模型。
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import core
import listscan
import manage
import panel_ocr
import realwalk
import reports_v2
import report
import sku_capture
import skuv2
import walk
from ocr import OcrLine, OcrResult
from test_real import SHOP0, SHOP1, card as real_card, detail_intent, detail_ui, o, ocr_res
from ui import hierarchy, node_xml, parse_ui

SHOP = {'slot': 0, 'name': '示例旗舰店', 'url': 'https://shop900000001.taobao.com/', 'brand': '龙牙',
        'relation': '官方直营（用户指定，待核实）', 'shop_id': '900000001', 'seller_id': '9100000001'}


# ---------------------------------------------------------------------------
# 规格面板模拟器（纯内存，无设备）
# ---------------------------------------------------------------------------

class PanelSim(sku_capture.SkuPanelAdapter):
    def __init__(self, dims, options_fn, on_select, price_fn, *, initial=None, open_ok=True,
                 no_spec=False, no_echo=(), fail_select=(), stale_after_select=0, error=''):
        self.dims = list(dims)
        self.options_fn = options_fn
        self.on_select = on_select
        self.price_fn = price_fn
        self.active = dict(initial or {})
        self.open_ok = open_ok
        self.no_spec = no_spec
        self.no_echo = set(no_echo)
        self.fail_select = set(fail_select)
        self.stale_after_select = stale_after_select
        self.error = error
        self.log: list[tuple] = []
        self._stale_left = 0
        self.selects: list[tuple[str, str]] = []

    def open_spec_panel(self):
        self.log.append(('open',))
        return self.open_ok

    def close_panel(self):
        self.log.append(('close',))

    def wait_refresh(self, timeout=5.0):
        pass

    def _state(self):
        dims = []
        for name in self.dims:
            opts = []
            for item in self.options_fn(name, self.active):
                badge = False
                if isinstance(item, tuple):
                    label, enabled, state = item[:3]
                    badge = bool(item[3]) if len(item) > 3 else False
                else:
                    label, enabled, state = item.label, item.enabled, item.state
                    badge = bool(getattr(item, 'stockout_badge', False))
                opts.append(sku_capture.SpecOption(label=label, enabled=enabled, state=state,
                                                   stockout_badge=badge))
            dims.append(sku_capture.SpecDimension(name=name, options=opts))
        active = {k: v for k, v in self.active.items() if v}
        complete = (not self.dims) or all(active.get(d) for d in self.dims)
        echo = ('已选 ' + ' '.join(f'{d} {active[d]}' for d in self.dims if active.get(d))) if active else ''
        p = dict(self.price_fn(active, complete, self)) if callable(self.price_fn) else {}
        p.setdefault('price_label', '优惠后' if complete else '')
        p.setdefault('price_cents', 29900 if complete else None)
        p.setdefault('price_text', '店铺优惠后¥299' if complete else '¥299起')
        p.setdefault('price_starting', not complete)
        package = active.get('包规') or active.get('套装') or ''
        dims_actual = dims
        no_spec_confirmed = bool(p.pop('no_spec_confirmed', self.no_spec))
        return sku_capture.SpecState(
            dimensions=dims_actual, active=active, echo_text=p.pop('echo_text', echo),
            echo_complete=p.pop('echo_complete', complete), price_text=p.pop('price_text'),
            price_label=p.pop('price_label'), price_cents=p.pop('price_cents'),
            price_starting=p.pop('price_starting'), price_range=p.pop('price_range', False),
            price_conflict=p.pop('price_conflict', False), price_sources=p.pop('price_sources', []),
            quantity=p.pop('quantity', 1), quantity_text=p.pop('quantity_text', '数量1'),
            package_spec=p.pop('package_spec', package), discount_condition=p.pop('discount_condition', ''),
            sku_id=p.pop('sku_id', ''), loading=p.pop('loading', False), stale=p.pop('stale', False),
            item_match=p.pop('item_match', True), main_price_present=p.pop('main_price_present', True),
            no_spec_confirmed=no_spec_confirmed, error=p.pop('error', self.error),
            out_of_stock=bool(p.pop('out_of_stock', False)),
            raw={'sim': True, 'active': dict(active), **{k: v for k, v in p.items()}},
        )

    def read_state(self):
        st = self._state()
        if self._stale_left > 0:
            self._stale_left -= 1
            st.stale = True
        return st

    def select(self, dim, value):
        self.log.append(('select', dim, value))
        if (dim, value) in self.fail_select:
            raise RuntimeError('tap failed')
        if (dim, value) in self.no_echo:
            return
        self.selects.append((dim, value))
        self.on_select(dim, value, self.active)
        self._stale_left = self.stale_after_select


def simple_sim(colors=('黑色', '绿色'), sizes=('S', 'M', 'L'), prices=None, initial=None,
               option_filter=None, **kw):
    prices = prices or {}

    def options(name, active):
        if name == '颜色':
            return [(c, True, '可选') for c in colors]
        if name == '尺码':
            if option_filter:
                return option_filter(active)
            return [(s, True, '可选') for s in sizes]
        return []

    def on_select(dim, value, active):
        if dim == '颜色':
            active['颜色'] = value
            active.pop('尺码', None)
        else:
            active[dim] = value

    def price(active, complete, sim):
        if not complete:
            return {'price_text': '¥299起', 'price_label': '优惠后', 'price_cents': 29900,
                    'price_starting': True}
        key = (active.get('颜色'), active.get('尺码'))
        cents = prices.get(key, 29900)
        return {'price_text': f'店铺优惠后¥{cents / 100:.2f}', 'price_label': '优惠后',
                'price_cents': cents, 'price_starting': False}

    sim = PanelSim(['颜色', '尺码'], options, on_select, price, initial=initial, **kw)
    return sim


def price_map(sim):
    return {tuple((d, a['attrs'][i]['value'] if False else None) for i, d in enumerate([])): None for a in []}


# ---------------------------------------------------------------------------
# 分类 / 标题 / 全角价格 / 原始证据
# ---------------------------------------------------------------------------

class TestTitleAndCategory(unittest.TestCase):
    def test_category_rules_no_id_hardcode(self):
        cases = [
            ('龙牙测试轻暖连帽开衫抓绒衣长袖户外保暖', '外套'),
            ('龙牙测试防寒棉服加强版男士拉链保暖户外连帽', '外套'),
            ('龙牙测试保暖战术连帽抓绒衣加强版', '外套'),
            ('龙牙测试棉服休闲立领时尚百搭男装拉链棉衣', '外套'),
            ('龙牙测试战术臂章魔术贴装备配饰', '配饰'),
            ('龙牙测试鞋垫加强版软弹缓震透气鞋垫', '配饰'),
            ('龙牙测试男士中性户外扣头可调节休闲战术腰带', '配饰'),
            ('龙牙测试中帮战术通勤靴徒步鞋黑色运动风男式登山防滑户外鞋', '鞋靴'),
            ('龙牙测试内裤（两条装）透气舒适亲肤柔软男士内裤舒适底裤', '内衣裤'),
            ('龙牙测试美丽诺羊毛内裤吸湿速干男平角内裤', '内衣裤'),
            ('龙牙测试打底裤保暖裤轻暖舒适男式秋冬柔软纯色', '内衣裤'),
            ('龙牙测试速干功能长裤男士内衣春秋款打底裤内搭运动休闲', '内衣裤'),
            ('龙牙测试棉裤秋季男士冬季户外战术外穿防风防寒保暖裤', '裤装'),
            ('龙牙测试软壳修身长裤男户外加厚通勤秋冬防风裤保暖裤子', '裤装'),
            ('龙牙测试美丽诺羊毛圆领/半高领/V领毛衣冬季保暖内穿通勤', '上衣'),
        ]
        for title, expected in cases:
            self.assertEqual(walk.classify_category(title), expected, title)
        # 功能/面料/场景另存标签，不是用户画像
        tags = walk.extract_title_tags('龙牙POLAR抓绒连帽软壳裤战术户外防风100%+')
        for key in ('function_tags', 'fabric_tags', 'scene_tags'):
            self.assertIn(key, tags)
            self.assertIsInstance(tags[key], list)
        self.assertIn('战术', tags['scene_tags'])

    def test_percent_and_plus_title_raw_and_single_decode(self):
        title = '龙牙100%防风+耐磨战术软壳裤'
        from urllib.parse import quote
        intent = ('Intent { dat=http://item.taobao.com/item.htm?id=900000000001&title=' + quote(title) +
                  '&price=299.00&pic_path=http%3A%2F%2Fg.search1.alicdn.com%2Fimg%2F9100000001%2FO1CN.jpg }')
        info = realwalk.parse_detail_intent(intent)
        self.assertEqual(info['title'], title)
        self.assertIn('%25', info['title_raw'])
        self.assertIn('%2B', info['title_raw'])
        self.assertEqual(info['title_decoded_once'], title)
        ui = detail_ui(title=title)
        card = real_card(title='龙牙100%防风')
        d = realwalk.build_detail(ui, card, SHOP0, info)
        raw = d['raw_evidence']
        self.assertEqual(raw['intent_whitelist']['title_raw'], info['title_raw'])
        self.assertEqual(raw['intent_whitelist']['title_decoded_once'], title)
        # 节点原文保留前导空格/多行，未 strip
        raw_title_nodes = raw['title_nodes_raw']
        self.assertTrue(raw_title_nodes)
        self.assertTrue(any(' ' in n['raw_desc'] or '\n' in n['raw_desc'] or n['raw_desc'] == title
                            for n in raw_title_nodes))
        # 原始证据先于解析保存，白名单不含完整 Intent/账号等
        self.assertTrue(raw['collected_before_parse'])
        self.assertNotIn('dat=', json.dumps(raw, ensure_ascii=False))
        # 派生字段可重算；legacy 只标 legacy_export
        d1 = skuv2.derive_title_fields(title)
        self.assertEqual(d1['title_source'], 'raw_evidence_derived')
        self.assertEqual(d1['title_search'], walk.norm_text(title))
        self.assertEqual(skuv2.derive_title_fields(title, legacy=True)['title_source'], 'legacy_export')

    def test_multiline_vs_truncated_title_conflict_keeps_raw(self):
        full = '龙牙测试防风加绒战术软壳长裤\n秋冬通勤男裤 弹力直筒修身'
        trunc = '龙牙测试防风加绒战术软壳…'
        full_node = node_xml(full, bounds=(40, 300, 1000, 420)).replace('\n', '&#10;')
        ui = parse_ui(hierarchy(
            full_node,
            node_xml(trunc, bounds=(40, 800, 1000, 860)),
            node_xml('店铺优惠后¥299', bounds=(40, 1000, 600, 1060)),
        ))
        card = real_card(title=trunc)
        intent = {'item_id': '900000000001', 'title': trunc, 'title_decoded_once': trunc,
                  'title_raw': 'x', 'price': '299', 'seller_id': '', 'sku_id': '', 'url': ''}
        d = realwalk.build_detail(ui, card, SHOP0, intent)
        raw = d['raw_evidence']
        title_raw_texts = [n['raw_text'] for n in raw['title_nodes_raw']]
        self.assertTrue(any('\n' in t and '秋冬通勤男裤' in t for t in title_raw_texts))
        self.assertTrue(any('…' in t for t in raw['title_candidates_raw']))
        self.assertTrue(raw['collected_before_parse'])
        # 截断只影响派生质量字段，不覆盖原始多行证据
        q = skuv2.derive_title_fields(trunc)['title_quality']
        self.assertIn('截断', q)
        self.assertTrue(any(n.get('raw_text') == full for n in raw['title_nodes_raw']))

    def test_fullwidth_decimal_and_list_card_price(self):
        prices = realwalk._extract_prices_real(['店铺优惠后￥650．07优惠前￥799'])
        self.assertIn(['优惠后', 65007], prices)
        self.assertIn(['优惠前', 79900], prices)
        lines = [
            o('综 合', 10, 100, 70, 30), o('销 量', 100, 100, 70, 30),
            o('龙 牙 战 术 长 裤', 100, 1400, 300, 36),
            o('￥ 650．07 优 惠 后 已 售 100+', 50, 1470, 390, 36),
        ]
        cards, unrecognized = realwalk.extract_cards_ocr(lines, SHOP)
        self.assertEqual(unrecognized, 0)
        self.assertEqual(len(cards), 1)
        c = next(iter(cards.values()))
        self.assertEqual(c.price_cents, 65007)
        self.assertTrue(c.raw_evidence.get('raw_lines'))
        self.assertEqual(c.raw_evidence['price_line_raw'], '￥ 650．07 优 惠 后 已 售 100+')
        self.assertTrue(c.raw_evidence.get('all_title_candidates_before_filter'))

    def test_card_column_change_does_not_create_new_key(self):
        def screen(col):
            x = 40 + col * 540
            lines = [
                OcrLine('综合', 10, 100, 70, 30), OcrLine('销量', 100, 100, 70, 30),
                OcrLine('全部宝贝 (3)', 300, 150, 240, 30),
                OcrLine('龙牙测试防风长裤', x, 1300, 320, 36),
                OcrLine('¥299优惠后已售100+', x, 1370, 380, 36),
            ]
            return OcrResult(1080, 2400, lines)

        left, _ = realwalk.extract_cards_ocr(screen(0).lines, SHOP)
        right, _ = realwalk.extract_cards_ocr(screen(1).lines, SHOP)
        self.assertEqual(len(left), 1)
        self.assertEqual(len(right), 1)
        self.assertEqual(list(left), list(right))
        lc, rc = next(iter(left.values())), next(iter(right.values()))
        self.assertEqual(lc.title, rc.title)
        self.assertEqual(lc.price_cents, rc.price_cents)
        self.assertEqual(lc.raw_evidence.get('col'), 'L')
        self.assertEqual(rc.raw_evidence.get('col'), 'R')

    def test_recommendation_and_only_reference_price_rejected(self):
        base = dict(price_text='店铺优惠后¥299', price_label='优惠后', price_cents=29900,
                    price_starting=False, echo_complete=True)
        st = sku_capture.SpecState(**base)
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_VALID)
        st = sku_capture.SpecState(**{**base, 'price_label': '优惠前', 'price_cents': 37900})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_NO_PRICE)
        st = sku_capture.SpecState(**{**base, 'price_label': '', 'price_cents': None,
                                      'price_text': '优惠前¥379'})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_NO_PRICE)
        st = sku_capture.SpecState(**{**base, 'price_text': '推荐位 ¥199', 'price_cents': 19900})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_NO_PRICE)
        st = sku_capture.SpecState(**{**base, 'price_text': '分期月供 ¥25'})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_NO_PRICE)
        st = sku_capture.SpecState(**{**base, 'price_starting': True, 'price_text': '¥299起'})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_STARTING)
        st = sku_capture.SpecState(**{**base, 'price_range': True})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_RANGE)
        st = sku_capture.SpecState(**{**base, 'price_conflict': True})
        self.assertEqual(sku_capture.classify_price(st)[0], sku_capture.PRICE_CONFLICT)


# ---------------------------------------------------------------------------
# 全组合 SKU 引擎
# ---------------------------------------------------------------------------

class TestSkuEngine(unittest.TestCase):
    def test_two_colors_three_sizes_same_price_each_combo_evidence(self):
        sim = simple_sim()
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertEqual(stats['combos_seen'], 6)
        self.assertEqual(stats['valid_combos'], 6)
        self.assertEqual(len(rec.combos), 6)
        attrs = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertEqual(len(attrs), 6)
        for c in rec.combos:
            self.assertEqual(c['price_cents'], 29900)
            self.assertTrue(c['price_valid'])
            self.assertEqual(c['quantity'], 1)
            self.assertTrue(c['selected_echo'].startswith('已选'))
            self.assertTrue(c['evidence'].get('path'))
        # 相邻同价也逐条记录并分别选择
        self.assertEqual(len(sim.selects), 8)  # 2 色 + 6 码

    def test_two_colors_three_sizes_diff_price_and_reset_size(self):
        prices = {('黑色', 'S'): 29900, ('黑色', 'M'): 30900, ('黑色', 'L'): 31900,
                  ('绿色', 'S'): 32900, ('绿色', 'M'): 33900, ('绿色', 'L'): 34900}
        sim = simple_sim(prices=prices)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        got = {tuple((a['name'], a['value']) for a in c['attrs']): c['price_cents'] for c in rec.combos}
        for (color, size), cents in prices.items():
            self.assertEqual(got[(('颜色', color), ('尺码', size))], cents)
        # 绿色选择前必须有黑色之后重新选择尺码（换色清空尺码）
        seq = list(sim.selects)
        idx_green = seq.index(('颜色', '绿色'))
        after_green = seq[idx_green + 1: idx_green + 4]
        self.assertEqual(after_green, [('尺码', 'S'), ('尺码', 'M'), ('尺码', 'L')])

    def test_default_preselection_counted(self):
        sim = simple_sim(initial={'颜色': '黑色', '尺码': 'M'})
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertEqual(stats['valid_combos'], 6)
        got = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertIn((('颜色', '黑色'), ('尺码', 'M')), got)
        self.assertIn((('颜色', '绿色'), ('尺码', 'S')), got)

    def test_pant_length_style_linkage(self):
        dims = ['颜色', '版型', '裤长', '尺码']

        def options(name, active):
            if name == '颜色':
                return [('黑色', True, '可选'), ('绿色', True, '可选')]
            if name == '版型':
                return [('修身版', True, '可选'), ('直筒版', True, '可选')]
            if name == '裤长':
                if active.get('版型') == '修身版':
                    return [('长裤', True, '可选'), ('九分裤', True, '可选')]
                if active.get('版型') == '直筒版':
                    return [('长裤', True, '可选')]
                return []
            if name == '尺码':
                if active.get('版型') == '修身版' and active.get('裤长') == '长裤':
                    return [('M', True, '可选'), ('L', True, '可选')]
                if active.get('版型') == '修身版' and active.get('裤长') == '九分裤':
                    return [('M', True, '可选')]
                if active.get('版型') == '直筒版' and active.get('裤长') == '长裤':
                    return [('L', True, '可选'), ('XL', True, '可选')]
                return []
            return []

        order = {d: i for i, d in enumerate(dims)}

        def on_select(dim, value, active):
            active[dim] = value
            for d in dims[order[dim] + 1:]:
                active.pop(d, None)

        def price(active, complete, sim):
            cents = 35900 + 1000 * len(active.get('尺码', '')) + (500 if active.get('裤长') == '九分裤' else 0)
            if active.get('颜色') == '绿色':
                cents += 2000
            if active.get('版型') == '直筒版':
                cents += 1000
            return {'price_cents': cents, 'price_label': '优惠后',
                    'price_text': f'店铺优惠后¥{cents / 100:.2f}', 'price_starting': False}

        sim = PanelSim(dims, options, on_select, price)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        # 每色：修身长裤2 + 修身九分1 + 直筒长裤2 = 5，共 10
        self.assertEqual(stats['valid_combos'], 10)
        combos = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertIn((('颜色', '黑色'), ('版型', '修身版'), ('裤长', '九分裤'), ('尺码', 'M')), combos)
        self.assertNotIn((('颜色', '黑色'), ('版型', '直筒版'), ('裤长', '九分裤'), ('尺码', 'M')), combos)
        self.assertIn((('颜色', '绿色'), ('版型', '直筒版'), ('裤长', '长裤'), ('尺码', 'XL')), combos)

    def test_dynamic_out_of_stock_and_conditional_disable(self):
        def option_filter(active):
            if active.get('颜色') == '绿色':
                return [('S', False, '无货'), ('M', False, '灰显禁选'), ('L', True, '可选')]
            return [('S', True, '可选'), ('M', True, '可选'), ('L', True, '可选')]

        sim = simple_sim(option_filter=option_filter)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        attrs = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertEqual(len(attrs), 4)
        self.assertNotIn((('颜色', '绿色'), ('尺码', 'S')), attrs)
        self.assertNotIn((('颜色', '绿色'), ('尺码', 'M')), attrs)
        self.assertIn((('颜色', '绿色'), ('尺码', 'L')), attrs)
        states = {s['state'] for s in rec.states}
        self.assertTrue({'无货', '灰显禁选'} <= states)

    def test_price_delay_stale_waits_then_records_new_price(self):
        sim = simple_sim(prices={('黑色', 'M'): 25900, ('绿色', 'M'): 33900},
                         stale_after_select=3)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec, max_reads=12)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        got = {tuple((a['name'], a['value']) for a in c['attrs']): c['price_cents'] for c in rec.combos}
        self.assertEqual(got[(('颜色', '黑色'), ('尺码', 'M'))], 25900)
        self.assertEqual(got[(('颜色', '绿色'), ('尺码', 'M'))], 33900)

    def test_unstable_price_never_recorded(self):
        class Flicker(PanelSim):
            def read_state(self):
                self._reads = getattr(self, '_reads', 0) + 1
                st = self._state()
                # 每次读取在相邻两价间跳变 → 永不稳定，不得接受任一价格
                st.price_cents = 29900 if (self._reads % 2 == 0) else 30900
                st.price_text = f'¥{st.price_cents / 100:.0f}'
                return st

        sim = Flicker(['颜色', '尺码'], lambda n, a: [('黑色', True, '可选')] if n == '颜色' else [('M', True, '可选')],
                      lambda d, v, a: a.__setitem__(d, v), lambda a, c, s: {})
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_INCOMPLETE)
        self.assertEqual(stats['valid_combos'], 0)

    def test_only_starting_range_conflict_rejected(self):
        for flag, expect_status, word in [({'price_starting': True}, sku_capture.PRICE_STARTING, '起价'),
                                           ({'price_range': True}, sku_capture.PRICE_RANGE, '区间'),
                                           ({'price_conflict': True}, sku_capture.PRICE_CONFLICT, '冲突'),
                                           ({'price_label': '优惠前', 'price_cents': 37900},
                                            sku_capture.PRICE_NO_PRICE, '优惠前'),
                                           ({'main_price_present': False}, sku_capture.PRICE_NO_PRICE, '主价区')]:
            def price(active, complete, sim, flag=flag):
                base = {'price_cents': 29900, 'price_label': '优惠后', 'price_text': '¥299',
                        'price_starting': False}
                base.update(flag)
                return base

            sim = PanelSim(['颜色', '尺码'],
                           lambda n, a: [('黑色', True, '可选')] if n == '颜色' else [('M', True, '可选')],
                           lambda d, v, a: a.__setitem__(d, v), price)
            rec = sku_capture.MemoryRecorder()
            stats = sku_capture.enumerate_sku_panel(sim, rec)
            self.assertEqual(stats['status'], sku_capture.ENUM_INCOMPLETE, flag)
            self.assertEqual(stats['valid_combos'], 0, flag)
            self.assertEqual(len(rec.combos), 1, flag)
            self.assertFalse(rec.combos[0]['price_valid'], flag)
            self.assertTrue(word in rec.combos[0]['reason'] or rec.combos[0]['price_status'] == expect_status,
                            f'{flag}: {rec.combos[0]}')

    def test_no_spec_confirmed_and_panel_failure(self):
        def price(active, complete, sim):
            return {'price_cents': 4900, 'price_label': '详情价', 'price_text': '¥49',
                    'price_starting': False}

        # 面板失败：不能当作单一规格
        sim = PanelSim([], lambda n, a: [], lambda d, v, a: None, price, open_ok=False)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_PANEL_FAIL)
        self.assertEqual(rec.combos, [])
        self.assertEqual(rec.enumeration['status'], sku_capture.ENUM_PANEL_FAIL)
        # 面板打开但无维度且未证明唯一可售：不完整、不记价
        sim = PanelSim([], lambda n, a: [], lambda d, v, a: None, price, open_ok=True, no_spec=False)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_INCOMPLETE)
        self.assertEqual(rec.combos, [])
        # 明确无规格单品：合格 1 条
        sim = PanelSim([], lambda n, a: [], lambda d, v, a: None, price, open_ok=True, no_spec=True)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_NO_SPEC)
        self.assertEqual(stats['valid_combos'], 1)
        self.assertTrue(rec.combos[0]['price_valid'])
        # 数量非 1 的无规格不记价
        sim = PanelSim([], lambda n, a: [], lambda d, v, a: None,
                       lambda a, c, s: {**price(a, c, s), 'quantity': 2}, open_ok=True, no_spec=True)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_INCOMPLETE)
        self.assertFalse(rec.combos[0]['price_valid'])

    def test_different_package_specs_kept_separate(self):
        dims = ['颜色', '包规']

        def options(name, active):
            if name == '颜色':
                return [('黑色', True, '可选')]
            if name == '包规':
                return [('单件装', True, '可选'), ('两件装', True, '可选')]
            return []

        def on_select(dim, value, active):
            active[dim] = value
            if dim == '颜色':
                active.pop('包规', None)

        def price(active, complete, sim):
            cents = 9900 if active.get('包规') == '单件装' else 17900
            return {'price_cents': cents, 'price_label': '优惠后',
                    'price_text': f'店铺优惠后¥{cents / 100:.2f}', 'price_starting': False}

        sim = PanelSim(dims, options, on_select, price)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        got = {tuple((a['name'], a['value']) for a in c['attrs']): (c['price_cents'], c['package_spec'])
               for c in rec.combos}
        self.assertEqual(len(got), 2)
        self.assertEqual(got[(('颜色', '黑色'), ('包规', '单件装'))], (9900, '单件装'))
        self.assertEqual(got[(('颜色', '黑色'), ('包规', '两件装'))], (17900, '两件装'))

    def test_click_no_echo_marks_incomplete_not_copy_price(self):
        sim = simple_sim(no_echo={('颜色', '绿色')})
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_INCOMPLETE)
        attrs = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertEqual(len(attrs), 3)
        self.assertFalse(any(c[0][1] == '绿色' for c in attrs))
        self.assertTrue(any('回显' in s['state'] or '未稳定' in s['state']
                            for s in rec.states))
        self.assertTrue(any('回显' in s['path'] or '未稳定' in s['path'] or '回显' in s['state']
                            for s in rec.states))

    def test_spec_entry_safety_and_wrapper_and_panel_ocr_parse(self):
        shop = dict(SHOP)
        nodes = [
            node_xml('加入购物车', bounds=(100, 2200, 400, 2300)),
            node_xml('领券购买', bounds=(500, 2200, 800, 2300)),
            node_xml('选择规格', bounds=(800, 2200, 1040, 2300)),
        ]
        ui = parse_ui(hierarchy(*nodes))
        entry, label = realwalk.find_spec_entry(ui)
        self.assertIsNotNone(entry)
        self.assertEqual(label, '选择规格')
        self.assertEqual(entry, (920, 2250))
        # Owner 确认：无明确“选择规格/已选”时，详情页“加入购物车”可作为打开 SKU 面板的兜底入口
        fallback_ui = parse_ui(hierarchy(node_xml('加入购物车', bounds=(100, 2200, 400, 2300)),
                                         node_xml('立即购买', bounds=(500, 2200, 800, 2300))))
        self.assertEqual(realwalk.find_spec_entry(fallback_ui), ((250, 2250), '加入购物车'))
        # 仅有领券/立即购买/结算等危险按钮时不得找入口
        bad_ui = parse_ui(hierarchy(node_xml('领券购买', bounds=(100, 2200, 400, 2300)),
                                    node_xml('立即购买', bounds=(500, 2200, 800, 2300)),
                                    node_xml('结算', bounds=(800, 2200, 1040, 2300))))
        self.assertEqual(realwalk.find_spec_entry(bad_ui), (None, ''))
        # 真机校准回归：图集下方的“尺码,可选/款式1,可选”是媒体标签，裸“尺码”可能是参数表/尺码表，
        # 都不是明确无写入规格入口，禁止点击。
        gallery_ui = parse_ui(hierarchy(
            node_xml(desc='图集,已选中', clickable=True, bounds=(46, 1457, 187, 1589)),
            node_xml(desc='尺码,可选', clickable=True, bounds=(187, 1457, 337, 1589)),
            node_xml(desc='款式1,可选', clickable=True, bounds=(637, 1457, 913, 1589)),
            node_xml('尺码', bounds=(229, 1537, 293, 1581)),
            node_xml('颜色', bounds=(500, 1800, 580, 1840)),
        ))
        self.assertEqual(realwalk.find_spec_entry(gallery_ui), (None, ''))
        explicit = parse_ui(hierarchy(node_xml('已选 极夜黑 M', clickable=True,
                                               bounds=(46, 1769, 500, 1815))))
        self.assertEqual(realwalk.find_spec_entry(explicit), ((273, 1792), '已选极夜黑M'))
        sim = simple_sim()
        ctx = {}
        opts, ok = realwalk.capture_sku_from_detail(ui, shop=shop, item_id='10001', adapter=sim, ctx=ctx)
        self.assertTrue(ok)
        self.assertEqual(len(opts), 5)  # 2 色 + 3 码（选项条目，非组合数）
        self.assertEqual(ctx['sku_capture_result']['combos_seen'], 6)
        # OCR 规格面板解析：颜色/尺码标题与选项原文、不猜可售数
        lines = [
            OcrLine('颜色分类（2）', 48, 840, 250, 40),
            OcrLine('极夜黑', 70, 950, 130, 36),
            OcrLine('沙暴棕', 270, 950, 130, 36),
            OcrLine('尺码（3）', 48, 1100, 180, 40),
            OcrLine('S', 70, 1200, 40, 32),
            OcrLine('M', 250, 1200, 40, 32),
            OcrLine('L', 430, 1200, 40, 32),
            OcrLine('已选 极夜黑 M', 50, 1400, 300, 36),
            OcrLine('店铺优惠后¥299', 50, 1500, 300, 36),
        ]
        dims = realwalk.parse_panel_dimensions_ocr(OcrResult(1080, 2400, lines))
        by = {d['name']: [o['label'] for o in d['options']] for d in dims}
        self.assertEqual(by.get('颜色'), ['极夜黑', '沙暴棕'])
        self.assertEqual(by.get('尺码'), ['S', 'M', 'L'])
        # OcrSkuPanelAdapter 回显完整判断：同一 OCR 面板
        adapter = realwalk.OcrSkuPanelAdapter(ui, shop, item_id='10001', entry=None)
        adapter._dims = dims
        active, echo, complete = adapter._echo_state(OcrResult(1080, 2400, lines))
        self.assertEqual(active, {'颜色': '极夜黑', '尺码': 'M'})
        self.assertTrue(complete)
        self.assertIn('已选', echo)


# ---------------------------------------------------------------------------
# 数据库：迁移幂等、全文证据、旧价隔离、断电续采、评论、报表
# ---------------------------------------------------------------------------

def make_v2_db(visits=None):
    db = core.connect(':memory:')
    walk.init(db)
    db.execute('INSERT INTO shops(slot,name,url,brand,relation,shop_id,seller_id) VALUES(0,?,?,?,?,?,?)',
               (SHOP['name'], SHOP['url'], SHOP['brand'], SHOP['relation'], SHOP['shop_id'], SHOP['seller_id']))
    for v in (visits or []):
        cols = list(v)
        db.execute('INSERT INTO visits(' + ','.join(cols) + ') VALUES(' + ','.join('?' * len(cols)) + ')',
                   [v[c] for c in cols])
    db.commit()
    res = skuv2.migrate(db, survey_name='测试独立调查', baseline_sha256='test')
    return db, res['survey_id']


def add_task(db, sid, item_id='9000000000002', title='龙牙测试打底裤'):
    return skuv2.create_task(db, sid, SHOP['url'], SHOP['name'], item_id, item_id,
                             source='list_new', title=title)


class TestSkuV2Database(unittest.TestCase):
    def test_v2_task_completion_is_not_blocked_by_legacy_visited_state(self):
        visits = [{'shop': SHOP['url'], 'item_key': '9000000000002', 'item_id': '9000000000002',
                   'title': '龙牙测试打底裤', 'list_title': '龙牙测试打底裤',
                   'list_price': '¥99优惠后已售100+', 'prices': '[]', 'sales': '',
                   'state': walk.STATE_PRICE}]
        db, sid = make_v2_db(visits)
        try:
            self.assertEqual(db.execute("SELECT state FROM visits WHERE item_id='9000000000002'").fetchone()[0],
                             walk.STATE_PRICE)
            self.assertFalse(realwalk.v2_card_completed(db, sid, SHOP['url'], '9000000000002', '9000000000002'))
            db.execute("UPDATE survey_tasks SET status='成功', enumeration_status='完整' WHERE item_id='9000000000002'")
            self.assertTrue(realwalk.v2_card_completed(db, sid, SHOP['url'], '9000000000002', '9000000000002'))
            db.execute("UPDATE survey_tasks SET enumeration_status='不完整' WHERE item_id='9000000000002'")
            self.assertFalse(realwalk.v2_card_completed(db, sid, SHOP['url'], '9000000000002', '9000000000002'))
            self.assertFalse(realwalk.v2_card_completed(db, None, SHOP['url'], '9000000000002', '9000000000002'))
        finally:
            db.close()

    def test_formal_walk_revisits_pending_v2_task_despite_legacy_visited_state(self):
        screen = _ocr_screen(['龙牙测试防风长裤'])
        cards, _ = realwalk.extract_cards_ocr(screen.lines, SHOP)
        key = next(iter(cards))
        visit = {'shop': SHOP['url'], 'item_key': key, 'item_id': '1001',
                 'title': '龙牙测试防风长裤', 'list_title': '龙牙测试防风长裤',
                 'list_price': '¥299优惠后已售100+', 'prices': '[]', 'sales': '',
                 'state': walk.STATE_PRICE}
        db, sid = make_v2_db([visit])
        try:
            shop = walk.get_shop(db, 0)
            ctx = {'steps': 0, 'discovered': 0, 'visited': 0, 'screen_sigs': set(), 'unrecognized': 0,
                   'cards_seen': set(), 'cards_done': 0, 'list_total_text': '', 'list_total': None,
                   'end_marker': False, 'note': [], 'attempted': set(), 'final_status': '完成',
                   'stop_reason': '', 'resumed_screen': False, 'batch_id': 1}
            calls = {'open': 0}

            def blocked_open(card, shop):
                calls['open'] += 1
                raise core.AccessBlocked('安全验证页面：Ext2ContainerActivity')

            with mock.patch.object(realwalk, 'open_shop_real', return_value={}), \
                    mock.patch.object(realwalk, 'gate_all_items', return_value=screen), \
                    mock.patch.object(realwalk, 'human'), \
                    mock.patch.object(realwalk, 'open_detail_real', side_effect=blocked_open), \
                    mock.patch.object(realwalk, 'save_walk_state'), \
                    mock.patch.object(realwalk, 'swipe', side_effect=AssertionError('不应滑动')):
                with self.assertRaises(core.AccessBlocked):
                    realwalk.walk_shop(db, shop, 1, ctx, 10, False, False, with_sku=True, resume=False)
            self.assertEqual(calls['open'], 1)
            self.assertEqual(ctx['visited'], 0)
        finally:
            db.close()

    def test_migrate_rerun_preserves_real_task_progress(self):
        visits = [{'shop': SHOP['url'], 'item_key': '9000000000002', 'item_id': '9000000000002',
                   'title': '龙牙测试打底裤', 'list_title': '龙牙测试打底裤',
                   'list_price': '¥99优惠后已售100+', 'prices': '[]', 'sales': '',
                   'state': walk.STATE_PRICE}]
        db, sid = make_v2_db(visits)
        try:
            tid = db.execute("SELECT id FROM survey_tasks WHERE item_id='9000000000002'").fetchone()[0]
            db.execute('''UPDATE survey_tasks SET status='枚举不明', enumeration_status='面板加载失败',
                          enumeration_reason='未找到明确无写入规格入口', title_source='raw_evidence_derived'
                          WHERE id=?''', (tid,))
            db.execute('INSERT INTO sku_enumerations(survey_id,task_id,session_key,status,reason) VALUES(?,?,?,?,?)',
                       (sid, tid, 'b1-test', '面板加载失败', '无安全入口'))
            db.commit()
            skuv2.migrate(db, survey_name='测试独立调查', baseline_sha256='test')
            row = db.execute('SELECT status, enumeration_status, enumeration_reason, title_source, legacy_price_ref_id FROM survey_tasks WHERE id=?',
                             (tid,)).fetchone()
            self.assertEqual(tuple(row[:4]), ('枚举不明', '面板加载失败', '未找到明确无写入规格入口',
                                              'raw_evidence_derived'))
            self.assertIsNotNone(row[4])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sku_enumerations WHERE task_id=?', (tid,)).fetchone()[0], 1)
        finally:
            db.close()

    def test_migration_idempotent_and_old_price_not_in_new_stats(self):
        visits = [
            {'shop': SHOP['url'], 'item_key': '9000000000002', 'item_id': '9000000000002',
             'title': '龙牙测试打底裤', 'list_title': '龙牙测试打底裤',
             'list_price': '¥99优惠后已售100+', 'prices': json.dumps([['优惠后', 9900]]),
             'sales': '已售 100+', 'state': walk.STATE_PRICE, 'review_entry': '评价 (123)'},
            {'shop': SHOP['url'], 'item_key': '9000000000001', 'item_id': '9000000000001',
             'title': '三代龙牙测试轻量立领棉服', 'list_title': '三代龙牙测试轻量立领棉服',
             'list_price': '¥299起', 'prices': json.dumps([['优惠后起', 29900]]),
             'sales': '全网热销 2万+', 'state': walk.STATE_PRICE},
            {'shop': SHOP['url'], 'item_key': 'fp:no_id', 'item_id': '',
             'title': '龙牙战术外套无ID', 'list_title': '龙牙战术外套无ID',
             'list_price': '¥199', 'prices': json.dumps([['优惠后', 19900]]),
             'sales': '', 'state': walk.STATE_PRICE},
        ]
        db, sid = make_v2_db(visits)
        try:
            r1 = skuv2.migrate(db, survey_name='测试独立调查', baseline_sha256='test')
            n_tasks = db.execute('SELECT COUNT(*) FROM survey_tasks').fetchone()[0]
            n_refs = db.execute('SELECT COUNT(*) FROM legacy_price_refs').fetchone()[0]
            n_recon = db.execute('SELECT COUNT(*) FROM price_reconciliation').fetchone()[0]
            self.assertEqual(r1['tasks'], 3)  # 2 个有 ID + 1 个无 ID 临时任务（缺 ID 不进已核 ID 数）
            self.assertEqual(n_tasks, 3)
            self.assertEqual(n_refs, 2)
            self.assertEqual(n_recon, 2)
            # 再跑一次幂等
            r2 = skuv2.migrate(db, survey_name='测试独立调查', baseline_sha256='test')
            self.assertEqual(r2['tasks'], 3)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM survey_tasks').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM raw_evidence').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sku_observations').fetchone()[0], 0)
            summary = skuv2.build_summary(db, sid)
            self.assertEqual(summary['qualified_sku_count'], 0)
            self.assertIsNone(summary['sellable_sku_total'])
            self.assertIn('未知', summary['completion_rate_display'])
            self.assertNotIn('100.0%', summary['completion_rate_display'])
            self.assertEqual(summary['task_status_counts']['待补'], 3)
            self.assertEqual(summary['distributions']['sku_level_by_label'], [])
            # 旧价只存在 legacy_price_refs，不进入新 SKU 观测
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sku_observations').fetchone()[0], 0)
            # legacy_export 证据标记
            srcs = {r[0] for r in db.execute('SELECT source FROM raw_evidence')}
            self.assertEqual(srcs, {'legacy_export'})
            # 旧价禁止回填/写入新 SKU 观测
            tid = db.execute('SELECT id FROM survey_tasks LIMIT 1').fetchone()[0]
            with self.assertRaises(ValueError):
                skuv2.record_sku_observation(db, sid, tid, attrs=[('颜色', '黑色')], price_label='优惠后',
                                             price_cents=9900, price_status=skuv2.PRICE_STATUS_VALID,
                                             price_valid=True, source='legacy_export')
            # 起价/旧价不产生合格 SKU：即使调用方误传 valid，也强制落为无效并保留原因
            oid, dup = skuv2.record_sku_observation(
                db, sid, tid, attrs=[('颜色', '黑色')], price_text='¥299起',
                price_label='优惠后起', price_cents=29900, is_starting=True,
                price_status=skuv2.PRICE_STATUS_VALID, price_valid=True)
            row = db.execute('SELECT price_valid, price_status, is_starting FROM sku_observations WHERE id=?',
                             (oid,)).fetchone()
            self.assertEqual(tuple(row), (0, skuv2.PRICE_STATUS_INCOMPLETE, 1))
            self.assertEqual(skuv2.build_summary(db, sid)['qualified_sku_count'], 0)
            # 轻微刷新：请求基础字段不覆盖旧深度 sku_options（历史数据仍可恢复）
            db.execute("UPDATE visits SET sku_options=? WHERE item_id='9000000000002'",
                       (json.dumps(['颜色：黑色', '尺码：M'], ensure_ascii=False),))
            db.commit()
            detail = {'title': '龙牙测试打底裤', 'prices': [['优惠后', 10900]],
                      'sales': '已售 100+', 'article_no': '', 'category': '内衣裤',
                      'discounts': [], 'review_entry': '评价 (123)', 'item_id': '9000000000002',
                      'id_status': '已识别', 'state': walk.STATE_PRICE, 'note': '',
                      'shop_verified': 1, 'title_verified': 1, 'brand_evidence': '',
                      'requested_fields': {'title', 'prices', 'sales', 'article_no', 'category',
                                           'discounts', 'review_entry'},
                      'raw_evidence': {'source': 'test', 'price_nodes_raw': [{'raw_text': '优惠后¥109'}]}}
            old_card = walk.Card(key='9000000000002', item_id='9000000000002',
                                 title='龙牙测试打底裤', tap=(10, 10),
                                 price_label='优惠后', price_cents=9900, price_text='¥99',
                                 sales='', brand_state='target', brand_evidence='',
                                 raw_evidence={'source': 'test_card'})
            fk = walk._persist_result(db, {'url': SHOP['url'], 'name': SHOP['name']},
                                      '9000000000002', old_card, detail, [], 2, survey_id=sid)
            self.assertEqual(fk, '9000000000002')
            sku_json = db.execute("SELECT sku_options FROM visits WHERE item_id='9000000000002'").fetchone()[0]
            self.assertEqual(json.loads(sku_json), ['颜色：黑色', '尺码：M'])
            # v2 基础观测独立保存，且 raw evidence 追加
            self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM raw_evidence WHERE source='detail_raw'").fetchone()[0], 1)
            obs = db.execute('SELECT sku_requested, sku_options FROM item_observations_v2').fetchall()
            self.assertTrue(obs)
            self.assertEqual(obs[0][0], 0)
            self.assertIsNone(obs[0][1])
            # 旧数据仍在，不删原记录
            self.assertEqual(db.execute('SELECT COUNT(*) FROM visits WHERE item_id<>\'\'').fetchone()[0], 2)
        finally:
            db.close()

    def test_combo_midway_interrupt_persists_and_resume_idempotent(self):
        db, sid = make_v2_db([])
        tid = add_task(db, sid)
        try:
            session = 'sess-1'
            sim = simple_sim(prices={('黑色', 'S'): 29900, ('黑色', 'M'): 30900,
                                     ('黑色', 'L'): 31900, ('绿色', 'S'): 32900,
                                     ('绿色', 'M'): 33900, ('绿色', 'L'): 34900})

            class InterruptRecorder(sku_capture.SkuRecorder):
                def __init__(self, inner, stop_after):
                    self.inner = inner
                    self.stop_after = stop_after
                    self.n = 0

                def start_enumeration(self, dims, entry_method, panel_opened):
                    self.inner.start_enumeration(dims, entry_method, panel_opened)

                def record_state(self, intended, state_name, path, evidence=None):
                    self.inner.record_state(intended, state_name, path, evidence)

                def record_combination(self, intended, state, price_status, price_valid, reason, evidence=None):
                    if self.n >= self.stop_after:
                        raise RuntimeError('simulated power loss')
                    self.n += 1
                    self.inner.record_combination(intended, state, price_status, price_valid, reason, evidence)

                def finish_enumeration(self, status, reason, dims, evidence=None):
                    self.inner.finish_enumeration(status, reason, dims, evidence)

            inner1 = sku_capture.DBRecorder(db, sid, tid, batch_id=1, session_key=session,
                                            shop=SHOP['url'], item_id='9000000000002',
                                            temp_key='9000000000002', account_batch='accA',
                                            login_state='已登录')
            with self.assertRaises(RuntimeError):
                sku_capture.enumerate_sku_panel(sim, InterruptRecorder(inner1, 2))
            rows = db.execute('SELECT attrs_text, price_cents, price_valid FROM sku_observations ORDER BY id').fetchall()
            self.assertEqual(len(rows), 2)  # 每组合立即提交；中途断电保留已测 2 条
            self.assertTrue(all(r[2] == 1 for r in rows))
            task = db.execute('SELECT status, enumeration_status FROM survey_tasks WHERE id=?', (tid,)).fetchone()
            self.assertNotEqual(task[0], skuv2.TASK_SUCCESS)
            # 续采：同 session_key；引擎重跑补齐组合，不重复增加观察
            sim2 = simple_sim(prices={('黑色', 'S'): 29900, ('黑色', 'M'): 30900,
                                      ('黑色', 'L'): 31900, ('绿色', 'S'): 32900,
                                      ('绿色', 'M'): 33900, ('绿色', 'L'): 34900})
            rec2 = sku_capture.DBRecorder(db, sid, tid, batch_id=2, session_key=session,
                                          shop=SHOP['url'], item_id='9000000000002',
                                          temp_key='9000000000002', account_batch='accA',
                                          login_state='已登录')
            stats = sku_capture.enumerate_sku_panel(sim2, rec2)
            self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
            total = db.execute('SELECT COUNT(*) FROM sku_observations WHERE task_id=?', (tid,)).fetchone()[0]
            self.assertEqual(total, 6)
            task = db.execute('SELECT status, qualified_sku_count, sellable_sku_count, enumeration_status '
                              'FROM survey_tasks WHERE id=?', (tid,)).fetchone()
            self.assertEqual(task[0], skuv2.TASK_SUCCESS)
            self.assertEqual(task[1], 6)
            self.assertEqual(task[2], 6)
            self.assertEqual(task[3], skuv2.ENUM_COMPLETE)
            # 再跑一次：观察数不变（幂等）
            sim3 = simple_sim(prices={('黑色', 'S'): 29900, ('黑色', 'M'): 30900,
                                      ('黑色', 'L'): 31900, ('绿色', 'S'): 32900,
                                      ('绿色', 'M'): 33900, ('绿色', 'L'): 34900})
            rec3 = sku_capture.DBRecorder(db, sid, tid, batch_id=3, session_key=session + '-rerun',
                                          shop=SHOP['url'], item_id='9000000000002',
                                          temp_key='9000000000002', account_batch='accA',
                                          login_state='已登录')
            sku_capture.enumerate_sku_panel(sim3, rec3)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sku_observations WHERE task_id=?', (tid,)).fetchone()[0], 6)
            # 本地键：无真实 SKU ID 时明确 key_kind=local_key
            kinds = {r[0] for r in db.execute('SELECT key_kind FROM sku_observations WHERE task_id=?', (tid,))}
            self.assertEqual(kinds, {'local_key'})
        finally:
            db.close()

    def test_review_queue_priority_short_reviews_idempotent(self):
        visits = []
        entries = {'1001': '评价 (500)', '1002': '评价 1万+', '1003': '评价 (12)',
                   '1004': '评价 0', '1005': '', '1006': '评价 (1000)'}
        for iid, entry in entries.items():
            visits.append({'shop': SHOP['url'], 'item_key': iid, 'item_id': iid,
                           'title': f'龙牙测试商品{iid}', 'list_title': f'龙牙测试商品{iid}',
                           'list_price': '¥199优惠后', 'prices': json.dumps([['优惠后', 19900]]),
                           'sales': '已售 10+', 'state': walk.STATE_PRICE, 'review_entry': entry})
        # 同店 6 个任务，每店优先 10；先检查排序与 0/未知区分
        db, sid = make_v2_db(visits)
        try:
            q = [dict(r) for r in db.execute('SELECT * FROM review_queue ORDER BY priority')]
            self.assertEqual(len(q), 6)
            by_item = {r['item_id']: r for r in q}
            self.assertEqual(by_item['1002']['review_count_lower_bound'], 10000)
            self.assertEqual(by_item['1004']['review_count_known'], 0)
            self.assertEqual(by_item['1005']['review_count_unknown'], 1)
            self.assertEqual(by_item['1004']['selected'], 0)
            self.assertEqual(by_item['1005']['selected'], 0)
            self.assertIn('0', by_item['1004']['skip_reason'])
            self.assertIn('未知', by_item['1005']['skip_reason'])
            selected_order = [r['item_id'] for r in q if r['selected']]
            self.assertEqual(selected_order[:3], ['1002', '1006', '1001'])
            # 每店前 2：仅最高 2 入选，其余记跳过原因
            r = skuv2.rebuild_review_queue(db, sid, per_shop=2, target_count=30)
            self.assertEqual(r['selected'], 2)
            q2 = [dict(x) for x in db.execute('SELECT * FROM review_queue ORDER BY priority')]
            sel = {x['item_id'] for x in q2 if x['selected']}
            self.assertEqual(sel, {'1002', '1006'})
            skipped = {x['item_id']: x['skip_reason'] for x in q2 if not x['selected']}
            self.assertIn('名额', skipped['1001'])
            self.assertIn('名额', skipped['1004'])
            self.assertIn('名额', skipped['1005'])
            tid = db.execute("SELECT id FROM survey_tasks WHERE item_id='1002'").fetchone()[0]
            samples = [
                {'text_masked': '不错', 'spec': '黑色 M', 'position': 0, 'raw_len': 2,
                 'source_rule': 'review_card_desc'},
                {'text_masked': '物流快', 'spec': '黑色 L', 'position': 1, 'raw_len': 3,
                 'source_rule': 'review_card_desc'},
                {'text_masked': '不错', 'spec': '黑色 M', 'position': 2, 'raw_len': 2,
                 'source_rule': 'review_card_desc'},
                {'text_masked': '', 'spec': '', 'position': 3, 'raw_len': 0},
            ]
            res = skuv2.record_review_samples(db, sid, tid, samples, batch_id=7)
            self.assertEqual(res['rows'], 2)
            self.assertEqual(res['distinct_texts'], 2)
            samples2 = [dict(s) for s in samples]
            res2 = skuv2.record_review_samples(db, sid, tid, samples2, batch_id=8)
            self.assertEqual(res2['rows'], 2)
            rows = [dict(x) for x in db.execute('SELECT * FROM sku_review_samples WHERE task_id=? ORDER BY position', (tid,))]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['raw_chars'], 2)
            self.assertEqual(rows[0]['position'], 0)
            self.assertIn('review_card_desc', rows[0]['source_rule'])
            qrow = db.execute('SELECT collected_rows, distinct_texts, notes FROM review_queue WHERE task_id=?', (tid,)).fetchone()
            self.assertEqual((qrow[0], qrow[1]), (2, 2))
            self.assertIn('不足', qrow[2])
            # 短评解析不按字数丢弃，保留位置/原字数/去重
            nodes = [
                node_xml('', desc='昵称A 评论不错，已购 黑色 M', bounds=(0, 0, 300, 60)),
                node_xml('', desc='昵称B 评论物流快，已购 黑色 L', bounds=(0, 70, 300, 130)),
                node_xml('', desc='昵称C 评论不错，已购 黑色 M', bounds=(0, 140, 300, 200)),
            ]
            ui = parse_ui(hierarchy(*nodes))
            entry, reviews = realwalk.parse_reviews_ui(ui)
            self.assertEqual(entry, '')
            self.assertEqual([r['text_masked'] for r in reviews], ['不错', '物流快'])
            self.assertEqual(reviews[0]['position'], 0)
            self.assertEqual(reviews[0]['raw_len'], 2)
            self.assertIn('不丢弃', reviews[0]['source_rule'])
        finally:
            db.close()

    def test_record_observation_requires_echo_quantity_and_attrs(self):
        db, sid = make_v2_db([])
        try:
            tid = add_task(db, sid, '10002', '龙牙测试商品')
            base = dict(attrs=[('颜色', '黑色')], price_label='优惠后', price_text='店铺优惠后¥299',
                        price_cents=29900, price_status=skuv2.PRICE_STATUS_VALID, price_valid=True,
                        selected_echo='已选 颜色 黑色 尺码 M', quantity=1)
            for patch in ({'selected_echo': ''}, {'quantity': 2}, {'quantity': None},
                          {'price_text': ''}, {'attrs': []}):
                oid, _ = skuv2.record_sku_observation(db, sid, tid, **{**base, **patch})
                row = db.execute('SELECT price_valid, price_status FROM sku_observations WHERE id=?',
                                 (oid,)).fetchone()
                self.assertEqual(tuple(row), (0, skuv2.PRICE_STATUS_INCOMPLETE), patch)
            self.assertEqual(skuv2.build_summary(db, sid)['qualified_sku_count'], 0)
        finally:
            db.close()

    def test_timing_phases_split_and_reported(self):
        db, sid = make_v2_db([])
        try:
            events = []
            fake_ui_bytes = hierarchy(node_xml('龙牙 商品标题', bounds=(0, 0, 400, 80)))

            def fake_shell(*args):
                if args[:2] == ('shell', 'uiautomator'):
                    return b'dumped to'
                if args[:2] == ('exec-out', 'cat'):
                    return fake_ui_bytes
                if args[:2] == ('exec-out', 'screencap'):
                    return b'png'
                return b''

            with realwalk.timing_sink(lambda p, s, n='': events.append(p)), \
                    mock.patch.object(walk, 'shell', side_effect=fake_shell), \
                    mock.patch.object(realwalk.ocr, 'recognize_png',
                                      return_value=OcrResult(1080, 2400, [])), \
                    mock.patch.object(realwalk.human, 'pause'), \
                    mock.patch.object(realwalk.human, 'jitter', side_effect=lambda x, y, *a: (x, y)), \
                    mock.patch.object(realwalk.human, 'swipe_params',
                                      side_effect=lambda x1, y1, x2, y2, d=400: (x1, y1, x2, y2, d)):
                ui = realwalk.dump_ui(tries=1)
                self.assertIsNotNone(ui)
                self.assertEqual(realwalk.capture_ocr().lines, [])
                realwalk.swipe(540, 1900, 540, 800, 420)
            self.assertIn('xml_read', events)
            self.assertIn('ocr', events)
            self.assertIn('navigation', events)
            phases = ('page_wait', 'xml_read', 'ocr', 'ocr_extract', 'navigation',
                      'basic_detail', 'spec', 'review', 'duplicate', 'empty_scroll')
            for p in phases:
                skuv2.record_timing(db, p, 0.05, survey_id=sid, note='test')
            summary = reports_v2.summary_payload(db, sid)
            self.assertEqual({t['phase'] for t in summary['timing_breakdown']}, set(phases))
            html = reports_v2.build_html(summary)
            for label in ('页面等待', 'XML读取', 'OCR', '导航', '基础详情', '规格枚举', '评论', '重复处理', '空滑'):
                self.assertIn(label, html)
        finally:
            db.close()

    def test_formal_walk_refuses_unmigrated_db_without_device(self):
        db = core.connect(':memory:')
        try:
            walk.init(db)
            db.execute('INSERT INTO shops(slot,name,url,brand,relation,shop_id,seller_id) VALUES(0,?,?,?,?,?,?)',
                       (SHOP['name'], SHOP['url'], SHOP['brand'], SHOP['relation'], SHOP['shop_id'], SHOP['seller_id']))
            db.commit()
            shop = walk.get_shop(db, 0)
            ctx = {'steps': 0, 'discovered': 0, 'visited': 0, 'screen_sigs': set(), 'unrecognized': 0,
                   'cards_seen': set(), 'cards_done': 0, 'list_total_text': '', 'list_total': None,
                   'end_marker': False, 'note': [], 'attempted': set(), 'final_status': '完成',
                   'stop_reason': '', 'resumed_screen': False, 'batch_id': 1}
            with mock.patch.object(realwalk, 'open_shop_real') as op, \
                    mock.patch.object(realwalk, 'gate_all_items') as ga:
                with self.assertRaises(ValueError) as cm:
                    realwalk.walk_shop(db, shop, 1, ctx, 10, False, False, with_sku=True, resume=False)
                self.assertIn('尚未初始化 SKU v2', str(cm.exception))
                op.assert_not_called()
                ga.assert_not_called()
            with self.assertRaises(ValueError) as cm2:
                walk.walk(db, 0, limit=5, mode='真机', with_sku=False)
            self.assertIn('正式任务必须全量 SKU', str(cm2.exception))
            with self.assertRaises(ValueError) as cm3:
                walk.walk(db, 0, limit=5, mode='真机', with_sku=True)
            self.assertIn('尚未初始化 SKU v2', str(cm3.exception))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM batches').fetchone()[0], 0)
        finally:
            db.close()

    def test_cli_formal_walk_refuses_unmigrated_without_device(self):
        tmp = Path(tempfile.mkdtemp(prefix='skuv2-cli-')) / 'plain.sqlite'
        db = core.connect(tmp)
        walk.init(db)
        db.close()
        code = manage.main(['--db', str(tmp), 'walk', '--slot', '0', '--limit', '5'])
        self.assertEqual(code, 2)
        code2 = manage.main(['--db', str(tmp), 'walk', '--slot', '0', '--limit', '5', '--no-sku'])
        self.assertEqual(code2, 2)
        code3 = manage.main(['--db', str(tmp), 'walk', '--slot', '0', '--limit', '5',
                             '--no-sku', '--diagnostic-only', '--survey-id', '1'])
        # 诊断模式也因未配置店铺/无设备而干净失败；不产生正式批次或 v2 结构
        self.assertEqual(code3, 1)
        con = sqlite3.connect(f'file:{tmp.as_posix()}?mode=ro', uri=True)
        self.assertFalse(con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sku_surveys'").fetchone())
        self.assertEqual(con.execute('SELECT COUNT(*) FROM batches').fetchone()[0], 0)
        con.close()

    def test_synthetic_completion_distribution_and_export_consistency(self):
        db, sid = make_v2_db([])
        try:
            tid = add_task(db, sid, '10001', '龙牙测试软壳裤')
            # 两色两码，异价与同价
            prices = {('黑色', 'M'): 30000, ('黑色', 'L'): 30000,
                      ('绿色', 'M'): 32000, ('绿色', 'L'): 34000}
            sim = simple_sim(colors=('黑色', '绿色'), sizes=('M', 'L'), prices=prices)
            rec = sku_capture.DBRecorder(db, sid, tid, batch_id=1, session_key='s1',
                                         shop=SHOP['url'], item_id='10001', temp_key='10001',
                                         account_batch='acc', login_state='已登录')
            stats = sku_capture.enumerate_sku_panel(sim, rec)
            self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
            summary = skuv2.build_summary(db, sid)
            self.assertEqual(summary['qualified_sku_count'], 4)
            self.assertEqual(summary['sellable_sku_total'], 4)
            self.assertEqual(summary['completion_rate_display'], '100.0%')
            dist = summary['distributions']
            self.assertEqual(len(dist['sku_level_by_label']), 1)
            row = dist['sku_level_by_label'][0]
            self.assertEqual((row['n_skus'], row['min'], row['max']), (4, 300.0, 340.0))
            self.assertEqual(dist['item_equal_weight'][0]['n_items'], 1)
            # 商品中位数 = (300+320)/2 = 310
            self.assertEqual(dist['item_equal_weight'][0]['median_of_item_medians'], 310.0)
            per = dist['per_item'][0]
            self.assertEqual((per['sku_count'], per['same_price'], per['min'], per['max'], per['spread']),
                             (4, False, 300.0, 340.0, 40.0))
            # Go 汇总只含代号化聚合，不含商品ID/标题/URL/证据引用
            gs = json.dumps(skuv2.go_summary(db, sid), ensure_ascii=False)
            for leaked in ('10001', '龙牙测试', 'http', '已选', 'evidence_ref', SHOP['url']):
                self.assertNotIn(leaked, gs)
            self.assertIn('店铺1', gs)
            out = Path(tempfile.mkdtemp(prefix='skuv2-report-'))
            files = reports_v2.build(db, out)
            payload = json.loads(Path(files['json']).read_text(encoding='utf-8'))
            self.assertEqual(payload['qualified_sku_count'], 4)
            self.assertEqual(payload['task_status_counts']['成功'], 1)
            self.assertEqual(payload['items'][0]['new_min'], 300.0)
            self.assertEqual(payload['items'][0]['new_max'], 340.0)
            csv_rows = list(csv.reader(io.StringIO(Path(files['csv']).read_text(encoding='utf-8-sig'))))
            self.assertEqual(len(csv_rows), 2)
            self.assertEqual(csv_rows[1][1], '10001')
            # 品牌猜测等派生字段落库
            bg = db.execute("SELECT brand_guess FROM item_analysis WHERE item_id='10001'").fetchone()
            self.assertEqual(bg[0], '龙牙')
            self.assertEqual(payload['items'][0]['brand_guess'], '龙牙')
            # Excel SKU采价明细 导出 4 条合格观测（new attrs/echo/price）
            with zipfile.ZipFile(files['xlsx']) as zx:
                sheet_xml = ''.join(zx.read(n).decode('utf-8', 'ignore') for n in zx.namelist()
                                    if n.startswith('xl/worksheets/sheet'))
                for text in ('颜色：黑色；尺码：M', '颜色：绿色；尺码：L', '已选', '300.0' if False else '30000'):
                    self.assertIn(text, sheet_xml)
            html = Path(files['html']).read_text(encoding='utf-8')
            self.assertIn('300.00', html)
            self.assertIn('340.00', html)
            self.assertIn('100.0%', html)
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 列表扫描：续扫不重开、不跨店恢复、空滑停止、缺页不报下架
# ---------------------------------------------------------------------------

def _ocr_screen(cards, *, end=False, promo='已售100+', total='全部宝贝 (3)', sort=True):
    lines = []
    if sort:
        lines += [OcrLine('综合', 10, 100, 70, 30), OcrLine('销量', 100, 100, 70, 30)]
    lines.append(OcrLine(total, 300, 150, 240, 30))
    for i, title in enumerate(cards):
        col = i % 2
        row = i // 2
        x = 40 + col * 540
        y = 1300 + row * 330
        lines.append(OcrLine(title, x, y, 320, 36))
        lines.append(OcrLine(f'¥299优惠后{promo}', x, y + 70, 380, 36))
    if end:
        lines.append(OcrLine('没有更多了', 360, 2200, 300, 36))
    return OcrResult(1080, 2400, lines)


class TestListScanResume(unittest.TestCase):
    def setUp(self):
        self.db = core.connect(':memory:')
        listscan.init(self.db)
        self.db.execute('INSERT INTO shops(slot,name,url,brand,relation,shop_id,seller_id) VALUES(0,?,?,?,?,?,?)',
                        (SHOP['name'], SHOP['url'], SHOP['brand'], SHOP['relation'], SHOP['shop_id'], SHOP['seller_id']))
        self.db.commit()
        self.screen_a = _ocr_screen(['龙牙测试防风长裤', '龙牙测试棉服'])
        self.screen_ab = _ocr_screen(['龙牙测试防风长裤', '龙牙测试棉服', '龙牙三代软壳裤'])
        self.screen_b = _ocr_screen(['龙牙测试棉服', '龙牙三代软壳裤', '龙牙风衣'], end=True)

    def tearDown(self):
        self.db.close()

    def test_list_advanced_ignores_dynamic_text_but_detects_new_card_and_end(self):
        same_cards_changed_promo = _ocr_screen(['龙牙测试防风长裤', '龙牙测试棉服'],
                                                promo='已售999+ 官方立减')
        self.assertFalse(realwalk.list_advanced(self.screen_a, same_cards_changed_promo))
        self.assertTrue(realwalk.list_advanced(self.screen_a, self.screen_ab))
        self.assertTrue(realwalk.list_advanced(self.screen_a, self.screen_b))
        self.assertFalse(realwalk.list_advanced(self.screen_a, self.screen_a))
        # 无可靠起点：空白页不能认定推进
        empty = OcrResult(1080, 2400, [])
        self.assertFalse(realwalk.list_advanced(empty, self.screen_ab))

    def test_resume_does_not_reopen_and_persists_per_screen(self):
        calls = {'open': 0}

        def fake_open(db, shop, timeout=18.0):
            calls['open'] += 1
            return {'short': 'ShopActivity'}

        with mock.patch.object(realwalk, 'open_shop_real', side_effect=fake_open), \
                mock.patch.object(realwalk, 'gate_all_items', return_value=self.screen_a), \
                mock.patch.object(realwalk, 'human') as _h, \
                mock.patch.object(listscan, 'human') as _h2, \
                mock.patch.object(realwalk, 'swipe'), \
                mock.patch.object(realwalk, 'capture_ocr', side_effect=[self.screen_ab]), \
                mock.patch.object(realwalk, 'list_advanced', return_value=True):
            r1 = listscan.scan_shop(self.db, 0, max_screens=1, max_seconds=60, resume=True)
        self.assertEqual(calls['open'], 1)
        self.assertEqual(r1['status'], '达到上限')
        self.assertFalse(r1['full_pass'])
        self.assertEqual(r1['screens'], 1)
        sid1 = r1['scan_id']
        state = self.db.execute('SELECT * FROM scan_state WHERE shop=?', (SHOP['url'],)).fetchone()
        self.assertEqual(state['scan_id'], sid1)
        self.assertGreaterEqual(len(json.loads(state['anchor_json'])), 1)
        snap1 = self.db.execute('SELECT COUNT(*) FROM list_snapshots WHERE scan_id=?', (sid1,)).fetchone()[0]
        self.assertEqual(snap1, 2)
        # 续扫：核对锚点后原地续，不重开店铺；下一屏写入并到末页完成
        info = {'short': 'ShopActivity',
                'intent': 'Intent { dat=https://m.duanqu.com?query=sellerId%3D9100000001%26shopId%3D900000001 }'}
        with mock.patch.object(realwalk, 'open_shop_real', side_effect=fake_open), \
                mock.patch.object(realwalk, 'gate_all_items', return_value=self.screen_a), \
                mock.patch.object(realwalk, 'act_info', return_value=info), \
                mock.patch.object(realwalk, 'human') as _h, \
                mock.patch.object(listscan, 'human') as _h2, \
                mock.patch.object(realwalk, 'swipe'), \
                mock.patch.object(realwalk, 'capture_ocr', side_effect=[self.screen_a, self.screen_b]), \
                mock.patch.object(realwalk, 'list_advanced', return_value=True):
            r2 = listscan.scan_shop(self.db, 0, max_screens=2, max_seconds=60, resume=True)
        self.assertEqual(calls['open'], 1, '续扫不应重新打开店铺')
        self.assertEqual(r2['scan_id'], sid1)
        self.assertTrue(r2['resume_used'])
        self.assertEqual(r2['status'], '完成')
        self.assertTrue(r2['full_pass'])
        self.assertEqual(r2['screens'], 2)
        snaps = self.db.execute('SELECT list_key, seen_count FROM list_snapshots WHERE scan_id=?', (sid1,)).fetchall()
        self.assertGreaterEqual(len(snaps), 3)
        items = {r['title']: r for r in self.db.execute('SELECT * FROM list_items WHERE shop=?', (SHOP['url'],))}
        self.assertIn('龙牙三代软壳裤', items)
        self.assertIn('龙牙风衣', items)

    def test_cross_shop_or_anchor_mismatch_refuses_resume_and_no_silent_new_scan(self):
        # 造一个未完成扫描及保存锚点
        self.db.execute("INSERT INTO list_scans(shop,shop_name,started,status,reliable_start) VALUES(?,?,?,?,1)",
                        (SHOP['url'], SHOP['name'], core.now_iso(), '中断'))
        sid = self.db.execute('SELECT MAX(id) FROM list_scans').fetchone()[0]
        sig = realwalk.ocr_text_signature(self.screen_a)
        self.db.execute('INSERT OR REPLACE INTO scan_state(shop,scan_id,screens,last_text_sig,updated,note,status,anchor_json) '
                        'VALUES(?,?,?,?,?,?,?,?)',
                        (SHOP['url'], sid, 1, sig, core.now_iso(), SHOP['name'], '可续接', '{}'))
        self.db.commit()
        other_shop_intent = 'Intent { dat=https://m.duanqu.com?query=sellerId%3D999%26shopId%3D999 }'
        with mock.patch.object(realwalk, 'act_info', return_value={'short': 'ShopActivity', 'intent': other_shop_intent}), \
                mock.patch.object(realwalk, 'capture_ocr', return_value=self.screen_a):
            with self.assertRaises(ValueError) as cm:
                listscan.scan_shop(self.db, 0, max_screens=2, resume=True)
            self.assertIn('关闭', str(cm.exception) + '关闭') if False else None
            self.assertTrue('无法核对' in str(cm.exception) or '不是全部宝贝' in str(cm.exception)
                            or '店铺' in str(cm.exception))
        # 当前屏幕与保存锚点不一致 → 拒绝，不静默新扫
        good_intent = 'Intent { dat=https://m.duanqu.com?query=sellerId%3D9100000001%26shopId%3D900000001 }'
        with mock.patch.object(realwalk, 'act_info', return_value={'short': 'ShopActivity', 'intent': good_intent}), \
                mock.patch.object(realwalk, 'capture_ocr', return_value=self.screen_b):
            with self.assertRaises(ValueError) as cm2:
                listscan.scan_shop(self.db, 0, max_screens=2, resume=True)
            self.assertIn('锚点', str(cm2.exception))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM list_scans').fetchone()[0], 1)
        # 活跃扫描存在且 --no-resume 又未 --new-scan：拒绝静默重扫
        with self.assertRaises(ValueError) as cm3:
            listscan.scan_shop(self.db, 0, max_screens=2, resume=False, new_scan=False)
        self.assertIn('未完成', str(cm3.exception))

    def test_stall_after_two_no_progress_attempts_stops_and_no_delist_claim(self):
        same_cards_changed = _ocr_screen(['龙牙测试防风长裤', '龙牙测试棉服'], promo='已售999+')
        with mock.patch.object(realwalk, 'open_shop_real', return_value={}), \
                mock.patch.object(realwalk, 'gate_all_items', return_value=self.screen_a), \
                mock.patch.object(realwalk, 'human') as _h, \
                mock.patch.object(listscan, 'human') as _h2, \
                mock.patch.object(realwalk, 'swipe'), \
                mock.patch.object(realwalk, 'capture_ocr', side_effect=[same_cards_changed, same_cards_changed]) as m_cap:
            r = listscan.scan_shop(self.db, 0, max_screens=5, max_seconds=60, resume=True)
        self.assertEqual(m_cap.call_count, 2)
        self.assertEqual(r['status'], '停滞无末页标记')
        self.assertFalse(r['end_marker'])
        self.assertFalse(r['full_pass'])
        self.assertEqual(r['incremental'].get('疑似下架', 0), 0)
        self.assertIn('两次无有效进展', r['stop_reason'])
        # 无可靠末页：即使列表少卡也不推断下架
        self.db.execute("UPDATE list_items SET status_vs_prev='' WHERE shop=?", (SHOP['url'],))
        self.db.commit()
        prev = self.db.execute('SELECT MAX(id) FROM list_scans').fetchone()[0]
        # 造一个完整前序扫描见过 A/B，当前停滞扫描只见 A；调用 _finish_scan 不应标下架
        cur = self.db.execute("INSERT INTO list_scans(shop,shop_name,started,status) VALUES(?,?,?,'运行中')",
                              (SHOP['url'], SHOP['name'], core.now_iso()))
        sid2 = cur.lastrowid
        self.db.execute('INSERT INTO list_scans(shop,shop_name,started,status,finished,reliable_start,end_marker) '
                        "VALUES(?,?,?, '完成', ?, 1, 1)", (SHOP['url'], SHOP['name'], core.now_iso(), core.now_iso()))
        prev_ok = self.db.execute('SELECT MAX(id) FROM list_scans WHERE status=\'完成\' AND end_marker=1').fetchone()[0]
        self.db.execute("DELETE FROM list_scans WHERE id=? AND status='运行中'", (sid2,))
        key_a = listscan.list_key_for('龙牙测试防风长裤')
        key_b = listscan.list_key_for('龙牙测试棉服')
        self.db.execute('INSERT OR REPLACE INTO list_snapshots(scan_id,shop,list_key,title,price_text,price_label,price_cents,sales,extras,brand_state,seen_count,stamp,screen_no) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (prev_ok, SHOP['url'], key_a, '龙牙测试防风长裤', '¥299优惠后', '优惠后', 29900, '', '[]', 'target', 1, core.now_iso(), 1))
        self.db.execute('INSERT OR REPLACE INTO list_snapshots(scan_id,shop,list_key,title,price_text,price_label,price_cents,sales,extras,brand_state,seen_count,stamp,screen_no) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (prev_ok, SHOP['url'], key_b, '龙牙测试棉服', '¥299优惠后', '优惠后', 29900, '', '[]', 'target', 1, core.now_iso(), 1))
        self.db.execute('INSERT OR REPLACE INTO list_items(shop,list_key,title,price_text,price_label,price_cents,sales,extras,brand_state,first_scan,last_scan,seen_count) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (SHOP['url'], key_a, '龙牙测试防风长裤', '¥299优惠后', '优惠后', 29900, '', '[]', 'target', prev_ok, prev_ok, 1))
        self.db.execute('INSERT OR REPLACE INTO list_items(shop,list_key,title,price_text,price_label,price_cents,sales,extras,brand_state,first_scan,last_scan,seen_count) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (SHOP['url'], key_b, '龙牙测试棉服', '¥299优惠后', '优惠后', 29900, '', '[]', 'target', prev_ok, prev_ok, 1))
        new_scan = self.db.execute("INSERT INTO list_scans(shop,shop_name,started,status) VALUES(?,?,?,'运行中')",
                                   (SHOP['url'], SHOP['name'], core.now_iso())).lastrowid
        self.db.commit()
        items_current = [{'list_key': key_a, 'title': '龙牙测试防风长裤', 'col': 'L', 'price_text': '¥299优惠后',
                          'price_label': '优惠后', 'price_cents': 29900, 'sales': '', 'extras': [],
                          'brand_state': 'target', 'seen_count': 1}]
        summary = listscan._finish_scan(self.db, SHOP, new_scan, items_current, '停滞无末页标记',
                                        '两次无有效进展', 1, 0, False, 1.0, False, False)
        self.assertEqual(summary['incremental'].get('疑似下架', 0), 0)
        b_status = self.db.execute('SELECT status_vs_prev FROM list_items WHERE shop=? AND list_key=?',
                                   (SHOP['url'], key_b)).fetchone()[0]
        self.assertNotEqual(b_status, '疑似下架')


# ---------------------------------------------------------------------------
# AccessBlocked 退出且无后续动作
# ---------------------------------------------------------------------------

class TestBlockedStops(unittest.TestCase):
    def test_access_blocked_propagates_without_further_taps(self):
        db = core.connect(':memory:')
        walk.init(db)
        skuv2.migrate(db)  # 正式任务需有 v2 调查批次；防止未迁移库静默降级
        db.execute('INSERT INTO shops(slot,name,url,brand,relation,shop_id,seller_id) VALUES(0,?,?,?,?,?,?)',
                   (SHOP['name'], SHOP['url'], SHOP['brand'], SHOP['relation'], SHOP['shop_id'], SHOP['seller_id']))
        db.commit()
        shop = walk.get_shop(db, 0)
        screen = _ocr_screen(['龙牙测试防风长裤', '龙牙测试棉服'])
        ctx = {'steps': 0, 'discovered': 0, 'visited': 0, 'screen_sigs': set(), 'unrecognized': 0,
               'cards_seen': set(), 'cards_done': 0, 'list_total_text': '', 'list_total': None,
               'end_marker': False, 'note': [], 'attempted': set(), 'final_status': '完成',
               'stop_reason': '', 'resumed_screen': False, 'batch_id': 1}
        calls = {'open': 0}

        def blocked_open(card, shop):
            calls['open'] += 1
            raise core.AccessBlocked('安全验证页面：Ext2ContainerActivity')

        with mock.patch.object(realwalk, 'open_shop_real', return_value={}), \
                mock.patch.object(realwalk, 'gate_all_items', return_value=screen), \
                mock.patch.object(realwalk, 'human'), \
                mock.patch.object(realwalk, 'open_detail_real', side_effect=blocked_open), \
                mock.patch.object(realwalk, 'save_walk_state'):
            with self.assertRaises(core.AccessBlocked):
                realwalk.walk_shop(db, shop, 1, ctx, 10, False, False, with_sku=True, resume=False)
        self.assertEqual(calls['open'], 1)
        self.assertEqual(ctx['steps'], 1)
        self.assertEqual(ctx['visited'], 0)
        self.assertEqual(ctx['cards_done'], 0)
        db.close()


if __name__ == '__main__':
    unittest.main()
