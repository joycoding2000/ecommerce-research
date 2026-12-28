"""Issue #147 定向回归测试：可信目标店铺列表复用、固定访问间隔、返回就绪与设备去重、真机锚点恢复与二停结算。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ocr import OcrLine, OcrResult

from research import cli, parsing, util
from research.device import PAGE_RELOGIN_AUTH
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeShop
from tests.test_research_runner import simple_product


def _make_store_and_shop(db_path: Path | str = ':memory:', *, with_ids: bool = True):
    store = Store.connect(db_path)
    shop = FakeShop()
    cid = store.create_campaign('Issue147 回归')
    store.upsert_shop(
        0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
        brand_policy=shop.brand_policy,
        shop_id=shop.shop_id if with_ids else '',
        seller_id=shop.seller_id if with_ids else '',
    )
    return store, cid, shop


class _PreflightOcrFakeDevice(FakeDevice):
    """模拟真机 AdbDevice.preflight_check() 同时产出只读 OCR，支持自定义起始列表状态/搜索框轮播词/其他店铺。"""

    def __init__(self, *a, start_state: str = 'list', override_shop_id: str | None = None,
                 override_seller_id: str | None = None, hide_shop_name_on_list: bool = True,
                 search_placeholder: str = 'p棉棉裤', **kw):
        super().__init__(*a, **kw)
        self.state = start_state
        self._override_shop_id = override_shop_id
        self._override_seller_id = override_seller_id
        self._hide_shop_name_on_list = hide_shop_name_on_list
        self.search_placeholder = search_placeholder
        self._last_preflight_ocr = None
        self._navigated_to_target = False

    def start_url(self, url: str) -> None:
        self._navigated_to_target = True
        super().start_url(url)

    def preflight_check(self) -> dict:
        self._last_preflight_ocr = None
        info = super().preflight_check()
        self._last_preflight_ocr = self.capture_ocr()
        return info

    def act_info(self) -> dict:
        info = super().act_info()
        if (self.state in ('shop', 'list') and not self._navigated_to_target
                and (self._override_shop_id is not None or self._override_seller_id is not None)):
            sid = self._override_shop_id if self._override_shop_id is not None else self.shop.shop_id
            sel = self._override_seller_id if self._override_seller_id is not None else self.shop.seller_id
            info['intent'] = (f'Intent {{ cmp=com.taobao.taobao/.shop.ShopActivity (has extras) }} '
                              f'shopId={sid} sellerId={sel}')
        return info

    def capture_ocr(self):
        res = super().capture_ocr()
        if self.state == 'list':
            lines = list(res.lines)
            if self._hide_shop_name_on_list:
                lines = [ln for ln in lines if util.norm_label(self.shop.name) not in util.norm_label(ln.text)]
            lines.insert(0, OcrLine(self.search_placeholder, 256, 145, 220, 40))
            return OcrResult(res.width, res.height, lines)
        return res


class TestIssue147StabilityAndResume(unittest.TestCase):
    def test_a1_reuse_trusted_target_shop_list_skips_start_url_and_persists_evidence(self):
        products = [
            simple_product('970000000001', '龙牙二代隐炽鹅绒羽绒服男防风', colors=('黑色',), sizes=('M',)),
            simple_product('970000000002', '龙牙二代隐冬战术连帽羽绒服男', colors=('黑色',), sizes=('M',)),
        ]
        with tempfile.TemporaryDirectory(prefix='ecom147-reuse-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite', with_ids=True)
            try:
                clock = FakeClock()
                dev = _PreflightOcrFakeDevice(shop, products, clock=clock, start_state='list',
                                              hide_shop_name_on_list=True)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(s['stop_code'], 'list_completed')
                self.assertEqual(len(s['items']), 2)
                self.assertEqual(sum(1 for c in dev.calls if c[0] == 'start_url'), 0)
                self.assertEqual(s['counters'].get('shop_context_reused'), 1)
                self.assertEqual(s['counters'].get('tap_all_items', 0), 0)
                shop_row = store.get_shop(0)
                self.assertTrue(shop_row['verified'])
                self.assertEqual(shop_row['verify_level'], 'intent_id_and_list_context')
                shop_evs = store.list_evidence(campaign_id=cid, kind='shop_identity')
                self.assertEqual(len(shop_evs), 1)
                self.assertEqual(cli.verify_store(store, ev), [])
            finally:
                store.close()

    def test_a2_wrong_shop_or_unconfigured_ids_never_skip_verification(self):
        p = simple_product('970000000003', '龙牙战术软壳外套核验不跳过', colors=('黑色',), sizes=('M',))
        # 1) 当前在前台的店铺 shop_id/seller_id 与目标不一致 -> 拒绝复用，必须走 start_url + 核验
        with tempfile.TemporaryDirectory(prefix='ecom147-wrongshop-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite', with_ids=True)
            try:
                clock = FakeClock()
                dev = _PreflightOcrFakeDevice(shop, [p], clock=clock, start_state='list',
                                              override_shop_id='999999', override_seller_id='888888')
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(sum(1 for c in dev.calls if c[0] == 'start_url'), 1)
                self.assertEqual(s['counters'].get('shop_context_reused', 0), 0)
            finally:
                store.close()

        # 2) 配置未给出 shop_id/seller_id 且列表页折叠了店铺名 -> 拒绝跳过核验，走 start_url + _verify_shop
        with tempfile.TemporaryDirectory(prefix='ecom147-noid-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite', with_ids=False)
            try:
                clock = FakeClock()
                dev = _PreflightOcrFakeDevice(shop, [p], clock=clock, start_state='list',
                                              hide_shop_name_on_list=True)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(sum(1 for c in dev.calls if c[0] == 'start_url'), 1)
                self.assertEqual(s['counters'].get('shop_context_reused', 0), 0)
            finally:
                store.close()

    def test_b1_fixed_item_interval_waits_between_items_and_honors_stop(self):
        products = [
            simple_product(f'97100000000{i}', f'龙牙访问间隔测试夹克{i}号', colors=('黑色',), sizes=('M',))
            for i in range(1, 4)
        ]
        with tempfile.TemporaryDirectory(prefix='ecom147-interval-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = FakeDevice(shop, products, clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                with self.assertRaises(ValueError):
                    Runner(store, ev, dev, item_interval_seconds=-1.0)
                sleeps: list[float] = []

                def rec_sleep(sec: float):
                    sleeps.append(round(sec, 3))
                    clock.advance(sec)

                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=rec_sleep, item_interval_seconds=1.2)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(len(s['items']), 3)
                # 3 件商品之间仅等待 2 次（第 1 件前不等、第 3 件后不等）
                self.assertEqual(s['counters'].get('item_interval_waits'), 2)
                self.assertGreaterEqual(s['timing'].get('page_wait', 0), 2400)
            finally:
                store.close()

        # 间隔等待期间收到 stop_file 立即优雅停止，不进入下一件
        with tempfile.TemporaryDirectory(prefix='ecom147-interval-stop-') as td:
            db_path = Path(td) / 'l1.sqlite'
            stop_path = Path(td) / 'l1.stop'
            store, cid, shop = _make_store_and_shop(db_path)
            try:
                clock = FakeClock()
                dev = FakeDevice(shop, products, clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')

                def stop_mid_sleep(sec: float):
                    clock.advance(sec)
                    if dev.detail_enters >= 1 and not stop_path.exists():
                        stop_path.write_text('{"reason":"mid_interval"}', encoding='utf-8')

                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                           sleep_fn=stop_mid_sleep, stop_file=stop_path, item_interval_seconds=3.0)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'paused_owner')
                self.assertEqual(s['stop_code'], 'owner_stop')
                self.assertEqual(len(s['items']), 1)
                self.assertEqual(dev.detail_enters, 1)
            finally:
                store.close()

    def test_b2_c1_return_to_list_waits_for_shop_activity_without_double_back(self):
        p = simple_product('972000000001', '龙牙返回就绪不双按返回测试外套', colors=('黑色',), sizes=('M',))

        class _SlowBackDevice(FakeDevice):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.pending_back_ticks = 0
                self.back_count = 0

            def back(self):
                self._rec('back', self.state)
                self.back_count += 1
                if self.state == 'detail':
                    # 模拟返回动画延迟：前 2 次 act_info 仍显示 TTDetailActivity，第 3 次才切回 list
                    self.pending_back_ticks = 2
                    return
                super().back()

            def act_info(self):
                if self.pending_back_ticks > 0:
                    self.pending_back_ticks -= 1
                    if self.pending_back_ticks == 0:
                        self.state = 'list'
                        self.current = None
                return super().act_info()

        with tempfile.TemporaryDirectory(prefix='ecom147-back-') as td:
            store, cid, shop = _make_store_and_shop(Path(td) / 'l1.sqlite')
            try:
                clock = FakeClock()
                dev = _SlowBackDevice(shop, [p], clock=clock)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso, sleep_fn=lambda s: None)
                s = r.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(s['status'], 'completed_slice')
                self.assertEqual(len(s['items']), 1)
                # 只按一次 back，不会因为 TTDetailActivity 仍在过渡而双按 back
                self.assertEqual(dev.back_count, 1)
            finally:
                store.close()

    def test_d1_stop_resume_with_rotating_search_placeholder_and_second_stop_settlement(self):
        products = [
            simple_product(f'97300000000{i}', f'龙牙断点锚点恢复测试羽绒服{i}号', colors=('黑色',), sizes=('M',))
            for i in range(1, 5)
        ]
        with tempfile.TemporaryDirectory(prefix='ecom147-resume-') as td:
            db_path = Path(td) / 'l1.sqlite'
            stop_path = Path(td) / 'l1.stop'
            store, cid, shop = _make_store_and_shop(db_path, with_ids=True)
            try:
                clock = FakeClock()
                dev = _PreflightOcrFakeDevice(shop, products, clock=clock, start_state='list',
                                              hide_shop_name_on_list=True,
                                              search_placeholder='p棉棉裤')
                ev = EvidenceStore(store, Path(td) / 'ev')

                # Run 1: 第 1 件后主动优雅停止
                r1 = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                            sleep_fn=lambda s: None, stop_file=stop_path)
                orig_proc1 = r1._process_card

                def stop_after_1(*a, **kw):
                    out = orig_proc1(*a, **kw)
                    cli.main(['stop', '--db', str(db_path), '--stop-file', str(stop_path)])
                    return out

                r1._process_card = stop_after_1  # type: ignore[method-assign]
                s1 = r1.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(s1['status'], 'paused_owner')
                self.assertEqual(len(s1['items']), 1)
                scan1 = store.get_list_scan(s1['scan_id'])
                self.assertEqual(scan1['status'], 'paused_owner')
                self.assertIsNotNone(scan1['finished_at'])

                # 模拟淘宝搜索框占位词轮播（屏幕未滚、卡片未变，但原始 screen_sig 改变）
                dev.search_placeholder = '寒锋软壳裤'

                # Run 2: 原地续扫同一 scan，第 2 件完成后再次主动停止，验证 finished_at 已清空且二停正确落库
                r2 = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                            sleep_fn=lambda s: None, stop_file=stop_path)
                orig_proc2 = r2._process_card

                def stop_after_2(*a, **kw):
                    out = orig_proc2(*a, **kw)
                    cli.main(['stop', '--db', str(db_path), '--stop-file', str(stop_path)])
                    return out

                r2._process_card = stop_after_2  # type: ignore[method-assign]
                s2 = r2.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only', resume=True)
                self.assertEqual(s2['status'], 'paused_owner')
                self.assertEqual(s2['scan_id'], s1['scan_id'])
                self.assertEqual(s2['counters'].get('scan_resumed_in_place'), 1)
                self.assertEqual(len(s2['items']), 1)
                self.assertEqual(s2['items'][0]['item_id'], '973000000002')
                self.assertEqual(sum(1 for c in dev.calls if c[0] == 'start_url'), 0)
                scan2 = store.get_list_scan(s1['scan_id'])
                self.assertEqual(scan2['status'], 'paused_owner')
                self.assertIsNotNone(scan2['finished_at'])

                # Run 3: 再次轮播占位词后原地续扫完成剩余 2 件（跨屏），零重复、零漏计
                dev.search_placeholder = '轻量化棉外套'
                r3 = Runner(store, ev, dev, clock=clock, now_fn=util.now_iso,
                            sleep_fn=lambda s: None, stop_file=stop_path)
                s3 = r3.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only', resume=True)
                self.assertEqual(s3['status'], 'completed_slice')
                self.assertEqual(s3['stop_code'], 'list_completed')
                self.assertEqual(s3['scan_id'], s1['scan_id'])
                self.assertEqual(s3['counters'].get('scan_resumed_in_place'), 1)
                self.assertEqual(store.list_running_runs(), [])
                obs_n = store.db.execute('SELECT COUNT(*) FROM product_observations').fetchone()[0]
                prod_n = store.db.execute("SELECT COUNT(*) FROM products WHERE identity_status='verified'").fetchone()[0]
                self.assertEqual(prod_n, 4)
                self.assertEqual(obs_n, 4)
                self.assertEqual(cli.verify_store(store, ev), [])
            finally:
                store.close()

    def test_d2_list_anchor_matches_fail_closed_on_scroll_or_card_change(self):
        shop = {'brand_target': '龙牙'}
        base_lines = [
            OcrLine('p棉棉裤', 256, 145, 220, 40),
            OcrLine('销量', 185, 380, 80, 40),
            OcrLine('价格', 460, 380, 80, 40),
            OcrLine('龙牙二代隐炽夹克鹅绒羽', 35, 1340, 400, 40),
            OcrLine('¥1094入会价已售1000+', 34, 1457, 380, 40),
        ]
        cards, _ = parsing.extract_list_cards(base_lines, shop, screen_no=1)
        anchor = {
            'screen_no': 1,
            'screen_sig': parsing.list_signature(base_lines),
            'end_marker': False,
            'cards_anchor': parsing.build_cards_anchor(cards),
        }
        # 搜索词变化、卡片未动 -> 匹配
        rotated = [OcrLine('寒锋软壳裤', 256, 145, 220, 40)] + base_lines[1:]
        ok, reason = parsing.list_anchor_matches(anchor, rotated, shop)
        self.assertTrue(ok)
        self.assertEqual(reason, 'cards_anchor_match')

        # 卡片纵向位移 > 25px（列表已滚动）-> 拒绝
        scrolled = [
            OcrLine('寒锋软壳裤', 256, 145, 220, 40),
            OcrLine('销量', 185, 380, 80, 40),
            OcrLine('价格', 460, 380, 80, 40),
            OcrLine('龙牙二代隐炽夹克鹅绒羽', 35, 1140, 400, 40),
            OcrLine('¥1094入会价已售1000+', 34, 1257, 380, 40),
        ]
        ok2, reason2 = parsing.list_anchor_matches(anchor, scrolled, shop)
        self.assertFalse(ok2)
        self.assertEqual(reason2, 'position_shifted')

        # 价格改变 -> 拒绝
        price_changed = [
            OcrLine('寒锋软壳裤', 256, 145, 220, 40),
            OcrLine('销量', 185, 380, 80, 40),
            OcrLine('价格', 460, 380, 80, 40),
            OcrLine('龙牙二代隐炽夹克鹅绒羽', 35, 1340, 400, 40),
            OcrLine('¥1294入会价已售1000+', 34, 1457, 380, 40),
        ]
        ok3, reason3 = parsing.list_anchor_matches(anchor, price_changed, shop)
        self.assertFalse(ok3)
        self.assertEqual(reason3, 'price_mismatch')


if __name__ == '__main__':
    unittest.main()
