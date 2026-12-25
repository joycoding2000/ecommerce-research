"""L1 列表基础调查 / 增量分类 / 断点续采状态 的离线回归测试。"""
import json
import sqlite3
import unittest

import core
import listscan
import realwalk
import walk
from ocr import OcrLine, OcrResult

SHOP = {'slot': 1, 'name': '示例授权专营店', 'url': 'https://shop900000002.taobao.com/',
        'brand': 'Helikon-Tex', 'relation': '授权店（用户指定，待核实）', 'shop_id': '900000002',
        'seller_id': '910000002'}


def _ocr(lines):
    return OcrResult(width=1080, height=2400,
                     lines=[OcrLine(text=t, x=x, y=y, w=w, h=h) for t, x, y, w, h in lines])


def _item(key, title, price, sales, col='L'):
    return {'list_key': key, 'title': title, 'col': col, 'price_text': f'¥{price}优惠后{sales}',
            'price_label': '优惠后价', 'price_cents': round(price * 100), 'sales': sales,
            'extras': [], 'brand_state': 'target', 'brand_evidence': '标题命中品牌词：Helikon-Tex',
            'item_id': '', 'seen_count': 1}


class TestListScan(unittest.TestCase):
    def setUp(self):
        self.db = core.connect(':memory:')
        listscan.init(self.db)
        self.db.execute("INSERT INTO shops(slot,name,url,brand,relation,shop_id,seller_id) VALUES(0,?,?,?,?,?,?)",
                        (SHOP['name'], SHOP['url'], SHOP['brand'], SHOP['relation'],
                         SHOP['shop_id'], SHOP['seller_id']))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _new_scan(self):
        cur = self.db.execute("INSERT INTO list_scans(shop,shop_name,started,status) VALUES(?,?,?,?)",
                              (SHOP['url'], SHOP['name'], core.now_iso(), '运行中'))
        self.db.commit()
        return int(cur.lastrowid)

    def test_list_key_stable_across_price_and_sales_jitter(self):
        k1 = listscan.list_key_for('Helikon赫利肯L', 'L')
        k2 = listscan.list_key_for('HeIikon 赫利肯 L', 'L')
        self.assertEqual(k1, k2)
        # 换列只换展示位置，不生成新品（列号不参与身份键）
        self.assertEqual(k1, listscan.list_key_for('Helikon赫利肯L', 'R'))

    def test_field_coverage_rates(self):
        items = [
            {'title': 'Helikon赫利肯L', 'price_cents': 16500, 'sales': '已售1000+', 'extras': ['官方立减'],
             'brand_state': 'target', 'item_id': '', 'image_url': ''},
            {'title': '爱默生新品秋冬', 'price_cents': 25900, 'sales': '', 'extras': [],
             'brand_state': 'other', 'item_id': '', 'image_url': ''},
            {'title': '无品牌商品', 'price_cents': None, 'sales': '', 'extras': [],
             'brand_state': 'unknown', 'item_id': '', 'image_url': ''},
        ]
        cov = listscan.field_coverage(items)
        self.assertEqual(cov['total_items'], 3)
        self.assertEqual(cov['price']['count'], 2)
        self.assertEqual(cov['price']['rate'], 0.6667)
        self.assertEqual(cov['sales']['count'], 1)
        self.assertEqual(cov['brand_known_from_title']['count'], 2)
        self.assertEqual(cov['item_id']['count'], 0)
        self.assertEqual(cov['image_url']['count'], 0)

    def test_incremental_new_changed_unchanged_delisted(self):
        a = _item('li:a', 'Helikon赫利肯L1级保暖', 165, '已售1000+')
        b = _item('li:b', 'Helikon赫利肯L2速干', 255, '已售500+', 'R')
        s1 = listscan._finish_scan(self.db, SHOP, self._new_scan(), [a, b], '完成', '', 4, 0, True, 20.0,
                                   False, True)
        self.assertEqual(s1['incremental'], {'新增': 2, '变化': 0, '未变化': 0, '疑似下架': 0})
        self.assertEqual(s1['per100_items_seconds'], 1000.0)
        self.assertTrue(s1['end_marker'])
        a2 = _item('li:a', 'Helikon赫利肯L1级保暖', 165, '已售1000+')
        b2 = _item('li:b', 'Helikon赫利肯L2速干', 245, '已售500+', 'R')
        c2 = _item('li:c', 'Helikon赫利肯L3软壳', 399, '已售200+')
        s2 = listscan._finish_scan(self.db, SHOP, self._new_scan(), [a2, b2, c2], '完成', '', 5, 1, True, 25.0,
                                   False, True)
        self.assertEqual(s2['incremental'], {'新增': 1, '变化': 1, '未变化': 1, '疑似下架': 0})
        # 第三次扫描：c 消失 → 完整通过后标记疑似下架；b 价格不变 → 未变化
        s3 = listscan._finish_scan(self.db, SHOP, self._new_scan(), [a2, b2], '完成', '', 4, 0, True, 18.0,
                                   False, True)
        self.assertEqual(s3['incremental'], {'新增': 0, '变化': 0, '未变化': 2, '疑似下架': 1})
        rows = {r[0]: r for r in self.db.execute(
            "SELECT list_key, price_cents, status_vs_prev, missing_since_scan FROM list_items WHERE shop=?",
            (SHOP['url'],)).fetchall()}
        self.assertEqual(rows['li:a'][2], '未变化')
        self.assertEqual(rows['li:b'][1], 24500)
        self.assertEqual(rows['li:b'][2], '未变化')
        self.assertEqual(rows['li:c'][2], '疑似下架')
        self.assertIsNotNone(rows['li:c'][3])
        self.assertIsNone(rows['li:a'][3])
        snaps = self.db.execute("SELECT COUNT(*) FROM list_snapshots WHERE shop=?", (SHOP['url'],)).fetchone()[0]
        self.assertEqual(snaps, 7)

    def test_walk_state_save_resume_and_clear(self):
        realwalk.save_walk_state(self.db, SHOP['url'], 7, _ocr([('龙 牙 测 试', 203, 1701, 280, 38)]))
        st = realwalk.load_walk_state(self.db, SHOP['url'])
        self.assertEqual(st['batch'], 7)
        same = _ocr([('龙 牙 测 试', 203, 1701, 280, 38)])
        self.assertTrue(realwalk.can_resume_screen(st['last_text_sig'], same))
        diff = _ocr([('二 代 龙 牙 测 试', 734, 1701, 283, 38)])
        self.assertFalse(realwalk.can_resume_screen(st['last_text_sig'], diff))
        realwalk.clear_walk_state(self.db, SHOP['url'])
        self.assertEqual(realwalk.load_walk_state(self.db, SHOP['url']), {})

    def test_fuzzy_canonicalize_keeps_unknown_id_separate(self):
        self.db.execute(
            "INSERT INTO visits(shop,item_key,item_id,title,list_title,list_sales,state) VALUES(?,?,?,?,?,?,?)",
            (SHOP['url'], '9000000000013', '9000000000013', '龙牙测试PRO战术连帽棉服保暖夹克外套男士休闲拉链棉衣',
             '龙牙测试PRO战术连帽棉服', '已售100+', '已访问-待核价'))
        self.db.commit()
        card = walk.Card(key='fp:dupe', item_id='', title='一牙测试PRO战木连帽棉服', tap=(200, 1400),
                         price_label='优惠后价', price_cents=109900, price_text='¥1099优惠后已售100+',
                         sales='已售100+', brand_state='target', brand_evidence='')
        out = realwalk._canonicalize_real_cards(self.db, SHOP['url'], {'fp:dupe': card})
        # 列表无 ID：禁止按标题模糊/前缀自动合并；保留独立观测并附弱关联候选
        self.assertEqual(list(out), ['fp:dupe'])
        hints = out['fp:dupe'].raw_evidence.get('weak_association_candidates', [])
        self.assertTrue(any(h['item_id'] == '9000000000013' for h in hints))
        self.assertIn('不自动合并', out['fp:dupe'].raw_evidence.get('identity_rule', ''))
        self.assertEqual(walk.norm_text('一牙测试PRO战木连帽棉服'), '龙牙测试pro战术连帽棉服')


if __name__ == '__main__':
    unittest.main()
