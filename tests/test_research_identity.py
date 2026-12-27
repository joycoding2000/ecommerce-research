"""Issue #52 结构化优先 / 真实商品身份闭环与待核实队列回归测试（离线合成夹具）。

覆盖：
- 同标题不同 ID：观测位置键不按标题/哈希合并，详情真实 ID 各自独立；
- 同 ID 标题改变：并入同一商品实体并保留标题历史；
- 无 ID 不可合并：保留待核实卡片队列，不计入已确认商品；
- 跨店错误/价格归属：跨店卡片/卖家不一致拒绝合并，列表展示价与详情展示价分口径；
- 可恢复队列/幂等：切片恢复不重复计数/不重复进详情，重复解析幂等；
- OCR 无法获取 ID：无 Intent/UI 明确商品ID时不得生成 item_id；
- 验证页无后续动作：阻断后零设备调用并保留断点队列。
"""
from __future__ import annotations

import json
import tempfile
import unittest

from ocr import OcrLine

from research import parsing, util
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import CardIdentityError, Store
from tests.research_fakes import FakeClock, FakeDevice, FakeProduct, FakeShop, FakeSkuSpec, dims_simple
from tests.test_research_runner import setup_env, simple_product


def _shop_dict(shop: FakeShop) -> dict:
    return {'name': shop.name, 'brand_target': shop.brand_target, 'seller_id': shop.seller_id,
            'shop_id': shop.shop_id, 'brand_policy': shop.brand_policy, 'slot': 0}


def _parse_detail(shop: FakeShop, product: FakeProduct) -> tuple[dict, dict]:
    device = FakeDevice(shop, [product])
    device.state = 'detail'
    device.current = 0
    ui = device.dump_ui()
    intent = parsing.parse_detail_intent(device.act_info()['intent'])
    card = {'title_raw': product.list_title or product.title_full[:14], 'item_id': ''}
    return parsing.parse_detail(ui, intent, card, _shop_dict(shop)), intent


def _seed_scan_card(store: Store, shop_row: dict, campaign_id: int, run_id: int, *,
                    screen_no: int = 1, card: dict | None = None) -> tuple[int, int]:
    scan_id = store.create_list_scan(campaign_id, run_id, shop_row['id'])
    ev_id = store.insert_evidence(
        kind='list_ocr_screen', source='test', campaign_id=campaign_id, run_id=run_id,
        shop_id=shop_row['id'], product_id=None, payload={'screen_text_lines': []},
        collected_at=util.now_iso())
    default = {
        'card_key': f'obs:{screen_no}:L:500', 'occurrence': 1, 'col': 'L',
        'title_raw': '龙牙同标题测试外套', 'price_text': '¥299优惠后已售10', 'price_label': '优惠后价',
        'price_cents': 29900, 'sales_raw': '已售10', 'extras': [], 'rank_raw': '',
        'brand_hint': 'target', 'brand_evidence': '标题命中目标品牌词：龙牙', 'tap_x': 200, 'tap_y': 500,
        'fingerprint': 'fp:test',
    }
    rec = store.record_list_screen(
        scan_id, screen_no=screen_no, signature=f'sig-{screen_no}', cards=[card or default],
        end_marker=False, evidence_id=ev_id, now=util.now_iso(), card_status='pending')
    return scan_id, int(rec['new_cards'][0]['id'])


