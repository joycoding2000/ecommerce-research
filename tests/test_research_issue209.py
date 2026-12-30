"""Issue #209 回归测试：列表 OCR 规范化清洗 + 多店列表确定性汇总导出（纯离线、零真机）。

覆盖：
1. 实库确证 OCR 噪声的确定性纯函数规范化（Helikon 混淆 / 热钅肖 / T忄血 / 正常文本不被误伤 / 截断不补字）；
2. 销量口径隔离解析（已售 vs 全网热销严格分列、unknown、不推算 GMV/成交额）；
3. 多店只读汇总（强制 mode=ro、输入库 SHA-256 零变化、无 wal/shm/journal 残留、确定性 JSON/MD 字节一致）；
4. CLI `list-summary` 子命令与 --brand helikon 兼容 Helikon/赫利肯。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from research import cli, list_summary, parsing


def _make_list_db(path: Path, *, shop_name: str, brand_target: str, screens: int,
                  end_marker: int, cards: list[dict]) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript('''
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE shops(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand_target TEXT NOT NULL,
            verified INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE list_scans(
            id INTEGER PRIMARY KEY, status TEXT NOT NULL, screens INTEGER NOT NULL,
            cards_seen INTEGER NOT NULL, cards_unique INTEGER NOT NULL,
            unrecognized INTEGER NOT NULL DEFAULT 0, end_marker INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE list_cards(
            id INTEGER PRIMARY KEY, screen_no INTEGER NOT NULL, col TEXT NOT NULL DEFAULT '',
            title_raw TEXT NOT NULL DEFAULT '', price_text TEXT NOT NULL DEFAULT '',
            price_label TEXT NOT NULL DEFAULT '', price_cents INTEGER,
            sales_raw TEXT NOT NULL DEFAULT '', rank_raw TEXT NOT NULL DEFAULT '',
            extras_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'listed_only'
        );
        CREATE TABLE products(id INTEGER PRIMARY KEY);
        ''')
        conn.execute("INSERT INTO meta VALUES('schema_version', 'research_v1')")
        conn.execute('INSERT INTO shops(id, name, brand_target, verified) VALUES(1, ?, ?, 0)',
                     (shop_name, brand_target))
        conn.execute(
            'INSERT INTO list_scans(id, status, screens, cards_seen, cards_unique, unrecognized, end_marker) '
            'VALUES(1, ?, ?, ?, ?, 0, ?)',
            ('in_progress', screens, len(cards), len(cards), end_marker))
        for i, card in enumerate(cards, 1):
            conn.execute(
                'INSERT INTO list_cards(id, screen_no, col, title_raw, price_text, price_label, '
                'price_cents, sales_raw, rank_raw, extras_json, status) '
                'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (i, card.get('screen_no', 1), card.get('col', 'L'), card.get('title_raw', ''),
                 card.get('price_text', ''), card.get('price_label', ''), card.get('price_cents'),
                 card.get('sales_raw', ''), card.get('rank_raw', ''), '[]',
                 card.get('status', 'listed_only')))
        conn.commit()
    finally:
        conn.close()


def _sample_cards_a() -> list[dict]:
    return [
        {'title_raw': 'HeIikon赫利肯抓绒衣', 'price_text': '¥271优惠后已售4000+',
         'price_label': '优惠后价', 'price_cents': 27100, 'sales_raw': '已售4000+',
         'rank_raw': '本店抓绒衣热钅肖第1名'},
        {'title_raw': '赫利肯战术裤', 'price_text': '¥199优惠后已售0',
         'price_label': '优惠后价', 'price_cents': 19900, 'sales_raw': '已售0',
         'rank_raw': '本店T忄血热钅肖第2名'},
        {'title_raw': '爱默生软壳夹克', 'price_text': '¥599已售100+',
         'price_label': '列表价', 'price_cents': 59900, 'sales_raw': '已售100+', 'rank_raw': ''},
        {'title_raw': '无品牌标题', 'price_text': '¥1099全网热销500+',
         'price_label': '列表价', 'price_cents': 109900, 'sales_raw': '全网热销500+', 'rank_raw': ''},
        {'title_raw': '普通短袖T恤', 'price_text': '¥100',
         'price_label': '列表价', 'price_cents': 10000, 'sales_raw': '', 'rank_raw': ''},
    ]


def _sample_cards_b() -> list[dict]:
    return [
        {'title_raw': '龙牙战术裤', 'price_text': '¥299已售50',
         'price_label': '列表价', 'price_cents': 29900, 'sales_raw': '已售50',
         'rank_raw': '本店裤装热钅肖第1名'},
        {'title_raw': 'Helikon赫利肯帽', 'price_text': '¥51已售1000+',
         'price_label': '列表价', 'price_cents': 5100, 'sales_raw': '已售1000+', 'rank_raw': ''},
    ]


class TestListOcrNormalizationIssue209(unittest.TestCase):
    def test_helikon_variants_normalized_and_normal_text_untouched(self):
        self.assertEqual(parsing.normalize_list_ocr_text('HeIikon赫利肯L'), 'Helikon赫利肯L')
        self.assertEqual(parsing.normalize_list_ocr_text('He1ikon 抓绒'), 'Helikon 抓绒')
        self.assertEqual(parsing.normalize_list_ocr_text('helikon赫利肯u'), 'Helikon赫利肯u')
        self.assertEqual(parsing.normalize_list_ocr_text('HE凵KON赫利肯'), 'Helikon赫利肯')
        # 正常/已是规范写法不被误伤
        for text in ('Helikon赫利肯', '赫利肯', '普通战术裤', 'T恤', '热销第1名', 'HELLO WORLD'):
            self.assertEqual(parsing.normalize_list_ocr_text(text), text)
        self.assertEqual(parsing.normalize_list_ocr_text(''), '')
        self.assertEqual(parsing.normalize_list_ocr_text(None), '')
        # 截断/不完整噪声不猜测补字
        for text in ('HeIik', 'HeIiko', 'He1ik', 'he凵ko', 'T忄', '热钅', '钅'):
            self.assertEqual(parsing.normalize_list_ocr_text(text), text)

    def test_chinese_split_radicals_restored(self):
        self.assertEqual(parsing.normalize_list_ocr_text('本店抓绒衣热钅肖第1名'), '本店抓绒衣热销第1名')
        self.assertEqual(parsing.normalize_list_ocr_text('本店速干T忄血热钅肖第1名'), '本店速干T恤热销第1名')
        self.assertEqual(parsing.normalize_list_rank('本店T忄血收藏第2名'), '本店T恤收藏第2名')
        self.assertEqual(parsing.normalize_list_rank('本店牛仔裤收藏第1名'), '本店牛仔裤收藏第1名')

    def test_count_noise_helper(self):
        self.assertEqual(
            parsing.count_list_ocr_noise('HeIikon热钅肖T忄血helikon'),
            {'helikon_variant': 2, 'split_xiao': 1, 'split_xu': 1})
        self.assertEqual(
            parsing.count_list_ocr_noise('Helikon热销T恤'),
            {'helikon_variant': 0, 'split_xiao': 0, 'split_xu': 0})
        self.assertEqual(
            parsing.count_list_ocr_noise(None),
            {'helikon_variant': 0, 'split_xiao': 0, 'split_xu': 0})


class TestListSalesIsolationIssue209(unittest.TestCase):
    def test_sold_scope_parse_and_tiers(self):
        p = parsing.parse_list_sales('已售4000+')
        self.assertEqual(p['scope'], 'sold')
        self.assertEqual(p['scope_label'], '已售')
        self.assertEqual(p['amount'], 4000)
        self.assertTrue(p['is_lower_bound'])
        self.assertEqual(p['amount_text'], '4000+')
        self.assertEqual(p['tier'], '100+')
        self.assertEqual(parsing.parse_list_sales('已售0')['tier'], '0')
        self.assertEqual(parsing.parse_list_sales('已售5')['tier'], '1-9')
        self.assertEqual(parsing.parse_list_sales('已售23')['tier'], '10-49')
        self.assertEqual(parsing.parse_list_sales('已售64')['tier'], '50-99')
        self.assertEqual(parsing.parse_list_sales('已售100+')['tier'], '100+')
        self.assertEqual(parsing.parse_list_sales('已售1000')['tier'], '100+')
        self.assertFalse(parsing.parse_list_sales('已售1000')['is_lower_bound'])
        w = parsing.parse_list_sales('已售2万+')
        self.assertEqual(w['scope'], 'sold')
        self.assertEqual(w['amount'], 20000)
        self.assertEqual(w['tier'], '100+')
        self.assertTrue(w['is_lower_bound'])

    def test_platform_hot_scope_never_mixed_with_sold(self):
        p = parsing.parse_list_sales('全网热销500+')
        self.assertEqual(p['scope'], 'platform_hot')
        self.assertEqual(p['scope_label'], '全网热销')
        self.assertEqual(p['keyword'], '全网热销')
        self.assertEqual(p['amount'], 500)
        self.assertEqual(p['tier'], '100+')
        bare = parsing.parse_list_sales('热销100+')
        self.assertEqual(bare['scope'], 'platform_hot')
        self.assertEqual(bare['tier'], '100+')
        self.assertEqual(parsing.parse_list_sales('全网热销')['scope'], 'platform_hot')
        self.assertIsNone(parsing.parse_list_sales('全网热销')['amount'])
        self.assertEqual(parsing.parse_list_sales('全网热销')['tier'], 'unknown')

    def test_unknown_and_garbled_values(self):
        for raw in ('', None, '   ', 'abc', '未知'):
            p = parsing.parse_list_sales(raw)
            self.assertEqual(p['scope'], 'unknown')
            self.assertEqual(p['tier'], 'unknown')
            self.assertIsNone(p['amount'])
        garbled = parsing.parse_list_sales('已售弘')
        self.assertEqual(garbled['scope'], 'sold')
        self.assertIsNone(garbled['amount'])
        self.assertEqual(garbled['tier'], 'unknown')
        # 绝不输出 GMV/成交额/推算字段
        keys = set(parsing.parse_list_sales('已售4000+').keys())
        self.assertFalse(any('gmv' in k.lower() or 'revenue' in k.lower() for k in keys))
        self.assertEqual(keys, {
            'raw', 'normalized', 'scope', 'scope_label', 'keyword', 'amount_text',
            'amount', 'is_lower_bound', 'tier',
        })


class TestListSummaryExportIssue209(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_a = self.tmp / 'shop_a.sqlite'
        self.db_b = self.tmp / 'shop_b.sqlite'
        _make_list_db(self.db_a, shop_name='甲店', brand_target='helikon-tex', screens=4,
                      end_marker=0, cards=_sample_cards_a())
        _make_list_db(self.db_b, shop_name='乙店', brand_target='龙牙', screens=2,
                      end_marker=1, cards=_sample_cards_b())

    def tearDown(self):
        self._tmp.cleanup()

    def _sha(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_build_summary_counts_and_scope(self):
        before = {p: self._sha(p) for p in (self.db_a, self.db_b)}
        summary = list_summary.build_summary([self.db_a, self.db_b], top_n=15)
        self.assertEqual(summary['schema'], 'ecom-list-summary/1')
        self.assertEqual(len(summary['databases']), 2)
        a, b = summary['databases']
        # 库元信息
        self.assertEqual(a['meta']['path'], 'shop_a.sqlite')
        self.assertEqual(a['meta']['sha256'], before[self.db_a])
        self.assertEqual(a['meta']['integrity_check'], 'ok')
        self.assertEqual(a['meta']['shop_name'], '甲店')
        self.assertEqual(a['meta']['screens'], 4)
        self.assertFalse(a['meta']['end_marker'])
        self.assertEqual(a['meta']['raw_cards'], 5)
        self.assertEqual(a['meta']['products_detail_count'], 0)
        self.assertEqual(a['meta']['observation_scope'], 'listed_only')
        self.assertTrue(a['meta']['weak_observation'])
        self.assertTrue(a['meta']['not_full_store_denominator'])
        self.assertTrue(b['meta']['end_marker'])
        self.assertEqual(b['meta']['raw_cards'], 2)
        # 品牌拆分：甲店默认取店铺目标品牌 helikon-tex（兼容 Helikon/赫利肯）
        bb = a['brand_breakdown']
        self.assertEqual(bb['focus_brand'], 'helikon-tex')
        self.assertIn('helikon', bb['focus_aliases'])
        self.assertIn('赫利肯', bb['focus_aliases'])
        self.assertEqual(bb['focus_count'], 2)
        self.assertEqual(bb['other_recognized_count'], 1)
        self.assertEqual(bb['unmatched_or_truncated_count'], 2)
        self.assertEqual(bb['recognized_brand_counts'], {'爱默生': 1})
        bb_b = b['brand_breakdown']
        self.assertEqual(bb_b['focus_brand'], '龙牙')
        self.assertEqual(bb_b['focus_count'], 1)
        self.assertEqual(bb_b['other_recognized_count'], 1)
        self.assertEqual(bb_b['recognized_brand_counts'], {'helikon-tex': 1})
        # 价带与展示价统计
        bands = {x['label']: x['count'] for x in a['price_bands']['bands']}
        self.assertEqual(bands, {'<200': 2, '200-399': 1, '400-599': 1, '600-999': 0, '≥1000': 1})
        st = a['price_bands']['stats']
        self.assertEqual(st['median_yuan'], 271.0)
        self.assertEqual(st['mean_yuan'], 453.6)
        self.assertEqual(st['min_yuan'], 100.0)
        self.assertEqual(st['max_yuan'], 1099.0)
        self.assertEqual(st['missing_count'], 0)
        # 品类初盘
        cats = a['categories']['counts']
        self.assertEqual(cats['裤装'], 1)
        self.assertEqual(cats['软壳'], 1)
        self.assertEqual(cats['抓绒·夹克'], 1)
        self.assertEqual(cats['衬衫·T恤·内衣'], 1)
        self.assertEqual(cats['其他/未定'], 1)
        # 分口径销量梯队：已售与全网热销严格分列
        sales = a['sales_tiers']
        self.assertEqual(sales['sold']['cards'], 3)
        self.assertEqual(sales['sold']['tiers']['0'], 1)
        self.assertEqual(sales['sold']['tiers']['100+'], 2)
        self.assertEqual(sales['platform_hot']['cards'], 1)
        self.assertEqual(sales['platform_hot']['tiers']['100+'], 1)
        self.assertEqual(sales['platform_hot']['tiers']['0'], 0)
        self.assertEqual(sales['unknown_scope_cards'], 1)
        sales_b = b['sales_tiers']
        self.assertEqual(sales_b['sold']['cards'], 2)
        self.assertEqual(sales_b['sold']['tiers']['50-99'], 1)
        self.assertEqual(sales_b['sold']['tiers']['100+'], 1)
        self.assertEqual(sales_b['platform_hot']['cards'], 0)
        # OCR 规范化命中统计（仅派生字段）
        norm_a = a['normalization']
        self.assertEqual(norm_a['pattern_hits'],
                         {'helikon_variant': 1, 'split_xiao': 2, 'split_xu': 1})
        self.assertEqual(norm_a['token_hits'], {'HeIikon': 1, 'T忄血': 1, '热钅肖': 2})
        self.assertEqual(norm_a['cards_changed'], 2)
        self.assertEqual(norm_a['fields_changed'],
                         {'title_raw': 1, 'rank_raw': 2, 'sales_raw': 0})
        # Top-N：按口径优先级+可见销量降序，展示规范标题并保留原 OCR/截断标识
        top = a['top_products']
        self.assertEqual(len(top), 5)
        self.assertEqual([t['sales_scope'] for t in top], ['sold', 'sold', 'sold', 'platform_hot', 'unknown'])
        self.assertEqual(top[0]['title_raw'], 'HeIikon赫利肯抓绒衣')
        self.assertEqual(top[0]['title_display'], 'Helikon赫利肯抓绒衣')
        self.assertTrue(top[0]['title_ocr_changed'])
        self.assertTrue(top[0]['title_truncated'])
        self.assertEqual(top[0]['rank_raw'], '本店抓绒衣热钅肖第1名')
        self.assertEqual(top[0]['rank_display'], '本店抓绒衣热销第1名')
        self.assertEqual(top[0]['price_yuan'], 271.0)
        self.assertEqual(top[0]['sales_tier'], '100+')
        self.assertEqual(top[1]['title_display'], '爱默生软壳夹克')
        self.assertEqual(top[1]['sales_tier'], '100+')
        self.assertEqual(top[2]['title_display'], '赫利肯战术裤')
        self.assertFalse(top[2]['title_truncated'])
        self.assertEqual(top[2]['sales_tier'], '0')
        self.assertEqual(top[3]['sales_scope_label'], '全网热销')
        self.assertEqual(top[4]['sales_scope'], 'unknown')
        self.assertEqual(top[4]['sales_tier'], 'unknown')
        # 只读：输入库 SHA-256 零变化、无 wal/shm/journal 残留
        for p in (self.db_a, self.db_b):
            self.assertEqual(self._sha(p), before[p])
            for suffix in ('-wal', '-shm', '-journal'):
                self.assertFalse(Path(str(p) + suffix).exists(), str(p) + suffix)

    def test_top_n_limit_and_brand_override(self):
        summary = list_summary.build_summary(
            [self.db_a, self.db_b], focus_brand='helikon', top_n=3)
        self.assertEqual(summary['options']['focus_brand'], 'helikon-tex')
        self.assertIn('Helikon', [a.capitalize() for a in summary['options']['focus_aliases']])
        a, b = summary['databases']
        self.assertEqual(a['brand_breakdown']['focus_count'], 2)
        self.assertEqual(len(a['top_products']), 3)
        # --brand helikon 应用于乙店：Helikon帽命中关注品牌，龙牙归其他已识别品牌
        self.assertEqual(b['brand_breakdown']['focus_brand'], 'helikon-tex')
        self.assertEqual(b['brand_breakdown']['focus_count'], 1)
        self.assertEqual(b['brand_breakdown']['other_recognized_count'], 1)
        self.assertEqual(b['brand_breakdown']['recognized_brand_counts'], {'龙牙': 1})
        empty_top = list_summary.build_summary([self.db_b], top_n=0)
        self.assertEqual(empty_top['databases'][0]['top_products'], [])

    def test_deterministic_outputs_and_cli(self):
        out1_json = self.tmp / 'out1' / 'summary.json'
        out1_md = self.tmp / 'out1' / 'summary.md'
        out2_json = self.tmp / 'out2' / 'summary.json'
        out2_md = self.tmp / 'out2' / 'summary.md'
        before = {p: self._sha(p) for p in (self.db_a, self.db_b)}
        outputs = []
        for out_json, out_md in ((out1_json, out1_md), (out2_json, out2_md)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main([
                    'list-summary', '--db', str(self.db_a), '--db', str(self.db_b),
                    '--out-json', str(out_json), '--out-md', str(out_md), '--top', '15'])
            self.assertEqual(rc, 0)
            outputs.append(json.loads(buf.getvalue()))
        self.assertEqual(out1_json.read_bytes(), out2_json.read_bytes())
        self.assertEqual(out1_md.read_bytes(), out2_md.read_bytes())
        self.assertTrue(outputs[0]['ok'])
        self.assertEqual(len(outputs[0]['databases']), 2)
        self.assertEqual(outputs[0]['written']['out_json_sha256'],
                         outputs[1]['written']['out_json_sha256'])
        data = json.loads(out1_json.read_text(encoding='utf-8'))
        self.assertEqual([d['meta']['shop_name'] for d in data['databases']], ['甲店', '乙店'])
        md = out1_md.read_text(encoding='utf-8')
        self.assertIn('多店列表确定性汇总', md)
        self.assertIn('Helikon赫利肯抓绒衣', md)
        self.assertIn('本店抓绒衣热销第1名', md)
        self.assertIn('已售', md)
        self.assertIn('全网热销', md)
        # 仍然只读
        for p in (self.db_a, self.db_b):
            self.assertEqual(self._sha(p), before[p])
            for suffix in ('-wal', '-shm', '-journal'):
                self.assertFalse(Path(str(p) + suffix).exists())

    def test_missing_db_fails_closed_without_creating_files(self):
        missing = self.tmp / 'missing.sqlite'
        with self.assertRaises(FileNotFoundError):
            list_summary.build_summary([missing])
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
