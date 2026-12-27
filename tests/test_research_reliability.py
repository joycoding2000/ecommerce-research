"""Issue #101 L1 身份归属、完成态/恢复/导航、主价语义离线回归。

覆盖 Codex #54 三个 P1 反例（跨扫描同位置错绑、末页待核实冒充完成、
多候选按节点顺序选主价）与真实导航中断/队列消费/原子提交/隔离恢复。
"""
from __future__ import annotations

import json
import tempfile
import unittest

from ocr import OcrLine, OcrResult
from ui import hierarchy, node_xml, parse_ui

from research import parsing, util
from research.runner import Runner
from research.store import Store
from research.timing import TimingRecorder
from tests.research_fakes import (FakeClock, FakeDevice, FakeProduct, FakeShop, FakeSkuSpec,
                                  dims_simple)
from tests.test_research_runner import setup_env, simple_product


def _shop_dict(shop: FakeShop) -> dict:
    return {'name': shop.name, 'brand_target': shop.brand_target, 'seller_id': shop.seller_id,
            'shop_id': shop.shop_id, 'brand_policy': shop.brand_policy, 'slot': 0}


def _custom_detail(shop: FakeShop | None = None, *, price_nodes=None, extra_nodes=None,
                   title: str = '龙牙测试外套男春秋防风', sales_text: str = '已售 120件',
                   item_id: str = '810000000001', intent_price: str = '999'):
    shop = shop or FakeShop()
    nodes = [
        node_xml(shop.name, bounds=(20, 20, 500, 70)),
        node_xml(title, bounds=(20, 90, 1060, 200)),
    ]
    nodes.extend(node_xml(text, bounds=bounds) for text, bounds in (price_nodes or []))
    nodes.extend(node_xml(text, bounds=bounds) for text, bounds in (extra_nodes or []))
    if sales_text:
        nodes.append(node_xml(sales_text, bounds=(20, 900, 500, 940)))
    nodes.append(node_xml(f'商品ID: {item_id}', bounds=(20, 980, 500, 1020)))
    ui = parse_ui(hierarchy(*nodes))
    intent = {'item_id': item_id, 'seller_id': shop.seller_id,
              'title_decoded_once': title, 'title': title,
              'price': intent_price, 'pic_path': f'http://img/{shop.seller_id}/x.jpg'}
    card = {'title_raw': title[:14], 'item_id': ''}
    detail = parsing.parse_detail(ui, intent, card, _shop_dict(shop))
    return detail, ui, intent, card, shop


def _price_shape(detail: dict) -> list[tuple]:
    return [(c['label'], c['price_type'], c['cents'], c['excluded'], c['exclude_reason'],
             c['main_candidate'], bool(c.get('starting')), bool(c.get('range')),
             bool(c.get('zero'))) for c in detail['prices']]


class _ShopHomeModalDevice(FakeDevice):
    """详情返回后落在店铺首页并带弹层：全部宝贝点击被弹层挡住，系统返回一次关闭弹层后可进入。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.modal_open = False
        self.modal_ignored_taps = 0

    def back(self):
        if self.state == 'detail' and not self.panel_open:
            self._rec('back', 'detail_to_shop_home')
            self.state = 'shop'
            self.current = None
            self.modal_open = True
            return
        if self.state == 'shop' and self.modal_open:
            self._rec('back', 'dismiss_modal')
            self.modal_open = False
            return
        super().back()

    def tap(self, x: int, y: int):
        if self.state == 'shop' and self.modal_open:
            self._rec('tap', f'modal_ignored:{x},{y}')
            self.modal_ignored_taps += 1
            return
        super().tap(x, y)


class _ReturnFailDevice(FakeDevice):
    """模拟返回列表失败（非 AccessBlocked）：验证 RuntimeError 异常终态不残留 running。"""

    def __init__(self, *args, fail_back_detail: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_back_detail = fail_back_detail

    def back(self):
        if self.state == 'detail' and not self.panel_open and self.fail_back_detail:
            self._rec('back', 'simulated_return_error')
            raise RuntimeError('模拟返回列表失败')
        super().back()


class _BlockOnReturnDevice(FakeDevice):
    """详情已提交、返回列表 OCR 时出现安全验证：阻断后必须零后续设备动作。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.return_block_armed = True

    def capture_ocr(self):
        if self.state == 'list' and self.return_block_armed and self.detail_enters > 0:
            self.return_block_armed = False
            self._rec('capture_ocr', 'blocked_on_return')
            self.state = 'blocked'
            self.last_detection = 'return_list_block'
            return OcrResult(1080, 2400, [
                OcrLine('安全验证', 200, 600, 300, 50),
                OcrLine('请拖动滑块完成验证', 150, 700, 500, 50),
            ])
        return super().capture_ocr()


class _UnrecognizedListDevice(FakeDevice):
    """列表价格行可见但标题候选缺失：unrecognized 卡位必须阻止宣称全店完整。"""

    def _list_ocr(self):
        return [ln for ln in super()._list_ocr() if '龙牙' not in ln.text]


