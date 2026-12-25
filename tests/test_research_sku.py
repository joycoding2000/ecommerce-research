"""M0.2-A 离线测试：L2 SKU 维度/噪声/采样/价格状态/完成口径/证据。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.research_fakes import (FakeClock, FakeDevice, FakeProduct, FakeShop, FakeSkuAdapter,
                                  FakeSkuDimension, FakeSkuOption, FakeSkuSpec, dims_simple)
from research import parsing, sku, util
from research.device import SafetyGate
from research.evidence import EvidenceStore
from research.store import Store


def make_env(product: FakeProduct, *, shop: FakeShop | None = None, tmp: str | None = None,
             allow_cart_fallback: bool = False):
    shop = shop or FakeShop()
    store = Store.connect(':memory:')
    cid = store.create_campaign('测试轮次')
    store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                      brand_policy=shop.brand_policy, shop_id=shop.shop_id, seller_id=shop.seller_id)
    shop_row = store.get_shop(0)
    run_id = store.create_run(cid, shop_row['id'])
    pid = store.upsert_product(shop_row['id'], item_id=product.item_id, identity_status='verified',
                               brand_state='target', seller_id=shop.seller_id,
                               title_display=product.title_full, title_source='intent_title')
    clock = FakeClock()
    device = FakeDevice(shop, [product], clock=clock)
    device.state = 'detail'
    device.current = 0
    device.panel_open = False
    detail_ui = device.dump_ui()
    gate = SafetyGate(device)
    adapter = FakeSkuAdapter(device, product, detail_ui, gate=gate,
                             allow_cart_fallback=allow_cart_fallback)
    evidence = EvidenceStore(store, tmp or tempfile.mkdtemp(prefix='m02-ev-'))
    engine = sku.SamplingEngine(
        store, evidence, campaign_id=cid, run_id=run_id, shop_id=shop_row['id'],
        product_id=pid, adapter=adapter, timing=None, clock=clock, resume=True)
    return {'store': store, 'evidence': evidence, 'adapter': adapter, 'device': device,
            'gate': gate, 'engine': engine, 'campaign': cid, 'run': run_id,
            'shop_id': shop_row['id'], 'product_id': pid, 'tmp': evidence.evidence_dir}


class TestSkuSampling(unittest.TestCase):
    def test_same_and_different_prices_selected_and_traceable(self):
        spec = FakeSkuSpec(
            dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('M', 'L')),
            prices={('黑色', 'M'): 29900, ('黑色', 'L'): 29900,
                    ('沙暴棕', 'M'): 31900, ('沙暴棕', 'L'): 32900},
            condition_text='官方立减80元')
        p = FakeProduct('100001', '龙牙战术长裤男秋冬加厚', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['status'], 'sampled')
        self.assertEqual(res['completion_status'], 'complete')
        self.assertEqual(res['planned_n'], 4)
        self.assertEqual(res['valid_n'], 4)
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertEqual(len(obs), 4)
        by_attrs = {o['attrs_key']: o for o in obs}
        expected = {
            util.attrs_key([{'name': '颜色', 'value': '黑色'}, {'name': '尺码', 'value': 'M'}]): 29900,
            util.attrs_key([{'name': '颜色', 'value': '黑色'}, {'name': '尺码', 'value': 'L'}]): 29900,
            util.attrs_key([{'name': '颜色', 'value': '沙暴棕'}, {'name': '尺码', 'value': 'M'}]): 31900,
            util.attrs_key([{'name': '颜色', 'value': '沙暴棕'}, {'name': '尺码', 'value': 'L'}]): 32900,
        }
        for key, cents in expected.items():
            o = by_attrs[key]
            self.assertEqual(o['price_cents'], cents)
            self.assertEqual(o['price_valid'], 1)
            self.assertEqual(o['price_result'], 'valid')
            self.assertEqual(o['price_label'], '优惠后')
            self.assertEqual(o['quantity'], 1)
            self.assertEqual(o['condition_text'], '官方立减80元')
            self.assertEqual(o['condition_observed'], 1)
            ev = env['store'].get_evidence(o['evidence_id'])
            self.assertIsNotNone(ev)
            self.assertEqual(ev['kind'], 'sku_combination')
            payload = json.loads(ev['payload_json'])
            self.assertEqual(payload['price_result'], 'valid')
            self.assertTrue(payload['selection_evidence'])
            self.assertNotIn('click', json.dumps(payload['selection_evidence'], ensure_ascii=False))
            shots = json.loads(o['screenshots_json'])
            self.assertTrue(shots)
            for sid in shots:
                sev = env['store'].get_evidence(sid)
                self.assertEqual(sev['kind'], 'screenshot_sku_selected_price')
                self.assertTrue((env['tmp'] / sev['file_path']).is_file())
        cov = env['store'].get_sku_coverage(env['campaign'], env['product_id'])
        self.assertEqual(cov['scope'], 'representative_sample')
        self.assertIsNone(cov['sellable_total'])
        self.assertEqual(cov['complete_claim'], 0)
        self.assertEqual(cov['l2_status'], 'complete')
        self.assertEqual(env['device'].panel_bottom_taps, [])
        self.assertEqual(env['device'].forbidden_taps, [])

    def test_delayed_refresh_old_price_not_accepted(self):
        spec = FakeSkuSpec(
            dimensions=[FakeSkuDimension('颜色', [FakeSkuOption(c) for c in
                                                ('黑色', '沙暴棕', '深渊蓝', '灰卡其', '军绿')])],
            prices={('黑色',): 29900, ('沙暴棕',): 31900, ('深渊蓝',): 33900,
                    ('灰卡其',): 35900, ('军绿',): 37900},
            default_active={'颜色': '黑色'},
            stale_reads_after_select=2)
        p = FakeProduct('100002', '龙牙战术长裤男', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['completion_status'], 'complete')
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertEqual(len(obs), 5)
        prices = {json.loads(o['attrs_json'])[0]['value']: o['price_cents'] for o in obs}
        self.assertEqual(prices, {'黑色': 29900, '沙暴棕': 31900, '深渊蓝': 33900,
                                  '灰卡其': 35900, '军绿': 37900})
        # 默认组合（黑色）无需点击，但必须读到正确 29900
        self.assertTrue(all(o['price_valid'] == 1 for o in obs))

    def test_stale_forever_never_becomes_valid(self):
        spec = FakeSkuSpec(
            dimensions=[FakeSkuDimension('颜色', [FakeSkuOption(c) for c in ('黑色', '白色')])],
            default_price_cents=29900, stale_forever=True)
        p = FakeProduct('100003', '龙牙测试上衣', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 0)
        self.assertIn(res['completion_status'], ('failed', 'partial'))
        self.assertEqual(env['store'].query_valid_prices(env['campaign']), [])
        # stale 永久时不能把旧价写入 valid
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertFalse(any(o['price_valid'] for o in obs))
        evs = [e for e in env['store'].list_evidence(env['campaign']) if e['kind'] == 'sku_attempt_failed']
        self.assertTrue(evs)

    def test_out_of_stock_disabled_not_counted_and_limited_complete(self):
        dims = [
            FakeSkuDimension('颜色', [FakeSkuOption('黑色', enabled=True, state='可选'),
                                    FakeSkuOption('灰卡其', enabled=False, state='灰显禁选')]),
            FakeSkuDimension('尺码', [FakeSkuOption('S'), FakeSkuOption('M')]),
        ]
        spec = FakeSkuSpec(dimensions=dims,
                           prices={('黑色', 'S'): 29900},
                           out_of_stock_combos={('黑色', 'M')})
        p = FakeProduct('100004', '龙牙战术裤测试', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 1)
        self.assertEqual(res['out_of_stock_n'], 1)
        self.assertEqual(res['disabled_n'], 2)
        self.assertEqual(res['completion_status'], 'limited_complete')
        self.assertEqual(res['status'], 'limited_sellable')
        self.assertTrue(res['finite_all_resolved'])
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertEqual(len(obs), 4)
        valid = [o for o in obs if o['price_valid'] == 1]
        self.assertEqual(len(valid), 1)
        self.assertEqual(valid[0]['attrs_key'], util.attrs_key(
            [{'name': '颜色', 'value': '黑色'}, {'name': '尺码', 'value': 'S'}]))
        self.assertEqual(valid[0]['price_cents'], 29900)
        oos = [o for o in obs if o['price_result'] == 'out_of_stock']
        self.assertEqual(len(oos), 1)
        self.assertIsNone(oos[0]['price_cents'])
        self.assertEqual(oos[0]['price_valid'], 0)
        dis = [o for o in obs if o['price_result'] == 'disabled']
        self.assertEqual(len(dis), 2)
        self.assertTrue(all(o['price_cents'] is None for o in dis))
        # 不适合点击的灰显项没有触发 select
        self.assertTrue(all(label != '灰卡其' for _, label in env['adapter'].select_calls))
        cov = env['store'].get_sku_coverage(env['campaign'], env['product_id'])
        self.assertEqual(cov['observed_valid_n'], 1)
        self.assertEqual(cov['observed_out_of_stock_n'], 1)
        self.assertEqual(cov['observed_disabled_n'], 2)
        self.assertIsNone(cov['sellable_total'])
        self.assertEqual(cov['complete_claim'], 0)
        # 无货/异常截图证据存在
        kinds = {e['kind'] for e in env['store'].list_evidence(env['campaign'])}
        self.assertIn('screenshot_sku_out_of_stock', kinds)
        self.assertIn('screenshot_sku_spec_anomaly', kinds)

    def test_invalid_price_patterns_and_quantity_echo(self):
        dims = [FakeSkuDimension('款式', [FakeSkuOption(x) for x in
                                        ('直筒', '修身', '加强', '薄款', '普通')])]
        keys = [('直筒',), ('修身',), ('加强',), ('薄款',), ('普通',)]
        spec = FakeSkuSpec(
            dimensions=dims, prices={keys[0]: 29900},
            starting_combos={keys[1]}, range_combos={keys[2]},
            conflict_combos={keys[3]}, pre_only_combos={keys[4]})
        p = FakeProduct('100005', '龙牙战术裤款式测试', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 1)  # 直筒 valid
        self.assertIn('partial', (res['completion_status'],))
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        results = sorted(o['price_result'] for o in obs)
        self.assertEqual(results, ['conflict', 'pre_discount_only', 'range', 'starting', 'valid'])
        for o in obs:
            if o['price_result'] != 'valid':
                self.assertEqual(o['price_valid'], 0)
                self.assertIsNone(o['price_cents'])

    def test_quantity_not_one_and_missing_selection_evidence_invalid(self):
        # 数量非 1 + 仅点击坐标证据
        spec = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色')])],
                           quantity=2, prices={('黑色',): 29900}, default_active={'颜色': '黑色'})
        env = make_env(FakeProduct('100006', '龙牙测试裤', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 0)
        self.assertEqual(res['completion_status'], 'failed')
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertEqual(obs[0]['price_result'], 'incomplete')
        self.assertIsNone(obs[0]['price_cents'])

        spec2 = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色')])],
                            prices={('黑色',): 29900}, default_active={'颜色': '黑色'},
                            evidence_mode='click_only')
        env2 = make_env(FakeProduct('100007', '龙牙测试裤2', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['valid_n'], 0)
        obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
        self.assertTrue(any('选中状态证据' in o['reason'] for o in obs2))

    def test_partial_sampling_not_inferred_and_no_full_enum(self):
        colors = tuple(f'颜色{i}' for i in range(4))
        sizes = tuple(f'{160 + i * 10}/80B' for i in range(4))
        dims = dims_simple(colors=colors, sizes=sizes)
        # 只有第一个组合有效，其余全部无货；选项空间 16 > 12，计划只应包含 5 主 + 最多 5 预留
        spec = FakeSkuSpec(dimensions=dims, default_price_cents=29900)
        spec.price_fn = lambda active, complete, s: (
            {'price_text': '¥299起', 'price_label': '优惠后起', 'price_cents': 29900,
             'price_type': 'discount', 'price_starting': True} if not complete else
            ({'price_text': '店铺优惠后¥299', 'price_label': '优惠后', 'price_cents': 29900,
              'price_type': 'discount'} if active.get('颜色') == colors[0] and active.get('尺码') == sizes[0]
             else {'price_text': '无货 到货提醒', 'price_label': '', 'price_cents': None,
                   'price_type': '', 'main_price_present': False, 'out_of_stock': True}))
        p = FakeProduct('100008', '龙牙战术裤部分采样', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 1)
        self.assertEqual(res['completion_status'], 'partial')
        self.assertFalse(res['finite_all_resolved'])
        session = env['store'].get_sku_session(res['session_id'])
        plan = json.loads(session['plan_json'])
        items = env['store'].get_plan_items(res['session_id'])
        self.assertEqual(plan['planned_n'], 5)
        self.assertLessEqual(len(items), 10)  # 5 主 + 最多 5 预留，不默认全量枚举
        self.assertLess(len(env['store'].get_sku_observations(session_id=res['session_id'])), 16)
        cov = env['store'].get_sku_coverage(env['campaign'], env['product_id'])
        self.assertEqual(cov['l2_status'], 'partial')
        self.assertIsNone(cov['sellable_total'])
        self.assertEqual(cov['complete_claim'], 0)
        # 未计划/未实际选中的组合没有观察
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        planned_keys = {i['attrs_key'] for i in items}
        for o in obs:
            self.assertIn(o['attrs_key'], planned_keys)

    def test_noise_unknown_dim_and_adjacent_size_rejected(self):
        # 噪声项 + 标题计数把噪声算进去 → 计数不一致，整件拒绝采价
        dims = [FakeSkuDimension('颜色', [FakeSkuOption('黑色'), FakeSkuOption('沙暴棕')])]
        spec = FakeSkuSpec(dimensions=dims, prices={('黑色',): 29900, ('沙暴棕',): 30900},
                           noise_options=[('颜色', '龙牙保暖裤区别概览'), ('颜色', '千人加')],
                           expected_counts={'颜色': 4})
        p = FakeProduct('100009', '龙牙噪声规格测试', sku=spec)
        env = make_env(p)
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 0)
        self.assertEqual(res['completion_status'], 'failed')
        self.assertEqual(env['adapter'].select_count, 0)
        self.assertEqual(env['store'].get_sku_observations(session_id=res['session_id']), [])
        inv_ev = [e for e in env['store'].list_evidence(env['campaign'])
                  if e['kind'] == 'sku_panel_inventory'][-1]
        payload = json.loads(inv_ev['payload_json'])
        self.assertTrue(any(i['code'] == 'count_mismatch' for i in payload['issues']))
        self.assertTrue(any(n['raw'] in ('龙牙保暖裤区别概览', '千人加')
                            for n in payload['noise_rejected']))
        self.assertEqual(payload['dimensions'][0]['options'][0]['label'], '黑色')
        self.assertNotIn('千人加', json.dumps(payload['dimensions'], ensure_ascii=False))

        # 噪声存在但计数只算合法选项 → 过滤噪声后正常采样，计划/观察不含噪声
        spec2 = FakeSkuSpec(
            dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色'), FakeSkuOption('沙暴棕')])],
            prices={('黑色',): 29900, ('沙暴棕',): 30900},
            noise_options=[('颜色', '千人加'), ('颜色', '近期热销')],
            expected_counts={'颜色': 2})
        env2 = make_env(FakeProduct('100010', '龙牙噪声兼容测试', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['valid_n'], 2)
        self.assertEqual(res2['completion_status'], 'complete')
        obs = env2['store'].get_sku_observations(session_id=res2['session_id'])
        self.assertFalse(any('千人加' in o['attrs_json'] for o in obs))
        self.assertFalse(any('近期热销' in o['attrs_json'] for o in obs))

        # 未命名维度
        spec3 = FakeSkuSpec(dimensions=[FakeSkuDimension('未命名规格', [FakeSkuOption('红色')])])
        env3 = make_env(FakeProduct('100011', '龙牙未命名维度', sku=spec3))
        res3 = env3['engine'].run()
        self.assertEqual(res3['valid_n'], 0)
        inv_ev3 = [e for e in env3['store'].list_evidence(env3['campaign'])
                   if e['kind'] == 'sku_panel_inventory'][-1]
        self.assertTrue(any(i['code'] == 'unknown_dimension'
                            for i in json.loads(inv_ev3['payload_json'])['issues']))

        # 相邻尺码拼接
        spec4 = FakeSkuSpec(dimensions=[FakeSkuDimension('尺码', [FakeSkuOption('160/78B160/84C')])])
        env4 = make_env(FakeProduct('100012', '龙牙拼接尺码', sku=spec4))
        res4 = env4['engine'].run()
        self.assertEqual(res4['valid_n'], 0)
        inv_ev4 = [e for e in env4['store'].list_evidence(env4['campaign'])
                   if e['kind'] == 'sku_panel_inventory'][-1]
        codes = {i['code'] for i in json.loads(inv_ev4['payload_json'])['issues']}
        self.assertTrue(codes & {'size_concat_or_deformed', 'invalid_size', 'count_mismatch'})

        # OCR 冲突：同一规范标签不同原文
        raw_inv = {'dimensions': [{'name': '颜色', 'options': [
            {'label': '沙暴棕（直筒款）', 'raw_label': '沙暴棕（直筒款）'},
            {'label': '沙暴棕〈直筒款〉', 'raw_label': '沙暴棕〈直筒款〉'},
        ]}]}
        inv, validation = sku.prepare_inventory(raw_inv)
        self.assertTrue(validation['fatal'])
        self.assertTrue(any(i['code'] == 'ocr_conflict' for i in validation['issues']))

        # 卡片式布局：适配器已按分组规范化 label，raw_label 保留 OCR 原文；校验以 label 为准
        card_inv = {'dimensions': [{'name': '款式', 'expected_count': 2, 'options': [
            {'label': '极夜黑（寒锋修身版）', 'raw_label': '极夜黑（寒逄修身版）', 'enabled': True},
            {'label': '灰卡其（隐烈直筒版）（烈锋）', 'raw_label': '灰卡其（烈直筒版）（烈锋）',
             'enabled': True},
        ]}]}
        inv_card, v_card = sku.prepare_inventory(card_inv)
        self.assertFalse(v_card['fatal'])
        labels = [o.label for o in inv_card.dimensions[0].options]
        self.assertEqual(labels, ['极夜黑(寒锋修身版)', '灰卡其(隐烈直筒版)(烈锋)'])
        self.assertEqual(inv_card.dimensions[0].options[0].raw_label, '极夜黑(寒逄修身版)')

    def test_entry_panel_failed_and_cart_fallback(self):
        spec = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色')])],
                           prices={('黑色',): 29900}, default_active={'颜色': '黑色'},
                           entry_mode='no_entry')
        env = make_env(FakeProduct('100013', '龙牙无入口测试', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['status'], 'panel_failed')
        self.assertEqual(res['completion_status'], 'failed')
        self.assertEqual(env['adapter'].select_count, 0)
        self.assertEqual(env['device'].forbidden_taps, [])
        self.assertTrue(any(e['kind'] == 'sku_panel_failed'
                            for e in env['store'].list_evidence(env['campaign'])))

        # 兜底默认关闭：只有“加入购物车”入口时不得点击，直接 panel_failed
        spec_default = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色')])],
                                   prices={('黑色',): 29900},
                                   entry_mode='cart_fallback')
        env_default = make_env(FakeProduct('100019', '龙牙购物车兜底默认关闭', sku=spec_default))
        res_default = env_default['engine'].run()
        self.assertEqual(res_default['status'], 'panel_failed')
        self.assertEqual(res_default['valid_n'], 0)
        self.assertEqual(env_default['adapter'].entry_method, 'unconfirmed')
        self.assertEqual(env_default['device'].forbidden_taps, [])
        self.assertEqual(sum(1 for c in env_default['device'].calls if c[0] == 'tap'), 0)

        spec2 = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色'), FakeSkuOption('沙暴棕')])],
                            prices={('黑色',): 29900, ('沙暴棕',): 30900},
                            entry_mode='cart_fallback')
        env2 = make_env(FakeProduct('100014', '龙牙购物车兜底测试', sku=spec2),
                        allow_cart_fallback=True)
        res2 = env2['engine'].run()
        self.assertEqual(res2['completion_status'], 'complete')
        self.assertEqual(env2['adapter'].entry_method, 'cart_fallback')
        session = env2['store'].get_sku_session(res2['session_id'])
        self.assertEqual(session['entry_method'], 'cart_fallback')
        self.assertEqual(env2['device'].forbidden_taps, [])
        self.assertEqual(env2['device'].panel_bottom_taps, [])
        ev = [e for e in env2['store'].list_evidence(env2['campaign'])
              if e['kind'] == 'sku_panel_inventory'][-1]
        self.assertEqual(json.loads(ev['payload_json'])['entry_method'], 'cart_fallback')

    def test_selection_mismatch_and_context_lost(self):
        spec = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('S', 'M')),
                           ignore_select={('颜色', '黑色')},
                           prices={('黑色', 'S'): 29900, ('黑色', 'M'): 29900,
                                   ('沙暴棕', 'S'): 30900, ('沙暴棕', 'M'): 31900})
        env = make_env(FakeProduct('100015', '龙牙选中失败测试', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 2)  # 只有沙暴棕两个组合有效
        self.assertEqual(res['completion_status'], 'partial')
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertFalse(any('黑色' in o['attrs_json'] for o in obs if o['price_valid'] == 1))
        self.assertTrue(any(e['kind'] == 'sku_attempt_failed'
                            for e in env['store'].list_evidence(env['campaign'])))

        spec2 = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('S', 'M')),
                            prices={}, context_lost_after_selects=1)
        env2 = make_env(FakeProduct('100016', '龙牙上下文丢失测试', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['status'], 'context_lost')
        self.assertEqual(res2['valid_n'], 0)
        self.assertEqual(res2['completion_status'], 'failed')
        self.assertEqual(env2['adapter'].select_count, 1)

    def test_no_spec_single_and_normal_price_type(self):
        spec = FakeSkuSpec(dimensions=[], prices={}, no_spec_confirmed=True,
                           default_active={}, price_fn=lambda a, c, s: {
                               'price_text': '店铺优惠后¥299', 'price_label': '优惠后',
                               'price_cents': 29900, 'price_type': 'discount'})
        env = make_env(FakeProduct('100017', '龙牙无规格单品', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 1)
        self.assertEqual(res['completion_status'], 'complete')
        obs = env['store'].get_sku_observations(session_id=res['session_id'])[0]
        self.assertEqual(obs['price_cents'], 29900)

        spec2 = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色'), FakeSkuOption('白色')])],
                            prices={('黑色',): 25900, ('白色',): 25900},
                            normal_price_combos={('黑色',), ('白色',)})
        env2 = make_env(FakeProduct('100018', '龙牙正常销售价测试', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['valid_n'], 2)
        obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
        self.assertTrue(all(o['price_label'] == '销售价' and o['price_type'] == 'normal'
                            for o in obs2))

    def test_representative_plan_anchors_and_determinism(self):
        dims = [FakeSkuDimension('颜色', [FakeSkuOption(c) for c in
                                        ('黑色', '沙暴棕', '深渊蓝', '灰卡其', '军绿', '卡其')]),
                FakeSkuDimension('尺码', [FakeSkuOption(s) for s in
                                        ('160/78B', '165/80B', '170/84B', '175/88B',
                                         '180/92B', '185/96B')])]
        inv = sku.Inventory(dimensions=dims, expected_counts={})
        inv2, v = sku.prepare_inventory(inv)
        self.assertFalse(v['fatal'])
        plan1 = sku.build_selection_plan(inv2)
        plan2 = sku.build_selection_plan(inv2)
        self.assertEqual(plan1, plan2)
        self.assertEqual(plan1['planned_n'], 5)
        self.assertEqual(plan1['anchors']['颜色'][0], '黑色')
        self.assertTrue(any('卡其' in a for a in plan1['anchors']['颜色']))
        self.assertEqual(plan1['anchors']['尺码'], ['160/78B', '185/96B'])
        keys = [i['attrs_key'] for i in plan1['items']]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertLessEqual(len(plan1['items']), 10)
        # 多件组：优先维度分组跨组锚点（直筒/修身）
        dims3 = [FakeSkuDimension('版型', [FakeSkuOption(x) for x in
                                         ('直筒款', '修身款', '直筒加绒', '修身加绒')])]
        inv3, _ = sku.prepare_inventory(sku.Inventory(dimensions=dims3))
        plan3 = sku.build_selection_plan(inv3)
        anchors = plan3['anchors']['版型']
        self.assertTrue(any('直筒' in a for a in anchors) and any('修身' in a for a in anchors))


    def test_refresh_unconfirmed_stock_unknown_and_oos_not_resolved(self):
        prices = {('黑色', 'M'): 29900, ('黑色', 'L'): 29900,
                  ('沙暴棕', 'M'): 31900, ('沙暴棕', 'L'): 32900}
        dims = dims_simple(colors=('黑色', '沙暴棕'), sizes=('M', 'L'))
        # 1) 稳定状态但无法确认刷新 → 不得有效（含默认组合）
        spec = FakeSkuSpec(dimensions=dims, prices=prices,
                           default_active={'颜色': '黑色', '尺码': 'M'},
                           refresh_confirmed=False)
        env = make_env(FakeProduct('100020', '龙牙刷新未确认测试', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 0)
        self.assertEqual(res['completion_status'], 'failed')
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertTrue(obs)
        self.assertTrue(all(o['price_result'] == 'incomplete' and o['price_valid'] == 0
                            and o['price_cents'] is None for o in obs))
        self.assertTrue(any('无法确认价格已刷新' in (o['reason'] or '') for o in obs))
        kinds = {e['kind'] for e in env['store'].list_evidence(env['campaign'])}
        self.assertIn('screenshot_sku_state_unconfirmed', kinds)
        self.assertEqual(env['store'].query_valid_prices(env['campaign']), [])

        # 2) 可售状态未知（有价格/选中正确）→ 不有效，也不记为缺货
        spec2 = FakeSkuSpec(dimensions=dims, prices=prices,
                            default_active={'颜色': '黑色', '尺码': 'M'},
                            stock_state_override='unknown')
        env2 = make_env(FakeProduct('100021', '龙牙可售未知测试', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['valid_n'], 0)
        self.assertEqual(res2['out_of_stock_n'], 0)
        self.assertEqual(res2['completion_status'], 'failed')
        obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
        self.assertTrue(obs2)
        self.assertTrue(all(o['price_result'] == 'incomplete' and o['price_cents'] is None
                            for o in obs2))
        self.assertTrue(any('可售状态未确认' in (o['reason'] or '') for o in obs2))
        kinds2 = {e['kind'] for e in env2['store'].list_evidence(env2['campaign'])}
        self.assertIn('screenshot_sku_state_unconfirmed', kinds2)

        # 3) 缺货但刷新未确认 → 不记 out_of_stock、不算已解决、不有效
        spec3 = FakeSkuSpec(dimensions=[FakeSkuDimension('颜色', [FakeSkuOption('黑色')])],
                            prices={('黑色',): 29900}, default_active={'颜色': '黑色'},
                            out_of_stock_combos={('黑色',)}, refresh_confirmed=False)
        env3 = make_env(FakeProduct('100022', '龙牙缺货未刷新测试', sku=spec3))
        res3 = env3['engine'].run()
        self.assertEqual(res3['valid_n'], 0)
        self.assertEqual(res3['out_of_stock_n'], 0)
        self.assertEqual(res3['completion_status'], 'failed')
        obs3 = env3['store'].get_sku_observations(session_id=res3['session_id'])
        self.assertEqual(len(obs3), 1)
        self.assertEqual(obs3[0]['price_result'], 'incomplete')
        self.assertIn('无货/缺货状态未确认刷新', obs3[0]['reason'])
        kinds3 = {e['kind'] for e in env3['store'].list_evidence(env3['campaign'])}
        self.assertIn('screenshot_sku_state_unconfirmed', kinds3)

    def test_same_price_loading_echo_text_and_strict_selection_evidence(self):
        # 同价 + 加载刷新周期：可确认并接受同价（不要求价格数值变化）
        spec = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=()),
                           prices={('黑色',): 29900, ('沙暴棕',): 29900},
                           default_active={'颜色': '黑色'},
                           loading_reads_after_select=1)
        env = make_env(FakeProduct('100023', '龙牙同价加载刷新测试', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['completion_status'], 'complete')
        self.assertEqual(res['valid_n'], 2)
        obs = env['store'].get_sku_observations(session_id=res['session_id'])
        self.assertTrue(all(o['price_cents'] == 29900 and o['price_valid'] == 1 for o in obs))

        # echo_text 证据模式：严格 维度=值 配对可追溯
        spec2 = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=()),
                            prices={('黑色',): 29900, ('沙暴棕',): 30900},
                            default_active={'颜色': '黑色'}, evidence_mode='echo_text')
        env2 = make_env(FakeProduct('100024', '龙牙回显证据测试', sku=spec2))
        res2 = env2['engine'].run()
        self.assertEqual(res2['completion_status'], 'complete')
        self.assertEqual(res2['valid_n'], 2)
        obs2 = env2['store'].get_sku_observations(session_id=res2['session_id'])
        self.assertTrue(all(o['price_valid'] == 1 for o in obs2))
        ev = env2['store'].get_evidence(obs2[0]['evidence_id'])
        sel = json.loads(ev['payload_json'])['selection_evidence']
        self.assertEqual(sel[0]['source'], 'echo_text')
        self.assertEqual(sel[0]['value'], '黑色')

        # 回显子串不得当选中证据：XL 不能证明 L；显式完整配对才通过
        st_bad = sku.SpecState(
            dimensions=[sku.SpecDimension('尺码', [sku.SpecOption('L'), sku.SpecOption('XL')])],
            active={'尺码': 'L'}, echo_text='已选：尺码 XL', echo_complete=True,
            refresh_confirmed=True, stock_state='in_stock')
        ok, _, reason = sku._selection_evidence(st_bad, [{'name': '尺码', 'value': 'L'}])
        self.assertFalse(ok)
        self.assertIn('缺少选中状态证据', reason)
        st_good = sku.SpecState(
            dimensions=[sku.SpecDimension('尺码', [sku.SpecOption('L'), sku.SpecOption('XL')])],
            active={'尺码': 'L'}, echo_text='已选：尺码=L', echo_complete=True,
            refresh_confirmed=True, stock_state='in_stock')
        ok2, ev2, reason2 = sku._selection_evidence(st_good, [{'name': '尺码', 'value': 'L'}])
        self.assertTrue(ok2, reason2)
        self.assertEqual(ev2[0]['source'], 'echo_text')

    def test_read_count_and_screenshot_efficiency_regression(self):
        prices = {('黑色', 'M'): 29900, ('黑色', 'L'): 29900,
                  ('沙暴棕', 'M'): 31900, ('沙暴棕', 'L'): 32900}
        # 2x2 异价：修改前 read_state=24、sku_reads 稳定读调用=12；修复后 16 / 8（-33.3%）
        spec = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('M', 'L')),
                           prices=prices, default_active={'颜色': '黑色', '尺码': 'M'})
        env = make_env(FakeProduct('100025', '龙牙读取计数异价外套', sku=spec))
        res = env['engine'].run()
        self.assertEqual(res['valid_n'], 4)
        self.assertEqual(env['adapter'].read_count, 16)
        self.assertEqual(env['adapter'].screenshot_calls, 4)

        # 2x2 同价：同样 16 / 4（不因同价增加重复读取）
        spec_same = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('M', 'L')),
                                prices={k: 29900 for k in prices},
                                default_active={'颜色': '黑色', '尺码': 'M'})
        env2 = make_env(FakeProduct('100026', '龙牙读取计数同价外套', sku=spec_same))
        res2 = env2['engine'].run()
        self.assertEqual(res2['valid_n'], 4)
        self.assertEqual(env2['adapter'].read_count, 16)
        self.assertEqual(env2['adapter'].screenshot_calls, 4)

        # 单默认组合：修改前 read_state=4；修复后 2（-50%）
        spec_one = FakeSkuSpec(dimensions=dims_simple(colors=('黑色',), sizes=('M',)),
                               prices={('黑色', 'M'): 29900},
                               default_active={'颜色': '黑色', '尺码': 'M'})
        env3 = make_env(FakeProduct('100027', '龙牙读取计数单组合外套', sku=spec_one))
        res3 = env3['engine'].run()
        self.assertEqual(res3['valid_n'], 1)
        self.assertEqual(env3['adapter'].read_count, 2)
        self.assertEqual(env3['adapter'].screenshot_calls, 1)

        # 截图失败：修改前每组合尝试 2 次（4 组合=8 次）；修复后每观察 1 次（=4 次），无重复截图
        spec_fail = FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'), sizes=('M', 'L')),
                                prices=prices, default_active={'颜色': '黑色', '尺码': 'M'},
                                fail_screenshot=True)
        env4 = make_env(FakeProduct('100028', '龙牙截图失败计数外套', sku=spec_fail))
        res4 = env4['engine'].run()
        self.assertEqual(res4['valid_n'], 0)
        self.assertEqual(env4['adapter'].read_count, 16)
        self.assertEqual(env4['adapter'].screenshot_calls, 4)
        obs4 = env4['store'].get_sku_observations(session_id=res4['session_id'])
        self.assertEqual(len(obs4), 4)
        self.assertTrue(all(o['price_result'] == 'incomplete'
                            and '缺少选中规格及主价区域截图证据' in o['reason'] for o in obs4))


if __name__ == '__main__':
    unittest.main()
