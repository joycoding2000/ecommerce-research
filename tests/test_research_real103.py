"""Issue #103 / #113 真机复验中发现的安全阻断、标题容错与 L1-only 回归：

1. 任何位置（启动 preflight / 打开店铺 / 点击列表卡后 / 详情等待）首次出现 UserLoginActivity
   或其他登录/验证页：立即抛出 AccessBlocked 并锁死 SafetyGate，零 12 秒轮询、零重试、
   零后续设备动作。
2. 列表 OCR 标题漏字/截断（与详情完整标题高度重合）不应把真实商品误判 pending，但不能取代
   真实 item_id 与 seller_id 核验。
3. L1-only 不采 L2 范围的详情滚动 extras（评价数量/参数/卖点），减少无效滚动与重复读取。
"""
from __future__ import annotations

import tempfile
import unittest

from research import cli, parsing, util
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeProduct, FakeShop
from tests.test_research_runner import setup_env, simple_product


class _LoginBridgeDevice(FakeDevice):
    """点击列表卡后先显示 UserLoginActivity：短暂过渡或持续停留在登录页。"""

    def __init__(self, shop, products, *, login_polls: int = 5, persistent: bool = False, **kw):
        super().__init__(shop, products, **kw)
        self.login_polls = login_polls
        self.persistent = persistent
        self._polls_left = 0
        self.card_taps = 0
        self.card_tap_call_index = -1

    def tap(self, x, y):
        was_list = self.state == 'list'
        super().tap(x, y)
        if was_list and self.state == 'detail':
            self.card_taps += 1
            self.card_tap_call_index = len(self.calls) - 1
            if self.persistent:
                self.state = 'login_persist'
            else:
                self.state = 'login_trampoline'
                self._polls_left = int(self.login_polls)

    def act_info(self):
        if self.state in ('login_trampoline', 'login_persist'):
            self._rec('act_info', self.state)
            if self.state == 'login_trampoline':
                self._polls_left -= 1
                if self._polls_left <= 0:
                    self.state = 'detail'
                    return super().act_info()
            return {'package': 'com.taobao.taobao',
                    'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                    'short': 'UserLoginActivity', 'intent': ''}
        return super().act_info()

    def back(self):
        if self.state in ('login_trampoline', 'login_persist'):
            self._rec('back', 'from_login_bridge')
            self.state = 'list'
            return
        super().back()


class TestLoginBridgeAndReal103Fixes(unittest.TestCase):
    def _custom_env(self, device_cls, products, **device_kw):
        shop = FakeShop()
        store = Store.connect(':memory:')
        cid = store.create_campaign('Issue103 回归')
        store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                          brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                          seller_id=shop.seller_id)
        clock = FakeClock()
        device = device_cls(shop, products, clock=clock, **device_kw)
        evidence = EvidenceStore(store, tempfile.mkdtemp(prefix='issue103-ev-'))
        env = {'store': store, 'cid': cid, 'device': device, 'evidence': evidence,
               'clock': clock, 'gate': None}

        def runner(**kw):
            return Runner(store, evidence, device, clock=clock, now_fn=util.now_iso,
                          sleep_fn=lambda s: None, stale_after_seconds=180.0, **kw)

        env['runner'] = runner
        return env

    def test_login_activity_after_card_tap_blocks_immediately_without_12s_polling(self):
        """#113 安全加固：点击列表卡后首次见到 UserLoginActivity 即刻阻断，禁止 12 秒轮询或重试。"""
        p = simple_product('930000000001', '龙牙战术软壳外套男防风', colors=('黑色',), sizes=('M',))
        env = self._custom_env(_LoginBridgeDevice, [p], login_polls=6)
        store, device = env['store'], env['device']
        try:
            r = env['runner']()
            res = r.run(env['cid'], 0, max_products=5, max_seconds=600, mode='l1_only')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertEqual(res['counters'].get('blocked_verify'), 1)
            self.assertTrue(r.gate.blocked)
            self.assertEqual(r.gate.post_block_calls, 0)
            self.assertEqual(res['counters'].get('detail_enter', 0), 0)
            self.assertEqual(device.card_taps, 1)
            after_tap = device.calls[device.card_tap_call_index + 1:]
            # 仅一次 act_info 检测到 UserLoginActivity，随后零任何设备调用（无 12s 轮询/重试）
            self.assertEqual(len(after_tap), 1)
            self.assertEqual(after_tap[0][0], 'act_info')
            self.assertEqual(store.list_products(), [])
            self.assertEqual(store.get_list_cards(res['scan_id'])[0]['status'], 'pending')
        finally:
            store.close()

    def test_persistent_login_activity_stops_all_device_actions(self):
        p = simple_product('930000000002', '龙牙战术软壳外套男防风', colors=('黑色',), sizes=('M',))
        env = self._custom_env(_LoginBridgeDevice, [p], persistent=True)
        store, device = env['store'], env['device']
        try:
            r = env['runner']()
            res = r.run(env['cid'], 0, max_products=5, max_seconds=600, mode='l1_only')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertEqual(res['counters'].get('blocked_verify'), 1)
            self.assertTrue(r.gate.blocked)
            self.assertEqual(r.gate.post_block_calls, 0)
            self.assertEqual(device.card_taps, 1)
            after_tap = device.calls[device.card_tap_call_index + 1:]
            self.assertEqual(len(after_tap), 1)
            self.assertEqual(after_tap[0][0], 'act_info')
            self.assertFalse(any(c[0] in ('back', 'swipe', 'start_url', 'tap') for c in after_tap))
            self.assertEqual(store.list_products(), [])
            card = store.get_list_cards(res['scan_id'])[0]
            self.assertEqual(card['status'], 'pending')
        finally:
            store.close()

    def test_shop_open_landing_on_login_page_blocks_without_taps_or_dumps(self):
        p = simple_product('930000000005', '龙牙战术软壳外套男防风', colors=('黑色',), sizes=('M',))

        class _LoginOnOpenDevice(FakeDevice):
            def start_url(self, url):
                self._rec('start_url', url)
                self.state = 'login_persist'

            def act_info(self):
                if self.state == 'login_persist':
                    self._rec('act_info', 'login_persist')
                    return {'package': 'com.taobao.taobao',
                            'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                            'short': 'UserLoginActivity', 'intent': ''}
                return super().act_info()

        env = self._custom_env(_LoginOnOpenDevice, [p])
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertEqual(res['counters'].get('blocked_verify'), 1)
            names = [c[0] for c in device.calls]
            self.assertIn('start_url', names)
            self.assertFalse(any(n in names for n in ('tap', 'back', 'swipe',
                                                      'dump_ui', 'capture_ocr')))
            self.assertEqual(store.list_products(), [])
            self.assertEqual(store.db.execute('SELECT COUNT(*) c FROM list_cards').fetchone()['c'], 0)
        finally:
            store.close()

    def test_titles_compatible_ocr_glitch_passes_but_different_products_fail(self):
        full = '龙牙战之火狼PRO战术连帽棉服保暖夹克外套男士休闲拉链棉衣'
        self.assertTrue(parsing.titles_compatible('龙牙之火狼PRO战术连帽棉服', full))
        self.assertTrue(parsing.titles_compatible('二代龙牙隐炽夹克鹅绒羽',
                                                  '二代龙牙隐炽夹克鹅绒羽绒服冬季保暖防风防寒外套'))
        self.assertFalse(parsing.titles_compatible('龙牙隐炽夹克鹅绒羽绒服',
                                                   '龙牙隐焰PI棉裤秋季男士冬季户外战术外穿'))
        self.assertFalse(parsing.titles_compatible('龙牙战术长裤', '龙牙战术外套'))
        self.assertFalse(parsing.titles_compatible('', full))

    def test_l1_only_skips_detail_extras_scroll_while_l1_l2_still_collects(self):
        class _ExtrasDevice(FakeDevice):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.extras_calls = 0

            def collect_detail_extras(self, max_swipes: int = 2):
                self._rec('collect_detail_extras', '')
                self.extras_calls += 1
                self._clock_tick(0.5)
                return {'review_entry_raw': '评价·123', 'review_detail_raw': '好评率98%',
                        'attributes': ['品牌：龙牙'], 'selling_point_lines': ['防风保暖'],
                        'screens': 2, 'ocr_line_count': 100, 'ui_word_count': 20}

        # L1-only：不调用滚动补采，核心字段仍完整，证据校验通过
        p = simple_product('930000000003', '龙牙测试外套男春秋防风', colors=('黑色',), sizes=('M',))
        env = self._custom_env(_ExtrasDevice, [p])
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600,
                                      mode='l1_only')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertTrue(res['l1_complete'])
            self.assertEqual(device.extras_calls, 0)
            self.assertEqual(res['counters'].get('detail_scroll_extras', 0), 0)
            self.assertEqual(res['completion']['core_fields_missing'], 0)
            self.assertEqual(store.db.execute(
                "SELECT COUNT(*) c FROM raw_evidence WHERE kind='detail_scroll_extras'").fetchone()['c'], 0)
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
        finally:
            store.close()

        # L1+L2：仍执行滚动补采并落库
        p2 = simple_product('930000000004', '龙牙测试外套男春秋防风', colors=('黑色',), sizes=('M',))
        env2 = self._custom_env(_ExtrasDevice, [p2])
        store2, device2 = env2['store'], env2['device']
        try:
            res2 = env2['runner']().run(env2['cid'], 0, max_products=5, max_seconds=600,
                                        mode='l1_l2')
            self.assertEqual(res2['stop_code'], 'list_completed')
            self.assertEqual(device2.extras_calls, 1)
            self.assertEqual(res2['counters'].get('detail_scroll_extras', 1), 1)
            self.assertEqual(store2.db.execute(
                "SELECT COUNT(*) c FROM raw_evidence WHERE kind='detail_scroll_extras'").fetchone()['c'], 1)
        finally:
            store2.close()


if __name__ == '__main__':
    unittest.main()
