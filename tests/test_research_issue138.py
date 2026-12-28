"""Issue #138 定向回归：页面分类边界、优雅停止与续扫、结构化价格落库、只读交接导出与本地通知。"""
from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ui import AccessBlocked, hierarchy, node_xml, parse_ui
from research import cli, util
from research.device import (
    PAGE_NORMAL_DETAIL,
    PAGE_NORMAL_LIST,
    PAGE_NORMAL_SHOP,
    PAGE_ORDINARY_ACCOUNT_SELECTOR,
    PAGE_RELOGIN_AUTH,
    PAGE_SECURITY_VERIFY,
    PAGE_UNKNOWN,
    SafetyGate,
    classify_page,
    load_local_account_config,
)
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeShop
from tests.test_research_runner import simple_product


class TestIssue138DeterministicCollector(unittest.TestCase):
    def test_classify_page_categories_and_fail_closed_boundaries(self):
        self.assertEqual(
            classify_page('ShopActivity', package='com.taobao.taobao', is_list=True)['category'],
            PAGE_NORMAL_LIST)
        self.assertEqual(
            classify_page('ShopActivity', package='com.taobao.taobao', is_list=False)['category'],
            PAGE_NORMAL_SHOP)
        self.assertEqual(
            classify_page('TTDetailActivity', package='com.taobao.taobao')['category'],
            PAGE_NORMAL_DETAIL)
        # 滑块/安全验证
        v = classify_page('Ext2ContainerActivity', package='com.taobao.taobao')
        self.assertEqual(v['category'], PAGE_SECURITY_VERIFY)
        self.assertTrue(v['stop_required'])
        v2 = classify_page('ShopActivity', package='com.taobao.taobao', texts=('请拖动滑块完成安全验证',))
        self.assertEqual(v2['category'], PAGE_SECURITY_VERIFY)
        # 重新登录/认证（含 UserLoginActivity）
        r1 = classify_page('UserLoginActivity', package='com.taobao.taobao',
                           texts=('切换账号', '当前登录'))
        self.assertEqual(r1['category'], PAGE_RELOGIN_AUTH)
        self.assertFalse(r1['allow_ordinary_account_select'])
        # 含混“切换账号”缺少已认证会话证据 -> 阻断
        r2 = classify_page('ShopActivity', package='com.taobao.taobao', texts=('选择账号', '账号A'))
        self.assertEqual(r2['category'], PAGE_RELOGIN_AUTH)
        self.assertTrue(r2['stop_required'])
        # 已认证会话内普通选择器（同时具备非登录 Activity + 已登录证据 + 零登录/验证关键词）
        ok_sel = classify_page('AccountSwitchActivity', package='com.taobao.taobao',
                               texts=('切换账号', '当前登录', '退出登录'))
        self.assertEqual(ok_sel['category'], PAGE_ORDINARY_ACCOUNT_SELECTOR)
        self.assertTrue(ok_sel['allow_ordinary_account_select'])
        # 未知/非淘宝页面 -> fail-closed
        u1 = classify_page('MainActivity', package='com.android.launcher')
        self.assertEqual(u1['category'], PAGE_UNKNOWN)
        self.assertTrue(u1['stop_required'])
        u2 = classify_page('', package='com.taobao.taobao')
        self.assertEqual(u2['category'], PAGE_UNKNOWN)

    def test_ordinary_account_selector_boundary_and_local_config(self):
        class _StubDev:
            def __init__(self, short: str, ui_xml: str):
                self.short = short
                self.ui_xml = ui_xml
                self.taps: list[tuple[int, int]] = []

            def act_info(self):
                return {'package': 'com.taobao.taobao', 'short': self.short, 'intent': ''}

            def dump_ui(self, attempts=1):
                return parse_ui(self.ui_xml)

            def tap(self, x, y):
                self.taps.append((x, y))
                self.short = 'ShopActivity'

        xml_in_session = hierarchy(
            node_xml(text='切换账号', bounds=(40, 120, 400, 180)),
            node_xml(text='当前登录', bounds=(40, 220, 400, 280)),
            node_xml(text='owner_demo_slot', clickable=True, bounds=(40, 320, 600, 420)),
        )
        # 1) 无本机配置：立即阻断，零点击
        dev1 = _StubDev('AccountSwitchActivity', xml_in_session)
        gate1 = SafetyGate(dev1, target_account_label=None)
        with self.assertRaises(AccessBlocked):
            gate1.handle_ordinary_account_selector(dev1.act_info(), texts=('切换账号', '当前登录'))
        self.assertEqual(dev1.taps, [])
        self.assertTrue(gate1.blocked)

        # 2) UserLoginActivity 即使有本机配置也绝不允许自动点账号
        with tempfile.TemporaryDirectory(prefix='ecom138-cfg-') as td:
            cfg = Path(td) / 'account.json'
            cfg.write_text(json.dumps({'target_account_label': 'owner_demo_slot'}), encoding='utf-8')
            label = load_local_account_config(cfg)
            self.assertEqual(label, 'owner_demo_slot')
            dev2 = _StubDev('UserLoginActivity', xml_in_session)
            gate2 = SafetyGate(dev2, target_account_label=label)
            with self.assertRaises(AccessBlocked):
                gate2.handle_ordinary_account_selector(dev2.act_info(), texts=('切换账号', '当前登录'))
            self.assertEqual(dev2.taps, [])
            self.assertEqual(gate2.block_category, PAGE_RELOGIN_AUTH)

            # 3) 已认证会话内普通选择器 + 本机明确配置 + 唯一匹配 -> 允许一次正常点击，第二次阻断
            dev3 = _StubDev('AccountSwitchActivity', xml_in_session)
            gate3 = SafetyGate(dev3, target_account_label=label)
            res = gate3.handle_ordinary_account_selector(dev3.act_info(), texts=('切换账号', '当前登录'))
            self.assertTrue(res['selected'])
            self.assertEqual(len(dev3.taps), 1)
            with self.assertRaises(AccessBlocked):
                gate3.handle_ordinary_account_selector(
                    {'package': 'com.taobao.taobao', 'short': 'AccountSwitchActivity'},
                    texts=('切换账号', '当前登录'))
            self.assertEqual(len(dev3.taps), 1)

    def test_blocked_run_persists_scan_checkpoint_and_operator_notice(self):
        p1 = simple_product('950000000001', '龙牙战术软壳外套男防风', colors=('黑色',), sizes=('M',))
        p2 = simple_product('950000000002', '龙牙隐炽鹅绒羽绒服男保暖', colors=('黑色',), sizes=('M',))

        class _BlockOnSecondDetail(FakeDevice):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._detail_hits = 0

            def tap(self, x, y):
                if self.state == 'list':
                    self._detail_hits += 1
                    if self._detail_hits >= 2:
                        self._rec('tap', (x, y))
                        self.state = 'login_blocked'
                        return
                super().tap(x, y)

            def act_info(self):
                if self.state == 'login_blocked':
                    self._rec('act_info', 'UserLoginActivity')
                    return {'package': 'com.taobao.taobao',
                            'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                            'short': 'UserLoginActivity', 'intent': ''}
                return super().act_info()

        with tempfile.TemporaryDirectory(prefix='ecom138-blk-') as td:
            db_path = Path(td) / 'l1.sqlite'
            store = Store.connect(db_path)
            try:
                shop = FakeShop()
                cid = store.create_campaign('Issue138 Block Notice')
                store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                                  brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                                  seller_id=shop.seller_id)
                clock = FakeClock()
                dev = _BlockOnSecondDetail(shop, [p1, p2], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                summary = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(summary['status'], 'blocked_verify')
                self.assertEqual(summary['page_category'], PAGE_RELOGIN_AUTH)
                self.assertTrue(summary['needs_human_action'])
                self.assertEqual(r.gate.post_block_calls, 0)
                scan = store.get_list_scan(summary['scan_id'])
                self.assertEqual(scan['status'], 'in_progress')
                self.assertIn(PAGE_RELOGIN_AUTH, scan['stop_reason'])
                self.assertTrue(json.loads(scan['anchor_json']).get('screen_sig'))
                notice_path = Path(td) / 'operator_notice.json'
                self.assertTrue(notice_path.is_file())
                notice = json.loads(notice_path.read_text(encoding='utf-8'))
                self.assertTrue(notice['needs_human_action'])
                self.assertEqual(notice['page_category'], PAGE_RELOGIN_AUTH)
                self.assertEqual(notice['shop']['seller_id'], shop.seller_id)
                # status --json 包含进度与通知
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(['status', '--db', str(db_path), '--json'])
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertTrue(st['operator_notice']['needs_human_action'])
                self.assertEqual(st['progress']['verified_complete_valid'], 1)
                self.assertEqual(st['progress']['latest_scan']['status'], 'in_progress')
                self.assertIn(PAGE_RELOGIN_AUTH, st['progress']['latest_scan']['stop_reason'])
            finally:
                store.close()

    def test_graceful_stop_and_resume_no_duplicates_or_missed_items(self):
        products = [
            simple_product(f'95100000000{i}', f'龙牙测试战术夹克{i}号男防风', colors=('黑色',), sizes=('M',))
            for i in range(1, 5)
        ]
        with tempfile.TemporaryDirectory(prefix='ecom138-stop-') as td:
            db_path = Path(td) / 'l1.sqlite'
            stop_path = Path(td) / 'l1.stop'
            store = Store.connect(db_path)
            try:
                shop = FakeShop()
                cid = store.create_campaign('Issue138 Stop Resume')
                store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                                  brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                                  seller_id=shop.seller_id)
                clock = FakeClock()
                dev = FakeDevice(shop, products, clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r1 = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                            sleep_fn=lambda s: None, stop_file=stop_path)
                orig_process = r1._process_card

                def stop_after_one(*a, **kw):
                    out = orig_process(*a, **kw)
                    # 第1件完成后通过 stop CLI 写入优雅停止标记
                    cli.main(['stop', '--db', str(db_path), '--stop-file', str(stop_path)])
                    return out

                r1._process_card = stop_after_one  # type: ignore[method-assign]
                s1 = r1.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(s1['status'], 'paused_owner')
                self.assertEqual(s1['stop_code'], 'owner_stop')
                self.assertEqual(len(s1['items']), 1)
                self.assertFalse(stop_path.exists())
                self.assertEqual(store.list_running_runs(), [])

                # 原地续扫完成剩余 3 件，不重复观察第 1 件、不漏计
                r2 = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                            sleep_fn=lambda s: None, stop_file=stop_path)
                s2 = r2.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only', resume=True)
                self.assertEqual(s2['status'], 'completed_slice')
                self.assertEqual(s2['stop_code'], 'list_completed')
                self.assertEqual(s2['scan_id'], s1['scan_id'])
                obs_count = store.db.execute('SELECT COUNT(*) FROM product_observations').fetchone()[0]
                prod_count = store.db.execute("SELECT COUNT(*) FROM products WHERE identity_status='verified'").fetchone()[0]
                self.assertEqual(prod_count, 4)
                self.assertEqual(obs_count, 4)
            finally:
                store.close()

    def test_structured_price_semantics_and_readonly_csv_json_export(self):
        p_cond = simple_product('952000000001', '龙牙二代隐炽夹克鹅绒羽绒服男', colors=('黑色',), sizes=('M',))
        p_cond.detail_prices = ['店铺入会后￥1094优惠前￥1349']
        p_cond.discounts = ['限时立减250元']
        p_cond.sales = '已售 1000+'
        p_unk = simple_product('952000000002', '龙牙战术防风软壳外套测试缺价', colors=('黑色',), sizes=('M',))
        p_unk.detail_prices = ['优惠前￥999']
        p_unk.sales = '全网热销 500+'

        with tempfile.TemporaryDirectory(prefix='ecom138-exp-') as td:
            db_path = Path(td) / 'l1.sqlite'
            out_csv = Path(td) / 'handoff.csv'
            out_json = Path(td) / 'handoff.json'
            store = Store.connect(db_path)
            try:
                shop = FakeShop()
                cid = store.create_campaign('Issue138 Export')
                store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                                  brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                                  seller_id=shop.seller_id)
                clock = FakeClock()
                dev = FakeDevice(shop, [p_cond, p_unk], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
            finally:
                store.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['export', '--db', str(db_path), '--campaign', str(cid),
                               '--out-csv', str(out_csv), '--out-json', str(out_json)])
            self.assertEqual(rc, 0)
            meta = json.loads(buf.getvalue())
            self.assertEqual(meta['row_count'], 2)
            self.assertTrue(meta['out_csv_sha256'])
            self.assertTrue(meta['out_json_sha256'])
            data = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(data['progress']['verified_complete_valid'], 1)
            self.assertEqual(data['progress']['verified_missing_fields'], 1)
            self.assertEqual(data['progress']['conditional_price_products'], 1)
            by_id = {row['item_id']: row for row in data['rows']}
            self.assertEqual(by_id['952000000001']['display_price_status'], 'conditional')
            self.assertTrue(by_id['952000000001']['is_conditional_price'])
            self.assertTrue(by_id['952000000001']['display_price_not_transaction_price'])
            self.assertEqual(by_id['952000000001']['display_price_cents'], 109400)
            self.assertEqual(by_id['952000000001']['sales_scope'], 'sold_label')
            # 未知价格保持 None/空串，不混淆为 0
            self.assertIsNone(by_id['952000000002']['display_price_cents'])
            self.assertEqual(by_id['952000000002']['display_price_status'], 'unknown')
            self.assertEqual(by_id['952000000002']['sales_scope'], 'platform_hot_label')
            with out_csv.open('r', encoding='utf-8-sig', newline='') as f:
                csv_rows = list(csv.DictReader(f))
            self.assertEqual(len(csv_rows), 2)
            csv_by_id = {row['item_id']: row for row in csv_rows}
            self.assertEqual(csv_by_id['952000000002']['display_price_cents'], '')
            self.assertEqual(csv_by_id['952000000001']['is_conditional_price'], 'True')


if __name__ == '__main__':
    unittest.main()
