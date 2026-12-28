"""Issue #141 定向修复端到端回归测试（收口 #138 独立验收 P1/P2/P3 全部缺陷）。

覆盖：
1. [P1] 经 Runner.run() 真实运行主循环触发 classify_page() 与 handle_ordinary_account_selector()：
   - unknown_page（非淘宝包名、空 Activity、未识别淘宝 Activity）确定性 fail-closed 拦截，零盲点；
   - 含混账号选择页（缺少已认证会话证明）即使配置本机账号也必须阻断，零点击；
   - ordinary_account_selector 无本机配置阻断、有本机配置且唯一匹配允许单次正常选择并继续采集、二次出现阻断；
   - UserLoginActivity 即使有本机配置也绝不自动点击。
2. [P2] record_json 写入真实 SHA-256 与 byte_size；research export CSV/JSON 每行含可复核非空
   evidence_sha256；兼容旧库空 sha256 只读计算与 verify。
3. [P3] _check_stop_requested() 覆盖 l1_list 与 direct_items 模式；AccessBlocked 的 blocked_page
   证据写入真实触发阻断的 activity_short 且 summary['scan_status'] 与 list_scans.status 一致；
   export_handoff_rows() 对条件价同时保留条件价前提标签（如“店铺入会后”）与优惠条件。
"""
from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from ocr import OcrLine, OcrResult
from ui import hierarchy, node_xml, parse_ui

from research import cli, util
from research.device import (
    PAGE_RELOGIN_AUTH,
    PAGE_UNKNOWN,
    load_local_account_config,
)
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeShop
from tests.test_research_runner import simple_product


def _make_store_and_shop(db_path: Path | str = ':memory:'):
    store = Store.connect(db_path)
    shop = FakeShop()
    cid = store.create_campaign('Issue141 回归')
    store.upsert_shop(
        0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
        brand_policy=shop.brand_policy, shop_id=shop.shop_id, seller_id=shop.seller_id,
    )
    return store, cid, shop


