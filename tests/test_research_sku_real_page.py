"""M0.2-B 真机证据驱动适配器的离线回归测试（不访问设备/数据库）。"""
from __future__ import annotations

import io
import unittest

from ocr import OcrLine
from research import util
from research.device import AdbDevice
from research.sku_real_page import (_crop_png, _extract_regions, _region_sig,
                                    analyze_stock_state)


def _line(text, cy, cx=540, w=300, h=36):
    return OcrLine(text=text, x=max(0, cx - w // 2), y=cy - h // 2, w=w, h=h)


class StockStateTests(unittest.TestCase):
    def test_imminent_sellout_is_in_stock_not_out_of_stock(self):
        out = analyze_stock_state(['（限购10件）即将售罄'], ['加入购物车'])
        self.assertEqual(out['state'], 'in_stock')
        self.assertEqual(out['shortage_texts'], [])
        self.assertTrue(out['has_buy_action'])

    def test_out_of_stock_copy_and_similar_action(self):
        out = analyze_stock_state(['无货', '0到货提醒'], ['找相似'])
        self.assertEqual(out['state'], 'out_of_stock')
        self.assertIn('无货', out['shortage_texts'])
        self.assertTrue(out['has_similar'])
        self.assertFalse(out['has_buy_action'])

    def test_bare_sellout_is_shortage_but_imminent_is_not(self):
        self.assertEqual(analyze_stock_state(['已售罄'], [])['state'], 'out_of_stock')
        self.assertEqual(analyze_stock_state(['即将售罄'], ['加入购物车'])['state'], 'in_stock')

    def test_unknown_without_evidence(self):
        out = analyze_stock_state([], [])
        self.assertEqual(out['state'], 'unknown')
        # 找相似与加入购物车同时出现时语义不明，按未知处理（fail-closed）
        out2 = analyze_stock_state([], ['加入购物车', '找相似'])
        self.assertEqual(out2['state'], 'unknown')


class RegionExtractionTests(unittest.TestCase):
    def test_price_stock_action_regions_and_quantity_exclusion(self):
        lines = [
            _line('店铺优惠后¥299优惠前¥379', 576, cx=600, w=580),
            _line('（限购10件）有货', 747, cx=760, w=340),
            _line('颜色（15）', 863, cx=140, w=190),
            _line('极夜黑（直筒版）', 994, cx=300, w=280),
            _line('官方立减80元', 760, cx=300, w=200),
            _line('加入购物车', 2270, cx=560, w=300),
        ]
        price, stock, promo, action, stock_raw = _extract_regions(lines, 2400)
        self.assertEqual(price, ['店铺优惠后¥299优惠前¥379'])
        self.assertEqual(stock, ['（限购10件）有货'])
        self.assertIn('官方立减80元', promo)
        self.assertIn('加入购物车', action)
        self.assertNotIn('极夜黑（直筒版）', stock_raw)
        # 主价解析为优惠后 299 元，且不会吞掉后面的优惠前标签
        entries = util.extract_price_entries(price)
        self.assertEqual([(e['label'], e['cents']) for e in entries],
                         [('优惠后', 29900), ('优惠前', 37900)])
        sig1 = _region_sig(price, stock, promo, action)
        sig2 = _region_sig(price, ['（限购10件）即将售罄'], promo, action)
        self.assertNotEqual(sig1, sig2)

    def test_out_of_stock_estimated_price_and_similar_action(self):
        lines = [
            _line('预估¥379', 576, cx=420, w=300),
            _line('无货', 747, cx=420, w=120),
            _line('0到货提醒', 747, cx=700, w=240),
            _line('加入购物车', 2270, cx=560, w=300),
            _line('找相似', 2270, cx=860, w=180),
        ]
        price, stock, promo, action, _ = _extract_regions(lines, 2400)
        entries = util.extract_price_entries(price)
        main = util.candidate_main_price(entries)
        # 缺货时的“预估¥379”不是当前可售价格，不进入主价候选（fail-closed）
        self.assertIsNone(main)
        state = analyze_stock_state(stock, action)
        self.assertEqual(state['state'], 'out_of_stock')
        self.assertTrue(state['has_similar'])


class NormalizationTests(unittest.TestCase):
    def test_fullwidth_and_ascii_parentheses_match_for_plan_lookup(self):
        a = util.compact('极夜黑（直筒版）')
        b = util.compact('极夜黑(直筒版)')
        self.assertEqual(a, '极夜黑(直筒版)')
        self.assertEqual(a, b)
        self.assertEqual(util.norm_label('极夜黑（直筒版）'), util.norm_label('极夜黑(直筒版)'))

    def test_size_label_strips_height_weight_hint_from_raw(self):
        import panel_ocr
        label, raw = panel_ocr.clean_option_label('160/78B（高160重105一129斤）', '尺码')
        self.assertEqual(label, '160/78B')
        self.assertIn('高160重', raw)


class CropSafetyTests(unittest.TestCase):
    @staticmethod
    def _png(w, h):
        from PIL import Image
        bio = io.BytesIO()
        Image.new('RGB', (w, h), (240, 240, 240)).save(bio, format='PNG')
        return bio.getvalue()

    def test_crop_returns_smaller_png(self):
        png = _crop_png(self._png(1080, 2400), (0, 500, 1080, 2160))
        from PIL import Image
        img = Image.open(io.BytesIO(png))
        self.assertEqual(img.size, (1080, 1660))

    def test_full_screen_crop_is_rejected(self):
        with self.assertRaises(ValueError):
            _crop_png(self._png(1080, 2400), (0, 0, 1080, 2400))

    def test_invalid_or_empty_input_returns_none(self):
        self.assertIsNone(_crop_png(b'', (0, 500, 1080, 2160)))
        self.assertIsNone(_crop_png(self._png(1080, 2400), None))


class OcrWordCenterTests(unittest.TestCase):
    def test_merged_ocr_line_uses_word_boxes_for_target_center(self):
        # 真机现象：“图集”与“尺码”常被合并成一行“图集尺”，按 words 词框定位
        ln = OcrLine(text='图集尺', x=900, y=1360, w=150, h=40, words=[
            {'t': '图集', 'x': 912, 'y': 1369, 'w': 90, 'h': 43},
            {'t': '尺', 'x': 1002, 'y': 1369, 'w': 40, 'h': 43},
        ])
        res = type('R', (), {'lines': [ln]})()
        center = AdbDevice._ocr_text_center(res, '图集')
        self.assertIsNotNone(center)
        self.assertEqual(center, (957, 1390))
        self.assertIsNone(AdbDevice._ocr_text_center(res, '不存在'))


class ExtraScreenshotTests(unittest.TestCase):
    def test_every_active_dim_with_cached_shot_is_included(self):
        from research.sku_real_page import RealPageSkuAdapter
        ad = object.__new__(RealPageSkuAdapter)
        ad._active = {'颜色': '沙暴棕（修身加强版）', '尺码': '160/78B'}
        ad._last_visible_dims = {'颜色'}  # 旧实现会因“颜色维度在屏”漏掉选中项补图
        fake_png = CropSafetyTests._png(1080, 660)
        ad._dim_shots = {
            '颜色': {'png': fake_png, 'region': {'x1': 0, 'y1': 1200, 'x2': 1080, 'y2': 1860},
                     'value': '沙暴棕(修身加强版)', 'bbox': [152, 1582, 499, 1617],
                     'pixels': {'orange': 0.3}, 'collected_at': 't1'},
            '尺码': {'png': fake_png, 'region': {'x1': 0, 'y1': 1300, 'x2': 1080, 'y2': 1960},
                     'value': '190/114C', 'bbox': [77, 2025, 609, 2059],
                     'pixels': {'orange': 0.24}, 'collected_at': 't2'},
        }
        out = ad.take_extra_screenshots()
        # 尺码缓存值 190/114C 与当前选中 160/78B 不一致 → 不应补充
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['payload']['dim'], '颜色')
        self.assertEqual(out[0]['payload']['value'], '沙暴棕(修身加强版)')
        self.assertTrue(out[0]['png'])


class DetailScrollExtrasTests(unittest.TestCase):
    def test_review_count_attributes_and_selling_points(self):
        from research import parsing
        out = parsing.parse_detail_scroll_extras(
            ['评价·1万+,查看全部', '评价·1万+'],
            ['评价．1万+近5个月好评率高达98．6％', '单穿：5、15℃', '春、秋、冬', '品牌：龙牙',
             '昵称某用户评论 这个裤子很保暖 已购黑色', '确认领取535元券'])
        self.assertEqual(out['review_entry_raw'], '评价·1万+')
        self.assertIn('好评率', out['review_detail_raw'])
        self.assertEqual(out['attributes'], ['品牌：龙牙'])
        self.assertIn('单穿:5、15°C', out['selling_point_lines'])
        self.assertIn('春、秋、冬', out['selling_point_lines'])
        self.assertFalse(any('昵称' in x or '领取' in x for x in out['selling_point_lines']))

    def test_missing_review_returns_empty_not_fabricated(self):
        from research import parsing
        out = parsing.parse_detail_scroll_extras(['尺码', '详情'], ['季节', '版型', '龙牙测试裤尺码推荐表'])
        self.assertEqual(out['review_entry_raw'], '')
        self.assertEqual(out['attributes'], [])
        self.assertEqual(out['selling_point_lines'], [])


class OosProbePlanTests(unittest.TestCase):
    def test_append_oos_probe_item_keeps_planned_n_and_targets_disabled_option(self):
        from research import sku
        inv = sku.Inventory(dimensions=[
            sku.SpecDimension(name='颜色', options=[
                sku.SpecOption('极夜黑', enabled=True, selected=True),
                sku.SpecOption('谍影灰', enabled=True),
                sku.SpecOption('沙暴棕', enabled=True),
                sku.SpecOption('灰卡其', enabled=False, state='灰显禁选'),
                sku.SpecOption('荒原色', enabled=False, state='灰显禁选'),
            ]),
            sku.SpecDimension(name='尺码', options=[
                sku.SpecOption('160/78B', enabled=True, selected=True),
                sku.SpecOption('165/70A', enabled=True),
                sku.SpecOption('170/80B', enabled=True),
                sku.SpecOption('175/90B', enabled=True),
                sku.SpecOption('180/94B', enabled=True),
                sku.SpecOption('190/114C', enabled=True),
            ]),
        ])
        default = {'颜色': '极夜黑', '尺码': '160/78B'}
        plan = sku.build_selection_plan(inv, default_active=default, target_min=3, target_max=5)
        planned_before = plan['planned_n']
        item = sku.append_oos_probe_item(plan, inv, default)
        self.assertIsNotNone(item)
        self.assertEqual(item['role'], 'oos_probe')
        self.assertEqual(planned_before, plan['planned_n'])
        self.assertIn(item['attrs'][0]['value'], ('灰卡其', '荒原色'))
        self.assertEqual(item['attrs'][1], {'name': '尺码', 'value': '160/78B'})
        self.assertEqual(plan['oos_probe']['dim'], '颜色')
        # 同组合不重复追加
        self.assertIsNone(sku.append_oos_probe_item(plan, inv, default))


class ThreeColumnGridOcrTests(unittest.TestCase):
    def test_three_column_grid_drops_thumbnail_noise_and_rejects_orange_badge(self):
        import panel_ocr
        lines = [
            _line('公', 994, cx=76, w=30),
            _line('极夜黑', 994, cx=207, w=110),
            _line('谍影灰', 994, cx=480, w=110),
            _line('灰卡其', 994, cx=754, w=110),
            _line('深渊蓝', 1116, cx=207, w=110),
            _line('卡其', 1116, cx=462, w=72),
            _line('荒原色', 1116, cx=718, w=108),
        ]
        rows = panel_ocr.parse_cells(lines, y_min=860, y_max=2190)
        raws = [[c.raw for _, c in sorted(r['cells'].items())] for r in rows]
        self.assertEqual(raws[0], ['极夜黑', '谍影灰', '灰卡其'])
        self.assertEqual(raws[1], ['深渊蓝', '卡其', '荒原色'])
        self.assertIsNone(panel_ocr.clean_option_label('近期热钅肖', '颜色'))
        self.assertIsNone(panel_ocr.clean_option_label('近期热销', '颜色'))

    def test_parse_screen_assigns_stockout_badge_to_nearest_3col_option(self):
        import panel_ocr
        from ocr import OcrResult
        lines = [
            _line('颜色（3）', 882, cx=120, w=160),
            _line('极夜黑', 994, cx=207, w=110),
            _line('谍影灰', 994, cx=480, w=110),
            _line('灰卡其', 994, cx=754, w=110),
            _line('缺货', 950, cx=770, w=54, h=28),
        ]
        out = panel_ocr.parse_screen(OcrResult(width=1080, height=2400, lines=lines), refine=False)
        opts = {e['label']: e for e in out['events'] if e.get('kind') == 'option'}
        self.assertEqual(set(opts), {'极夜黑', '谍影灰', '灰卡其'})
        self.assertTrue(opts['灰卡其']['stockout_badge'])
        self.assertFalse(opts['极夜黑']['stockout_badge'])
        self.assertFalse(opts['谍影灰']['stockout_badge'])


class CardLayoutOcrTests(unittest.TestCase):
    """卡片式规格列表（如商品款式（26）+ 分组标题 + 名称/标签/单价）。"""

    def test_card_layout_header_group_option_and_price_hint(self):
        import panel_ocr
        from ocr import OcrResult
        lines = [
            _line('商品款式（26）', 883, cx=180, w=280),
            _line('寒锋修身版系列（7）', 991, cx=220, w=340),
            _line('极夜黑（寒锋修身版）', 1078, cx=325, w=350),
            _line('〖冬季薄绒〗', 1078, cx=647, w=180),
            _line('¥379', 1078, cx=818, w=76),
            _line('谍影灰（寒锋修身版）', 1199, cx=325, w=350),
            _line('〖冬季薄绒〗', 1199, cx=647, w=180),
            _line('¥299', 1199, cx=818, w=76),
            _line('隐烈修身版系列（6）', 1310, cx=220, w=340),
            _line('谍影灰（隐烈修身版）', 1398, cx=325, w=350),
            _line('〖冬季厚款〗', 1398, cx=647, w=180),
            _line('¥329', 1398, cx=818, w=76),
        ]
        out = panel_ocr.parse_screen(OcrResult(width=1080, height=2400, lines=lines), refine=False)
        hdr = [e for e in out['events'] if e.get('kind') == 'header']
        self.assertEqual(hdr[0]['dim'], '款式')
        self.assertEqual(hdr[0]['count'], 26)
        groups = [e for e in out['events'] if e.get('kind') == 'group_header']
        self.assertEqual([(g['group'], g['count']) for g in groups],
                         [('寒锋修身版', 7), ('隐烈修身版', 6)])
        opts = [e for e in out['events'] if e.get('kind') == 'option']
        self.assertEqual([o['label'] for o in opts],
                         ['极夜黑（寒锋修身版）', '谍影灰（寒锋修身版）', '谍影灰（隐烈修身版）'])
        self.assertEqual([o['price_hint'] for o in opts], ['379', '299', '329'])
        self.assertEqual([o['group'] for o in opts],
                         ['寒锋修身版', '寒锋修身版', '隐烈修身版'])
        self.assertNotIn('〖冬季薄绒〗', [o['label'] for o in opts])
        self.assertNotIn('¥379', [o['label'] for o in opts])

    def test_grouped_card_noise_fragment_rejected(self):
        import panel_ocr
        from ocr import OcrResult
        lines = [
            _line('商品款式（26）', 883, cx=180, w=280),
            _line('寒锋修身版系列（7）', 991, cx=220, w=340),
            # 顶部裁切残片：名称片段位于右半区且无括号后缀
            _line('子子示人', 878, cx=666, w=107),
            _line('¥429', 878, cx=818, w=76),
            _line('极夜黑（寒锋修身版）', 1078, cx=325, w=350),
            _line('¥379', 1078, cx=818, w=76),
        ]
        out = panel_ocr.parse_screen(OcrResult(width=1080, height=2400, lines=lines), refine=False)
        opts = [e for e in out['events'] if e.get('kind') == 'option']
        self.assertEqual([o['label'] for o in opts], ['极夜黑（寒锋修身版）'])
        # 分组列表内无括号后缀的标签同样拒绝（即使位于左半区）
        lines2 = [
            _line('商品款式（2）', 883, cx=180, w=280),
            _line('寒锋修身版系列（2）', 991, cx=220, w=340),
            _line('子子示人', 1078, cx=200, w=140),
            _line('¥429', 1078, cx=818, w=76),
            _line('谍影灰（寒锋修身版）', 1200, cx=325, w=350),
            _line('¥299', 1200, cx=818, w=76),
        ]
        out2 = panel_ocr.parse_screen(OcrResult(width=1080, height=2400, lines=lines2), refine=False)
        opts2 = [e for e in out2['events'] if e.get('kind') == 'option']
        self.assertEqual([o['label'] for o in opts2], ['谍影灰（寒锋修身版）'])

    def test_size_rows_without_header_stay_size_dim(self):
        from ocr import OcrResult
        from research.sku_real_page import RealPageSkuAdapter
        from research import util
        ad = object.__new__(RealPageSkuAdapter)
        ad._canon = {'款式': {util.norm_label('极夜黑(寒锋修身版)'): '极夜黑(寒锋修身版)'},
                     '尺码': {util.norm_label('165/82B'): '165/82B',
                              util.norm_label('170/86B'): '170/86B'}}
        ad._all_lookup = {}
        for d, cm in ad._canon.items():
            for lab in cm.values():
                ad._all_lookup.setdefault(util.norm_label(lab), []).append((d, lab))
        lines = [
            _line('165/82B（高165重126一145斤）', 920, cx=300, w=380),
            _line('170/86B（高170重146一165斤）', 1040, cx=300, w=380),
        ]
        cells, _h, _cur = ad._fast_cells(OcrResult(width=1080, height=2400, lines=lines), None, '款式')
        self.assertEqual([(c['dim'], c['label']) for c in cells],
                         [('尺码', '165/82B'), ('尺码', '170/86B')])

    def test_group_label_normalization_and_token_reconcile(self):
        import panel_ocr
        self.assertEqual(panel_ocr.header_from_text('商品款式（26）'), {'dim': '款式', 'count': 26})
        self.assertIsNone(panel_ocr.clean_option_label('寒锋修身版系列（7）', '款式'))
        self.assertEqual(panel_ocr.group_header_from_text('寒锋修身版系列（7）'),
                         {'group': '寒锋修身版', 'count': 7})
        self.assertEqual(panel_ocr.normalize_group_label('灰卡其（烈直筒版）（烈锋）', '隐烈直筒版'),
                         '灰卡其（隐烈直筒版）（烈锋）')
        self.assertEqual(panel_ocr.normalize_group_label('极夜黑（寒逄修身版）', '寒锋修身版'),
                         '极夜黑（寒锋修身版）')
        fix = panel_ocr.reconcile_trailing_tokens([
            '极夜黑（隐烈直筒版）（烈逄）',
            '谍影灰（隐烈直筒版）（烈锋）',
            '灰卡其（隐烈直筒版）（烈锋）',
            '深渊蓝（隐烈直筒版）（烈锋）',
        ])
        self.assertEqual(fix, {'极夜黑（隐烈直筒版）（烈逄）': '极夜黑（隐烈直筒版）（烈锋）'})
        fix2 = panel_ocr.reconcile_trailing_tokens([
            '卡其（隐烈直筒版）',
            '极夜黑（隐烈直筒版）（烈逄）',
            '谍影灰（隐烈直筒版）（烈锋）',
            '灰卡其（隐烈直筒版）（烈锋）',
        ])
        self.assertEqual(fix2, {
            '卡其（隐烈直筒版）': '卡其（隐烈直筒版）（烈锋）',
            '极夜黑（隐烈直筒版）（烈逄）': '极夜黑（隐烈直筒版）（烈锋）',
        })
        fix_base = panel_ocr.reconcile_base_tokens([
            '极夜黑(寒锋修身版)', '谍影灰(寒锋修身版)', '灰卡其(寒锋修身版)',
            '极夜黑(寒锋直筒版)', '谍影灰(寒锋直筒版)', '灰卡其(寒锋直筒版)',
            '极夜黑(隐烈修身版)', '谍影灰(隐烈修身版)', '灰卡其(隐烈修身版)',
            '深渊蓝(隐烈修身版)', '深渊蓝(隐烈直筒版)', '深渊监(隐烈直筒版)',
        ])
        self.assertEqual(fix_base, {'深渊监(隐烈直筒版)': '深渊蓝(隐烈直筒版)'})
        self.assertEqual(panel_ocr.clean_option_label('「灰卡其（隐烈直筒版）（烈锋）', '款式')[0],
                         '灰卡其（隐烈直筒版）（烈锋）')
        # 滚动帧顶部残余行归属：重复出现的分组标题上方属于前一分组
        self.assertEqual(panel_ocr.resolve_top_group(
            '寒锋直筒版', '寒锋直筒版', ['寒锋修身版', '寒锋直筒版']), '寒锋修身版')
        self.assertEqual(panel_ocr.resolve_top_group(
            '隐烈修身版', '隐烈修身版', ['寒锋修身版', '寒锋直筒版', '隐烈修身版']), '寒锋直筒版')
        self.assertEqual(panel_ocr.resolve_top_group(
            '隐烈直筒版', '隐烈直筒版', ['寒锋修身版', '寒锋直筒版', '隐烈修身版', '隐烈直筒版']),
            '隐烈修身版')
        self.assertEqual(panel_ocr.resolve_top_group('', '隐烈直筒版', ['隐烈直筒版']), '隐烈直筒版')
        self.assertEqual(panel_ocr.resolve_top_group('新分组版', '隐烈直筒版', ['隐烈直筒版']), '隐烈直筒版')


class LabelCanonicalizationTests(unittest.TestCase):
    def test_fuzzy_canonical_label_and_model_ocr_cleanup(self):
        import panel_ocr
        from research.sku_real_page import RealPageSkuAdapter
        lab = panel_ocr.clean_option_label('谍影灰（云骑pr。直筒版）', '颜色')[0]
        self.assertIn('pro', lab)
        self.assertNotIn('pr。', lab)
        ad = object.__new__(RealPageSkuAdapter)
        ad._canon = {'颜色': {
            '谍影灰轻骑pro修身版': '谍影灰(轻骑pro修身版)',
            '鳄色轻骑pro修身版': '鳄色(轻骑pro修身版)',
            '极夜黑轻骑pro修身版': '极夜黑(轻骑pro修身版)',
            '深渊蓝轻骑pro修身版': '深渊蓝(轻骑pro修身版)',
            '极夜黑云骑pro直筒版': '极夜黑(云骑pro直筒版)',
            '谍影灰云骑pro直筒版': '谍影灰(云骑pro直筒版)',
        }}
        self.assertEqual(ad._canonical_label('颜色', '深渊监（轻骑pro修身版）'),
                         '深渊蓝(轻骑pro修身版)')
        self.assertEqual(ad._canonical_label('颜色', '谍影灰（云骑pro直筒版）'),
                         '谍影灰(云骑pro直筒版)')
        self.assertIsNone(ad._canonical_label('颜色', 'h（轻骑pro修身版）'))


class CrossDimensionAvailabilityTests(unittest.TestCase):
    """规格可售性跨维度联动：目标颜色在当前尺码下灰显时，应先切到目标尺码解锁。"""

    def test_select_enabled_dimension_first_to_unlock_disabled_target(self):
        from tests.research_fakes import (FakeProduct, FakeShop, FakeSkuDimension, FakeSkuOption,
                                          FakeSkuSpec)
        from tests import test_research_sku as base
        import copy

        class CrossDimAdapter(base.FakeSkuAdapter):
            def _build_state(self, *, force_item_match: bool = True):
                st = super()._build_state(force_item_match=force_item_match)
                for d in st.dimensions:
                    for o in d.options:
                        if d.name == '颜色' and o.label == '灰卡其':
                            o.enabled = (self.active.get('尺码') == '160/78B'
                                         or self.active.get('颜色') == '灰卡其')
                            o.state = '可选' if o.enabled else '灰显禁选'
                        if d.name == '尺码' and o.label == '190/108C':
                            o.enabled = (self.active.get('颜色') != '灰卡其')
                return st

        dims = [
            FakeSkuDimension('颜色', [FakeSkuOption('极夜黑', True), FakeSkuOption('灰卡其', True)]),
            FakeSkuDimension('尺码', [FakeSkuOption('160/78B', True), FakeSkuOption('190/108C', True)]),
        ]
        spec = FakeSkuSpec(dimensions=dims, prices={
            ('极夜黑', '160/78B'): 32900, ('极夜黑', '190/108C'): 32900,
            ('灰卡其', '160/78B'): 32900})
        p = FakeProduct('900000000002', '龙牙测试软壳直筒长裤冬季加绒', sku=spec)
        env = base.make_env(p)
        env['adapter'].__class__ = CrossDimAdapter
        res = env['engine'].run()
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        valid = [o for o in obs if o['price_valid'] == 1]
        disabled = [o for o in obs if o['price_result'] == 'disabled']
        self.assertEqual(len(valid), 3)
        self.assertEqual(len(disabled), 1)
        self.assertEqual(disabled[0]['attrs_key'], util.attrs_key(
            [{'name': '颜色', 'value': '灰卡其'}, {'name': '尺码', 'value': '190/108C'}]))
        self.assertTrue(all(o['price_cents'] == 32900 for o in valid))
        calls = env['adapter'].select_calls
        # 灰卡其+160/78B 之前必须先切尺码解锁，而不是在 190/108C 约束下误判灰卡其为禁选
        gray_start = calls.index(('颜色', '灰卡其'))
        self.assertIn(('尺码', '160/78B'), calls[:gray_start])


if __name__ == '__main__':
    unittest.main()