class TestIdentityClosedLoop(unittest.TestCase):
    def test_same_title_different_ids_stay_independent_with_position_observation_keys(self):
        title = '龙牙同标题战术外套'
        p1 = simple_product('520000000001', title, colors=('黑色',), sizes=('M',), price_cents=29900)
        p2 = simple_product('520000000002', title, colors=('黑色',), sizes=('M',), price_cents=29900)
        for p in (p1, p2):
            p.list_title = title
            p.list_price_text = '¥399'
            p.list_sales = '已售 30件'
        env = setup_env([p1, p2], per_screen=2)
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'list_completed')
            scan_id = res['scan_id']
            cards = store.get_list_cards(scan_id)
            self.assertEqual(len(cards), 2)
            self.assertEqual(len({c['card_key'] for c in cards}), 2)
            self.assertTrue(all(c['card_key'].startswith('obs:') for c in cards))
            self.assertFalse(any(c['card_key'].startswith('lk:') for c in cards))
            products = store.list_products()
            self.assertEqual(len(products), 2)
            self.assertEqual({p['item_id'] for p in products},
                             {'520000000001', '520000000002'})
            for p in products:
                self.assertEqual(p['identity_status'], 'verified')
                self.assertEqual(len(store.get_product_observations(p['id'])), 1)
            summary = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(summary['confirmed_products'], 2)
            self.assertEqual(summary['pending_verification'], 0)
            self.assertEqual(device.detail_enters, 2)
        finally:
            store.close()

    def test_position_keys_do_not_merge_same_title_across_screens(self):
        lines = [
            OcrLine('综合', 30, 120, 80, 36), OcrLine('销量', 140, 120, 80, 36),
            OcrLine('价格', 250, 120, 80, 36),
            OcrLine('龙牙同标题战术外套', 42, 400, 420, 50),
            OcrLine('¥299优惠后已售10', 42, 470, 360, 38),
        ]
        c1, _ = parsing.extract_list_cards(lines, {'brand_target': '龙牙'}, screen_no=1)
        c2, _ = parsing.extract_list_cards(lines, {'brand_target': '龙牙'}, screen_no=2)
        self.assertEqual(len(c1), 1)
        self.assertEqual(len(c2), 1)
        self.assertNotEqual(c1[0]['card_key'], c2[0]['card_key'])
        self.assertTrue(c1[0]['card_key'].startswith('obs:1:'))
        self.assertTrue(c2[0]['card_key'].startswith('obs:2:'))
        self.assertEqual(c1[0]['fingerprint'], c2[0]['fingerprint'])  # 非身份线索相同但键不同
        # 仅列表层同样不按标题哈希合并
        lo = Runner._list_only_cards(c1 + c2)
        self.assertEqual(len({x['card_key'] for x in lo}), 2)
        self.assertFalse(any(x['card_key'].startswith('lk:') for x in lo))

    def test_same_id_title_change_keeps_one_product_and_tracks_history(self):
        shop = FakeShop()
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('同ID标题变更')
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                              brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            shop_row = store.get_shop(0)
            rid = store.create_run(cid, shop_row['id'])
            ev = EvidenceStore(store, tempfile.mkdtemp(prefix='issue52-title-'))
            scan_id, card_a = _seed_scan_card(store, shop_row, cid, rid, screen_no=1)
            _scan_b, card_b = _seed_scan_card(store, shop_row, cid, rid, screen_no=2)

            p_old = FakeProduct('530000000001', '龙牙旧标题防风战术外套', list_title='龙牙旧标题防风')
            d1, _ = _parse_detail(shop, p_old)
            self.assertEqual(d1['identity_status'], 'verified')
            r1 = store.resolve_card_identity(
                card_a, shop_id=shop_row['id'], item_id=d1['item_id'], seller_id=d1['seller_id'],
                brand_state=d1['brand_state'], title_display=d1['title_full'],
                title_source=d1['title_source'], title_quality=d1['title_quality'])
            self.assertTrue(r1['created'])
            ev1 = ev.record_json('detail_xml_whitelist', {'step': 1}, source='test',
                                 campaign_id=cid, run_id=rid, shop_id=shop_row['id'],
                                 product_id=r1['product_id'])
            store.record_product_observation(
                product_id=r1['product_id'], campaign_id=cid, run_id=rid,
                identity_status='verified', brand_state=d1['brand_state'],
                fields={'title_full': d1['title_full'], 'prices': d1['prices'],
                        'display_price_cents': d1['display_price_cents'],
                        'display_price_label': d1['display_price_label'],
                        'sales_raw': d1['sales_raw']},
                evidence_id=ev1)

            p_new = FakeProduct('530000000001', '龙牙新标题加绒战术外套', list_title='龙牙新标题加绒')
            d2, _ = _parse_detail(shop, p_new)
            self.assertEqual(d2['identity_status'], 'verified')
            r2 = store.resolve_card_identity(
                card_b, shop_id=shop_row['id'], item_id=d2['item_id'], seller_id=d2['seller_id'],
                brand_state=d2['brand_state'], title_display=d2['title_full'],
                title_source=d2['title_source'], title_quality=d2['title_quality'])
            self.assertEqual(r2['product_id'], r1['product_id'])
            self.assertFalse(r2['created'])
            ev2 = ev.record_json('detail_xml_whitelist', {'step': 2}, source='test',
                                 campaign_id=cid, run_id=rid, shop_id=shop_row['id'],
                                 product_id=r1['product_id'])
            store.record_product_observation(
                product_id=r1['product_id'], campaign_id=cid, run_id=rid,
                identity_status='verified', brand_state=d2['brand_state'],
                fields={'title_full': d2['title_full'], 'prices': d2['prices'],
                        'display_price_cents': d2['display_price_cents'],
                        'display_price_label': d2['display_price_label'],
                        'sales_raw': d2['sales_raw']},
                evidence_id=ev2, observation_kind='l1_identity_update')

            self.assertEqual(len(store.list_products()), 1)
            prod = store.get_product(r1['product_id'])
            self.assertEqual(prod['item_id'], '530000000001')
            self.assertEqual(prod['title_display'], d2['title_full'])
            obs = store.get_product_observations(r1['product_id'])
            self.assertEqual(len(obs), 2)
            self.assertEqual([o['title_full'] for o in obs], [d1['title_full'], d2['title_full']])
            latest = store.get_product_latest(r1['product_id'])
            self.assertEqual(latest['title_full'], d2['title_full'])
            summary = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(summary['confirmed_products'], 1)
            self.assertEqual(summary['cards_total'], 1)
        finally:
            store.close()

    def test_no_id_cards_cannot_merge_by_title_and_stay_pending(self):
        title = '龙牙无ID同标题测试外套'
        p1 = FakeProduct('', title, list_title=title, list_price_text='¥399',
                         list_sales='已售 30件', detail_page_ids=[])
        p2 = FakeProduct('', title, list_title=title, list_price_text='¥399',
                         list_sales='已售 30件', detail_page_ids=[])
        env = setup_env([p1, p2], per_screen=2)
        store = env['store']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['status'], 'completed_slice')
            # 待核实/无 ID 不算完成：到达末页也只标 partial，不宣称全店完整
            self.assertEqual(res['stop_code'], 'list_partial')
            self.assertFalse(res.get('l1_complete', False))
            self.assertEqual(res['completion']['pending_identity'], 2)
            self.assertIn('pending_identity', res['completion']['gap_reasons'])
            self.assertEqual(store.get_list_scan(res['scan_id'])['status'], 'partial')
            cards = store.get_list_cards(res['scan_id'])
            self.assertEqual(len(cards), 2)
            self.assertEqual(len({c['card_key'] for c in cards}), 2)
            self.assertTrue(all(c['status'] == 'pending_identity' for c in cards))
            products = store.list_products()
            self.assertEqual(len(products), 2)
            self.assertTrue(all(p['identity_status'] == 'pending' for p in products))
            self.assertTrue(all(p['item_id'] is None for p in products))
            self.assertNotEqual(products[0]['temp_key'], products[1]['temp_key'])
            summary = store.verification_queue_summary(scan_id=res['scan_id'])
            self.assertEqual(summary['confirmed_products'], 0)
            self.assertEqual(summary['pending_verification'], 2)
            self.assertEqual(summary['cards_linked_product'], 0)
            # 无真实 ID 不能通过 resolve 合并成实体
            shop_row = store.get_shop(0)
            with self.assertRaises(CardIdentityError):
                store.resolve_card_identity(cards[0]['id'], shop_id=shop_row['id'],
                                            item_id='', seller_id=shop_row['seller_id'])
            with self.assertRaises(CardIdentityError):
                store.resolve_card_identity(cards[0]['id'], shop_id=shop_row['id'],
                                            item_id='not-a-number',
                                            seller_id=shop_row['seller_id'])
            # 标记为待核实只更新队列，不创建实体
            r = store.resolve_card_identity(cards[0]['id'], shop_id=shop_row['id'],
                                            identity_status='pending',
                                            notes='缺少真实商品ID')
            self.assertEqual(r['status'], 'pending_identity')
            self.assertEqual(r['identity_status'], 'pending')
            self.assertEqual(store.get_product(r['product_id'])['identity_status'], 'pending')
        finally:
            store.close()

    def test_cross_shop_attribution_and_price_ownership_rejected(self):
        shop_a = FakeShop()
        shop_b = FakeShop(name='另一家授权店', url='https://other.tmall.com/?shop_id=700002',
                          shop_id='700002', seller_id='900002', brand_target='龙牙',
                          brand_policy='strict')
        # 跨店卖家错误：详情卖家 ID 与店铺配置不一致 → conflict，不并入已确认实体
        p_bad = simple_product('540000000001', '龙牙卖家错配战术外套', colors=('黑色',), sizes=('M',))
        p_bad.seller_id = '900002'
        env = setup_env([p_bad], shop=shop_a)
        store = env['store']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                      mode='l1_only')
            # 身份冲突不算完成：末页标 partial，且冲突单列
            self.assertEqual(res['stop_code'], 'list_partial')
            self.assertFalse(res.get('l1_complete', False))
            self.assertEqual(res['completion']['conflict'], 1)
            self.assertIn('conflict', res['completion']['gap_reasons'])
            cards = store.get_list_cards(res['scan_id'])
            self.assertEqual(cards[0]['status'], 'conflict')
            products = store.list_products()
            self.assertEqual(len(products), 1)
            self.assertEqual(products[0]['identity_status'], 'conflict')
            self.assertIsNone(products[0]['item_id'])
            self.assertIsNone(store.get_product_by_item(store.get_shop(0)['id'], '540000000001'))
            summary = store.verification_queue_summary(scan_id=res['scan_id'])
            self.assertEqual(summary['confirmed_products'], 0)
            self.assertEqual(summary['conflict'], 1)
            self.assertEqual(summary['pending_verification'], 0)
        finally:
            store.close()

        # 店铺级归属与价格口径：列表展示价与详情展示价分开，不归到错误店铺
        p_ok = simple_product('540000000002', '龙牙展示价口径战术外套', colors=('黑色',), sizes=('M',))
        p_ok.list_price_text = '¥399优惠后'
        p_ok.detail_prices = ['店铺优惠后¥299', '优惠前¥399']
        env2 = setup_env([p_ok], shop=shop_a)
        store2 = env2['store']
        try:
            res2 = env2['runner']().run(env2['cid'], 0, max_products=10, max_seconds=600,
                                        mode='l1_only')
            self.assertEqual(res2['stop_code'], 'list_completed')
            card = store2.get_list_cards(res2['scan_id'])[0]
            self.assertEqual(card['price_cents'], 39900)       # 列表卡展示价原文
            self.assertEqual(card['price_label'], '优惠后价')
            prod = store2.get_product_by_item(store2.get_shop(0)['id'], '540000000002')
            self.assertIsNotNone(prod)
            latest = store2.get_product_latest(prod['id'])
            self.assertEqual(latest['display_price_cents'], 29900)  # 详情页展示价
            self.assertEqual(latest['display_price_label'], '优惠后')
            self.assertEqual(latest['identity_status'], 'verified')
            # 同 item_id 在另一店铺是独立实体（按 shop_id 归属），且跨店卡片解析被拒绝
            store2.upsert_shop(1, shop_b.name, shop_b.url, shop_b.brand_target,
                               relation='owner_specified_authorized', brand_policy='strict',
                               shop_id=shop_b.shop_id, seller_id=shop_b.seller_id)
            shop_b_row = store2.get_shop(1)
            rid_b = store2.create_run(res2['campaign_id'], shop_b_row['id'])
            _scan_b, card_b = _seed_scan_card(store2, shop_b_row, res2['campaign_id'], rid_b,
                                              screen_no=1,
                                              card={'card_key': 'obs:1:L:500', 'occurrence': 1,
                                                    'col': 'L', 'title_raw': '龙牙展示价口径战术外套',
                                                    'price_text': '¥399', 'price_label': '优惠后价',
                                                    'price_cents': 39900, 'sales_raw': '已售10',
                                                    'extras': [], 'rank_raw': '',
                                                    'brand_hint': 'target', 'brand_evidence': '',
                                                    'tap_x': 200, 'tap_y': 500})
            shop_a_row = store2.get_shop(0)
            with self.assertRaises(CardIdentityError):
                store2.resolve_card_identity(card_b, shop_id=shop_a_row['id'],
                                             item_id='540000000002',
                                             seller_id=shop_a_row['seller_id'])
            with self.assertRaises(CardIdentityError):
                store2.resolve_card_identity(
                    store2.get_list_cards(res2['scan_id'])[0]['id'], shop_id=shop_a_row['id'],
                    item_id='540000000002', seller_id=shop_b.seller_id)
            rb = store2.resolve_card_identity(
                card_b, shop_id=shop_b_row['id'], item_id='540000000002',
                seller_id=shop_b.seller_id, brand_state='target',
                title_display='龙牙展示价口径战术外套', title_source='intent_title',
                title_quality='full_intent_title')
            self.assertNotEqual(rb['product_id'], prod['id'])
            self.assertEqual(len(store2.list_products()), 2)
        finally:
            store2.close()

    def test_recoverable_queue_idempotent_resume_and_no_duplicate_observations(self):
        products = [simple_product(f'55000000000{i}', f'龙牙队列恢复测试商品{i}外套',
                                   colors=('黑色',), sizes=('M',), price_cents=29900 + i * 100)
                    for i in range(3)]
        env = setup_env(products, per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=1, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['status'], 'completed_slice')
            self.assertEqual(r1['stop_code'], 'slice_limit')
            scan_id = r1['scan_id']
            cards1 = store.get_list_cards(scan_id)
            self.assertEqual(len(cards1), 2)  # 第 1 屏两张卡已落库
            self.assertEqual(cards1[0]['status'], 'l1_complete')
            self.assertEqual(cards1[1]['status'], 'pending')
            q1 = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(q1['confirmed_products'], 1)
            self.assertEqual(q1['pending_verification'], 1)
            self.assertEqual(len(store.get_verification_queue(scan_id=scan_id,
                                                              statuses=('pending',))), 1)

            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['status'], 'completed_slice')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertEqual(r2['scan_id'], scan_id)
            self.assertEqual(device.detail_enters, 3)  # 第一张卡未重复进详情
            self.assertEqual(len(store.list_products()), 3)
            for p in store.list_products():
                self.assertEqual(len(store.get_product_observations(p['id'])), 1)
            q2 = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(q2['confirmed_products'], 3)
            self.assertEqual(q2['pending_verification'], 0)

            # 新扫描（新采样时点）必须重新进详情核对真实 item_id+卖家，禁止按旧位置静默跳过；
            # 同店同 item_id 仍归并同一实体，但观察时点独立（新 run 新观察），不误绑定/不重复实体
            r3 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r3['stop_code'], 'list_completed')
            self.assertEqual(device.detail_enters, 6)
            self.assertEqual(len(store.list_products()), 3)
            for p in store.list_products():
                obs3 = store.get_product_observations(p['id'])
                self.assertEqual(len(obs3), 2)
                self.assertEqual(len({o['run_id'] for o in obs3}), 2)
            self.assertEqual(r3['counters'].get('revisit_skipped', 0), 0)
            self.assertGreaterEqual(r3['counters'].get('l1_observations', 0), 3)

            # resolve_card_identity 重复调用幂等：不新增实体、不改绑
            shop_row = store.get_shop(0)
            scan_id2, card_id = _seed_scan_card(store, shop_row, env['cid'], r3['run_id'])
            res_a = store.resolve_card_identity(card_id, shop_id=shop_row['id'],
                                                item_id='550000000000', seller_id=shop_row['seller_id'],
                                                title_display='龙牙队列恢复测试商品0外套',
                                                title_source='intent_title')
            res_b = store.resolve_card_identity(card_id, shop_id=shop_row['id'],
                                                item_id='550000000000', seller_id=shop_row['seller_id'],
                                                title_display='龙牙队列恢复测试商品0外套',
                                                title_source='intent_title')
            self.assertEqual(res_a['product_id'], res_b['product_id'])
            self.assertFalse(res_a['created'])
            self.assertTrue(res_b['idempotent'])
            with self.assertRaises(CardIdentityError):
                store.resolve_card_identity(card_id, shop_id=shop_row['id'],
                                            item_id='550000000001',
                                            seller_id=shop_row['seller_id'])
            self.assertEqual(len(store.list_products()), 3)
        finally:
            store.close()

    def test_ocr_text_cannot_supply_item_id(self):
        shop = FakeShop()
        title = '龙牙2026新款999999战术外套'
        p = FakeProduct('', title, list_title=title, detail_page_ids=[])
        detail, intent = _parse_detail(shop, p)
        self.assertEqual(intent.get('item_id'), '')
        self.assertEqual(detail['item_id'], '')
        self.assertEqual(detail['item_id_source'], '')
        self.assertNotEqual(detail['identity_status'], 'verified')
        # Intent 仅含标题/数字但无合法 id 参数 → 不得当商品 ID
        self.assertEqual(parsing.parse_detail_intent(
            'Intent { dat=https://item.taobao.com/item.htm?title=%E9%BE%99%E7%89%99999999 }')['item_id'], '')
        # 页面 UI 只有普通数字文本/编号，没有“商品ID:”明确节点 → 不取 ID
        dev = FakeDevice(shop, [p])
        dev.state = 'detail'
        dev.current = 0
        ui = dev.dump_ui()
        words = ui.words()
        self.assertFalse(any('商品ID' in w and any(ch.isdigit() for ch in w.split('商品ID', 1)[-1])
                             for w in words))
        # 列表 OCR 卡不携带 item_id，也不因标题含数字/商品ID字样而生成 ID
        lines = [
            OcrLine('综合', 30, 120, 80, 36), OcrLine('销量', 140, 120, 80, 36),
            OcrLine('价格', 250, 120, 80, 36),
            OcrLine('龙牙商品ID:123456789战术外套', 42, 400, 500, 50),
            OcrLine('¥299优惠后已售10', 42, 470, 360, 38),
        ]
        cards, _ = parsing.extract_list_cards(lines, {'brand_target': '龙牙'}, screen_no=1)
        if cards:
            self.assertNotIn('item_id', cards[0])
        # 端到端：无 ID 卡进详情后仍为待核实，不创建已确认商品
        env = setup_env([FakeProduct('', '龙牙无ID测试战术外套', detail_page_ids=[])], per_screen=2)
        store = env['store']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['stop_code'], 'list_partial')
            self.assertFalse(res.get('l1_complete', False))
            self.assertEqual(res['completion']['pending_identity'], 1)
            self.assertEqual(store.get_list_cards(res['scan_id'])[0]['status'], 'pending_identity')
            prods = store.list_products()
            self.assertEqual(len(prods), 1)
            self.assertEqual(prods[0]['identity_status'], 'pending')
            self.assertIsNone(prods[0]['item_id'])
            self.assertEqual(store.db.execute(
                "SELECT COUNT(*) c FROM products WHERE item_id IS NOT NULL AND identity_status='verified'"
            ).fetchone()['c'], 0)
        finally:
            store.close()

    def test_raw_evidence_keeps_intent_whitelist_and_strips_sensitive_keys(self):
        from research import evidence as ev_mod
        clean, truncated = ev_mod.sanitize_payload({
            'intent_whitelist': {'item_id': '1234567890', 'seller_id': '900001',
                                 'title_decoded_once': '龙牙测试标题', 'sku_id': ''},
            'price_nodes_raw': [{'text': '店铺优惠后¥299'}],
            'password': 'x', 'cookie': 'y', 'phone': 'z', 'session_token': 'w',
        })
        self.assertFalse(truncated)
        self.assertIn('intent_whitelist', clean)
        self.assertEqual(clean['intent_whitelist']['item_id'], '1234567890')
        self.assertEqual(clean['intent_whitelist']['seller_id'], '900001')
        for bad in ('password', 'cookie', 'phone', 'session_token'):
            self.assertNotIn(bad, clean)
        # 端到端离线：详情原始证据落库后保留 Intent 白名单（身份字段可复核）
        shop = FakeShop()
        p = FakeProduct('570000000001', '龙牙证据白名单测试外套', list_title='龙牙证据白名单')
        device = FakeDevice(shop, [p])
        device.state = 'detail'
        device.current = 0
        ui = device.dump_ui()
        intent = parsing.parse_detail_intent(device.act_info()['intent'])
        payload = parsing.collect_detail_evidence(ui, intent, {'title_raw': p.list_title}, _shop_dict(shop))
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('证据白名单')
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                              brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            shop_row = store.get_shop(0)
            ev = EvidenceStore(store, tempfile.mkdtemp(prefix='issue52-ev-'))
            ev_id = ev.record_json('detail_xml_whitelist', payload, source='test',
                                   campaign_id=cid, run_id=None, shop_id=shop_row['id'])
            saved = json.loads(store.get_evidence(ev_id)['payload_json'])
            self.assertIn('intent_whitelist', saved)
            self.assertEqual(saved['intent_whitelist']['item_id'], '570000000001')
            self.assertEqual(saved['intent_whitelist']['seller_id'], shop.seller_id)
            self.assertTrue(saved['intent_whitelist']['title_decoded_once'])
        finally:
            store.close()

    def test_lenticular_bracket_title_normalized_for_detail_match(self):
        shop = FakeShop()
        p = FakeProduct('580000000001',
                        '【龙牙】五代寒锋战术软壳立领夹克休闲拉链男士外套户外运动',
                        list_title='〖龙牙〗五代寒锋战术软壳')
        d, _ = _parse_detail(shop, p)
        self.assertEqual(d['identity_status'], 'verified')
        self.assertTrue(d['title_matches_list'])
        self.assertEqual(util.norm_label('〖龙牙〗五代'), util.norm_label('【龙牙】五代'))

    def test_verification_page_stops_without_further_actions_and_keeps_queue(self):
        products = [simple_product('560000000001', '龙牙验证页测试商品一外套'),
                    simple_product('560000000002', '龙牙验证页测试商品二外套')]
        env = setup_env(products, per_screen=2, device_kwargs={'block_on': {'detail_tap'}})
        store, device, gate = env['store'], env['device'], env['gate']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertEqual(res['counters'].get('blocked_verify'), 1)
            self.assertEqual(gate.post_block_calls, 0)
            # 阻断后零后续动作（无 back/tap/swipe/start_url/dump_ui 等）
            self.assertIn(device.calls[-1][0], ('act_info', 'capture_ocr', 'dump_ui'))
            self.assertNotIn(device.calls[-1][0], ('tap', 'swipe', 'drag_scroll', 'back', 'start_url'))
            cards = store.get_list_cards(res['scan_id'])
            self.assertEqual(len(cards), 2)
            self.assertTrue(all(c['status'] == 'pending' for c in cards))
            self.assertEqual(store.list_products(), [])
            summary = store.verification_queue_summary(scan_id=res['scan_id'])
            self.assertEqual(summary['confirmed_products'], 0)
            self.assertEqual(summary['pending_verification'], 2)
            scan = store.get_resumable_scan(store.get_shop(0)['id'])
            self.assertIsNotNone(scan)
            self.assertEqual(scan['id'], res['scan_id'])
            self.assertEqual(scan['status'], 'in_progress')
            ev = store.get_evidence(res['blocked_evidence_id'])
            self.assertEqual(ev['kind'], 'blocked_page')
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()
