"""M0.2-A 离线测试：解析/身份/隔离/证据/历史不覆盖/CLI。"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ocr import OcrLine, OcrResult

from research import SCHEMA_VERSION, cli, parsing, sku, util
from research.evidence import EvidenceStore, make_region_png, png_size
from research.store import IsolationError, Store
from tests.research_fakes import (FakeClock, FakeDevice, FakeProduct, FakeShop, FakeSkuSpec,
                                  FakeSkuDimension, FakeSkuOption)


def make_campaign_env(store: Store, shop: FakeShop | None = None, tmp_dir: str | None = None):
    shop = shop or FakeShop()
    cid = store.create_campaign('核心测试')
    store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                      brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                      seller_id=shop.seller_id)
    row = store.get_shop(0)
    rid = store.create_run(cid, row['id'])
    ev = EvidenceStore(store, tmp_dir or tempfile.mkdtemp(prefix='m02-core-'))
    return cid, row, rid, ev


def parse_product_detail(product: FakeProduct, shop: FakeShop | None = None,
                         *, parse_shop_override: dict | None = None):
    shop = shop or FakeShop()
    device = FakeDevice(shop, [product])
    device.state = 'detail'
    device.current = 0
    ui = device.dump_ui()
    info = device.act_info()
    intent = parsing.parse_detail_intent(info['intent'])
    shop_dict = {'name': shop.name, 'brand_target': shop.brand_target,
                 'seller_id': shop.seller_id, 'shop_id': shop.shop_id,
                 'brand_policy': shop.brand_policy, 'slot': 0}
    if parse_shop_override:
        shop_dict.update(parse_shop_override)
    card = {'title_raw': product.list_title or product.title_full[:14], 'item_id': ''}
    evidence = parsing.collect_detail_evidence(ui, intent, card, shop_dict)
    detail = parsing.parse_detail(ui, intent, card, shop_dict)
    return detail, evidence, ui, intent


class TestCoreParsingIdentity(unittest.TestCase):
    def test_complete_title_and_list_truncated_does_not_override(self):
        full = '龙牙测试外套男春秋防风防水透气户外冲锋衣（含% + 空格 标点&测试）'
        p = FakeProduct('1234567890', full, list_title='龙牙测试外套男春秋防风',
                        detail_prices=['店铺优惠后¥399', '优惠前¥499'])
        detail, evidence, ui, intent = parse_product_detail(p)
        self.assertEqual(detail['title_full'], full)
        self.assertEqual(detail['title_source'], 'intent_title')
        self.assertEqual(detail['title_intent_raw'], intent['title_raw'])
        self.assertTrue(detail['title_page_matches_intent'])
        self.assertTrue(detail['title_matches_list'])
        self.assertEqual(detail['identity_status'], 'verified')
        self.assertEqual(detail['item_id'], '1234567890')
        self.assertEqual(detail['display_price_cents'], 39900)
        self.assertEqual(detail['display_price_label'], '优惠后')
        self.assertTrue(evidence['collected_before_parse'])
        self.assertTrue(evidence['intent_whitelist']['title_decoded_once'])
        self.assertTrue(evidence['title_nodes_raw'])
        self.assertEqual(evidence['intent_whitelist']['item_id'], '1234567890')

        # 存储视图：列表截断标题不覆盖完整标题；空值刷新不覆盖历史有效值
        store = Store.connect(':memory:')
        try:
            cid, shop, rid, ev = make_campaign_env(store)
            pid = store.upsert_product(
                shop['id'], item_id=detail['item_id'], identity_status='verified',
                brand_state='target', seller_id=detail['seller_id'],
                title_display=detail['title_full'], title_source='intent_title')
            ev1 = ev.record_json('detail_xml_whitelist', evidence, source='test',
                                 campaign_id=cid, run_id=rid, shop_id=shop['id'])
            base_fields = {
                'title_full': full, 'title_source': 'intent_title',
                'title_raw_intent': intent['title_raw'], 'prices': detail['prices'],
                'display_price_cents': detail['display_price_cents'],
                'display_price_label': detail['display_price_label'],
                'sales_raw': detail['sales_raw'], 'discounts': detail['discounts'],
                'attributes': detail['attributes'],
            }
            store.record_product_observation(
                product_id=pid, campaign_id=cid, run_id=rid, identity_status='verified',
                brand_state='target', fields=base_fields, evidence_id=ev1)
            ev2 = ev.record_json('refresh_partial', {'note': '仅刷新销量'}, source='test',
                                 campaign_id=cid, run_id=rid, shop_id=shop['id'])
            store.record_product_observation(
                product_id=pid, campaign_id=cid, run_id=rid, identity_status='verified',
                brand_state='target', fields={'sales_raw': '已售 200件'}, evidence_id=ev2,
                observation_kind='refresh')
            latest = store.get_product_latest(pid)
            self.assertEqual(latest['title_full'], full)
            self.assertEqual(latest['display_price_cents'], 39900)
            self.assertEqual(latest['sales_raw'], '已售 200件')
            # 空串/未请求字段也不得覆盖历史标题/价格
            ev3 = ev.record_json('refresh_empty', {}, source='test', campaign_id=cid,
                                 run_id=rid, shop_id=shop['id'])
            store.record_product_observation(
                product_id=pid, campaign_id=cid, run_id=rid, identity_status='verified',
                brand_state='target', fields={'title_full': '', 'prices': None},
                evidence_id=ev3, observation_kind='refresh')
            latest2 = store.get_product_latest(pid)
            self.assertEqual(latest2['title_full'], full)
            self.assertEqual(latest2['display_price_cents'], 39900)
            self.assertEqual(len(store.get_product_observations(pid)), 3)
        finally:
            store.close()

    def test_different_item_ids_same_title_stay_independent(self):
        title = '龙牙战术长裤男秋冬耐磨'
        store = Store.connect(':memory:')
        try:
            _, shop, _, _ = make_campaign_env(store)
            d1, _, _, _ = parse_product_detail(FakeProduct('111111111', title, list_title=title))
            d2, _, _, _ = parse_product_detail(FakeProduct('222222222', title, list_title=title))
            self.assertEqual(d1['identity_status'], 'verified')
            self.assertEqual(d2['identity_status'], 'verified')
            p1 = store.upsert_product(shop['id'], item_id=d1['item_id'], identity_status='verified',
                                      brand_state='target', seller_id=d1['seller_id'],
                                      title_display=d1['title_full'], title_source='intent_title')
            p2 = store.upsert_product(shop['id'], item_id=d2['item_id'], identity_status='verified',
                                      brand_state='target', seller_id=d2['seller_id'],
                                      title_display=d2['title_full'], title_source='intent_title')
            self.assertNotEqual(p1, p2)
            self.assertEqual(store.get_product(p1)['title_display'], title)
            self.assertEqual(store.get_product(p2)['title_display'], title)
            self.assertEqual(len(store.list_products()), 2)
            self.assertEqual(store.get_product_by_item(shop['id'], '111111111')['id'], p1)
            self.assertEqual(store.get_product_by_item(shop['id'], '222222222')['id'], p2)
        finally:
            store.close()

    def test_identity_conflict_other_brand_and_unknown(self):
        # 页面出现冲突 ID
        p_conf = FakeProduct('333333333', '龙牙测试软壳', detail_page_ids=['333333333', '444444444'])
        d, _, _, _ = parse_product_detail(p_conf)
        self.assertEqual(d['identity_status'], 'conflict')
        self.assertIn('商品ID与页面/列表冲突', '；'.join(d['identity_reasons']))
        # 卖家 ID 与配置不一致
        p_seller = FakeProduct('555555555', '龙牙测试软壳', seller_id='999999')
        d2, _, _, _ = parse_product_detail(p_seller)
        self.assertEqual(d2['identity_status'], 'conflict')
        # 其他品牌（混卖/授权店）
        p_other = FakeProduct('666666666', '爱默生战术软壳外套')
        strict_shop = FakeShop(name='Helikon授权店', brand_target='Helikon-Tex',
                               brand_policy='strict', seller_id='900002')
        d3, _, _, _ = parse_product_detail(p_other, strict_shop)
        self.assertEqual(d3['identity_status'], 'other_brand')
        # 归属不明：严格店 pending；官方旗舰店策略 verified
        p_unknown = FakeProduct('777777777', '战术软壳户外防护外套男')
        d4, _, _, _ = parse_product_detail(p_unknown, strict_shop)
        self.assertEqual(d4['identity_status'], 'pending')
        official_shop = FakeShop(name='示例旗舰店', brand_target='龙牙',
                                 brand_policy='official', seller_id='900001')
        p_unknown2 = FakeProduct('888888888', '战术软壳户外防护外套男', seller_id='900001')
        d5, _, _, _ = parse_product_detail(p_unknown2, official_shop)
        self.assertEqual(d5['identity_status'], 'verified')
        # 页面标题与 Intent 不一致 → 不得 verified
        p_title = FakeProduct('999999999', '龙牙战术长裤男', title_ui='完全不相关的另一件商品')
        d6, _, _, _ = parse_product_detail(p_title)
        self.assertNotEqual(d6['identity_status'], 'verified')
        self.assertTrue(any('页面标题' in r for r in d6['identity_reasons']))

    def test_list_ocr_parse_truncation_end_marker_and_advance(self):
        shop = FakeShop()
        products = [
            FakeProduct('101', '龙牙测试外套男春秋防风', list_title='龙牙测试外套男春秋防风',
                        list_price_text='¥399', list_sales='已售 30件'),
            FakeProduct('102', '龙牙战术长裤男秋冬加厚', list_title='龙牙战术长裤男秋冬加厚',
                        list_price_text='¥299', list_sales='已售 1万+件'),
            FakeProduct('103', 'Helikon-Tex 战术软壳', list_title='Helikon-Tex 战术软壳',
                        list_price_text='¥599', list_sales='已售 20件'),
        ]
        dev = FakeDevice(shop, products, per_screen=2)
        dev.state = 'list'
        dev.page = 0
        res1 = dev.capture_ocr()
        cards, unrecognized = parsing.extract_list_cards(res1.lines, {'brand_target': '龙牙'})
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]['title_raw'], '龙牙测试外套男春秋防风')
        self.assertEqual(cards[0]['price_cents'], 39900)
        self.assertEqual(cards[0]['brand_hint'], 'target')
        self.assertFalse(parsing.list_end_marker(res1.lines))
        total_text, total = parsing.parse_total_ocr(res1.lines)
        self.assertEqual(total, 3)
        self.assertFalse(parsing.list_advanced(res1.lines, res1.lines, {'brand_target': '龙牙'}))
        dev.page = 1
        res2 = dev.capture_ocr()
        self.assertTrue(parsing.list_end_marker(res2.lines))
        cards2, _ = parsing.extract_list_cards(res2.lines, {'brand_target': '龙牙'})
        self.assertEqual(len(cards2), 1)
        self.assertEqual(cards2[0]['brand_hint'], 'other')
        self.assertTrue(parsing.list_advanced(res1.lines, res2.lines, {'brand_target': '龙牙'}))
        # 重复标题同屏卡片生成不同临时键，不合并
        dup_title = '龙牙重复标题测试外套'
        dev_dup = FakeDevice(shop, [FakeProduct('201', dup_title, list_title=dup_title),
                                    FakeProduct('202', dup_title, list_title=dup_title)])
        dev_dup.state = 'list'
        res_dup = dev_dup.capture_ocr()
        dup_cards, _ = parsing.extract_list_cards(res_dup.lines, {'brand_target': '龙牙'})
        self.assertEqual(len(dup_cards), 2)
        self.assertNotEqual(dup_cards[0]['card_key'], dup_cards[1]['card_key'])

    def test_list_ocr_tolerates_split_sales_sort_glyph(self):
        lines = [
            OcrLine('钅 肖 量', 185, 638, 160, 35),
            OcrLine('上 新 价 格 ．', 323, 638, 229, 35),
            OcrLine('¥ 169 优 惠 后 已 售 500 +', 34, 1406, 368, 39),
        ]
        self.assertTrue(parsing.is_list_ocr(lines))
        self.assertEqual(parsing._sort_line_text('钅 肖 量'), '销量')
        merged = [
            OcrLine('钅 肖 量 上 新 价 格 ．', 185, 638, 300, 35),
            OcrLine('¥ 247 补 贴 后 已 售 400 +', 34, 1715, 368, 39),
        ]
        self.assertTrue(parsing.is_list_ocr(merged))

    def test_list_ocr_rejects_campaign_notice_line_as_title(self):
        """复现：活动/统计说明长句出现在卡片上方时会抢在真实标题前被选为标题（真机 49 屏部分扫描发现 1 例）。
        修复要求：拒绝说明文案作为标题候选；真实标题仍被正确选中；仅剩说明文案的卡记未识别、不编造标题。"""
        from ocr import OcrLine
        # 合成样例（不复制真实商品/页面原文数据）：说明句 + 真实标题 + 价格行
        notice = '活动说明：龙牙线上线下系列累计销量，统计截至2026年12月20日。'
        real_title = '〖龙牙〗三代轻量抓绒外套'
        lines = [
            OcrLine('综合', 30, 120, 80, 36), OcrLine('销量', 140, 120, 80, 36),
            OcrLine('价格', 250, 120, 80, 36),
            OcrLine(notice, 38, 1432, 700, 40),
            OcrLine(real_title, 42, 1476, 400, 44),
            OcrLine('¥299优惠后已售12', 38, 1542, 380, 40),
        ]
        cards, unrecognized = parsing.extract_list_cards(lines, {'brand_target': '龙牙'})
        self.assertEqual(len(cards), 1)
        self.assertEqual(unrecognized, 0)
        self.assertEqual(cards[0]['title_raw'], real_title)
        self.assertEqual(cards[0]['price_cents'], 29900)
        # 只有说明文案、没有真实标题时：不把说明句当标题，记未识别
        only_notice = [ln for ln in lines if ln.text != real_title]
        cards2, unrecognized2 = parsing.extract_list_cards(only_notice, {'brand_target': '龙牙'})
        self.assertEqual(cards2, [])
        self.assertGreaterEqual(unrecognized2, 1)
        # 带逗号/句号的长句（>28 字）即使不含说明关键词也不作标题
        self.assertFalse(parsing.is_title_candidate('龙牙系列户外服装,多场景适用,本店推荐,活动正在进行中,欢迎选购哦。'))
        self.assertTrue(parsing.is_title_candidate(real_title))

    def test_panel_inventory_noise_rejected(self):
        fixture = [
            ('颜色（6）', 48, 870, 260, 40),
            ('黑色', 80, 940, 120, 34),
            ('沙暴棕', 80, 990, 120, 34),
            ('龙牙保暖裤区别概览', 80, 1040, 360, 34),
            ('千人加', 80, 1090, 120, 34),
            ('超4千人加购', 80, 1140, 240, 34),
            ('近期热销', 80, 1190, 180, 34),
            ('尺码（4）', 48, 1280, 260, 40),
            ('160/78B（高160重105-129斤）', 80, 1350, 360, 34),
            ('170/80B', 80, 1400, 120, 34),
            ('170/86B', 80, 1450, 120, 34),
            ('160/78B160/84C', 80, 1500, 260, 34),
        ]
        lines = [OcrLine(t, x, y, w, h) for t, x, y, w, h in fixture]
        inv = parsing.parse_panel_inventory(lines)
        dims = {d['name']: [o['label'] for o in d['options']] for d in inv['dimensions']}
        self.assertEqual(dims['颜色'], ['黑色', '沙暴棕'])
        self.assertEqual(dims['尺码'], ['160/78B', '170/80B', '170/86B'])
        self.assertNotIn('龙牙保暖裤区别概览', dims['颜色'])
        self.assertNotIn('千人加', dims['颜色'])
        self.assertNotIn('160/78B160/84C', dims['尺码'])
        reasons = {n['reason'] for n in inv['noise_rejected']}
        self.assertIn('noise_marketing', reasons)
        self.assertTrue(any(i['code'] == 'count_mismatch' for i in inv['issues']))
        self.assertTrue(any(i['code'] == 'size_concat_or_deformed' for i in inv['issues']))
        noise_raws = {n['raw'] for n in inv['noise_rejected']}
        self.assertTrue({'龙牙保暖裤区别概览', '千人加', '超4千人加购', '近期热销'} <= noise_raws)
        # 无标题行的选项不得归入未命名规格
        inv2 = parsing.parse_panel_inventory([OcrLine('未命名规格', 80, 900, 180, 34),
                                             OcrLine('红色', 80, 950, 80, 34)])
        self.assertEqual(inv2['dimensions'], [])
        self.assertTrue(any(i['code'] == 'unknown_dimension' for i in inv2['issues']))
        # 直接校验若干畸形/噪声
        for dim, raw in [('颜色', '千人加'), ('颜色', '龙牙保暖裤区别概览'),
                         ('颜色', 'h深渊蓝（修身加强版）'), ('颜色', '（修身加强版）'),
                         ('颜色', '深蓝（直筒款'), ('尺码', '160/78B160/84C'),
                         ('颜色', '90%买家认为')]:
            label, reason, _ = parsing.validate_option_label(dim, raw)
            self.assertIsNone(label, f'{raw} 不应通过：{reason}')


class TestEvidenceStoreIsolation(unittest.TestCase):
    def test_old_db_refused_readonly_and_new_db_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            old = Path(td) / 'samples.sqlite'
            con = sqlite3.connect(old)
            con.execute('CREATE TABLE aliases(item_key TEXT, item_id TEXT)')
            con.execute("INSERT INTO aliases VALUES('fp:old','123456')")
            con.commit()
            con.close()
            before = util.sha256_bytes(old.read_bytes())
            store = None
            try:
                with self.assertRaises(IsolationError):
                    Store.connect(old)
                self.assertEqual(util.sha256_bytes(old.read_bytes()), before)
                new = Path(td) / 'research_v1.sqlite'
                store = Store.connect(new)
                self.assertEqual(store.schema_version(), SCHEMA_VERSION)
                tables = {r[0] for r in store.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn('raw_evidence', tables)
                self.assertIn('product_observations', tables)
                self.assertNotIn('aliases', tables)
                self.assertNotIn('visits', tables)
                row = store.db.execute("SELECT value FROM meta WHERE key='profile'").fetchone()
                self.assertEqual(row[0], 'fresh-isolated')
                self.assertEqual(util.sha256_bytes(old.read_bytes()), before)
            finally:
                if store:
                    store.close()
            # CLI 同样拒绝旧库
            code = cli.main(['init', '--db', str(old)])
            self.assertEqual(code, 4)
            self.assertEqual(util.sha256_bytes(old.read_bytes()), before)

    def test_evidence_append_only_whitelist_and_region_screenshot(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store.connect(Path(td) / 'r.sqlite')
            try:
                cid, shop, rid, ev = make_campaign_env(store, tmp_dir=td)
                ev_id = ev.record_json(
                    'detail_xml_whitelist',
                    {'title': '龙牙测试', 'password': 'p@ss', 'phone': '13800138000',
                     'nested': {'cookie': 'abc', 'buyer_nick': 'nick', 'ok': 1},
                     'items': list(range(250))},
                    source='test', campaign_id=cid, run_id=rid, shop_id=shop['id'])
                row = store.get_evidence(ev_id)
                payload = json.loads(row['payload_json'])
                raw = row['payload_json']
                for secret in ('p@ss', '13800138000', 'cookie', 'buyer_nick'):
                    self.assertNotIn(secret, raw)
                self.assertEqual(payload['nested']['ok'], 1)
                self.assertEqual(len(payload['items']), 200)
                self.assertEqual(row['truncated'], 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    store.db.execute("UPDATE raw_evidence SET note='x' WHERE id=?", (ev_id,))
                with self.assertRaises(sqlite3.IntegrityError):
                    store.db.execute("DELETE FROM raw_evidence WHERE id=?", (ev_id,))
                # 区域截图：小图落盘，只新建不覆盖
                png = make_region_png(120, 60)
                self.assertEqual(png_size(png), (120, 60))
                s1 = ev.record_region_screenshot(
                    'screenshot_title', png, region={'x1': 0, 'y1': 0, 'x2': 120, 'y2': 60},
                    source='test', campaign_id=cid, run_id=rid, shop_id=shop['id'])
                s2 = ev.record_region_screenshot(
                    'screenshot_title', png, region={'x1': 0, 'y1': 0, 'x2': 120, 'y2': 60},
                    source='test', campaign_id=cid, run_id=rid, shop_id=shop['id'])
                r1, r2 = store.get_evidence(s1), store.get_evidence(s2)
                self.assertNotEqual(r1['file_path'], r2['file_path'])
                self.assertTrue((Path(td) / r1['file_path']).is_file())
                self.assertTrue(ev.verify_file(r1))
                # 拒绝保存整屏截图
                with self.assertRaises(ValueError):
                    ev.record_region_screenshot(
                        'screenshot_title', make_region_png(1080, 2400),
                        region={'x1': 0, 'y1': 0, 'x2': 1080, 'y2': 2400},
                        source='test', campaign_id=cid, run_id=rid, shop_id=shop['id'])
                # 截图文件被篡改/删除可检测
                full = Path(td) / r1['file_path']
                full.write_bytes(b'broken')
                self.assertFalse(ev.verify_file(r1))
            finally:
                store.close()

    def test_workspace_old_databases_untouched(self):
        root = Path(__file__).resolve().parent.parent
        old_paths = [root / 'samples.sqlite', root / 'artifacts/longya-full/samples.sqlite',
                     root / 'artifacts/sku-v2/samples-work.sqlite']
        before = {str(p): (util.sha256_bytes(p.read_bytes()) if p.is_file() else None)
                  for p in old_paths}
        with tempfile.TemporaryDirectory() as td:
            store = Store.connect(Path(td) / 'fresh.sqlite')
            try:
                cid, shop, rid, ev = make_campaign_env(store, tmp_dir=td)
                self.assertGreater(cid, 0)
            finally:
                store.close()
        after = {str(p): (util.sha256_bytes(p.read_bytes()) if p.is_file() else None)
                 for p in old_paths}
        self.assertEqual(before, after)

    def test_cli_init_shop_campaign_status_and_run_gate(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / 'research_v1.sqlite')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli.main(['init', '--db', db]), 0)
                self.assertEqual(cli.main([
                    'add-shop', '--db', db, '--slot', '0', '--name', '示例旗舰店',
                    '--url', 'https://longya.tmall.com/?shop_id=700001',
                    '--brand', '龙牙', '--shop-id', '700001', '--seller-id', '900001']), 0)
                self.assertEqual(cli.main(['campaign', '--db', db, '--name', '测试轮次']), 0)
                self.assertEqual(cli.main(['status', '--db', db, '--json']), 0)
                self.assertEqual(cli.main(['summary', '--db', db, '--campaign', '1']), 0)
                self.assertEqual(cli.main(['verify', '--db', db,
                                           '--evidence-dir', str(Path(td) / 'evidence')]), 0)
            out = buf.getvalue()
            self.assertIn('research_v1', out)
            self.assertIn('示例旗舰店', out)
            self.assertIn('"ok": true', out)
            # run 未显式 --confirm-device 必须拒绝且不产生 run
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = cli.main(['run', '--db', db, '--campaign', '1', '--shop', '0'])
            self.assertEqual(code, 2)
            self.assertIn('暂停', err.getvalue())
            store = Store.connect(db)
            try:
                self.assertEqual(store.list_runs(), [])
                shop = store.get_shop(0)
                self.assertEqual(shop['verified'], 0)
                self.assertEqual(shop['status'], 'configured')
            finally:
                store.close()


class TestDirectDetailIdentity(unittest.TestCase):
    def test_direct_detail_uses_ui_title_only_when_direct_and_seller_verified(self):
        from tests.research_fakes import FakeProduct, FakeShop
        full = '龙牙测试软壳直筒长裤冬季加绒加厚直筒通勤防风户外休闲'
        p = FakeProduct('900000000002', full)
        shop = FakeShop()
        device = FakeDevice(shop, [p])
        device.state = 'detail'
        device.current = 0
        ui = device.dump_ui()
        intent = {'item_id': '900000000002', 'title': '', 'title_raw': '', 'title_decoded_once': '',
                  'seller_id': shop.seller_id, 'url': 'https://item.taobao.com/item.htm?id=900000000002',
                  'pic_path': '', 'price': '', 'sku_id': ''}
        shop_dict = {'name': shop.name, 'brand_target': shop.brand_target,
                     'seller_id': shop.seller_id, 'shop_id': shop.shop_id,
                     'brand_policy': shop.brand_policy, 'slot': 0}
        # 非定向模式：无 Intent title 且无列表卡 → 不得 verified
        self.assertEqual(parsing.parse_detail(ui, intent, None, shop_dict)['identity_status'], 'pending')
        # 定向模式但未证明店铺归属（Intent 无 seller_id 且未通过店铺页核对）→ 仍 pending
        intent_no_seller = dict(intent, seller_id='')
        self.assertEqual(parsing.parse_detail(ui, intent_no_seller, None, shop_dict,
                                              direct=True)['identity_status'], 'pending')
        # 定向模式：UI 标题足够长且 seller_id 已核对 → verified
        d = parsing.parse_detail(ui, intent, None, shop_dict, direct=True)
        self.assertEqual(d['identity_status'], 'verified')
        self.assertEqual(d['title_source'], 'ui_title')
        self.assertEqual(d['title_full'], full)
        self.assertEqual(d['item_id'], '900000000002')
        # 定向模式：店铺归属经详情页“店铺”按钮页面核对 → verified
        d2 = parsing.parse_detail(ui, intent_no_seller, None, shop_dict, direct=True,
                                  direct_shop_verified=True)
        self.assertEqual(d2['identity_status'], 'verified')
        self.assertEqual(d2['seller_id'], shop.seller_id)


if __name__ == '__main__':
    unittest.main()
