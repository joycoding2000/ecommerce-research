"""Issue #113 定向离线安全与语义反例回归：

1. 启动 preflight 即处于 UserLoginActivity 时，必须在 start_url / capture_ocr / tap 之前即刻阻断。
2. wait_detail_ui 遇到 UserLoginActivity 时必须立刻抛 AccessBlocked（禁止返回 None 触发 back/重试）。
3. 淘宝账号选择/一键登录/短信登录 OCR 文本必须立刻触发 AccessBlocked。
4. 标题容错（titles_compatible）绝不能取代真实 item_id 与 seller_id 核验。
5. L1-only 仅跳过非核心 extras 滚动，核心展示价/销量/优惠/标题截图证据必须完整保留。
"""
from __future__ import annotations

import tempfile
import unittest

from ui import AccessBlocked, BLOCK_RE, hierarchy, node_xml, parse_ui
from research import cli, parsing, util
from research.device import AdbDevice, SafetyGate, is_blocked_activity, is_login_activity
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeShop
from tests.test_research_runner import simple_product


class TestIssue113SafetyAndSemantics(unittest.TestCase):
    def _env(self, device_cls, products, **kw):
        shop = FakeShop()
        store = Store.connect(':memory:')
        cid = store.create_campaign('Issue113 安全反例')
        store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                          brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                          seller_id=shop.seller_id)
        clock = FakeClock()
        device = device_cls(shop, products, clock=clock, **kw)
        evidence = EvidenceStore(store, tempfile.mkdtemp(prefix='issue113-ev-'))
        return store, cid, device, evidence, clock, shop

    def test_preflight_on_login_activity_blocks_before_start_url_or_ocr(self):
        p = simple_product('940000000001', '龙牙战术软壳外套男防风', colors=('黑色',), sizes=('M',))

        class _AlreadyLoginDevice(FakeDevice):
            def act_info(self):
                self._rec('act_info', 'UserLoginActivity')
                return {'package': 'com.taobao.taobao',
                        'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                        'short': 'UserLoginActivity', 'intent': ''}

        store, cid, device, evidence, clock, _shop = self._env(_AlreadyLoginDevice, [p])
        try:
            r = Runner(store, evidence, device, clock=clock, now_fn=util.now_iso,
                       sleep_fn=lambda s: None, stale_after_seconds=180.0)
            res = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertTrue(r.gate.blocked)
            self.assertEqual(r.gate.post_block_calls, 0)
            names = [c[0] for c in device.calls]
            self.assertEqual(names, ['preflight_check', 'act_info'])
            self.assertNotIn('start_url', names)
            self.assertNotIn('capture_ocr', names)
            self.assertNotIn('tap', names)
            self.assertNotIn('back', names)
        finally:
            store.close()

    def test_adb_preflight_and_wait_detail_ui_block_on_user_login_activity(self):
        dev = AdbDevice.__new__(AdbDevice)
        dev.counters = {'act_info': 0, 'dump_ui': 0, 'capture_ocr': 0, 'screencap': 0,
                        'tap': 0, 'swipe': 0, 'drag_scroll': 0, 'back': 0, 'start_url': 0,
                        'region_png': 0, 'gallery_tap': 0, 'fast_capture': 0, 'fast_fallback': 0}
        calls = []

        def fake_act_info():
            calls.append('act_info')
            return {'package': 'com.taobao.taobao',
                    'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                    'short': 'UserLoginActivity', 'intent': ''}

        def fake_capture_ocr():
            calls.append('capture_ocr')
            raise AssertionError('preflight 不得在登录页后执行 capture_ocr')

        dev.act_info = fake_act_info  # type: ignore[method-assign]
        dev.capture_ocr = fake_capture_ocr  # type: ignore[method-assign]

        with self.assertRaises(AccessBlocked):
            dev.preflight_check()
        self.assertEqual(calls, ['act_info'])

        calls.clear()
        with self.assertRaises(AccessBlocked):
            dev.wait_detail_ui(timeout=5.0)
        self.assertEqual(calls, ['act_info'])

    def test_login_activity_and_login_ocr_regex_detection(self):
        self.assertTrue(is_login_activity('UserLoginActivity'))
        self.assertTrue(is_login_activity('AlibcLoginActivity'))
        self.assertTrue(is_login_activity('AccountLoginActivity'))
        self.assertTrue(is_blocked_activity('UserLoginActivity'))
        self.assertFalse(is_blocked_activity('ShopActivity'))
        self.assertFalse(is_blocked_activity('TTDetailActivity'))
        for text in ('本机号码一键登录', '切换账号', '短信验证码登录', '密码登录', '选择登录账号'):
            self.assertIsNotNone(BLOCK_RE.search(text), msg=f'未命中登录文案：{text}')
        for normal in ('龙牙官方旗舰店 优惠后 ¥449 已售 1000+ 官方立减100元',):
            self.assertIsNone(BLOCK_RE.search(normal), msg=f'正常商品文案误命中：{normal}')

    def test_titles_compatible_cannot_bypass_missing_item_id_or_wrong_seller(self):
        shop = {'name': '龙牙官方旗舰店', 'brand_target': '龙牙', 'brand_policy': 'official',
                'shop_id': '103989379', 'seller_id': '1689313950'}
        full = '龙牙战之火狼PRO战术连帽棉服保暖夹克外套男士休闲拉链棉衣'
        card = {'title_raw': '龙牙之火狼PRO战术连帽棉服'}
        ui = parse_ui(hierarchy(
            node_xml(text=full, bounds=(40, 1200, 1040, 1320)),
            node_xml(text='优惠后 ¥1099', bounds=(40, 1080, 480, 1160)),
            node_xml(text='已售 100+', bounds=(720, 1080, 1020, 1150)),
        ))
        # 1) 标题兼容但缺少 item_id -> 绝不能 verified
        d_no_id = parsing.parse_detail(
            ui, {'item_id': '', 'title': full, 'title_decoded_once': full, 'seller_id': '1689313950'},
            card, shop)
        self.assertEqual(d_no_id['identity_status'], 'pending')
        self.assertTrue(d_no_id['title_matches_list'])

        # 2) 标题兼容且有 item_id，但 seller_id 跨店不匹配 -> 必须 conflict
        d_wrong_seller = parsing.parse_detail(
            ui, {'item_id': '1096804608283', 'title': full, 'title_decoded_once': full,
                 'seller_id': '9999999999'},
            card, shop)
        self.assertEqual(d_wrong_seller['identity_status'], 'conflict')

        # 3) 标题兼容且 item_id + seller_id 一致 -> verified
        d_ok = parsing.parse_detail(
            ui, {'item_id': '1096804608283', 'title': full, 'title_decoded_once': full,
                 'seller_id': '1689313950'},
            card, shop)
        self.assertEqual(d_ok['identity_status'], 'verified')

    def test_l1_only_keeps_core_fields_and_evidence_while_skipping_extras(self):
        p = simple_product('940000000002', '龙牙二代隐炽夹克鹅绒羽绒服男防风', colors=('黑色',), sizes=('M',))

        class _ExtrasSpyDevice(FakeDevice):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.extras_calls = 0

            def collect_detail_extras(self, max_swipes: int = 2):
                self.extras_calls += 1
                raise AssertionError('l1_only 不应调用 collect_detail_extras')

        store, cid, device, evidence, clock, _shop = self._env(_ExtrasSpyDevice, [p])
        try:
            r = Runner(store, evidence, device, clock=clock, now_fn=util.now_iso,
                       sleep_fn=lambda s: None, stale_after_seconds=180.0)
            res = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertEqual(device.extras_calls, 0)
            self.assertEqual(len(res['items']), 1)
            item = res['items'][0]
            self.assertEqual(item['item_id'], '940000000002')
            self.assertEqual(item['identity_status'], 'verified')
            self.assertEqual(item['display_price_status'], 'ok')
            self.assertGreater(item['display_price_cents'], 0)
            self.assertTrue(item['sales_raw'])
            self.assertIsNotNone(item['title_screenshot_evidence_id'])
            self.assertEqual(cli.verify_store(store, evidence), [])
        finally:
            store.close()

    def test_conditional_membership_price_separated_from_unconditional_and_pre(self):
        """复现 #113 现场真机证据（店铺入会后￥XXXX优惠前￥YYYY）的条件价独立语义。"""
        shop = {'name': '龙牙官方旗舰店', 'brand_target': '龙牙', 'brand_policy': 'official',
                'shop_id': '103989379', 'seller_id': '1689313950'}
        title = '二代龙牙隐炽夹克鹅绒羽绒服冬季保暖防风防寒外套长袖加厚'
        ui = parse_ui(hierarchy(
            node_xml(desc='店铺入会后￥1094优惠前￥1349', bounds=(46, 1670, 841, 1751)),
            node_xml(desc='已售 1000+', bounds=(853, 1699, 1034, 1745)),
            node_xml(desc='限时立减250元', bounds=(466, 1769, 709, 1815)),
            node_xml(text=title, bounds=(40, 1820, 1040, 1940)),
        ))
        detail = parsing.parse_detail(
            ui, {'item_id': '661268345934', 'title': title, 'title_decoded_once': title,
                 'seller_id': '1689313950', 'price': '1094.00'},
            {'title_raw': '二代龙牙隐炽夹克鹅绒羽'}, shop)
        self.assertEqual(detail['identity_status'], 'verified')
        self.assertEqual(detail['display_price_status'], 'conditional')
        self.assertEqual(detail['display_price_reason'], 'unique_conditional_candidate')
        self.assertEqual(detail['display_price_cents'], 109400)
        self.assertEqual(detail['display_price_label'], '店铺入会后')
        self.assertFalse(detail['display_price_conflict'])
        # 同时保留优惠前原价与条件价条目，且明确标记 conditional=True
        types = {(p['label'], p['price_type'], p['cents'], p['conditional']) for p in detail['prices']}
        self.assertIn(('店铺入会后', 'conditional', 109400, True), types)
        self.assertIn(('优惠前', 'pre', 134900, False), types)
        # 优惠前起价不应污染条件价
        ui_start = parse_ui(hierarchy(
            node_xml(desc='店铺入会后￥1394优惠前￥1749起', bounds=(46, 1631, 907, 1712)),
            node_xml(desc='已售 16', bounds=(919, 1660, 1034, 1706)),
            node_xml(text=title, bounds=(40, 1820, 1040, 1940)),
        ))
        d_start = parsing.parse_detail(
            ui_start, {'item_id': '1103315719272', 'title': title, 'title_decoded_once': title,
                       'seller_id': '1689313950'}, {'title_raw': '二代龙牙隐炽夹克鹅绒羽'}, shop)
        self.assertEqual(d_start['display_price_status'], 'conditional')
        self.assertEqual(d_start['display_price_cents'], 139400)
        # 若同时有无条件优惠后价，优先无条件价，不被条件价覆盖
        ui_both = parse_ui(hierarchy(
            node_xml(desc='优惠后￥1199 店铺入会后￥1094 优惠前￥1349', bounds=(46, 1670, 900, 1751)),
            node_xml(desc='已售 1000+', bounds=(853, 1699, 1034, 1745)),
            node_xml(text=title, bounds=(40, 1820, 1040, 1940)),
        ))
        d_both = parsing.parse_detail(
            ui_both, {'item_id': '661268345934', 'title': title, 'title_decoded_once': title,
                      'seller_id': '1689313950'}, {'title_raw': '二代龙牙隐炽夹克鹅绒羽'}, shop)
        self.assertEqual(d_both['display_price_status'], 'ok')
        self.assertEqual(d_both['display_price_cents'], 119900)
        self.assertEqual(d_both['display_price_label'], '优惠后')
        # 列表卡“入会价”标签保留
        lp = util.parse_list_price_line('¥1094入会价已售1000+')
        self.assertIsNotNone(lp)
        self.assertEqual(lp['label'], '入会价')
        self.assertEqual(lp['cents'], 109400)

    def test_wait_detail_ui_retries_when_only_bottom_bar_loaded_without_price(self):
        """复现 #113 EV3：仅出现底部“加入购物车”而价格/销量未渲染时有限重读，等到价格出现再返回。"""
        dev = AdbDevice.__new__(AdbDevice)
        dev.counters = {'act_info': 0, 'dump_ui': 0, 'capture_ocr': 0, 'screencap': 0,
                        'tap': 0, 'swipe': 0, 'drag_scroll': 0, 'back': 0, 'start_url': 0,
                        'region_png': 0, 'gallery_tap': 0, 'fast_capture': 0, 'fast_fallback': 0}
        ui_partial = parse_ui(hierarchy(
            node_xml(text='商品图片', bounds=(0, 0, 1080, 1080)),
            node_xml(text='加入购物车', bounds=(500, 2200, 800, 2320)),
        ))
        ui_ready = parse_ui(hierarchy(
            node_xml(desc='店铺入会后￥724优惠前￥929', bounds=(46, 1670, 841, 1751)),
            node_xml(desc='已售 800+', bounds=(853, 1699, 1034, 1745)),
            node_xml(text='加入购物车', bounds=(500, 2200, 800, 2320)),
        ))
        dumps = [ui_partial, ui_ready]
        dump_calls = [0]

        dev.act_info = lambda: {'package': 'com.taobao.taobao', 'short': 'TTDetailActivity', 'intent': ''}  # type: ignore[method-assign]

        def fake_dump(attempts=1):
            idx = min(dump_calls[0], len(dumps) - 1)
            dump_calls[0] += 1
            return dumps[idx]

        dev.dump_ui = fake_dump  # type: ignore[method-assign]
        res = dev.wait_detail_ui(timeout=5.0)
        self.assertIs(res, ui_ready)
        self.assertEqual(dump_calls[0], 2)

    def test_run_impl_reuses_list_ocr_without_double_capture_per_screen(self):
        """#113 效率去重：_run_impl 复用已采集的列表屏 OCR，不对同一静止屏重复截屏 OCR。"""
        p1 = simple_product('940000000011', '龙牙软壳测试甲防风外套男', colors=('黑色',), sizes=('M',))
        p2 = simple_product('940000000012', '龙牙软壳测试乙保暖棉服男', colors=('黑色',), sizes=('M',))
        store, cid, device, evidence, clock, _shop = self._env(FakeDevice, [p1, p2])
        try:
            r = Runner(store, evidence, device, clock=clock, now_fn=util.now_iso,
                       sleep_fn=lambda s: None, stale_after_seconds=180.0)
            res = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
            self.assertEqual(res['stop_code'], 'list_completed')
            # 1 screen total: shop_ocr(1) + enter_all_items(1) + return_to_list(2) = 4 (不再有额外重复 list screen OCR)
            ocr_notes = [row['note'] for row in store.db.execute(
                "SELECT note FROM timing_events WHERE phase='ocr_list'")]
            self.assertNotIn('list screen OCR', ocr_notes)
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()