class TestCrossScanIdentityBinding(unittest.TestCase):
    """P1-A（Codex 反例 1）：跨扫描同位置复用导致旧商品错绑。"""

    def test_cross_scan_same_position_swap_reverifies_and_never_misbinds(self):
        p1 = simple_product('610000000001', '龙牙旧款防风外套', colors=('黑色',), sizes=('M',))
        p2 = simple_product('610000000002', '龙牙新款加绒外套', colors=('黑色',), sizes=('M',))
        env = setup_env([p1], per_screen=1)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'list_completed')
            self.assertTrue(r1['l1_complete'])
            self.assertEqual(device.detail_enters, 1)
            card1 = store.get_list_cards(r1['scan_id'])[0]
            prod1 = store.get_product_by_item(store.get_shop(0)['id'], '610000000001')
            self.assertEqual(card1['product_id'], prod1['id'])
            # 同一店铺同一首屏同位置替换为不同标题、不同 ID 的新商品
            device.products[0] = p2
            device.page = 0
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertTrue(r2['l1_complete'])
            self.assertNotEqual(r2['scan_id'], r1['scan_id'])
            self.assertEqual(device.detail_enters, 2)  # 必须重新进详情核对，不能沿用旧位置
            card2 = store.get_list_cards(r2['scan_id'])[0]
            self.assertEqual(card2['card_key'], card1['card_key'])  # 位置键相同
            prod2 = store.get_product_by_item(store.get_shop(0)['id'], '610000000002')
            self.assertIsNotNone(prod2)
            self.assertNotEqual(prod2['id'], prod1['id'])
            self.assertEqual(card2['product_id'], prod2['id'])
            self.assertEqual(card2['status'], 'l1_complete')
            self.assertEqual(len(store.get_product_observations(prod1['id'])), 1)
            self.assertEqual(len(store.get_product_observations(prod2['id'])), 1)
            self.assertEqual(store.get_product_latest(prod2['id'])['title_full'], p2.title_full)
            self.assertEqual(r2['counters'].get('revisit_skipped', 0), 0)
            self.assertEqual(len(store.list_products()), 2)
            self.assertEqual(r2['completion']['confirmed_products'], 1)
        finally:
            store.close()

    def test_cross_scan_position_swap_keeps_both_products_independent(self):
        p1 = simple_product('610000000011', '龙牙换位外套一', colors=('黑色',), sizes=('M',))
        p2 = simple_product('610000000012', '龙牙换位外套二', colors=('黑色',), sizes=('M',))
        env = setup_env([p1, p2], per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'list_completed')
            prod1 = store.get_product_by_item(store.get_shop(0)['id'], p1.item_id)
            prod2 = store.get_product_by_item(store.get_shop(0)['id'], p2.item_id)
            self.assertNotEqual(prod1['id'], prod2['id'])
            # 第二屏同位置两张卡换位（标题/ID 对调）
            device.products[:] = [p2, p1]
            device.page = 0
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertEqual(device.detail_enters, 4)
            cards2 = {c['col']: c for c in store.get_list_cards(r2['scan_id'])}
            self.assertEqual(cards2['L']['title_raw'], p2.list_title)
            self.assertEqual(cards2['R']['title_raw'], p1.list_title)
            self.assertEqual(cards2['L']['product_id'], prod2['id'])
            self.assertEqual(cards2['R']['product_id'], prod1['id'])
            self.assertEqual(len(store.list_products()), 2)
            for prod in (prod1, prod2):
                obs = store.get_product_observations(prod['id'])
                self.assertEqual(len(obs), 2)
                self.assertEqual(len({o['run_id'] for o in obs}), 2)  # 新采样时点独立
                self.assertTrue(all(o['identity_status'] == 'verified' for o in obs))
        finally:
            store.close()

    def test_same_title_multi_id_and_same_id_rename_across_scans(self):
        title = '龙牙同标题测试外套'
        p1 = simple_product('710000000001', title, colors=('黑色',), sizes=('M',))
        p2 = simple_product('710000000002', title, colors=('黑色',), sizes=('M',))
        p1.list_title = title
        p2.list_title = title
        env = setup_env([p1, p2], per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'list_completed')
            self.assertEqual(len(store.list_products()), 2)
            # 新扫描：同 ID 改名 + 新增同标题第三 ID
            p1_new = simple_product('710000000001', '龙牙同标题改名加绒外套',
                                    colors=('黑色',), sizes=('M',))
            p1_new.list_title = '龙牙同标题改名加绒外套'
            p3 = simple_product('710000000003', title, colors=('黑色',), sizes=('M',))
            p3.list_title = title
            device.products[:] = [p1_new, p3]
            device.page = 0
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertEqual(device.detail_enters, 4)
            prod1 = store.get_product_by_item(store.get_shop(0)['id'], '710000000001')
            prod2 = store.get_product_by_item(store.get_shop(0)['id'], '710000000002')
            prod3 = store.get_product_by_item(store.get_shop(0)['id'], '710000000003')
            self.assertEqual(len(store.list_products()), 3)
            self.assertNotEqual(prod1['id'], prod2['id'])
            self.assertNotEqual(prod1['id'], prod3['id'])
            self.assertEqual(prod1['title_display'], '龙牙同标题改名加绒外套')
            obs1 = store.get_product_observations(prod1['id'])
            self.assertEqual([o['title_full'] for o in obs1], [title, '龙牙同标题改名加绒外套'])
            self.assertEqual(len(store.get_product_observations(prod2['id'])), 1)
            self.assertEqual(len(store.get_product_observations(prod3['id'])), 1)
            cards2 = {c['col']: c for c in store.get_list_cards(r2['scan_id'])}
            self.assertEqual(cards2['L']['product_id'], prod1['id'])
            self.assertEqual(cards2['R']['product_id'], prod3['id'])
        finally:
            store.close()

    def test_old_temp_conflict_not_reused_by_position_on_new_scan(self):
        bad = simple_product('720000000001', '龙牙错店冲突外套', colors=('黑色',), sizes=('M',))
        bad.seller_id = '900999'
        good = simple_product('720000000002', '龙牙正确归属外套', colors=('黑色',), sizes=('M',))
        env = setup_env([bad], per_screen=1)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'list_partial')
            self.assertEqual(r1['completion']['conflict'], 1)
            conflict_prod = store.list_products()[0]
            self.assertEqual(conflict_prod['identity_status'], 'conflict')
            self.assertIsNone(conflict_prod['item_id'])
            device.products[0] = good
            device.page = 0
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertTrue(r2['l1_complete'])
            self.assertEqual(device.detail_enters, 2)
            verified = store.get_product_by_item(store.get_shop(0)['id'], good.item_id)
            self.assertIsNotNone(verified)
            self.assertNotEqual(verified['id'], conflict_prod['id'])
            card2 = store.get_list_cards(r2['scan_id'])[0]
            self.assertEqual(card2['product_id'], verified['id'])
            self.assertEqual(store.get_product(conflict_prod['id'])['identity_status'], 'conflict')
            self.assertEqual(len(store.get_product_observations(conflict_prod['id'])), 1)
            self.assertEqual(len(store.get_product_observations(verified['id'])), 1)
            self.assertEqual(r2['completion']['confirmed_products'], 1)
            self.assertEqual(r2['completion']['conflict'], 0)
        finally:
            store.close()

    def test_same_scan_trusted_anchor_resume_reuses_link_without_detail(self):
        products = [simple_product('730000000001', '龙牙同扫描恢复外套一', colors=('黑色',), sizes=('M',)),
                    simple_product('730000000002', '龙牙同扫描恢复外套二', colors=('黑色',), sizes=('M',))]
        env = setup_env(products, per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=1, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'slice_limit')
            scan_id = r1['scan_id']
            cards1 = store.get_list_cards(scan_id)
            self.assertEqual(cards1[0]['status'], 'l1_complete')
            self.assertEqual(cards1[1]['status'], 'pending')
            prod1_id = int(cards1[0]['product_id'])
            obs_before = len(store.get_product_observations(prod1_id))
            # 直接验证 _process_card：同扫描+可信锚点可复用已确证关联，不重复进详情/观察
            ctx = {'run_id': r1['run_id'], 'campaign_id': env['cid'],
                   'items_processed': [], 'anchor_verified': True,
                   'resumed_scan_id': scan_id, 'scan_id': scan_id}
            runner = env['runner']()
            timing = TimingRecorder(store, r1['run_id'], clock=env['clock'], now_fn=util.now_iso)
            shop_row = store.get_shop(0)
            outcome = runner._process_card(ctx, dict(cards1[0]), shop_row, 'l1_only', timing, scan_id)
            self.assertEqual(outcome['status'], 'same_scan_reused')
            self.assertEqual(device.detail_enters, 1)
            self.assertEqual(len(store.get_product_observations(prod1_id)), obs_before)
            self.assertGreaterEqual(store.get_counters(r1['run_id']).get('same_scan_anchor_reused', 0), 1)
            # 失锚（新扫描）时不得复用，必须进入详情重新核对（见其他跨扫描用例）
            self.assertEqual(store.find_same_scan_verified_link(scan_id, cards1[0]['card_key'])['product_id'],
                             prod1_id)
        finally:
            store.close()

    def test_anchor_invalidation_rescans_and_records_new_sampling_timepoint(self):
        products = [simple_product(f'74000000000{i}', f'龙牙锚点失效外套{i}',
                                   colors=('黑色',), sizes=('M',)) for i in range(3)]
        env = setup_env(products, per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=1, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['stop_code'], 'slice_limit')
            scan1 = store.get_list_scan(r1['scan_id'])
            self.assertEqual(scan1['status'], 'in_progress')
            self.assertEqual(device.detail_enters, 1)
            # 模拟页面滚动/锚点变化：当前列表签名与保存锚点不一致 → 不得原地复用旧扫描
            device.page = 1
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertTrue(r2['l1_complete'])
            self.assertNotEqual(r2['scan_id'], r1['scan_id'])
            scans = [dict(row) for row in store.db.execute('SELECT * FROM list_scans ORDER BY id')]
            self.assertEqual(len(scans), 2)
            self.assertEqual(scans[0]['status'], 'rescan_replaced')
            self.assertEqual(scans[1]['rescan_after_interrupt'], 1)
            self.assertEqual(scans[1]['resumed_from_scan_id'], scan1['id'])
            self.assertEqual(device.detail_enters, 4)  # 1 + 新扫描重新核对 3 件
            self.assertEqual(len(store.list_products()), 3)
            p0 = store.get_product_by_item(store.get_shop(0)['id'], products[0].item_id)
            obs0 = store.get_product_observations(p0['id'])
            self.assertEqual(len(obs0), 2)
            self.assertEqual(len({o['run_id'] for o in obs0}), 2)
            self.assertEqual(r2['completion']['confirmed_products'], 3)
            self.assertEqual(r2['completion']['pending_verification'], 0)
        finally:
            store.close()


