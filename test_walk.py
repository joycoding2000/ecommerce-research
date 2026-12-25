import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import core
import walk
from fakes import DEFAULT_SHOP, FakeDevice, item
from ui import hierarchy, node_xml, parse_ui


@contextmanager
def fake_device(fake):
    with patch('walk.ensure_device', return_value='adb'), \
         patch('walk.shell', side_effect=fake.shell), \
         patch('walk.time.sleep', lambda *_: None):
        yield fake


class Base(unittest.TestCase):
    def setUp(self):
        self.db = core.connect(':memory:')
        walk.init(self.db)
        self.shop = dict(DEFAULT_SHOP)
        walk.configure(self.db, {'name0': self.shop['name'], 'url0': self.shop['url']})

    def tearDown(self):
        self.db.close()

    def rows(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()


class TestConfigure(Base):
    def test_shops(self):
        f = dict(name0=self.shop['name'], url0=self.shop['url'])
        for i in range(1, 4):
            f.update({'name' + str(i): str(i), 'url' + str(i): f'https://shop{i}.tmall.com/'})
        walk.configure(self.db, f)
        shops = self.rows('SELECT slot,name,brand,relation,shop_id FROM shops ORDER BY slot')
        self.assertEqual(len(shops), 4)
        self.assertEqual(shops[0][2:], ('龙牙', '官方直营（用户指定，待核实）', '123456'))
        self.assertEqual(shops[1][2:], ('Helikon-Tex', '授权店（用户指定，待核实）', ''))
        for u in ['http://shop.taobao.com/', 'https://x.taobao.com.example.org/', 'https://x.taobao.com/;bad']:
            with self.assertRaises(ValueError):
                walk.configure(self.db, dict(f, url1=u))
        with self.assertRaises(ValueError):
            walk.configure(self.db, dict(f, name1='', url1='https://x.tmall.com/'))
        with self.assertRaises(ValueError):
            walk.configure(self.db, {'name0': '重复', 'url0': 'https://a.tmall.com/',
                                     'name1': '重复', 'url1': 'https://b.tmall.com/'})
        with self.assertRaises(ValueError):
            walk.configure(self.db, {'name0': '店A', 'url0': 'https://a.tmall.com/',
                                     'name1': '店B', 'url1': 'https://a.tmall.com/'})
        # 空行允许
        walk.configure(self.db, {'name0': self.shop['name'], 'url0': self.shop['url'], 'name2': '', 'url2': '',
                                 'name1': '  ', 'url1': ''})
        self.assertEqual(self.rows('SELECT COUNT(*) FROM shops')[0][0], 1)

    def test_legacy_visits_migration(self):
        db = core.connect(':memory:')
        db.execute('''CREATE TABLE visits(shop TEXT,item TEXT,title TEXT,prices TEXT,sales TEXT,
                      state TEXT,stamp TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(shop,item))''')
        db.execute("INSERT INTO visits(shop,item,title,state) VALUES('https://s.taobao.com/','12345','旧标题','待访问')")
        walk.init(db)
        row = db.execute('SELECT item_key,item_id,title,id_status FROM visits').fetchone()
        self.assertEqual(tuple(row), ('12345', '12345', '旧标题', '已识别'))
        db.close()

    def test_geo_fallback_and_helpers(self):
        raw = hierarchy(
            node_xml('示例旗舰店', bounds=(0, 0, 720, 80)),
            node_xml('综合', bounds=(10, 90, 100, 130)), node_xml('销量', bounds=(120, 90, 220, 130)),
            node_xml('全部宝贝 (2)', bounds=(300, 90, 600, 130)),
            node_xml('龙牙战术裤男户外', bounds=(40, 200, 600, 250)),
            node_xml('券后 ¥299', bounds=(40, 260, 260, 300)),
            node_xml('已售 5件', bounds=(300, 260, 500, 300)),
            node_xml('¥399', bounds=(40, 900, 200, 940)),
        )
        ui = parse_ui(raw)
        cards, unrecognized = walk.extract_cards(ui, self.shop)
        self.assertEqual(len(cards), 1)
        self.assertEqual(unrecognized, 1)
        card = next(iter(cards.values()))
        self.assertEqual(card.title, '龙牙战术裤男户外')
        self.assertEqual(card.tap, (320, 225))
        self.assertEqual(card.price_cents, 29900)
        self.assertEqual(card.price_label, '券后价')
        self.assertTrue(card.key.startswith('fp:'))
        self.assertEqual(walk.parse_list_total(['全部宝贝 (24)']), ('全部宝贝 (24)', 24))
        self.assertEqual(walk.mask_text('电话 13800138000 邮箱 a@b.com @user 订单 2026122312345 https://x.cn/a'),
                         '电话 1********** 邮箱 [邮箱已脱敏] @*** 订单 [数字已脱敏] [链接已脱敏]')
        self.assertEqual(walk.classify_brand('5.11 战术裤', self.shop)[0], 'other')
        self.assertEqual(walk.classify_brand('Helikon 战术裤', {'brand': 'Helikon-Tex'})[0], 'target')
        self.assertEqual(walk.classify_category('龙牙战术软壳裤'), '裤装')
        self.assertEqual(walk.classify_category('Helikon 战术外套'), '外套')


class TestWalk(Base):
    def test_full_survey_resume_and_reviews(self):
        items = [
            item('龙牙测试外套男春秋防风', id='12345'),
            item('龙牙战术长裤男户外工装', id='22345', detail_price='到手价 ¥359.00',
                 extra_prices=('活动价 ¥369.00',), article_no='LY-P-002', review_entry=''),
            item('龙牙短袖T恤男夏季', id=None, detail_id=False, share_desc='32345',
                 detail_price='券后价 ¥99.00', extra_prices=(), sales='月销 2万+', article_no='LY-T-003',
                 review_entry=''),
            item('龙牙战术腰带', id='42345', detail_id=False, extra_prices=('券后价 ¥79.00',),
                 detail_price='预估到手价 ¥69.00', sales='已售 5件', review_entry=''),
        ]
        fake = FakeDevice(self.shop, items, per_screen=2, block_on_detail_index=1)
        with fake_device(fake):
            with self.assertRaises(WalkError := ValueError) as cm:
                walk.walk(self.db, 0, limit=100, mode='回放')
            self.assertIn('验证', str(cm.exception))
            b1 = self.rows('SELECT status, stop_reason, visited FROM batches ORDER BY id DESC LIMIT 1')[0]
            self.assertEqual(b1[0], '中断')
            self.assertIn('验证', b1[1])
            self.assertEqual(b1[2], 1)
            states = dict(self.rows('SELECT state, COUNT(*) FROM visits GROUP BY state'))
            self.assertEqual(states.get('已访问-待核价'), 1)
            self.assertEqual(states.get('待访问'), 1)
            self.assertEqual(self.rows('SELECT COUNT(*) FROM visits')[0][0], 2)
            self.assertEqual(len(fake.forbidden_taps), 0)
            self.assertEqual(fake.wrong_taps, [])
        fake.block_on_detail_index = None
        with fake_device(fake):
            msg = walk.walk(self.db, 0, limit=100, mode='回放')
        self.assertIn('末尾', msg)
        self.assertIn('本批访问 3', msg)
        self.assertEqual(len(fake.forbidden_taps), 0)
        rows = self.rows('''SELECT item_key,item_id,id_status,title,prices,sales,state,article_no,category,
            sku_options,discounts,review_entry,shop_verified,title_verified,last_batch FROM visits ORDER BY item_id''')
        self.assertEqual(len(rows), 4)
        by_id = {r[1]: r for r in rows}
        self.assertIn('12345', by_id)
        r0 = by_id['12345']
        self.assertEqual(r0[0], '12345')
        self.assertEqual(r0[2], '已识别')
        self.assertIn(['券后价', 29900], json.loads(r0[4]))
        self.assertIn(['预估到手价', 28900], json.loads(r0[4]))
        self.assertEqual(r0[5], '已售 12件')
        self.assertEqual(r0[6], '已访问-待核价')
        self.assertEqual(r0[7], 'LY-ABC-001')
        self.assertEqual(r0[8], '外套')
        self.assertTrue(any('黑色 L' in x for x in json.loads(r0[9])))
        self.assertTrue(r0[10] and '券' in r0[10])
        self.assertEqual(r0[11], '评价 (123)')
        self.assertEqual((r0[12], r0[13]), (1, 1))
        # 缺少详情 ID 的商品：从分享链接 content-desc 识别
        self.assertIn('32345', by_id)
        self.assertEqual(by_id['32345'][0], '32345')
        self.assertEqual(by_id['32345'][5], '月销 2万+')
        # 列表无 ID 且详情无 ID：保持指纹键，不猜测 ID
        fp_rows = [r for r in rows if r[0].startswith('fp:')]
        self.assertEqual(len(fp_rows), 1)
        self.assertEqual(fp_rows[0][2], '未识别')
        note = self.rows("SELECT note FROM visits WHERE id_status='未识别'")[0][0]
        self.assertIn('商品ID未识别', note)
        # 评论脱敏
        reviews = self.rows('SELECT text_masked FROM reviews')
        self.assertEqual(len(reviews), 2)
        joined_reviews = ' '.join(r[0] for r in reviews)
        self.assertNotIn('13800138000', joined_reviews)
        self.assertNotIn('buyer@example.com', joined_reviews)
        self.assertNotIn('20261223123456789', joined_reviews)
        self.assertNotIn('someuser', joined_reviews)
        self.assertIn('1**********', joined_reviews)
        self.assertIn('[邮箱已脱敏]', joined_reviews)
        # 批次、列表元数据、观察记录
        batches = self.rows('SELECT status, mode, kind, visited, discovered, stop_reason FROM batches ORDER BY id')
        self.assertEqual(len(batches), 2)
        self.assertEqual(tuple(batches[1]), ('完成', '回放', '调查', 3, 2, ''))
        meta = self.rows('SELECT list_total, end_marker, screens, cards_seen, unrecognized FROM list_meta ORDER BY batch DESC LIMIT 1')[0]
        self.assertEqual(meta[0], 4)
        self.assertEqual(meta[1], 1)
        self.assertGreaterEqual(meta[2], 2)
        self.assertEqual(meta[4], 0)
        self.assertEqual(self.rows('SELECT COUNT(*) FROM observations')[0][0], 4)
        self.assertEqual(fake.detail_visits[0], 1)  # 续采跳过已访问，不重复进入首件

    def test_list_reset_on_back_and_batch_limit(self):
        items = [item(f'龙牙战术外套男款{i}', id=str(10000 + i), review_entry='') for i in range(4)]
        fake = FakeDevice(self.shop, items, per_screen=2, reset_on_back=True)
        with fake_device(fake):
            msg = walk.walk(self.db, 0, limit=5, mode='回放')
        self.assertIn('上限', msg)
        self.assertEqual(self.rows('SELECT status FROM batches ORDER BY id DESC LIMIT 1')[0][0], '达到批次上限')
        first_visited = self.rows("SELECT COUNT(*) FROM visits WHERE state='已访问-待核价'")[0][0]
        self.assertGreaterEqual(first_visited, 1)
        with fake_device(fake):
            msg2 = walk.walk(self.db, 0, limit=100, mode='回放')
        self.assertIn('末尾', msg2)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM visits WHERE state='已访问-待核价'")[0][0], 4)
        self.assertEqual(len(fake.forbidden_taps), 0)
        # 每件只进入一次详情，列表回跳后仍能推进
        self.assertTrue(all(v == 1 for v in fake.detail_visits.values()))

    def test_refresh_updates_price_and_keeps_history(self):
        items = [item('龙牙战术外套男款', id='12345', detail_price='券后价 ¥299.00', review_entry=''),
                 item('龙牙战术长裤男款', id='22345', detail_price='券后价 ¥259.00', review_entry='')]
        fake = FakeDevice(self.shop, items)
        with fake_device(fake):
            walk.walk(self.db, 0, limit=100, mode='回放')
        self.assertEqual(self.rows('SELECT COUNT(*) FROM observations')[0][0], 2)
        # 刷新前改价
        fake.items[0]['detail_price'] = '券后价 ¥279.00'
        with fake_device(fake):
            msg = walk.walk(self.db, 0, limit=100, refresh=True, mode='回放')
        self.assertIn('本批访问 2', msg)
        self.assertEqual(self.rows('SELECT COUNT(*) FROM observations')[0][0], 4)
        batch = self.rows('SELECT kind, status FROM batches ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual(tuple(batch), ('刷新', '完成'))
        prices = json.loads(self.rows("SELECT prices FROM visits WHERE item_id='12345'")[0][0])
        self.assertIn(['券后价', 27900], prices)
        # 刷新连续失败保留原有状态，不覆盖成失败
        fake2 = FakeDevice(self.shop, items, detail_fail_always={0, 1})
        with fake_device(fake2):
            with self.assertRaises(ValueError):
                walk.walk(self.db, 0, limit=100, refresh=True, mode='回放')
        state, note = self.rows("SELECT state, note FROM visits WHERE item_id='12345'")[0]
        self.assertEqual(state, '已访问-待核价')
        self.assertIn('刷新失败', note)

    def test_mixed_shop_other_brand_and_suspicious(self):
        walk.configure(self.db, {'name0': self.shop['name'], 'url0': self.shop['url'],
                                 'name1': 'Helikon-Tex 授权店', 'url1': 'https://helikon-auth.taobao.com/?shop_id=777'})
        shop1 = walk.get_shop(self.db, 1)
        self.assertEqual(shop1['brand'], 'Helikon-Tex')
        items = [
            item('Helikon-Tex 战术软壳裤', id='50001', detail_id=True),
            item('5.11 战术长裤男', id='50002', detail_id=True),
            item('户外通勤长裤男款', id='50003', detail_id=True, detail_title='户外通勤长裤男款'),
        ]
        fake = FakeDevice(shop1, items, per_screen=3)
        with fake_device(fake):
            walk.walk(self.db, 1, limit=100, mode='回放')
        rows = self.rows('SELECT title, state, item_id FROM visits WHERE shop=?', (shop1['url'],))
        states = {r[0]: r[1] for r in rows}
        self.assertEqual(states['Helikon-Tex 战术软壳裤'], '已访问-待核价')
        self.assertEqual(states['5.11 战术长裤男'], '其他品牌')
        self.assertEqual(states['户外通勤长裤男款'], '已访问-待核实')
        self.assertEqual(fake.opened.count('50002'), 0)  # 列表已判定其他品牌，不进入详情
        self.assertEqual(fake.detail_visits.get(2), 1)
        other = [r for r in rows if r[1] == '其他品牌'][0]
        self.assertEqual(other[2], '')  # 未进详情，不猜 ID
        note = self.rows("SELECT note FROM visits WHERE item_id='50003'")[0][0]
        self.assertIn('疑似项', note)
        self.assertIn('未识别目标品牌词', note)

    def test_wrong_detail_and_title_mismatch(self):
        items = [item('龙牙战术外套男款', id='12345', detail_title='完全不同商品名称示例', detail_id=True)]
        fake = FakeDevice(self.shop, items)
        with fake_device(fake):
            walk.walk(self.db, 0, limit=100, mode='回放')
        state, note, tv = self.rows("SELECT state, note, title_verified FROM visits")[0]
        self.assertEqual(state, '已访问-待核实')
        self.assertEqual(tv, 0)
        self.assertIn('详情标题与列表不一致', note)

    def test_detail_retry_and_consecutive_failure(self):
        items = [item('龙牙战术外套男款', id='12345', review_entry='')]
        fake = FakeDevice(self.shop, items, detail_fail_once={0})
        with fake_device(fake):
            msg = walk.walk(self.db, 0, limit=100, mode='回放')
        self.assertIn('末尾', msg)
        self.assertEqual(fake.detail_visits[0], 1)
        self.assertEqual(self.rows('SELECT state FROM visits')[0][0], '已访问-待核价')
        # 连续两件详情打不开 → 暂停并保留断点
        items2 = [item(f'龙牙战术外套{i}', id=str(20000 + i), review_entry='') for i in range(2)]
        fake2 = FakeDevice(self.shop, items2, detail_fail_always={0, 1})
        with fake_device(fake2):
            with self.assertRaises(ValueError) as cm:
                walk.walk(self.db, 0, limit=100, mode='回放')
            self.assertIn('连续详情页打开失败', str(cm.exception))
        batch = self.rows('SELECT status, stop_reason FROM batches ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual(batch[0], '中断')
        self.assertIn('连续详情页打开失败', batch[1])
        failed = self.rows("SELECT COUNT(*) FROM visits WHERE state='失败'")[0][0]
        self.assertEqual(failed, 2)

    def test_list_stall_stops_without_completion(self):
        items = [item(f'龙牙战术外套{i}', id=str(30000 + i), review_entry='') for i in range(4)]
        fake = FakeDevice(self.shop, items, per_screen=2, stall_swipe=True)
        with fake_device(fake):
            with self.assertRaises(ValueError) as cm:
                walk.walk(self.db, 0, limit=100, mode='回放')
            self.assertIn('未见末尾', str(cm.exception))
        batch = self.rows('SELECT status, stop_reason FROM batches ORDER BY id DESC LIMIT 1')[0]
        self.assertEqual(batch[0], '中断')
        self.assertIn('列表没有新卡片', batch[1])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM visits WHERE state='已访问-待核价'")[0][0], 2)
        cov = walk.shop_coverage(self.db, self.shop)
        self.assertFalse(cov['complete'])
        self.assertFalse(cov['end_marker'])
        self.assertEqual(cov['discovered'], 2)
        self.assertEqual(cov['pending_visit'], 0)
        self.assertEqual(cov['list_total'], 4)

    def test_ocr_fallback_for_missing_id(self):
        items = [item('龙牙战术外套男女同款', id=None, detail_id=False, review_entry='', detail_price='券后价 ¥199.00')]
        fake = FakeDevice(self.shop, items)
        with fake_device(fake), patch('walk.ocr_item_id', return_value='88888'):
            walk.walk(self.db, 0, limit=100, mode='回放')
        row = self.rows('SELECT item_key, item_id, id_status, note, state FROM visits')[0]
        self.assertEqual(row[:3], ('88888', '88888', '已识别'))
        self.assertIn('OCR', row[3])
        self.assertEqual(row[4], '已访问-待核价')
        with patch('walk.shutil.which', return_value=None), patch('walk.find_adb', return_value='adb'):
            self.assertEqual(walk.ocr_item_id(), '')

    def test_describe_screen_sanitized(self):
        fake = FakeDevice(self.shop, [item('龙牙战术外套男款', id='12345')])
        fake._open()
        fake.state = 'list'
        ui = parse_ui(fake.xml())
        info = walk.describe_screen(ui, self.shop)
        self.assertTrue(info['is_list_screen'])
        self.assertEqual(info['list_total'][1], 1)
        self.assertEqual(len(info['cards']), 1)
        self.assertEqual(info['cards'][0]['title'], '龙牙战术外套男款')
        self.assertIn('nodes', info)
        fake2 = FakeDevice(self.shop, [item('龙牙战术外套男款', id='12345')])
        fake2._open(); fake2.state = 'detail'; fake2.current = 0; fake2.state = 'reviews'
        ui2 = parse_ui(fake2.xml())
        info2 = walk.describe_screen(ui2, self.shop)
        joined = json.dumps(info2, ensure_ascii=False)
        self.assertNotIn('13800138000', joined)
        self.assertNotIn('buyer@example.com', joined)
        self.assertIn('1**********', joined)

    def test_invalid_detail_does_not_guess_id_and_batch_message(self):
        items = [item('龙牙战术外套男女同款', id=None, detail_id=False, review_entry='', detail_price='券后价 ¥199.00')]
        fake = FakeDevice(self.shop, items)
        with fake_device(fake):
            walk.walk(self.db, 0, limit=100, mode='回放')
        row = self.rows('SELECT item_key,item_id,id_status,state,note,prices FROM visits')[0]
        self.assertTrue(row[0].startswith('fp:'))
        self.assertEqual(row[1], '')
        self.assertEqual(row[2], '未识别')
        self.assertEqual(row[3], '已访问-待核价')
        self.assertIn('商品ID未识别', row[4])
        self.assertIn(['券后价', 19900], json.loads(row[5]))


if __name__ == '__main__':
    unittest.main()