class TestIssue141P1RuntimePageClassification(unittest.TestCase):
    def test_runner_blocks_unknown_page_non_taobao_empty_and_unrecognized_activity(self):
        cases = [
            ('non_taobao', {'package': 'com.android.launcher', 'activity': 'com.android.launcher.MainActivity',
                            'short': 'MainActivity', 'intent': ''}, 'MainActivity'),
            ('empty_activity', {'package': 'com.taobao.taobao', 'activity': '',
                                'short': '', 'intent': ''}, ''),
            ('unrecognized_taobao', {'package': 'com.taobao.taobao',
                                     'activity': 'com.taobao.taobao.UnknownPopupActivity',
                                     'short': 'UnknownPopupActivity', 'intent': ''}, 'UnknownPopupActivity'),
        ]
        for label, fake_info, expected_short in cases:
            with self.subTest(case=label):
                p = simple_product('961000000001', '龙牙未知页拦截测试外套', colors=('黑色',), sizes=('M',))

                class _UnknownDevice(FakeDevice):
                    def act_info(self):
                        self._rec('act_info', fake_info['short'])
                        return dict(fake_info)

                with tempfile.TemporaryDirectory(prefix=f'ecom141-unk-{label}-') as td:
                    store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
                    try:
                        clock = FakeClock()
                        dev = _UnknownDevice(shop, [p], clock=clock)
                        ev = EvidenceStore(store, Path(td) / 'ev')
                        r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                        summary = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                        self.assertEqual(summary['status'], 'blocked_verify')
                        self.assertEqual(summary['run_status'], 'blocked_verify')
                        self.assertEqual(summary['page_category'], PAGE_UNKNOWN)
                        self.assertTrue(r.gate.blocked)
                        self.assertEqual(r.gate.post_block_calls, 0)
                        call_names = [c[0] for c in dev.calls]
                        self.assertNotIn('start_url', call_names)
                        self.assertNotIn('tap', call_names)
                        self.assertNotIn('swipe', call_names)
                        ev_row = store.get_evidence(summary['blocked_evidence_id'])
                        payload = json.loads(ev_row['payload_json'])
                        self.assertEqual(payload['page_category'], PAGE_UNKNOWN)
                        self.assertEqual(payload['activity_short'], expected_short)
                    finally:
                        store.close()

    def test_runner_blocks_ambiguous_account_selector_even_with_local_config(self):
        p = simple_product('961000000002', '龙牙含混账号页拦截外套', colors=('黑色',), sizes=('M',))

        class _AmbiguousSelectorDevice(FakeDevice):
            def capture_ocr(self):
                self._rec('capture_ocr', 'ambiguous_selector')
                return OcrResult(1080, 2400, [
                    OcrLine('选择账号', 100, 300, 300, 50),
                    OcrLine('owner_demo_slot', 100, 420, 400, 50),
                ])

        with tempfile.TemporaryDirectory(prefix='ecom141-amb-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _AmbiguousSelectorDevice(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label='owner_demo_slot')
                summary = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(summary['status'], 'blocked_verify')
                self.assertEqual(summary['page_category'], PAGE_RELOGIN_AUTH)
                self.assertTrue(r.gate.blocked)
                self.assertEqual(r.gate.post_block_calls, 0)
                self.assertEqual(r.gate.ordinary_account_selects, 0)
                self.assertFalse(any(c[0] == 'tap' for c in dev.calls))
            finally:
                store.close()

    def test_runner_ordinary_account_selector_without_and_with_local_config(self):
        p = simple_product('961000000003', '龙牙普通账号选择门禁外套', colors=('黑色',), sizes=('M',))
        selector_xml = hierarchy(
            node_xml(text='切换账号', bounds=(40, 120, 400, 180)),
            node_xml(text='当前登录', bounds=(40, 220, 400, 280)),
            node_xml(text='owner_demo_slot', clickable=True, bounds=(40, 320, 600, 420)),
        )

        class _InSessionAccountSwitchDevice(FakeDevice):
            def __init__(self, *a, trigger_twice: bool = False, **kw):
                super().__init__(*a, **kw)
                self.in_selector = True
                self.trigger_twice = trigger_twice
                self.selector_taps = 0

            def act_info(self):
                if self.in_selector:
                    self._rec('act_info', 'AccountSwitchActivity')
                    return {'package': 'com.taobao.taobao',
                            'activity': 'com.taobao.taobao.AccountSwitchActivity',
                            'short': 'AccountSwitchActivity', 'intent': ''}
                return super().act_info()

            def dump_ui(self, attempts=1):
                if self.in_selector:
                    self._rec('dump_ui', 'AccountSwitchActivity')
                    return parse_ui(selector_xml)
                return super().dump_ui()

            def tap(self, x, y):
                if self.in_selector:
                    self._rec('tap', f'selector:{x},{y}')
                    if 40 <= x <= 600 and 320 <= y <= 420:
                        self.selector_taps += 1
                        self.in_selector = False
                        self.state = 'shop'
                    return
                super().tap(x, y)

            def back(self):
                super().back()
                if self.trigger_twice and self.selector_taps == 1:
                    self.in_selector = True

        # 1) 无本机配置：Runner.run() 在 preflight 即阻断，零点击、零 start_url
        with tempfile.TemporaryDirectory(prefix='ecom141-sel-nocfg-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _InSessionAccountSwitchDevice(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label=None)
                s1 = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s1['status'], 'blocked_verify')
                self.assertEqual(s1['page_category'], PAGE_RELOGIN_AUTH)
                self.assertEqual(dev.selector_taps, 0)
                self.assertFalse(any(c[0] in ('tap', 'start_url') for c in dev.calls))
                self.assertEqual(r.gate.post_block_calls, 0)
            finally:
                store.close()

        # 2) 有本机配置：Runner.run() 真实调用 handle_ordinary_account_selector 单次点击后完成采集
        with tempfile.TemporaryDirectory(prefix='ecom141-sel-cfg-') as td:
            cfg = Path(td) / 'account.json'
            cfg.write_text(json.dumps({'target_account_label': 'owner_demo_slot'}), encoding='utf-8')
            label = load_local_account_config(cfg)
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _InSessionAccountSwitchDevice(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label=label)
                s2 = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s2['status'], 'completed_slice')
                self.assertEqual(dev.selector_taps, 1)
                self.assertEqual(r.gate.ordinary_account_selects, 1)
                self.assertEqual(len(s2['items']), 1)
                self.assertEqual(s2['items'][0]['item_id'], '961000000003')
                ev_kinds = [row['kind'] for row in store.db.execute('SELECT kind FROM run_events')]
                self.assertIn('ordinary_account_select', ev_kinds)
            finally:
                store.close()

        # 3) 同一轮内第二次出现普通账号选择页 -> 超 1 次上限，立即阻断，零第二次点击
        with tempfile.TemporaryDirectory(prefix='ecom141-sel-twice-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _InSessionAccountSwitchDevice(shop, [p], clock=clock, trigger_twice=True)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label='owner_demo_slot')
                s3 = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s3['status'], 'blocked_verify')
                self.assertEqual(dev.selector_taps, 1)
                self.assertEqual(r.gate.ordinary_account_selects, 1)
                self.assertEqual(r.gate.post_block_calls, 0)
            finally:
                store.close()

    def test_runner_ordinary_account_selector_overlay_on_shop_activity_via_ocr(self):
        """ShopActivity 上 OCR 检测到强正面普通账号选择弹层时，运行主循环通过 _check_ocr_page 触发门禁。"""
        p = simple_product('961000000005', '龙牙店铺弹层普通账号选择外套', colors=('黑色',), sizes=('M',))
        overlay_xml = hierarchy(
            node_xml(text='切换账号', bounds=(40, 120, 400, 180)),
            node_xml(text='当前登录', bounds=(40, 220, 400, 280)),
            node_xml(text='owner_demo_slot', clickable=True, bounds=(40, 320, 600, 420)),
        )

        class _ShopOverlaySelectorDevice(FakeDevice):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.overlay_active = True
                self.overlay_taps = 0

            def capture_ocr(self):
                if self.overlay_active:
                    self._rec('capture_ocr', 'shop_ordinary_selector_overlay')
                    return OcrResult(1080, 2400, [
                        OcrLine('切换账号', 40, 120, 360, 60),
                        OcrLine('当前登录', 40, 220, 360, 60),
                        OcrLine('owner_demo_slot', 40, 320, 560, 100),
                    ])
                return super().capture_ocr()

            def dump_ui(self, attempts=1):
                if self.overlay_active:
                    self._rec('dump_ui', 'shop_ordinary_selector_overlay')
                    return parse_ui(overlay_xml)
                return super().dump_ui()

            def tap(self, x, y):
                if self.overlay_active:
                    self._rec('tap', f'overlay_selector:{x},{y}')
                    if 40 <= x <= 600 and 320 <= y <= 420:
                        self.overlay_taps += 1
                        self.overlay_active = False
                    return
                super().tap(x, y)

        with tempfile.TemporaryDirectory(prefix='ecom141-sel-ov-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _ShopOverlaySelectorDevice(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label='owner_demo_slot')
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(dev.overlay_taps, 1)
                self.assertEqual(r.gate.ordinary_account_selects, 1)
                self.assertEqual(len(s['items']), 1)
                self.assertEqual(s['items'][0]['item_id'], '961000000005')
            finally:
                store.close()

    def test_runner_never_clicks_user_login_activity_even_with_local_config(self):
        p = simple_product('961000000004', '龙牙登录页禁点外套', colors=('黑色',), sizes=('M',))

        class _LoginEvenWithConfig(FakeDevice):
            def act_info(self):
                self._rec('act_info', 'UserLoginActivity')
                return {'package': 'com.taobao.taobao',
                        'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                        'short': 'UserLoginActivity', 'intent': ''}

        with tempfile.TemporaryDirectory(prefix='ecom141-login-cfg-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _LoginEvenWithConfig(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, target_account_label='owner_demo_slot')
                summary = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(summary['status'], 'blocked_verify')
                self.assertEqual(summary['page_category'], PAGE_RELOGIN_AUTH)
                self.assertEqual(r.gate.ordinary_account_selects, 0)
                self.assertFalse(any(c[0] in ('tap', 'dump_ui', 'start_url') for c in dev.calls))
            finally:
                store.close()


class TestIssue141P2AndP3Fixes(unittest.TestCase):
    def test_p2_json_evidence_sha256_and_p3_conditional_price_conditions_export(self):
        p_cond = simple_product('962000000001', '龙牙二代隐炽鹅绒羽绒服男', colors=('黑色',), sizes=('M',))
        p_cond.detail_prices = ['店铺入会后￥1094优惠前￥1349']
        p_cond.discounts = ['限时立减250元']
        p_cond.sales = '已售 1000+'
        p_norm = simple_product('962000000002', '龙牙战术软壳外套普通价', colors=('黑色',), sizes=('M',))
        p_norm.detail_prices = ['优惠后￥599优惠前￥699']
        p_norm.discounts = ['官方立减100元']
        p_norm.sales = '已售 500+'

        with tempfile.TemporaryDirectory(prefix='ecom141-p2-') as td:
            db_path = Path(td) / 'l1.sqlite'
            ev_dir = Path(td) / 'ev'
            out_csv = Path(td) / 'handoff.csv'
            out_json = Path(td) / 'handoff.json'
            store, cid, shop = _make_store_and_shop(db_path)
            try:
                clock = FakeClock()
                dev = FakeDevice(shop, [p_cond, p_norm], clock=clock)
                ev = EvidenceStore(store, ev_dir)
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                # 1) raw_evidence 中每条 JSON 证据均写入真实 sha256 与 byte_size
                for row in store.list_evidence():
                    if not row['file_path']:
                        expected = util.sha256_text(row['payload_json'])
                        self.assertEqual(row['sha256'], expected)
                        self.assertGreater(row['byte_size'], 0)
                # 2) verify_store 校验通过
                self.assertEqual(cli.verify_store(store, ev), [])
            finally:
                store.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['export', '--db', str(db_path), '--campaign', str(cid),
                               '--out-csv', str(out_csv), '--out-json', str(out_json)])
            self.assertEqual(rc, 0)
            data = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(len(data['rows']), 2)
            by_id = {row['item_id']: row for row in data['rows']}
            # P2: JSON 与 CSV 每行均含非空且与数据库 payload_json 一致的 evidence_sha256
            store2 = Store.connect(db_path)
            try:
                for item_id, row in by_id.items():
                    self.assertEqual(len(row['evidence_sha256']), 64, msg=f'item {item_id} missing sha256')
                    ev_row = store2.get_evidence(int(row['evidence_id']))
                    self.assertEqual(row['evidence_sha256'], util.sha256_text(ev_row['payload_json']))
            finally:
                store2.close()
            # P3-c: 条件价同时保留“店铺入会后”与“限时立减250元”
            self.assertIn('店铺入会后', by_id['962000000001']['price_conditions'])
            self.assertIn('限时立减250元', by_id['962000000001']['price_conditions'])
            self.assertEqual(by_id['962000000002']['price_conditions'], ['官方立减100元'])
            with out_csv.open('r', encoding='utf-8-sig', newline='') as f:
                csv_rows = list(csv.DictReader(f))
            self.assertEqual(len(csv_rows), 2)
            csv_by_id = {r['item_id']: r for r in csv_rows}
            for item_id, crow in csv_by_id.items():
                self.assertEqual(crow['evidence_sha256'], by_id[item_id]['evidence_sha256'])
            self.assertIn('店铺入会后', json.loads(csv_by_id['962000000001']['price_conditions_json']))
            self.assertIn('限时立减250元', json.loads(csv_by_id['962000000001']['price_conditions_json']))

    def test_p2_export_readonly_computes_sha256_for_legacy_empty_sha_rows(self):
        """兼容旧库（如 data/issue138）：raw_evidence.sha256 为空时 export 仍只读算出可复核哈希且 verify 通过。"""
        with tempfile.TemporaryDirectory(prefix='ecom141-legacy-') as td:
            db_path = Path(td) / 'legacy.sqlite'
            ev_dir = Path(td) / 'ev'
            store, cid, shop = _make_store_and_shop(db_path)
            try:
                shop_row = store.get_shop(0)
                run_id = store.create_run(cid, shop_row['id'])
                ev_id = store.insert_evidence(
                    kind='detail_xml_whitelist', source='detail_ui_intent',
                    campaign_id=cid, run_id=run_id, shop_id=shop_row['id'], product_id=None,
                    payload={'item_id': '962000000099'}, collected_at=util.now_iso(),
                    file_path='', sha256='', byte_size=0,
                )
                prod_id = store.upsert_product(
                    shop_row['id'], item_id='962000000099', seller_id=shop.seller_id,
                    identity_status='verified', brand_state='target',
                    title_display='龙牙旧库兼容商品',
                    title_source='detail_ui', title_quality='complete',
                )
                store.record_product_observation(
                    product_id=prod_id, campaign_id=cid, run_id=run_id,
                    identity_status='verified', brand_state='target',
                    fields={'title_full': '龙牙旧库兼容商品', 'display_price_cents': 39900,
                            'display_price_label': '优惠后', 'display_price_status': 'ok',
                            'sales_raw': '已售 100+', 'sales_scope': 'sold_label'},
                    evidence_id=ev_id,
                )
                ev_store = EvidenceStore(store, ev_dir)
                from research.evidence import make_region_png
                ev_store.record_region_screenshot(
                    'screenshot_title', make_region_png(120, 40),
                    region={'x1': 0, 'y1': 0, 'x2': 120, 'y2': 40},
                    source='detail_title_region', campaign_id=cid, run_id=run_id,
                    shop_id=shop_row['id'], product_id=prod_id,
                )
                self.assertEqual(cli.verify_store(store, ev_store), [])
                rows = store.export_handoff_rows(campaign_id=cid)
                self.assertEqual(len(rows), 1)
                expected = util.sha256_text(store.get_evidence(ev_id)['payload_json'])
                self.assertEqual(rows[0]['evidence_sha256'], expected)
            finally:
                store.close()

    def test_p3_graceful_stop_in_list_only_and_direct_modes(self):
        products = [
            simple_product(f'96300000000{i}', f'龙牙全模式停止测试{i}', colors=('黑色',), sizes=('M',))
            for i in range(1, 5)
        ]
        # 1) l1_list 模式
        with tempfile.TemporaryDirectory(prefix='ecom141-stop-list-') as td:
            db_path = Path(td) / 'list.sqlite'
            stop_path = Path(td) / 'list.stop'
            store, cid, shop = _make_store_and_shop(db_path)
            try:
                clock = FakeClock()
                dev = FakeDevice(shop, products, per_screen=2, clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, stop_file=stop_path)
                orig_persist = r._persist_list_screen

                def stop_after_first_screen(*a, **kw):
                    anchor = orig_persist(*a, **kw)
                    cli.main(['stop', '--db', str(db_path), '--stop-file', str(stop_path)])
                    return anchor

                r._persist_list_screen = stop_after_first_screen  # type: ignore[method-assign]
                s = r.run(cid, 0, max_screens=10, max_seconds=600, mode='l1_list')
                self.assertEqual(s['status'], 'paused_owner')
                self.assertEqual(s['run_status'], 'paused_owner')
                self.assertEqual(s['stop_code'], 'owner_stop')
                self.assertEqual(s['scan_status'], 'paused_owner')
                self.assertFalse(stop_path.exists())
                self.assertEqual(store.list_running_runs(), [])
                scan = store.get_list_scan(s['scan_id'])
                self.assertEqual(scan['status'], 'paused_owner')
                self.assertEqual(scan['screens'], 1)
                self.assertTrue(json.loads(scan['anchor_json']).get('screen_sig'))
            finally:
                store.close()

        # 2) direct_items 模式
        with tempfile.TemporaryDirectory(prefix='ecom141-stop-direct-') as td:
            db_path = Path(td) / 'direct.sqlite'
            stop_path = Path(td) / 'direct.stop'
            store, cid, shop = _make_store_and_shop(db_path)
            try:
                clock = FakeClock()
                dev = FakeDevice(shop, products, clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=lambda s: None, stop_file=stop_path)
                orig_process = r._process_card

                def stop_after_first_direct(*a, **kw):
                    out = orig_process(*a, **kw)
                    cli.main(['stop', '--db', str(db_path), '--stop-file', str(stop_path)])
                    return out

                r._process_card = stop_after_first_direct  # type: ignore[method-assign]
                s = r.run(cid, 0, max_products=4, max_seconds=600, mode='l1_only',
                          direct_items=[p.item_id for p in products])
                self.assertEqual(s['status'], 'paused_owner')
                self.assertEqual(s['run_status'], 'paused_owner')
                self.assertEqual(s['stop_code'], 'owner_stop')
                self.assertEqual(len(s['items']), 1)
                self.assertFalse(stop_path.exists())
                self.assertEqual(store.list_running_runs(), [])
            finally:
                store.close()

    def test_p3_blocked_evidence_records_real_activity_and_matches_scan_status(self):
        p1 = simple_product('964000000001', '龙牙阻断证据测试商品1', colors=('黑色',), sizes=('M',))
        p2 = simple_product('964000000002', '龙牙阻断证据测试商品2', colors=('黑色',), sizes=('M',))

        class _LoginAfterReturnDevice(FakeDevice):
            def back(self):
                was_detail = self.state == 'detail' and not self.panel_open
                super().back()
                if was_detail and self.detail_enters >= 1:
                    self.state = 'login_after_return'

            def act_info(self):
                if self.state == 'login_after_return':
                    self._rec('act_info', 'UserLoginActivity')
                    return {'package': 'com.taobao.taobao',
                            'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                            'short': 'UserLoginActivity', 'intent': ''}
                return super().act_info()

        with tempfile.TemporaryDirectory(prefix='ecom141-blkact-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _LoginAfterReturnDevice(shop, [p1, p2], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                summary = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(summary['status'], 'blocked_verify')
                self.assertEqual(summary['run_status'], 'blocked_verify')
                scan = store.get_list_scan(summary['scan_id'])
                # summary['scan_status'] 与 list_scans.status 严格一致（均为 in_progress）
                self.assertEqual(scan['status'], 'in_progress')
                self.assertEqual(summary['scan_status'], scan['status'])
                # blocked_page 证据记录真实触发阻断的 UserLoginActivity，而非残留的 TTDetailActivity
                ev_row = store.get_evidence(summary['blocked_evidence_id'])
                payload = json.loads(ev_row['payload_json'])
                self.assertEqual(payload['activity_short'], 'UserLoginActivity')
                self.assertEqual(payload['page_category'], PAGE_RELOGIN_AUTH)
                self.assertEqual(r.gate.post_block_calls, 0)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
