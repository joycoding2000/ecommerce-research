"""M0.2-A 离线端到端/恢复/安全暂停/计时/无进展 测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from research import cli, parsing, sku, util
from research.device import SafetyGate
from research.evidence import EvidenceStore, png_size
from research.runner import Runner, RunLockedError
from research.store import LEAF_PHASES, Store
from research.timing import TimingRecorder
from tests.research_fakes import (FakeClock, FakeDevice, FakeProduct, FakeShop, FakeSkuDimension,
                                  FakeSkuOption, FakeSkuSpec, dims_simple)


def simple_product(item_id: str, title: str, price_cents: int = 29900,
                   colors=('黑色', '沙暴棕'), sizes=('M', 'L'), **kw) -> FakeProduct:
    spec = FakeSkuSpec(dimensions=dims_simple(colors=colors, sizes=sizes),
                       prices={}, default_price_cents=price_cents)
    return FakeProduct(item_id, title, list_title=title[:14], sku=spec, **kw)


def setup_env(products, *, shop=None, per_screen=2, device_kwargs=None, db_path=':memory:',
              evidence_dir=None, clock=None, now_fn=util.now_iso, stale_after_seconds=180.0):
    shop = shop or FakeShop()
    store = Store.connect(db_path)
    cid = store.create_campaign('测试轮次')
    store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                      brand_policy=shop.brand_policy, shop_id=shop.shop_id, seller_id=shop.seller_id)
    clock = clock or FakeClock()
    device = FakeDevice(shop, products, per_screen=per_screen, clock=clock,
                        **(device_kwargs or {}))
    evidence = EvidenceStore(store, evidence_dir or tempfile.mkdtemp(prefix='m02-run-'))
    gate = SafetyGate(device)

    def runner(**kw):
        return Runner(store, evidence, gate, clock=clock, now_fn=now_fn,
                      sleep_fn=lambda s: None, stale_after_seconds=stale_after_seconds, **kw)

    return {'store': store, 'cid': cid, 'device': device, 'evidence': evidence,
            'clock': clock, 'runner': runner, 'shop': shop, 'gate': gate}


class TestRunnerEndToEnd(unittest.TestCase):
    def test_end_to_end_list_discover_detail_l1_l2_save_and_next(self):
        p1 = simple_product('200001', '龙牙测试外套男春秋防风防水冲锋衣')
        p1.list_title = '龙牙测试外套男春秋防风'
        p1.detail_prices = ['店铺优惠后¥299', '优惠前¥399']
        p1.sku.prices = {('黑色', 'M'): 29900, ('黑色', 'L'): 30900,
                         ('沙暴棕', 'M'): 29900, ('沙暴棕', 'L'): 31900}
        p1.sku.condition_text = '官方立减80元'
        p2 = simple_product('200002', '龙牙战术长裤男秋冬加厚耐磨')
        p2.list_title = '龙牙战术长裤男秋冬加厚'
        p2.list_price_text = '¥329'
        p2.sku.prices = {('黑色', 'M'): 32900, ('黑色', 'L'): 32900,
                         ('沙暴棕', 'M'): 33900, ('沙暴棕', 'L'): 34900}
        p3 = FakeProduct('200003', 'Helikon-Tex 战术软壳外套', list_title='Helikon-Tex战术软壳',
                         list_price_text='¥599')
        env = setup_env([p1, p2, p3])
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            store = env['store']
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertTrue(res['l1_complete'])
            self.assertEqual(res['scan_status'], 'complete')
            scan = store.get_list_scan(res['scan_id'])
            self.assertEqual(scan['status'], 'complete')
            self.assertEqual(scan['end_marker'], 1)
            self.assertEqual(scan['cards_unique'], 3)
            cards = store.get_list_cards(res['scan_id'])
            statuses = {c['title_raw']: c['status'] for c in cards}
            self.assertEqual(statuses['龙牙测试外套男春秋防风'], 'completed')
            self.assertEqual(statuses['龙牙战术长裤男秋冬加厚'], 'completed')
            self.assertEqual(statuses['Helikon-Tex战术软壳'], 'other_brand')
            # 其他品牌仅保留发现记录，不进入详情/L2
            self.assertEqual(env['device'].detail_enters, 2)
            products = store.list_products()
            self.assertEqual(len(products), 2)
            self.assertEqual({p['item_id'] for p in products}, {'200001', '200002'})
            # 每个商品：完整标题 L1 观察 + 标题区域截图 + L2 完成
            for p in products:
                obs = store.get_product_observations(p['id'])
                self.assertEqual(len(obs), 1)
                latest = store.get_product_latest(p['id'])
                self.assertEqual(latest['title_full'], p['title_display'])
                self.assertEqual(p['identity_status'], 'verified')
                self.assertEqual(p['l2_status'], 'complete')
                cov = store.get_sku_coverage(env['cid'], p['id'])
                self.assertEqual(cov['scope'], 'representative_sample')
                self.assertEqual(cov['l2_status'], 'complete')
                self.assertEqual(cov['observed_valid_n'], 4)
                self.assertIsNone(cov['sellable_total'])
                self.assertEqual(cov['complete_claim'], 0)
                title_shots = store.db.execute(
                    "SELECT * FROM raw_evidence WHERE product_id=? AND kind='screenshot_title'",
                    (p['id'],)).fetchall()
                self.assertTrue(title_shots)
            valid = store.query_valid_prices(env['cid'])
            self.assertEqual(len(valid), 8)
            self.assertTrue(all(v['identity_status'] == 'verified' for v in valid))
            # 规格与价格对应正确（p1 L 版本 30900/31900）
            p1_row = next(p for p in products if p['item_id'] == '200001')
            obs1 = store.get_sku_observations(product_id=p1_row['id'])
            price_map = {tuple((a['name'], a['value']) for a in json.loads(o['attrs_json'])):
                         o['price_cents'] for o in obs1}
            self.assertEqual(price_map[(('颜色', '黑色'), ('尺码', 'L'))], 30900)
            self.assertEqual(price_map[(('颜色', '沙暴棕'), ('尺码', 'L'))], 31900)
            self.assertEqual(price_map[(('颜色', '黑色'), ('尺码', 'M'))], 29900)
            self.assertEqual(price_map[(('颜色', '沙暴棕'), ('尺码', 'M'))], 29900)
            for o in obs1:
                self.assertEqual(o['condition_text'], '官方立减80元')
                self.assertEqual(o['condition_observed'], 1)
                ev = store.get_evidence(o['evidence_id'])
                self.assertEqual(ev['kind'], 'sku_combination')
                shots = json.loads(o['screenshots_json'])
                self.assertTrue(shots)
                for sid in shots:
                    sev = store.get_evidence(sid)
                    self.assertEqual(sev['kind'], 'screenshot_sku_selected_price')
                    self.assertTrue((env['evidence'].evidence_dir / sev['file_path']).is_file())
                    w, h = png_size((env['evidence'].evidence_dir / sev['file_path']).read_bytes())
                    self.assertLess(w, 1000)
                    self.assertLess(h, 2000)
            # 所有截图都是必要小图，未保存整屏
            for e in store.list_evidence(env['cid']):
                if e['file_path']:
                    self.assertLessEqual(e['width'], 200)
                    self.assertLessEqual(e['height'], 80)
            self.assertEqual(env['device'].forbidden_taps, [])
            self.assertEqual(env['device'].panel_bottom_taps, [])
            # 证据链校验通过
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
            # 计时：只含叶阶段、无嵌套重复、Σ叶阶段 ≤ 墙钟
            timing = res['timing']
            self.assertTrue(timing)
            self.assertTrue(set(timing) <= set(LEAF_PHASES))
            self.assertNotIn('spec', timing)
            self.assertLessEqual(sum(timing.values()), res['wall_ms'])
            self.assertEqual(res['counters'].get('detail_enter'), env['device'].detail_enters)
            self.assertEqual(res['counters'].get('sku_select'), env['device'].panel_selects)
            self.assertEqual(res['counters'].get('l1_observations'), 2)
            self.assertEqual(res['counters'].get('screenshot_title'), 2)
            self.assertGreater(res['counters'].get('sku_valid_observations', 0), 0)
            # 原始详情证据与 Intent 白名单存在且不含敏感字段
            detail_evs = [e for e in store.list_evidence(env['cid'])
                          if e['kind'] == 'detail_xml_whitelist']
            self.assertEqual(len(detail_evs), 2)
            self.assertTrue(all('password' not in e['payload_json'].lower()
                                and 'cookie' not in e['payload_json'].lower()
                                for e in detail_evs))
        finally:
            env['store'].close()

    def test_failure_recovery_rescan_skips_completed_and_resumes_sku(self):
        pa = simple_product('300001', '龙牙已完成商品外套', colors=('黑色',), sizes=('M',), price_cents=25900)
        pb = FakeProduct('300002', '龙牙中断恢复长裤',
                         sku=FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'),
                                                               sizes=('S', 'M')),
                                         default_active={'颜色': '黑色', '尺码': 'S'},
                                         prices={('黑色', 'S'): 29900, ('黑色', 'M'): 30900,
                                                 ('沙暴棕', 'S'): 31900, ('沙暴棕', 'M'): 32900},
                                         crash_after_selects=2))
        pc = simple_product('300003', '龙牙后续商品外套', colors=('黑色',), sizes=('M',), price_cents=26900)
        clock = FakeClock()
        env = setup_env([pa, pb, pc], clock=clock,
                        now_fn=lambda: '2026-01-01T10:00:00+08:00')
        store, device = env['store'], env['device']
        try:
            with self.assertRaises(KeyboardInterrupt):
                env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            # 硬中断后 run 仍为 running（模拟进程被杀，无 finally 结算）
            runs = store.list_runs()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]['status'], 'running')
            run1 = runs[0]['id']
            scan1 = store.db.execute('SELECT * FROM list_scans ORDER BY id DESC LIMIT 1').fetchone()
            self.assertEqual(scan1['status'], 'in_progress')
            prod_a = store.get_product_by_item(store.get_shop(0)['id'], '300001')
            prod_b = store.get_product_by_item(store.get_shop(0)['id'], '300002')
            self.assertIsNotNone(prod_a)
            self.assertIsNotNone(prod_b)
            self.assertEqual(prod_a['l2_status'], 'complete')
            self.assertIsNotNone(prod_b['l2_status'])
            obs_b_before = store.get_sku_observations(product_id=prod_b['id'])
            self.assertEqual(len(obs_b_before), 2)  # 每组合即时提交，中断前已保存 2 条
            self.assertTrue(all(o['price_valid'] == 1 for o in obs_b_before))
            sessions_b = store.db.execute(
                'SELECT * FROM sku_sessions WHERE product_id=?', (prod_b['id'],)).fetchall()
            self.assertEqual(len(sessions_b), 1)
            self.assertEqual(sessions_b[0]['status'], 'in_progress')
            self.assertEqual(len(store.get_product_observations(prod_a['id'])), 1)
            self.assertEqual(len(store.get_product_observations(prod_b['id'])), 1)
            l1_b_before = len(store.get_product_observations(prod_b['id']))

            # 新进程：陈旧 running 先标 interrupted_unknown，再按显式指令续接
            r2 = Runner(store, env['evidence'], device, clock=clock,
                        now_fn=lambda: '2026-01-01T10:10:00+08:00', sleep_fn=lambda s: None,
                        stale_after_seconds=180)
            res2 = r2.run(env['cid'], 0, max_products=10, max_seconds=600)
            self.assertEqual(res2['status'], 'completed_slice')
            self.assertEqual(res2['stop_code'], 'list_completed')
            self.assertTrue(res2['l1_complete'])
            self.assertIn(run1, res2['marked_stale_runs'])
            run1_row = store.get_run(run1)
            self.assertEqual(run1_row['status'], 'interrupted_unknown')
            self.assertEqual(run1_row['stop_code'], 'stale_heartbeat')
            self.assertIsNotNone(run1_row['finished_at'])
            # 新扫描标记 rescan_after_interrupt
            scans = [dict(r) for r in store.db.execute('SELECT * FROM list_scans ORDER BY id')]
            self.assertEqual(len(scans), 2)
            self.assertEqual(scans[0]['status'], 'rescan_replaced')
            self.assertEqual(scans[1]['rescan_after_interrupt'], 1)
            self.assertEqual(scans[1]['resumed_from_scan_id'], scans[0]['id'])
            # 新扫描必须重新核对真实 ID+卖家：A/B 重新进详情并写独立新观察；B 复用 SKU 会话补齐 L2；C 正常处理
            self.assertEqual(len(store.get_product_observations(prod_a['id'])), 2)
            self.assertEqual(len(store.get_product_observations(prod_b['id'])), l1_b_before + 1)
            prod_c = store.get_product_by_item(store.get_shop(0)['id'], '300003')
            self.assertIsNotNone(prod_c)
            self.assertEqual(len(store.get_product_observations(prod_c['id'])), 1)
            self.assertEqual(len({o['run_id'] for o in store.get_product_observations(prod_a['id'])}), 2)
            # B 的 SKU 会话复用并补齐，观察不重复
            sessions_b2 = store.db.execute(
                'SELECT * FROM sku_sessions WHERE product_id=?', (prod_b['id'],)).fetchall()
            self.assertEqual(len(sessions_b2), 1)
            self.assertEqual(sessions_b2[0]['status'], 'sampled')
            self.assertGreaterEqual(sessions_b2[0]['resume_count'], 1)
            obs_b_after = store.get_sku_observations(product_id=prod_b['id'])
            self.assertEqual(len(obs_b_after), 4)
            self.assertEqual(len({o['attrs_key'] for o in obs_b_after}), 4)
            self.assertTrue(all(o['price_valid'] == 1 for o in obs_b_after))
            prices_b = {o['attrs_key']: o['price_cents'] for o in obs_b_after}
            self.assertEqual(len(prices_b), 4)
            self.assertEqual(store.get_product(prod_b['id'])['l2_status'], 'complete')
            self.assertEqual(store.get_sku_coverage(env['cid'], prod_b['id'])['l2_status'], 'complete')
            # 设备访问次数：新扫描重核 A/B/C 各进详情 1 次（A/B 此前已各进 1 次）→ A=2,B=2,C=1
            self.assertEqual(device.detail_visits.get('300001'), 2)
            self.assertEqual(device.detail_visits.get('300002'), 2)
            self.assertEqual(device.detail_visits.get('300003'), 1)
            c2 = res2['counters']
            self.assertEqual(c2.get('revisit_skipped', 0), 0)
            self.assertGreaterEqual(c2.get('revisit_reverified', 0), 2)
            self.assertEqual(c2.get('l2_resume_only'), 1)
            self.assertEqual(c2.get('l1_resume_skipped', 0), 0)
            self.assertGreaterEqual(c2.get('l1_observations', 0), 3)
            # 最终总有效价 A1+B4+C1=6
            self.assertEqual(len(store.query_valid_prices(env['cid'])), 6)
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
        finally:
            store.close()

    def test_resume_slice_limit_does_not_count_completed_skip(self):
        pa = simple_product('301001', '龙牙已完成外套', colors=('黑色',), sizes=('M',), price_cents=25900)
        pb = FakeProduct('301002', '龙牙中断恢复长裤',
                         sku=FakeSkuSpec(dimensions=dims_simple(colors=('黑色', '沙暴棕'),
                                                               sizes=('S', 'M')),
                                         default_active={'颜色': '黑色', '尺码': 'S'},
                                         prices={('黑色', 'S'): 29900, ('黑色', 'M'): 30900,
                                                 ('沙暴棕', 'S'): 31900, ('沙暴棕', 'M'): 32900},
                                         crash_after_selects=2))
        pc = simple_product('301003', '龙牙后续外套', colors=('黑色',), sizes=('M',), price_cents=26900)
        clock = FakeClock()
        env = setup_env([pa, pb, pc], clock=clock,
                        now_fn=lambda: '2026-01-01T10:00:00+08:00')
        store, device = env['store'], env['device']
        try:
            with self.assertRaises(KeyboardInterrupt):
                env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            r2 = Runner(store, env['evidence'], device, clock=clock,
                        now_fn=lambda: '2026-01-01T10:10:00+08:00', sleep_fn=lambda s: None,
                        stale_after_seconds=180)
            # 切片额度 1：重扫先跳过已完成 A，不应消耗额度；应继续恢复 B 后停止，不处理 C
            res2 = r2.run(env['cid'], 0, max_products=1, max_seconds=600)
            self.assertEqual(res2['status'], 'completed_slice')
            self.assertEqual(res2['stop_code'], 'slice_limit')
            self.assertGreaterEqual(res2['counters'].get('revisit_reverified', 0), 1)
            self.assertGreaterEqual(res2['counters'].get('slice_skipped_not_counted', 0), 1)
            prod_b = store.get_product_by_item(store.get_shop(0)['id'], '301002')
            self.assertEqual(prod_b['l2_status'], 'complete')
            self.assertEqual(len(store.get_sku_observations(product_id=prod_b['id'])), 4)
            self.assertIsNone(store.get_product_by_item(store.get_shop(0)['id'], '301003'))
        finally:
            store.close()

    def test_slice_limit_in_place_list_checkpoint_resume(self):
        products = [simple_product(f'40000{i}', f'龙牙切片测试商品{i}外套', colors=('黑色',),
                                   sizes=('M',), price_cents=20000 + i * 100)
                    for i in range(4)]
        env = setup_env(products, per_screen=2)
        store, device = env['store'], env['device']
        try:
            res1 = env['runner']().run(env['cid'], 0, max_products=1, max_seconds=600)
            self.assertEqual(res1['status'], 'completed_slice')
            self.assertEqual(res1['stop_code'], 'slice_limit')
            self.assertEqual(store.get_list_scan(res1['scan_id'])['status'], 'in_progress')
            self.assertEqual(store.get_list_scan(res1['scan_id'])['screens'], 1)
            self.assertEqual(len(store.list_products()), 1)
            start_url_calls_after1 = sum(1 for c in device.calls if c[0] == 'start_url')
            self.assertEqual(start_url_calls_after1, 1)
            self.assertEqual(device.state, 'list')

            res2 = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self.assertEqual(res2['status'], 'completed_slice')
            self.assertEqual(res2['stop_code'], 'list_completed')
            self.assertTrue(res2['l1_complete'])
            self.assertEqual(res2['scan_id'], res1['scan_id'])  # 原地续扫同一 scan
            scan = store.get_list_scan(res1['scan_id'])
            self.assertEqual(scan['status'], 'complete')
            self.assertEqual(scan['resume_used'], 1)
            self.assertEqual(scan['screens'], 2)
            self.assertEqual(res2['counters'].get('scan_resumed_in_place'), 1)
            self.assertEqual(sum(1 for c in device.calls if c[0] == 'start_url'), 1)  # 未重开店铺
            self.assertEqual(len(store.list_products()), 4)
            self.assertEqual(len(store.query_valid_prices(env['cid'])), 4)
            for p in store.list_products():
                self.assertEqual(len(store.get_product_observations(p['id'])), 1)
            self.assertEqual(device.detail_enters, 4)
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
        finally:
            store.close()

    def test_partial_card_failure_and_bounded_retry(self):
        # 第一次打开详情失败，重试一次成功
        p = simple_product('500001', '龙牙失败重试商品外套', colors=('黑色',), sizes=('M',))
        p.detail_fail_times = 1
        env = setup_env([p])
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600)
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertEqual(env['device'].detail_enters, 1)
            self.assertEqual(res['counters'].get('detail_open_attempt'), 2)
            self.assertEqual(len(env['store'].list_products()), 1)
        finally:
            env['store'].close()

    def test_no_progress_list_pauses_and_does_not_claim_complete(self):
        products = [simple_product(f'60000{i}', f'龙牙无进展测试商品{i}外套', colors=('黑色',),
                                   sizes=('M',), price_cents=20000 + i * 100)
                    for i in range(3)]
        env = setup_env(products, per_screen=2, device_kwargs={'stall_swipe': True,
                                                              'hide_end_marker': True})
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self.assertEqual(res['status'], 'paused_owner')
            self.assertEqual(res['stop_code'], 'list_no_progress')
            scan = store.get_list_scan(res['scan_id'])
            self.assertEqual(scan['status'], 'paused_no_progress')
            self.assertEqual(scan['end_marker'], 0)
            self.assertEqual(res['counters'].get('empty_scroll'), 2)
            self.assertEqual(res['counters'].get('no_progress_pause'), 1)
            self.assertEqual(sum(1 for c in device.calls if c[0] in ('swipe', 'drag_scroll')), 2)
            self.assertEqual(len(store.list_products()), 2)
            self.assertFalse(res.get('l1_complete', False))
            self.assertEqual(store.get_run(res['run_id'])['status'], 'paused_owner')
        finally:
            store.close()

    def test_detail_open_fails_twice_pauses_owner(self):
        p1 = simple_product('700001', '龙牙详情失败商品一外套', colors=('黑色',), sizes=('M',))
        p2 = simple_product('700002', '龙牙详情失败商品二外套', colors=('黑色',), sizes=('M',))
        p1.detail_fail_always = True
        p2.detail_fail_always = True
        env = setup_env([p1, p2])
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self.assertEqual(res['status'], 'paused_owner')
            self.assertEqual(res['stop_code'], 'detail_open_failed_twice')
            self.assertEqual(device.detail_enters, 0)
            self.assertEqual(res['counters'].get('detail_enter', 0), 0)
            events = store.run_events(res['run_id'])
            attempts = [e for e in events if e['kind'] == 'detail_open_attempt']
            self.assertEqual(len(attempts), 4)  # 两张卡各最多 2 次，有限重试
            self.assertEqual(len(store.list_products()), 0)
            cards = store.get_list_cards(res['scan_id'])
            self.assertTrue(all(c['status'] == 'failed_detail' for c in cards))
            self.assertEqual(store.get_list_scan(res['scan_id'])['status'], 'paused_owner')
        finally:
            store.close()


class TestRunnerListSurvey(unittest.TestCase):
    """L1 列表层全店扫描（--list-only）：不进详情、末页才 complete、切片续扫、无进展暂停、验证锁死。"""

    @staticmethod
    def _products(n=6):
        return [simple_product(f'8100{i:02d}', f'龙牙列表铺底测试商品{i}防风外套', colors=('黑色',),
                               sizes=('M',), price_cents=29900 + i * 100)
                for i in range(n)]

    def test_list_only_full_scan_reaches_reliable_end_without_detail_visits(self):
        products = self._products(6)
        env = setup_env(products, per_screen=2)
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list', max_screens=200)
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertTrue(res['l1_complete'])
            self.assertEqual(res['scan_status'], 'complete')
            scan = store.get_list_scan(res['scan_id'])
            self.assertEqual(scan['status'], 'complete')
            self.assertEqual(scan['end_marker'], 1)
            self.assertEqual(scan['screens'], 3)
            self.assertEqual(scan['cards_unique'], 6)
            self.assertEqual(scan['cards_seen'], 6)
            self.assertEqual(scan['gap_detected'], 0)
            cards = store.get_list_cards(res['scan_id'])
            self.assertEqual(len(cards), 6)
            self.assertTrue(all(c['status'] == 'listed_only' for c in cards))
            self.assertEqual({c['title_raw'] for c in cards}, {p.list_title for p in products})
            # 绝不进入详情/SKU 面板/购物车/收藏等动作
            self.assertEqual(device.detail_enters, 0)
            self.assertEqual(device.panel_opens, 0)
            self.assertEqual(device.forbidden_taps, [])
            self.assertEqual(device.wrong_taps, [])
            self.assertEqual(len(store.list_products()), 0)
            self.assertEqual(store.get_run(res['run_id'])['status'], 'completed_slice')
            self.assertEqual(res['counters'].get('list_scan_complete'), 1)
            self.assertEqual(res['counters'].get('list_screen_persisted'), 3)
            self.assertEqual(res['counters'].get('list_swipe'), 2)
            # 默认使用快速截屏路径（夹具记录 capture_ocr_fast）
            self.assertTrue(any(c[0] == 'capture_ocr_fast' for c in device.calls))
            # 仅列表层：不写 L1 详情观察/SKU 观察/商品覆盖
            self.assertEqual(store.db.execute('SELECT COUNT(*) FROM product_observations').fetchone()[0], 0)
            self.assertEqual(store.db.execute('SELECT COUNT(*) FROM sku_observations').fetchone()[0], 0)
            timings = set(store.timing_summary(res['run_id']).keys())
            self.assertTrue({'ocr_list', 'ocr_extract', 'navigation', 'db_commit'} <= timings)
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
        finally:
            store.close()

    def test_list_only_slice_limit_resumes_in_place_without_recount_or_reopen(self):
        env = setup_env(self._products(6), per_screen=2)
        store, device = env['store'], env['device']
        try:
            r1 = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list', max_screens=1)
            self.assertEqual(r1['status'], 'completed_slice')
            self.assertEqual(r1['stop_code'], 'slice_limit')
            self.assertFalse(r1.get('l1_complete', False))
            scan = store.get_list_scan(r1['scan_id'])
            self.assertEqual(scan['status'], 'in_progress')
            self.assertEqual(scan['screens'], 1)
            self.assertEqual(scan['cards_unique'], 2)
            starts_after_first = sum(1 for c in device.calls if c[0] == 'start_url')
            # 夹具仍停留在第 1 屏（与保存的屏幕锚点一致）→ 原地续扫同一 scan
            r2 = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list', max_screens=200)
            self.assertEqual(r2['stop_code'], 'list_completed')
            self.assertEqual(r2['scan_id'], r1['scan_id'])
            self.assertEqual(r2['counters'].get('scan_resumed_in_place'), 1)
            self.assertEqual(sum(1 for c in device.calls if c[0] == 'start_url'), starts_after_first)
            scan2 = store.get_list_scan(r1['scan_id'])
            self.assertEqual(scan2['status'], 'complete')
            self.assertEqual(scan2['screens'], 3)
            self.assertEqual(scan2['cards_unique'], 6)
            cards = store.get_list_cards(r1['scan_id'])
            self.assertEqual(len(cards), 6)
            self.assertEqual(len({c['card_key'] for c in cards}), 6)
            self.assertEqual(device.detail_enters, 0)
        finally:
            store.close()

    def test_list_only_does_not_claim_complete_on_no_progress(self):
        env = setup_env(self._products(3), per_screen=2,
                        device_kwargs={'stall_swipe': True, 'hide_end_marker': True})
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list')
            self.assertEqual(res['status'], 'paused_owner')
            self.assertEqual(res['stop_code'], 'list_no_progress')
            self.assertFalse(res.get('l1_complete', False))
            scan = store.get_list_scan(res['scan_id'])
            self.assertEqual(scan['status'], 'paused_no_progress')
            self.assertEqual(scan['end_marker'], 0)
            self.assertEqual(scan['gap_detected'], 1)
            self.assertEqual(res['counters'].get('empty_scroll'), 2)
            self.assertEqual(res['counters'].get('no_progress_pause'), 1)
            self.assertEqual(device.detail_enters, 0)
        finally:
            store.close()

    def test_list_only_block_stops_all_device_actions(self):
        env = setup_env(self._products(4), per_screen=2,
                        device_kwargs={'block_on': {'list_ocr'}})
        store, device, gate = env['store'], env['device'], env['gate']
        try:
            res = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(res['stop_code'], 'access_blocked')
            self.assertEqual(res['counters'].get('blocked_verify'), 1)
            self.assertEqual(gate.post_block_calls, 0)
            self.assertNotIn(device.calls[-1][0], ('tap', 'swipe', 'back', 'start_url'))
            self.assertEqual(device.detail_enters, 0)
            ev = store.get_evidence(res['blocked_evidence_id'])
            self.assertEqual(ev['kind'], 'blocked_page')
        finally:
            store.close()

    def test_list_only_block_on_swipe_after_stops_before_any_more_action(self):
        env = setup_env(self._products(4), per_screen=2,
                        device_kwargs={'block_on': {'list_swipe_after'}})
        store, device, gate = env['store'], env['device'], env['gate']
        try:
            res = env['runner']().run(env['cid'], 0, max_seconds=600, mode='l1_list')
            self.assertEqual(res['status'], 'blocked_verify')
            self.assertEqual(gate.post_block_calls, 0)
            scrolls = [c for c in device.calls if c[0] in ('swipe', 'drag_scroll')]
            self.assertEqual(len(scrolls), 1)
            self.assertIn(device.calls[-1][0], ('capture_ocr_fast', 'capture_ocr'))
            self.assertNotIn(device.calls[-1][0], ('tap', 'swipe', 'drag_scroll', 'back', 'start_url'))
            self.assertEqual(device.detail_enters, 0)
        finally:
            store.close()

    def test_legacy_capture_baseline_path_uses_full_screencap_ocr_only(self):
        env = setup_env(self._products(4), per_screen=2)
        store, device = env['store'], env['device']
        try:
            res = env['runner'](legacy_list_capture=True).run(env['cid'], 0, max_seconds=600,
                                                              mode='l1_list')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertTrue(res['l1_complete'])
            self.assertFalse(any(c[0] == 'capture_ocr_fast' for c in device.calls))
            self.assertEqual(store.get_list_scan(res['scan_id'])['cards_unique'], 4)
            self.assertEqual(device.detail_enters, 0)
        finally:
            store.close()


class TestRunnerSafetyAndState(unittest.TestCase):
    def _assert_blocked(self, env, res):
        store, device, gate = env['store'], env['device'], env['gate']
        self.assertEqual(res['status'], 'blocked_verify')
        self.assertEqual(res['stop_code'], 'access_blocked')
        run = store.get_run(res['run_id'])
        self.assertEqual(run['status'], 'blocked_verify')
        self.assertIsNotNone(run['finished_at'])
        self.assertEqual(res['counters'].get('blocked_verify'), 1)
        self.assertEqual(gate.post_block_calls, 0)
        self.assertTrue(device.calls)
        self.assertIn(device.calls[-1][0], ('act_info', 'capture_ocr', 'dump_ui'))
        ev = store.get_evidence(res['blocked_evidence_id'])
        self.assertEqual(ev['kind'], 'blocked_page')
        payload = json.loads(ev['payload_json'])
        self.assertIn('reason', payload)
        self.assertNotIn('password', ev['payload_json'].lower())
        # 阻断后没有任何动作调用
        self.assertNotIn(device.calls[-1][0], ('tap', 'swipe', 'back', 'start_url'))

    def test_block_on_list_ocr(self):
        env = setup_env([simple_product('800001', '龙牙列表验证外套')],
                        device_kwargs={'block_on': {'list_ocr'}})
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self._assert_blocked(env, res)
            self.assertEqual(env['device'].last_detection, 'list_ocr_blocked')
            self.assertEqual(env['device'].detail_enters, 0)
            self.assertEqual(len(env['store'].list_products()), 0)
        finally:
            env['store'].close()

    def test_block_on_detail_ui(self):
        env = setup_env([simple_product('800002', '龙牙详情验证外套')],
                        device_kwargs={'block_on': {'detail_ui'}})
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self._assert_blocked(env, res)
            self.assertEqual(env['device'].last_detection, 'dump_ui_block')
            self.assertEqual(len(env['store'].list_products()), 0)
            self.assertEqual(env['device'].forbidden_taps, [])
        finally:
            env['store'].close()

    def test_block_ocr_keyword(self):
        env = setup_env([simple_product('800003', '龙牙文案验证外套')],
                        device_kwargs={'block_keyword_next': True})
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self._assert_blocked(env, res)
            self.assertEqual(env['device'].last_detection, 'ocr_keyword')
            self.assertEqual(sum(1 for c in env['device'].calls if c[0] == 'tap'), 0)
        finally:
            env['store'].close()

    def test_block_on_panel_select_keeps_l1_and_skips_close_actions(self):
        p = simple_product('800004', '龙牙面板验证外套')
        env = setup_env([p], device_kwargs={'block_on': {'panel_select'}})
        store, device = env['store'], env['device']
        try:
            res = env['runner']().run(env['cid'], 0, max_products=10, max_seconds=600)
            self._assert_blocked(env, res)
            # L1 基础信息已独立落库；SKU 会话保留检查点
            products = store.list_products()
            self.assertEqual(len(products), 1)
            self.assertEqual(len(store.get_product_observations(products[0]['id'])), 1)
            sessions = store.db.execute('SELECT * FROM sku_sessions').fetchall()
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]['status'], 'blocked_verify')
            self.assertEqual(sessions[0]['completion_status'], 'failed')
            # 阻断后未执行关闭面板/返回动作
            self.assertEqual(sum(1 for c in device.calls if c[0] == 'back'), 0)
            self.assertEqual(device.panel_closes, 0)
            self.assertEqual(cli.verify_store(store, env['evidence']), [])
        finally:
            store.close()

    def test_stale_running_marked_before_new_run_and_fresh_lock(self):
        shop = FakeShop()
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('陈旧运行测试')
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                              brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            shop_row = store.get_shop(0)
            old_run = store.create_run(cid, shop_row['id'], now='2026-01-01T09:00:00+08:00')
            clock = FakeClock()
            device = FakeDevice(shop, [simple_product('900001', '龙牙陈旧运行外套')], clock=clock)
            evidence = EvidenceStore(store, tempfile.mkdtemp(prefix='m02-stale-'))
            r = Runner(store, evidence, device, clock=clock,
                       now_fn=lambda: '2026-01-01T09:10:00+08:00', sleep_fn=lambda s: None,
                       stale_after_seconds=180)
            res = r.run(cid, 0, max_products=5, max_seconds=600)
            self.assertEqual(res['status'], 'completed_slice')
            self.assertIn(old_run, res['marked_stale_runs'])
            old = store.get_run(old_run)
            self.assertEqual(old['status'], 'interrupted_unknown')
            self.assertEqual(old['stop_code'], 'stale_heartbeat')
            self.assertIsNotNone(old['finished_at'])
            self.assertEqual(store.get_run(res['run_id'])['status'], 'completed_slice')

            # 活跃 running 未过期 → 单设备锁拒绝并发，且零设备调用
            fresh = store.create_run(cid, shop_row['id'], now='2026-01-01T09:10:00+08:00')
            device2 = FakeDevice(shop, [], clock=clock)
            r2 = Runner(store, evidence, device2, clock=clock,
                        now_fn=lambda: '2026-01-01T09:10:01+08:00', sleep_fn=lambda s: None,
                        stale_after_seconds=180)
            with self.assertRaises(RunLockedError):
                r2.run(cid, 0, max_products=5, max_seconds=600)
            self.assertEqual(device2.total_calls, 0)
            self.assertEqual(store.get_run(fresh)['status'], 'running')
        finally:
            store.close()

    def test_nested_timing_not_double_counted(self):
        store = Store.connect(':memory:')
        try:
            cid = store.create_campaign('计时测试')
            shop = FakeShop()
            store.upsert_shop(0, shop.name, shop.url, shop.brand_target, shop_id=shop.shop_id,
                              seller_id=shop.seller_id)
            row = store.get_shop(0)
            rid = store.create_run(cid, row['id'])
            clock = FakeClock()
            timing = TimingRecorder(store, rid, clock=clock)
            with timing.phase('navigation'):
                clock.advance(1.0)
                with timing.phase('sku_select'):  # 嵌套阶段不得重复计时
                    clock.advance(0.5)
            with timing.phase('sku_read'):
                clock.advance(0.25)
            events = store.list_timing(rid)
            self.assertEqual([e['phase'] for e in events], ['navigation', 'sku_read'])
            self.assertEqual(events[0]['duration_ms'], 1500)  # 外层包含嵌套时间，但不重复记事件
            self.assertEqual(events[1]['duration_ms'], 250)
            self.assertEqual(sum(e['duration_ms'] for e in events), 1750)
            self.assertLessEqual(sum(e['duration_ms'] for e in events), 1750)
            with self.assertRaises(ValueError):
                with timing.phase('spec'):
                    pass
            self.assertEqual(sum(store.timing_summary(rid).values()), 1750)
        finally:
            store.close()


class TestRunnerDirectItems(unittest.TestCase):
    def test_direct_item_opens_by_url_without_list_scan(self):
        p = simple_product('900000000002', '龙牙测试软壳直筒长裤冬季加绒加厚')
        p.sku.prices = {('黑色', 'M'): 32900, ('黑色', 'L'): 32900,
                        ('沙暴棕', 'M'): 32900, ('沙暴棕', 'L'): 32900}
        env = setup_env([p])
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600,
                                      direct_items=['900000000002'])
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'direct_items_done')
            self.assertEqual(len(res['items']), 1)
            self.assertEqual(res['items'][0]['item_id'], '900000000002')
            self.assertTrue(res['items'][0].get('direct'))
            self.assertIsNone(res['scan_id'])
            start_calls = [c for c in env['device'].calls if c[0] == 'start_url']
            self.assertTrue(any('id=900000000002' in c[1] for c in start_calls))
            store = env['store']
            self.assertIsNone(store.get_resumable_scan(store.get_shop(0)['id']))
            row = store.db.execute('select item_id, identity_status, l2_status from products').fetchone()
            self.assertEqual((row['item_id'], row['identity_status'], row['l2_status']),
                             ('900000000002', 'verified', 'complete'))
            obs = store.db.execute('select count(*) c from sku_observations where price_result=?',
                                   ('valid',)).fetchone()
            self.assertEqual(obs['c'], 4)
            # 定向商品 ID 非法直接拒绝，不产生设备调用
            with self.assertRaises(ValueError):
                env['runner']().run(env['cid'], 0, direct_items=['abc'])
        finally:
            env['store'].close()

    def test_direct_item_l1_only_backfills_review_without_l2(self):
        p = simple_product('9000000000012', '龙牙测试战术软壳长裤修身加强版')
        p.review_entry = '评价·800+'
        env = setup_env([p])
        try:
            res = env['runner']().run(env['cid'], 0, max_products=5, max_seconds=600,
                                      mode='l1_only', direct_items=['9000000000012'])
            self.assertEqual(res['stop_code'], 'direct_items_done')
            row = env['store'].db.execute('select l2_status from products').fetchone()
            self.assertEqual(row['l2_status'], 'not_started')
            self.assertEqual(env['store'].db.execute('select count(*) c from sku_sessions').fetchone()['c'], 0)
            obs = env['store'].db.execute('select review_entry_raw from product_observations').fetchone()
            self.assertEqual(obs['review_entry_raw'], '评价·800+')
        finally:
            env['store'].close()


if __name__ == '__main__':
    unittest.main()