class TestCompletionRecoveryNavigation(unittest.TestCase):
    """P1-B（Codex 反例 2）+ 续跑/导航异常终态/原子提交/队列消费。"""

    def test_end_marker_pending_identity_is_partial_and_queue_consumed_on_resume(self):
        p = FakeProduct('', '龙牙待核实队列测试外套', list_title='龙牙待核实队列测试外套',
                        detail_page_ids=[])
        env = setup_env([p], per_screen=1)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            # 末页已见但待核实不算完成（旧缺陷：l1_complete=True + pending_verification=1）
            self.assertEqual(r1['stop_code'], 'list_partial')
            self.assertFalse(r1['l1_complete'])
            self.assertEqual(r1['scan_status'], 'partial')
            self.assertEqual(r1['completion']['end_marker_seen'], True)
            self.assertEqual(r1['completion']['pending_identity'], 1)
            self.assertEqual(r1['completion']['confirmed_products'], 0)
            self.assertIn('pending_identity', r1['completion']['gap_reasons'])
            self.assertEqual(store.get_list_scan(r1['scan_id'])['status'], 'partial')
            self.assertEqual(store.get_list_cards(r1['scan_id'])[0]['status'], 'pending_identity')
            # 设备侧后续可见真实 ID：原地可信锚点续扫必须实际消费待核实队列
            p.item_id = '750000000001'
            p.detail_page_ids = None
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['scan_id'], r1['scan_id'])
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertTrue(r2['l1_complete'])
            self.assertEqual(r2['completion']['confirmed_products'], 1)
            self.assertEqual(r2['completion']['pending_identity'], 0)
            self.assertEqual(r2['completion']['pending_verification'], 0)
            self.assertEqual(r2['completion']['core_fields_missing'], 0)
            self.assertEqual(device.detail_enters, 2)
            self.assertGreaterEqual(r2['counters'].get('queue_cards_retried', 0), 1)
            card = store.get_list_cards(r1['scan_id'])[0]
            self.assertEqual(card['status'], 'l1_complete')
            verified = store.get_product_by_item(store.get_shop(0)['id'], '750000000001')
            self.assertIsNotNone(verified)
            self.assertEqual(card['product_id'], verified['id'])
            self.assertEqual(len(store.get_product_observations(verified['id'])), 1)
            # 旧临时实体仍是未确证，未进入已确认历史/未误绑
            old_temps = [x for x in store.list_products() if x['identity_status'] != 'verified']
            self.assertEqual(len(old_temps), 1)
            self.assertIsNone(old_temps[0]['item_id'])
            self.assertEqual(store.verification_queue_summary(scan_id=r1['scan_id'])['confirmed_products'], 1)
        finally:
            store.close()

    def test_core_fields_missing_marks_partial_and_records_reason(self):
        p = simple_product('760000000001', '龙牙核心字段缺失外套', colors=('黑色',), sizes=('M',))
        p.detail_prices = []
        p.sales = ''
        env = setup_env([p], per_screen=1)
        store = env['store']
        try:
            r = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                    mode='l1_only')
            self.assertEqual(r['stop_code'], 'list_partial')
            self.assertFalse(r['l1_complete'])
            self.assertEqual(r['completion']['core_fields_missing'], 1)
            self.assertIn('core_fields_missing', r['completion']['gap_reasons'])
            self.assertEqual(r['completion']['confirmed_products'], 1)
            self.assertEqual(r['completion']['cards_confirmed_linked'], 1)
            prod = store.get_product_by_item(store.get_shop(0)['id'], p.item_id)
            latest = store.get_product_latest(prod['id'])
            obs = store.get_product_observations(prod['id'])[-1]
            self.assertIsNone(latest['display_price_cents'])
            self.assertIsNone(latest['sales_raw'])  # 空值不冒充已观察销量
            self.assertEqual(obs['sales_raw'], '')
            self.assertIn('price_status=unknown', obs['notes'])
            self.assertIn('sales_scope=unknown', obs['notes'])
            unknown = json.loads(obs['fields_unknown_json'])
            self.assertIn('display_price', unknown)
            self.assertIn('sales_raw', unknown)
        finally:
            store.close()

    def test_unrecognized_card_position_prevents_complete_claim(self):
        p = simple_product('765000000001', '龙牙未识别卡位外套', colors=('黑色',), sizes=('M',))
        env = setup_env([p], per_screen=1, device_kwargs={})
        device = env['device']
        # 换成“价格可见但标题缺失”的列表设备
        replacement = _UnrecognizedListDevice(env['shop'], [p], per_screen=1, clock=env['clock'])
        env['runner'] = lambda **kw: Runner(env['store'], env['evidence'], replacement,
                                            clock=env['clock'], now_fn=util.now_iso,
                                            sleep_fn=lambda s: None, **kw)
        store = env['store']
        try:
            r = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                    mode='l1_only')
            self.assertEqual(r['stop_code'], 'list_partial')
            self.assertFalse(r['l1_complete'])
            self.assertEqual(r['completion']['unrecognized'], 1)
            self.assertIn('unrecognized_cards', r['completion']['gap_reasons'])
            self.assertEqual(replacement.detail_enters, 0)
        finally:
            store.close()

    def test_return_to_list_shop_home_modal_finite_safe_navigation(self):
        p = simple_product('770000000001', '龙牙店铺首页弹层返回外套', colors=('黑色',), sizes=('M',))
        env = setup_env([p], per_screen=1, device_kwargs={})
        device = _ShopHomeModalDevice(env['shop'], [p], per_screen=1, clock=env['clock'])
        env['runner'] = lambda **kw: Runner(env['store'], env['evidence'], device,
                                            clock=env['clock'], now_fn=util.now_iso,
                                            sleep_fn=lambda s: None, **kw)
        store = env['store']
        try:
            r = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                    mode='l1_only')
            self.assertEqual(r['stop_code'], 'list_completed')
            self.assertTrue(r['l1_complete'])
            self.assertFalse(device.modal_open)
            self.assertEqual(device.detail_enters, 1)
            self.assertGreaterEqual(r['counters'].get('return_shop_home_recovery', 0), 1)
            self.assertEqual(device.forbidden_taps, [])
            self.assertEqual(device.wrong_taps, [])
            card = store.get_list_cards(r['scan_id'])[0]
            self.assertEqual(card['status'], 'l1_complete')
            prod = store.get_product_by_item(store.get_shop(0)['id'], p.item_id)
            self.assertEqual(len(store.get_product_observations(prod['id'])), 1)
        finally:
            store.close()

    def test_return_to_list_failure_settles_blocked_error_and_resume_no_duplicate(self):
        p = simple_product('775000000001', '龙牙返回失败结算外套', colors=('黑色',), sizes=('M',))
        env = setup_env([p], per_screen=1, device_kwargs={})
        device = _ReturnFailDevice(env['shop'], [p], per_screen=1, clock=env['clock'])
        env['runner'] = lambda **kw: Runner(env['store'], env['evidence'], device,
                                            clock=env['clock'], now_fn=util.now_iso,
                                            sleep_fn=lambda s: None, **kw)
        store = env['store']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r1['status'], 'blocked_error')
            self.assertEqual(r1['stop_code'], 'return_to_list_failed')
            self.assertEqual(r1['scan_status'], 'paused_owner')
            self.assertFalse(r1['l1_complete'])
            run_row = store.get_run(r1['run_id'])
            self.assertEqual(run_row['status'], 'blocked_error')  # 不残留假 running
            self.assertIsNotNone(run_row['finished_at'])
            scan_row = store.get_list_scan(r1['scan_id'])
            self.assertEqual(scan_row['status'], 'paused_owner')
            # 原子提交：卡/实体/观察已一致闭环，不受返回失败影响
            card = store.get_list_cards(r1['scan_id'])[0]
            self.assertEqual(card['status'], 'l1_complete')
            prod = store.get_product_by_item(store.get_shop(0)['id'], p.item_id)
            self.assertEqual(card['product_id'], prod['id'])
            self.assertEqual(len(store.get_product_observations(prod['id'])), 1)
            # 修复设备返回后可原地可信锚点续扫完成，不重复进详情/观察
            device.fail_back_detail = False
            device.state = 'list'
            device.current = None
            device.panel_open = False
            device.page = 0
            r2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                     mode='l1_only')
            self.assertEqual(r2['scan_id'], r1['scan_id'])
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertTrue(r2['l1_complete'])
            self.assertEqual(r2['counters'].get('scan_resumed_in_place'), 1)
            self.assertEqual(device.detail_enters, 1)
            self.assertEqual(len(store.get_product_observations(prod['id'])), 1)
            self.assertEqual(store.get_list_scan(r1['scan_id'])['status'], 'complete')
        finally:
            store.close()

    def test_platform_block_during_return_stops_all_device_actions(self):
        p = simple_product('778000000001', '龙牙返回阻断测试外套', colors=('黑色',), sizes=('M',))
        env = setup_env([p], per_screen=1, device_kwargs={})
        device = _BlockOnReturnDevice(env['shop'], [p], per_screen=1, clock=env['clock'])
        env['runner'] = lambda **kw: Runner(env['store'], env['evidence'], device,
                                            clock=env['clock'], now_fn=util.now_iso,
                                            sleep_fn=lambda s: None, **kw)
        store, gate = env['store'], env['gate']
        try:
            r = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                    mode='l1_only')
            self.assertEqual(r['status'], 'blocked_verify')
            self.assertEqual(r['stop_code'], 'access_blocked')
            self.assertEqual(gate.post_block_calls, 0)
            self.assertEqual(device.calls[-1], ('capture_ocr', 'blocked_on_return'))
            # 阻断后绝无 tap/swipe/back/start_url 等动作
            post = [c for c in device.calls[device.calls.index(('capture_ocr', 'blocked_on_return')) + 1:]]
            self.assertEqual(post, [])
            # 阻断前已原子提交的卡/实体/观察保持一致
            card = store.get_list_cards(r['scan_id'])[0]
            self.assertEqual(card['status'], 'l1_complete')
            prod = store.get_product_by_item(store.get_shop(0)['id'], p.item_id)
            self.assertEqual(card['product_id'], prod['id'])
            self.assertEqual(len(store.get_product_observations(prod['id'])), 1)
            self.assertFalse(r.get('l1_complete', False))
            self.assertEqual(store.get_run(r['run_id'])['status'], 'blocked_verify')
            ev = store.get_evidence(r['blocked_evidence_id'])
            self.assertEqual(ev['kind'], 'blocked_page')
        finally:
            store.close()

    def test_write_interval_interruption_atomic_and_new_run_independent(self):
        shop = FakeShop()
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('原子提交测试')
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                              brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            shop_row = store.get_shop(0)
            rid = store.create_run(cid, shop_row['id'], mode='l1_only')
            scan_id = store.create_list_scan(cid, rid, shop_row['id'])
            ev_list = store.insert_evidence(
                kind='list_ocr_screen', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None, payload={}, collected_at=util.now_iso())
            card_spec = {'card_key': 'obs:1:L:500', 'occurrence': 1, 'col': 'L',
                         'title_raw': '龙牙原子提交外套', 'price_text': '¥299',
                         'price_label': '优惠后价', 'price_cents': 29900, 'sales_raw': '已售10',
                         'extras': [], 'rank_raw': '', 'brand_hint': 'target',
                         'brand_evidence': '', 'tap_x': 200, 'tap_y': 500}
            rec = store.record_list_screen(scan_id, screen_no=1, signature='sig-1',
                                           cards=[card_spec], end_marker=True,
                                           evidence_id=ev_list, now=util.now_iso(),
                                           card_status='pending')
            card_id = int(rec['new_cards'][0]['id'])
            ev_det = store.insert_evidence(
                kind='detail_xml_whitelist', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None,
                payload={'intent_whitelist': {'item_id': '790000000001'}},
                collected_at=util.now_iso())
            obs = {
                'campaign_id': cid, 'run_id': rid,
                'fields': {'title_full': '龙牙原子提交外套', 'prices': [
                    {'label': '优惠后', 'cents': 29900}], 'display_price_cents': 29900,
                    'display_price_label': '优惠后', 'sales_raw': '已售 10'},
                'evidence_id': ev_det, 'fields_requested': ['title_full'],
                'fields_unknown': [], 'source_level': 'test', 'notes': 'test',
            }
            kwargs = dict(shop_id=shop_row['id'], identity_status='verified',
                          brand_state='target', seller_id=shop.seller_id,
                          item_id='790000000001', title_display='龙牙原子提交外套',
                          title_source='intent_title', title_quality='full_intent_title',
                          card_status='l1_complete', observation=dict(obs))
            orig = store._record_product_observation_in_tx

            def boom(*args, **kw):
                raise KeyboardInterrupt('模拟写入间隔中断')

            store._record_product_observation_in_tx = boom
            with self.assertRaises(KeyboardInterrupt):
                store.commit_card_l1(card_id, **kwargs)
            store._record_product_observation_in_tx = orig
            # 事务整体回滚：不残留半套卡片关联/实体/观察
            self.assertEqual(store.list_products(), [])
            card = store.get_list_cards(scan_id)[0]
            self.assertEqual(card['status'], 'pending')
            self.assertIsNone(card['product_id'])
            self.assertEqual(store.db.execute('SELECT COUNT(*) FROM product_observations').fetchone()[0], 0)
            # 重试成功且一致
            res = store.commit_card_l1(card_id, **kwargs)
            self.assertTrue(res['observation_inserted'])
            card = store.get_list_cards(scan_id)[0]
            self.assertEqual(card['status'], 'l1_complete')
            self.assertEqual(card['product_id'], res['product_id'])
            prod_id = int(res['product_id'])
            self.assertEqual(len(store.get_product_observations(prod_id)), 1)
            # 同一 run 重复提交幂等：不重复商品/观察
            res2 = store.commit_card_l1(card_id, **kwargs)
            self.assertFalse(res2['observation_inserted'])
            self.assertTrue(res2['observation_skipped_duplicate_run'])
            self.assertEqual(len(store.list_products()), 1)
            self.assertEqual(len(store.get_product_observations(prod_id)), 1)
            # 新 run/新扫描同一真实 ID：复用实体、观察时点独立
            rid2 = store.create_run(cid, shop_row['id'], mode='l1_only')
            scan2 = store.create_list_scan(cid, rid2, shop_row['id'])
            ev_list2 = store.insert_evidence(
                kind='list_ocr_screen', source='test', campaign_id=cid, run_id=rid2,
                shop_id=shop_row['id'], product_id=None, payload={}, collected_at=util.now_iso())
            rec2 = store.record_list_screen(scan2, screen_no=1, signature='sig-2',
                                            cards=[dict(card_spec)], end_marker=True,
                                            evidence_id=ev_list2, now=util.now_iso(),
                                            card_status='pending')
            card2 = int(rec2['new_cards'][0]['id'])
            ev_det2 = store.insert_evidence(
                kind='detail_xml_whitelist', source='test', campaign_id=cid, run_id=rid2,
                shop_id=shop_row['id'], product_id=None,
                payload={'intent_whitelist': {'item_id': '790000000001'}},
                collected_at=util.now_iso())
            obs2 = dict(obs, run_id=rid2, evidence_id=ev_det2)
            res3 = store.commit_card_l1(
                card2, shop_id=shop_row['id'], identity_status='verified',
                brand_state='target', seller_id=shop.seller_id, item_id='790000000001',
                title_display='龙牙原子提交外套', title_source='intent_title',
                title_quality='full_intent_title', card_status='l1_complete',
                observation=obs2)
            self.assertTrue(res3['observation_inserted'])
            self.assertEqual(int(res3['product_id']), prod_id)
            obs_all = store.get_product_observations(prod_id)
            self.assertEqual(len(obs_all), 2)
            self.assertEqual({int(o['run_id']) for o in obs_all}, {rid, rid2})
        finally:
            store.close()

    def test_reconcile_pending_links_unique_evidence_no_reobservation(self):
        shop = FakeShop()
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('隔离恢复测试')
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                              brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            shop_row = store.get_shop(0)
            rid = store.create_run(cid, shop_row['id'], mode='l1_only')
            scan_id = store.create_list_scan(cid, rid, shop_row['id'])
            t_card = '2026-12-27T10:27:20+08:00'
            ev_list = store.insert_evidence(
                kind='list_ocr_screen', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None, payload={}, collected_at=t_card)
            cards_spec = [
                {'card_key': 'obs:1:L:1457', 'occurrence': 1, 'col': 'L',
                 'title_raw': '二代龙牙隐炽夹克鹅绒羽', 'price_text': '¥1099优惠后',
                 'price_label': '优惠后价', 'price_cents': 109900, 'sales_raw': '已售1000+',
                 'extras': [], 'rank_raw': '', 'brand_hint': 'target', 'brand_evidence': '',
                 'tap_x': 257, 'tap_y': 1359},
                {'card_key': 'obs:1:R:1406', 'occurrence': 1, 'col': 'R',
                 'title_raw': '龙牙隐之炽犀战术连帽羽', 'price_text': '¥1599优惠后',
                 'price_label': '优惠后价', 'price_cents': 159900, 'sales_raw': '已售13',
                 'extras': [], 'rank_raw': '', 'brand_hint': 'target', 'brand_evidence': '',
                 'tap_x': 789, 'tap_y': 1359},
            ]
            rec = store.record_list_screen(scan_id, screen_no=1, signature='sig-v2',
                                           cards=cards_spec, end_marker=False,
                                           evidence_id=ev_list, now=t_card, card_status='pending')
            card1, card2 = [int(c['id']) for c in rec['new_cards']]
            ev1 = store.insert_evidence(
                kind='detail_xml_whitelist', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None,
                payload={'intent_whitelist': {
                    'item_id': '830000000001', 'seller_id': shop.seller_id,
                    'title_decoded_once': '二代龙牙隐炽夹克鹅绒羽绒服冬季保暖防风防寒外套长袖加厚'}},
                collected_at='2026-12-27T10:27:24+08:00')
            ev2 = store.insert_evidence(
                kind='detail_xml_whitelist', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None,
                payload={'intent_whitelist': {
                    'item_id': '830000000002', 'seller_id': shop.seller_id,
                    'title_decoded_once': '龙牙隐之炽犀战术连帽羽绒服加强版冬季防寒保暖外套羽绒服黑色'}},
                collected_at='2026-12-27T10:27:45+08:00')
            p1 = store.upsert_product(
                shop_row['id'], item_id='830000000001', identity_status='verified',
                brand_state='target', seller_id=shop.seller_id,
                title_display='二代龙牙隐炽夹克鹅绒羽绒服冬季保暖防风防寒外套长袖加厚',
                title_source='intent_title')
            store.record_product_observation(
                product_id=p1, campaign_id=cid, run_id=rid, identity_status='verified',
                brand_state='target', fields={
                    'title_full': '二代龙牙隐炽夹克鹅绒羽绒服冬季保暖防风防寒外套长袖加厚',
                    'display_price_cents': 109900, 'display_price_label': '优惠后',
                    'sales_raw': '已售 1000+'}, evidence_id=ev1,
                observed_at='2026-12-27T10:27:39+08:00')
            store.update_card_resolution(card1, 'l1_complete', product_id=p1,
                                         note='正常完成首卡', now='2026-12-27T10:27:39+08:00')
            p2 = store.upsert_product(
                shop_row['id'], item_id='830000000002', identity_status='verified',
                brand_state='target', seller_id=shop.seller_id,
                title_display='龙牙隐之炽犀战术连帽羽绒服加强版冬季防寒保暖外套羽绒服黑色',
                title_source='intent_title')
            store.record_product_observation(
                product_id=p2, campaign_id=cid, run_id=rid, identity_status='verified',
                brand_state='target', fields={
                    'title_full': '龙牙隐之炽犀战术连帽羽绒服加强版冬季防寒保暖外套羽绒服黑色',
                    'display_price_cents': 139900, 'display_price_label': '优惠后',
                    'sales_raw': '已售 14'}, evidence_id=ev2,
                observed_at='2026-12-27T10:27:57+08:00')
            # 旧中断状态：2 个详情确证 + 2 条观察，但仅 1 张卡完成关联（card2 仍 pending 无 product_id）
            self.assertEqual(len(store.get_product_observations(p2)), 1)
            before_summary = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(len(store.list_products()), 2)
            self.assertEqual(before_summary['confirmed_products'], 1)  # 仅 1 张卡已闭环关联
            self.assertEqual(before_summary['cards_linked_product'], 1)
            self.assertEqual(before_summary['pending_verification'], 1)
            self.assertEqual(store.db.execute(
                'SELECT COUNT(*) FROM product_observations').fetchone()[0], 2)
            res = store.reconcile_pending_links(scan_id=scan_id, now='2026-12-27T12:00:00+08:00')
            self.assertEqual(res['linked_count'], 1)
            self.assertEqual(res['ambiguous_count'], 0)
            linked = res['linked'][0]
            self.assertEqual(linked['card_id'], card2)
            self.assertEqual(linked['product_id'], p2)
            self.assertEqual(linked['evidence_id'], ev2)
            card2_row = store.get_list_cards(scan_id)[1]
            self.assertEqual(card2_row['status'], 'l1_complete')
            self.assertEqual(card2_row['product_id'], p2)
            # 不重复观察、不新增实体、不误绑定
            self.assertEqual(store.db.execute(
                'SELECT COUNT(*) FROM product_observations').fetchone()[0], 2)
            self.assertEqual(len(store.get_product_observations(p2)), 1)
            self.assertEqual(len(store.list_products()), 2)
            after = store.verification_queue_summary(scan_id=scan_id)
            self.assertEqual(after['confirmed_products'], 2)
            self.assertEqual(after['cards_linked_product'], 2)
            self.assertEqual(after['pending_verification'], 0)
            # 歧义不绑定：两件已确证商品都匹配同一卡标题时保持 pending
            scan2 = store.create_list_scan(cid, rid, shop_row['id'])
            t2 = '2026-12-27T11:00:00+08:00'
            ev_list2 = store.insert_evidence(
                kind='list_ocr_screen', source='test', campaign_id=cid, run_id=rid,
                shop_id=shop_row['id'], product_id=None, payload={}, collected_at=t2)
            rec2 = store.record_list_screen(
                scan2, screen_no=1, signature='sig-amb',
                cards=[dict(cards_spec[1])], end_marker=False, evidence_id=ev_list2,
                now=t2, card_status='pending')
            amb_card = int(rec2['new_cards'][0]['id'])
            for iid, title in (('830000000003', '龙牙隐之炽犀战术连帽羽绒服加强版测试'),
                               ('830000000004', '龙牙隐之炽犀战术连帽羽绒服加强版测试')):
                p = store.upsert_product(
                    shop_row['id'], item_id=iid, identity_status='verified',
                    brand_state='target', seller_id=shop.seller_id, title_display=title,
                    title_source='intent_title')
                ev = store.insert_evidence(
                    kind='detail_xml_whitelist', source='test', campaign_id=cid, run_id=rid,
                    shop_id=shop_row['id'], product_id=None,
                    payload={'intent_whitelist': {'item_id': iid, 'seller_id': shop.seller_id,
                                                  'title_decoded_once': title}},
                    collected_at='2026-12-27T11:01:00+08:00')
                store.record_product_observation(
                    product_id=p, campaign_id=cid, run_id=rid, identity_status='verified',
                    brand_state='target', fields={'title_full': title,
                                                  'display_price_cents': 139900,
                                                  'display_price_label': '优惠后',
                                                  'sales_raw': '已售 14'}, evidence_id=ev)
            res2 = store.reconcile_pending_links(scan_id=scan2, now='2026-12-27T12:00:00+08:00')
            self.assertEqual(res2['linked_count'], 0)
            self.assertEqual(res2['ambiguous_count'], 1)
            card = store.get_list_cards(scan2)[0]
            self.assertEqual(card['id'], amb_card)
            self.assertEqual(card['status'], 'pending')
            self.assertIsNone(card['product_id'])
        finally:
            store.close()


