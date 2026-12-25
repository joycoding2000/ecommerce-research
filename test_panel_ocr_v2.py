"""新版 SKU 底部弹层解析与恢复逻辑离线测试（无设备/联网/模型）。"""
from __future__ import annotations

import io
import unittest
from unittest import mock

import panel_ocr
import realwalk
import sku_capture
from ocr import OcrLine, OcrResult
from test_sku_v2 import PanelSim, SHOP, simple_sim
from ui import hierarchy, parse_ui

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except Exception:  # pragma: no cover
    HAS_PIL = False


class TestRealPanelAdapterV2(unittest.TestCase):
    def test_clean_option_label_noise_and_size_code(self):
        p = panel_ocr.clean_option_label
        self.assertEqual(p('0沙暴棕（直筒款）', '颜色'), ('沙暴棕（直筒款）', '沙暴棕（直筒款）'))
        self.assertIsNone(p('缺货', '颜色'))
        self.assertIsNone(p('（修身加强版）', '颜色'))
        self.assertEqual(p('160/78B（高160重105-129斤）', '尺码')[0], '160/78B')
        # 修正历史错误规则：营销文案/OCR 变形/相邻尺码拼接不得成为规格选项
        self.assertIsNone(p('龙牙保暖裤区别概览', '颜色'))
        self.assertIsNone(p('千人加', '颜色'))
        self.assertIsNone(p('超4千人加购', '颜色'))
        self.assertIsNone(p('160/78B160/84C', '尺码'))
        self.assertIsNone(p('90%买家认为尺码标准推荐160/78B', '尺码'))
        self.assertIsNone(p('创建档案>', '尺码'))

    def test_pick_candidate_row5_priority(self):
        self.assertEqual(panel_ocr._pick_candidate([('normal', '深渊监（直筒版）'),
                                                    ('contrast', '深渊监（直筒版）'),
                                                    ('row5', '深渊蓝（直筒版）')]), '深渊蓝（直筒版）')
        self.assertEqual(panel_ocr._pick_candidate([('normal', '沙棕（直筒款）'),
                                                    ('contrast', '沙暴棕（直筒款）')]), '沙暴棕（直筒款）')

    @unittest.skipUnless(HAS_PIL, 'PIL 不可用')
    def test_parse_screen_pixel_states_and_row5_refine(self):
        img = Image.new('RGB', (1080, 2400), 'white')
        d = ImageDraw.Draw(img)
        # 选中(橙) / 可选(深色) / 缺货灰显
        d.rectangle((150, 980, 310, 1022), fill=(255, 90, 0))
        d.rectangle((620, 980, 780, 1022), fill=(40, 40, 40))
        d.rectangle((150, 1100, 310, 1142), fill=(201, 201, 201))
        bio = io.BytesIO(); img.save(bio, format='PNG')
        res = OcrResult(1080, 2400, [], image_png=bio.getvalue())
        header = OcrLine('颜色（3）', 48, 870, 220, 40)
        normal = [header,
                  OcrLine('红色（A）', 150, 988, 150, 34),
                  OcrLine('蓝色（B）', 620, 988, 150, 34)]
        contrast = list(normal) + [OcrLine('绿色（C）', 150, 1108, 150, 34)]
        with mock.patch.object(panel_ocr, 'panel_ocr_lines',
                               side_effect=lambda r, v: normal if v == 'normal' else contrast):
            parsed = panel_ocr.parse_screen(res, current_dim='', refine=False)
        opts = {e['label']: e for e in parsed['events'] if e.get('kind') == 'option'}
        self.assertEqual(set(opts), {'红色（A）', '蓝色（B）', '绿色（C）'})
        self.assertTrue(opts['红色（A）']['selected'])
        self.assertTrue(opts['红色（A）']['enabled'])
        self.assertTrue(opts['蓝色（B）']['enabled'])
        self.assertFalse(opts['蓝色（B）']['selected'])
        self.assertFalse(opts['绿色（C）']['enabled'])

        def fake_row(image, row_y, **kw):
            if abs(row_y - 994) <= 12:
                return [OcrLine('红色（A）', 150, 988, 150, 34),
                        OcrLine('蓝色（B）', 620, 988, 150, 34)]
            return []
        normal_bad = [header, OcrLine('深蓝（A）', 150, 988, 150, 34),
                      OcrLine('蓝色（B）', 620, 988, 150, 34)]
        with mock.patch.object(panel_ocr, 'panel_ocr_lines',
                               side_effect=lambda r, v: normal_bad if v == 'normal' else normal_bad):
            with mock.patch.object(panel_ocr, 'row_ocr_lines', side_effect=fake_row):
                parsed2 = panel_ocr.parse_screen(res, current_dim='', refine=True)
        labels2 = {e['label'] for e in parsed2['events'] if e.get('kind') == 'option'}
        self.assertIn('红色（A）', labels2)
        self.assertNotIn('深蓝（A）', labels2)

    def test_canonical_dedupe_exact_sizes_and_header_count(self):
        adapter = realwalk.OcrSkuPanelAdapter(parse_ui(hierarchy()), SHOP)
        raw = [
            {'dim': '尺码', 'label': '170/80B', 'enabled': True, 'selected': False},
            {'dim': '尺码', 'label': '170/86B', 'enabled': True, 'selected': False},
            {'dim': '尺码', 'label': '170/80B', 'enabled': True, 'selected': True},
        ]
        dims, active, problems = adapter._build_canonical(raw, {'尺码': 3})
        self.assertEqual([o.label for o in dims[0].options], ['170/80B', '170/86B'])
        self.assertEqual(active, {'尺码': '170/80B'})
        self.assertTrue(any('计数' in x for x in problems))

    def test_light_match_color_fuzzy_size_exact(self):
        adapter = realwalk.OcrSkuPanelAdapter(parse_ui(hierarchy()), SHOP)
        adapter._canonical_dims = [
            sku_capture.SpecDimension('颜色', [sku_capture.SpecOption('深渊蓝（直筒版）'),
                                               sku_capture.SpecOption('沙暴棕（修身加强版）')]),
            sku_capture.SpecDimension('尺码', [sku_capture.SpecOption('160/78B'),
                                               sku_capture.SpecOption('170/80B'),
                                               sku_capture.SpecOption('170/86B')]),
        ]
        adapter._canonical_order = ['颜色', '尺码']
        events = [
            {'dim': '颜色', 'label': '深渊监（直筒版）', 'enabled': True, 'selected': True},
            {'dim': '颜色', 'label': '沙暴棕（修身加强版）', 'enabled': False, 'selected': False},
            {'dim': '尺码', 'label': '160/78B', 'enabled': True, 'selected': True},
            {'dim': '尺码', 'label': '170/80B', 'enabled': False, 'selected': False},
            {'dim': '尺码', 'label': '170/86B', 'enabled': True, 'selected': False},
        ]
        dims, active, missing, unmatched = adapter._apply_light_events(events)
        self.assertFalse(missing)
        self.assertFalse(unmatched)
        self.assertEqual(active, {'颜色': '深渊蓝（直筒版）', '尺码': '160/78B'})
        col = {o.label: o for o in dims[0].options}
        self.assertTrue(col['深渊蓝（直筒版）'].enabled)
        self.assertFalse(col['沙暴棕（修身加强版）'].enabled)
        events2 = [e for e in events if not (e['dim'] == '尺码' and e['label'] == '170/86B')]
        events2.append({'dim': '尺码', 'label': '170/8OB', 'enabled': True, 'selected': False})
        _, _, missing2, unmatched2 = adapter._apply_light_events(events2)
        self.assertIn('尺码=170/86B', missing2)
        self.assertTrue(any('170/8OB' in x for x in unmatched2))

    def test_out_of_stock_combo_recorded_as_state_not_price(self):
        def price_fn(active, complete, sim):
            if complete and active.get('尺码') == 'S':
                return {'price_text': '无货 预估¥379 到货提醒', 'price_label': '', 'price_cents': None,
                        'main_price_present': False, 'out_of_stock': True}
            return {'price_text': '店铺优惠后¥299', 'price_label': '优惠后', 'price_cents': 29900,
                    'out_of_stock': False}
        sim = simple_sim(colors=('黑色',), sizes=('S', 'L'), prices={('黑色', 'L'): 29900})
        sim.price_fn = price_fn
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertTrue(any(s['state'] == '无货' for s in rec.states))
        self.assertEqual(len(rec.combos), 1)
        self.assertEqual(rec.combos[0]['attrs'][1]['value'], 'L')
        self.assertTrue(rec.combos[0]['price_valid'])

    def test_engine_restores_deep_active_before_sibling(self):
        dims = ['颜色', '尺码']

        class RestoreSim(PanelSim):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.restore_calls = []
                self.physical_ok = True

            def restore_active_values(self, targets):
                self.restore_calls.append(dict(targets))
                for d, v in targets.items():
                    if self.active.get(d) != v:
                        self.select(d, v)
                ok = all(self.active.get(k) == v for k, v in targets.items())
                self.physical_ok = self.physical_ok and ok
                return ok

        def options(name, active):
            if name == '颜色':
                return [('红', True, '可选'), ('蓝', True, '可选')]
            return [('S', True, '可选'), ('M', True, '可选')]

        def on_select(dim, value, active):
            if dim == '颜色':
                active['颜色'] = value
                active.pop('尺码', None)
            else:
                active[dim] = value
        sim = RestoreSim(dims, options, on_select,
                         lambda a, c, s: {'price_text': '店铺优惠后¥299', 'price_label': '优惠后',
                                          'price_cents': 29900}, initial={'颜色': '红', '尺码': 'S'})
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertTrue(sim.restore_calls)
        self.assertEqual(len(rec.combos), 4)
        self.assertTrue(sim.physical_ok)

    def test_badge_option_clickable_color_first_and_buttons_out_of_stock(self):
        def options(name, active):
            if name == '颜色':
                return [('黑色', True, '可选'), ('灰卡其', False, '缺货', True)]
            return [('S', True, '可选'), ('M', False, '缺货', True)]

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
            if active.get('颜色') == '灰卡其' or active.get('尺码') == 'M':
                return {'price_text': '加入购物车；找相似', 'price_label': '', 'price_cents': None,
                        'price_starting': False, 'main_price_present': False, 'out_of_stock': True}
            return {'price_text': '店铺优惠后¥299', 'price_label': '优惠后', 'price_cents': 29900,
                    'price_starting': False}

        sim = PanelSim(['颜色', '尺码'], options, on_select, price)
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        # 先选颜色，再选尺码
        self.assertEqual(sim.selects[0], ('颜色', '黑色'))
        color_pos = [i for i, x in enumerate(sim.selects) if x[0] == '颜色']
        self.assertTrue(color_pos)
        for i in color_pos:
            self.assertTrue(i + 1 < len(sim.selects) and sim.selects[i + 1][0] == '尺码')
        gi = sim.selects.index(('颜色', '灰卡其'))
        self.assertEqual(sim.selects[gi + 1], ('尺码', 'S'))
        combos = {tuple((a['name'], a['value']) for a in c['attrs']) for c in rec.combos}
        self.assertEqual(combos, {(('颜色', '黑色'), ('尺码', 'S'))})
        out_states = {tuple((a['name'], a['value']) for a in st['attrs'])
                      for st in rec.states if st['state'] == '无货'}
        self.assertIn((('颜色', '黑色'), ('尺码', 'M')), out_states)
        self.assertIn((('颜色', '灰卡其'), ('尺码', 'S')), out_states)
        self.assertIn((('颜色', '灰卡其'), ('尺码', 'M')), out_states)

    def test_disabled_click_recheck_recorded_as_gray_state_not_gap(self):
        sim = simple_sim(colors=('黑色',), sizes=('S', 'M'))
        orig = sim.select

        def sel(dim, value):
            if dim == '尺码' and value == 'M':
                raise ValueError('选项当前灰显/缺货，不点击：尺码=M')
            return orig(dim, value)

        sim.select = sel
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertEqual(len(rec.combos), 1)
        self.assertTrue(any(st['state'] == '灰显禁选' and '复核不可点' in st['path'] for st in rec.states))
        self.assertFalse(any(st['state'] == '点击失败' for st in rec.states))

    def test_canonical_merges_ocr_variants_and_preserves_badge(self):
        adapter = realwalk.OcrSkuPanelAdapter(parse_ui(hierarchy()), SHOP)
        raw = [
            {'dim': '颜色', 'label': '灰卡其（直筒款）', 'enabled': False, 'selected': False,
             'stockout_badge': True},
            {'dim': '颜色', 'label': '灰卡其〈直筒款）', 'enabled': False, 'selected': False,
             'stockout_badge': True},
            {'dim': '颜色', 'label': '深渊蓝（修身加强版）', 'enabled': True, 'selected': False},
            {'dim': '颜色', 'label': 'h深渊蓝（修身加强版）', 'enabled': True, 'selected': False},
            {'dim': '颜色', 'label': '黑色', 'enabled': True, 'selected': True},
            {'dim': '尺码', 'label': '170/80B', 'enabled': True, 'selected': False},
            {'dim': '尺码', 'label': '170/86B', 'enabled': True, 'selected': False},
        ]
        dims, active, problems = adapter._build_canonical(raw, {'颜色': 3, '尺码': 2})
        # OCR 变形/括号残片不再静默合并，必须标记问题（新链路据此拒绝进入采价）
        self.assertTrue(any('OCR' in x or '非法选项' in x for x in problems))
        cols = {o.label: o for o in dims[0].options}
        self.assertEqual(set(cols), {'灰卡其（直筒款）', '深渊蓝（修身加强版）', '黑色'})
        self.assertTrue(cols['灰卡其（直筒款）'].stockout_badge)
        self.assertFalse(cols['灰卡其（直筒款）'].enabled)
        self.assertEqual(cols['灰卡其（直筒款）'].state, '缺货')
        self.assertEqual([o.label for o in dims[1].options], ['170/80B', '170/86B'])

    def test_panel_header_two_buttons_marks_out_of_stock(self):
        lines = [OcrLine('店铺优惠后¥299优惠前¥379', 48, 560, 500, 40),
                 OcrLine('加入购物车', 120, 2250, 300, 50),
                 OcrLine('找相似', 760, 2250, 250, 50)]
        res = OcrResult(1080, 2400, lines)
        h = realwalk._panel_price_header(res)
        self.assertTrue(h['out_of_stock'])
        self.assertTrue(h['has_similar'])
        self.assertIn('找相似', h['action_text'])
        self.assertIsNone(h['price_cents'])
        lines2 = [OcrLine('店铺优惠后¥299优惠前¥379', 48, 560, 500, 40),
                  OcrLine('加入购物车', 120, 2250, 300, 50)]
        h2 = realwalk._panel_price_header(OcrResult(1080, 2400, lines2))
        self.assertFalse(h2['out_of_stock'])
        self.assertEqual(h2['price_cents'], 29900)

    @unittest.skipUnless(HAS_PIL, 'PIL 不可用')
    def test_parse_screen_marks_stockout_badge_and_gray_state(self):
        img = Image.new('RGB', (1080, 2400), 'white')
        d = ImageDraw.Draw(img)
        d.rectangle((150, 1100, 310, 1142), fill=(201, 201, 201))
        bio = io.BytesIO(); img.save(bio, format='PNG')
        res = OcrResult(1080, 2400, [], image_png=bio.getvalue())
        header = OcrLine('颜色（2）', 48, 870, 220, 40)
        normal = [header, OcrLine('黑色', 150, 988, 150, 34), OcrLine('缺货', 420, 1100, 60, 30),
                  OcrLine('灰卡其', 150, 1108, 120, 34)]
        with mock.patch.object(panel_ocr, 'panel_ocr_lines',
                               side_effect=lambda r, v: normal if v == 'normal' else list(normal)):
            parsed = panel_ocr.parse_screen(res, current_dim='', refine=False)
        opts = {e['label']: e for e in parsed['events'] if e.get('kind') == 'option'}
        self.assertTrue(opts['灰卡其']['stockout_badge'])
        self.assertFalse(opts['灰卡其']['enabled'])
        self.assertEqual(opts['灰卡其']['state'], '缺货')
        self.assertFalse(opts['黑色']['stockout_badge'])

    def test_real_adapter_flag_clicks_gray_option_and_uses_out_of_stock_state(self):
        def options(name, active):
            if name == '颜色':
                return [('黑色', True, '可选'), ('灰卡其', False, '灰显禁选')]
            return [('S', True, '可选')]

        def on_select(dim, value, active):
            active['颜色'] = value if dim == '颜色' else active.get('颜色')
            if dim == '尺码':
                active['尺码'] = value

        def price(active, complete, sim):
            if complete and active.get('颜色') == '灰卡其':
                return {'price_text': '加入购物车；找相似', 'price_label': '', 'price_cents': None,
                        'price_starting': False, 'main_price_present': False, 'out_of_stock': True}
            if not complete:
                return {'price_text': '¥299起', 'price_label': '优惠后', 'price_cents': 29900,
                        'price_starting': True}
            return {'price_text': '店铺优惠后¥299', 'price_label': '优惠后', 'price_cents': 29900,
                    'price_starting': False}

        sim = PanelSim(['颜色', '尺码'], options, on_select, price)
        sim.attempt_all_spec_options = True
        rec = sku_capture.MemoryRecorder()
        stats = sku_capture.enumerate_sku_panel(sim, rec)
        self.assertEqual(stats['status'], sku_capture.ENUM_COMPLETE)
        self.assertIn(('颜色', '灰卡其'), sim.selects)
        self.assertEqual(len(rec.combos), 1)
        self.assertTrue(any(st['state'] == '无货' and st['attrs'][0]['value'] == '灰卡其'
                            for st in rec.states))


if __name__ == '__main__':
    unittest.main()