class TestMainPriceSemantics(unittest.TestCase):
    """P1-C（Codex 反例 3）：详情主价不能按节点先后选，冲突/未知/0 分开表示。"""

    def test_multiple_discount_candidates_order_independent_conflict(self):
        nodes_a = [('店铺优惠后¥299', (20, 230, 900, 270)),
                   ('限时补贴后¥319', (20, 280, 900, 320))]
        nodes_b = list(reversed(nodes_a))
        d1, *_ = _custom_detail(price_nodes=nodes_a)
        d2, *_ = _custom_detail(price_nodes=nodes_b)
        self.assertEqual(_price_shape(d1), _price_shape(d2))
        for d in (d1, d2):
            self.assertIsNone(d['display_price_cents'])
            self.assertEqual(d['display_price_label'], '')
            self.assertEqual(d['display_price_status'], 'conflict')
            self.assertEqual(d['display_price_reason'], 'multiple_distinct_discount_candidates')
            self.assertTrue(d['display_price_conflict'])
            self.assertEqual(sorted(c['cents'] for c in d['prices']), [29900, 31900])
            self.assertFalse(any(c['main_candidate'] for c in d['prices']))
            self.assertTrue(all(c['currency'] == 'CNY' for c in d['prices']))
        # 同组两优惠金额真实上下互换（bounds 随文本交换）也必须同结论，不随顺序改变主价
        nodes_c = [('限时补贴后¥319', (20, 230, 900, 270)),
                   ('店铺优惠后¥299', (20, 280, 900, 320))]
        d3, *_ = _custom_detail(price_nodes=nodes_c)
        self.assertEqual(d3['display_price_status'], 'conflict')
        self.assertIsNone(d3['display_price_cents'])
        self.assertEqual(sorted(c['cents'] for c in d3['prices']), [29900, 31900])

    def test_recommendation_and_additional_prices_excluded_before_main(self):
        # 推荐位节点在节点顺序上排在主价之前，仍有明确上下文/区域与主价区分
        price_nodes = [
            ('猜你喜欢 优惠后¥199', (20, 1080, 500, 1120)),
            ('运费 到手价¥10', (20, 420, 500, 460)),
            ('店铺优惠后¥299', (20, 360, 900, 400)),
        ]
        d, *_ = _custom_detail(price_nodes=price_nodes)
        self.assertEqual(d['display_price_cents'], 29900)
        self.assertEqual(d['display_price_label'], '优惠后')
        self.assertEqual(d['display_price_status'], 'ok')
        self.assertFalse(d['display_price_conflict'])
        excluded = {c['cents']: c for c in d['prices'] if c['excluded']}
        self.assertEqual(set(excluded), {19900, 1000})
        self.assertEqual(excluded[19900]['exclude_reason'], 'recommendation')
        self.assertEqual(excluded[1000]['exclude_reason'], 'additional')
        main = [c for c in d['prices'] if c['main_candidate']]
        self.assertEqual(len(main), 1)
        self.assertEqual(main[0]['cents'], 29900)
        self.assertEqual(d['sales_raw'], '已售 120件')

    def test_range_starting_zero_missing_and_pre_only_are_distinct(self):
        d, *_ = _custom_detail(price_nodes=[('店铺优惠后¥299-¥399', (20, 360, 900, 400))])
        self.assertIsNone(d['display_price_cents'])
        self.assertEqual(d['display_price_status'], 'range')
        self.assertEqual(d['display_price_reason'], 'range_discount_candidate')
        self.assertTrue(any(c['range'] for c in d['prices']))

        d, *_ = _custom_detail(price_nodes=[('店铺优惠后¥299起', (20, 360, 900, 400))])
        self.assertIsNone(d['display_price_cents'])
        self.assertEqual(d['display_price_status'], 'starting')
        self.assertEqual(d['display_price_reason'], 'starting_discount_candidate')
        self.assertTrue(any(c['starting'] for c in d['prices']))

        d, *_ = _custom_detail(price_nodes=[('店铺优惠后¥0', (20, 360, 900, 400))])
        self.assertEqual(d['display_price_cents'], 0)  # 明确 0 元 ≠ 缺失/未知/冲突
        self.assertEqual(d['display_price_label'], '优惠后')
        self.assertEqual(d['display_price_status'], 'zero')
        self.assertEqual(d['display_price_reason'], 'explicit_zero_price')
        zero = [c for c in d['prices'] if c['zero']]
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0]['cents'], 0)

        d, *_ = _custom_detail(price_nodes=[])
        self.assertIsNone(d['display_price_cents'])
        self.assertEqual(d['display_price_status'], 'unknown')
        self.assertEqual(d['display_price_reason'], 'no_main_price_candidate')
        self.assertEqual(d['prices'], [])

        d, *_ = _custom_detail(price_nodes=[('优惠前¥399', (20, 360, 900, 400))])
        self.assertIsNone(d['display_price_cents'])
        self.assertEqual(d['display_price_status'], 'unknown')
        self.assertEqual(d['display_price_reason'], 'pre_price_only')
        self.assertEqual([(c['label'], c['cents'], c['price_type']) for c in d['prices']],
                         [('优惠前', 39900, 'pre')])

    def test_discount_condition_intent_auxiliary_sales_scope_and_evidence(self):
        shop = FakeShop()
        detail, ui, intent, card, _ = _custom_detail(
            shop,
            price_nodes=[('券后价¥299', (20, 360, 900, 400)),
                         ('优惠前¥399', (20, 420, 900, 460))],
            extra_nodes=[('满300减30', (20, 470, 500, 510)),
                         ('官方立减20元', (20, 520, 500, 560))],
            intent_price='999')
        self.assertEqual(detail['display_price_cents'], 29900)
        self.assertEqual(detail['display_price_label'], '券后价')
        self.assertEqual(detail['display_price_status'], 'ok')
        self.assertEqual(detail['display_price_currency'], 'CNY')
        self.assertEqual(detail['display_price_source'], 'detail_ui_main_region')
        self.assertEqual(detail['intent_price_raw'], '999')
        self.assertEqual(detail['intent_price_role'], 'auxiliary_only')
        self.assertIn('满300减30', detail['discounts'])
        self.assertIn('官方立减20元', detail['discounts'])
        self.assertEqual(detail['price_conditions'], detail['discounts'])
        self.assertEqual(detail['sales_raw'], '已售 120件')
        self.assertEqual(detail['sales_scope'], 'sold_label')
        # 独立页面证据：白名单原始价格节点保留原文，解析值与原始节点一致
        evidence = parsing.collect_detail_evidence(ui, intent, card, _shop_dict(shop))
        raw_texts = ' '.join(str(n.get('raw_text') or n.get('raw_desc') or n.get('text') or n.get('desc'))
                             for n in evidence['price_nodes_raw'])
        self.assertIn('券后价¥299', raw_texts)
        self.assertIn('优惠前¥399', raw_texts)
        self.assertEqual(evidence['intent_whitelist']['price'], '999')
        # 销量保留原文和统计口径，不换算成交/库存
        d_hot, *_ = _custom_detail(price_nodes=[('店铺优惠后¥399', (20, 360, 900, 400))],
                                   sales_text='全网热销 1000+')
        self.assertEqual(d_hot['sales_raw'], '全网热销 1000+')
        self.assertEqual(d_hot['sales_scope'], 'platform_hot_label')
        self.assertFalse(any(k in d_hot for k in ('sales_count', 'stock_count', 'inventory')))

    def test_conflicting_and_zero_price_persisted_with_status_reason_candidates(self):
        p = simple_product('820000000001', '龙牙多价候选持久化外套', colors=('黑色',), sizes=('M',))
        p.detail_prices = ['店铺优惠后¥299', '限时补贴后¥319']
        env = setup_env([p], per_screen=1)
        store = env['store']
        try:
            r = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600,
                                    mode='l1_only')
            self.assertEqual(r['stop_code'], 'list_partial')  # 主价冲突 → 核心字段缺失，不称完整
            prod = store.get_product_by_item(store.get_shop(0)['id'], p.item_id)
            obs = store.get_product_observations(prod['id'])[-1]
            self.assertIsNone(obs['display_price_cents'])
            prices = json.loads(obs['prices_json'])
            self.assertEqual(sorted(c['cents'] for c in prices), [29900, 31900])
            self.assertIn('price_status=conflict', obs['notes'])
            self.assertIn('price_reason=multiple_distinct_discount_candidates', obs['notes'])
            self.assertIn('price_conflict=1', obs['notes'])
            self.assertIn('price_currency=CNY', obs['notes'])
            self.assertIn('display_price_not_transaction_price', obs['notes'])
            self.assertIn('display_price', json.loads(obs['fields_unknown_json']))
            self.assertEqual(r['completion']['core_fields_missing'], 1)
            self.assertIn('core_fields_missing', r['completion']['gap_reasons'])
        finally:
            store.close()
        # 明确 0 元与缺失/冲突分开持久化
        z = simple_product('820000000002', '龙牙零元显示持久化外套', colors=('黑色',), sizes=('M',))
        z.detail_prices = ['店铺优惠后¥0']
        env2 = setup_env([z], per_screen=1)
        store2 = env2['store']
        try:
            r2 = env2['runner']().run(env2['cid'], 0, max_products=10, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(r2['stop_code'], 'list_partial')
            prod2 = store2.get_product_by_item(store2.get_shop(0)['id'], z.item_id)
            obs2 = store2.get_product_observations(prod2['id'])[-1]
            self.assertEqual(obs2['display_price_cents'], 0)
            self.assertEqual(obs2['display_price_label'], '优惠后')
            self.assertIn('price_status=zero', obs2['notes'])
            self.assertIn('price_reason=explicit_zero_price', obs2['notes'])
            cands = json.loads(obs2['prices_json'])
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]['cents'], 0)
            self.assertTrue(cands[0]['zero'])
        finally:
            store2.close()


if __name__ == '__main__':
    unittest.main()
