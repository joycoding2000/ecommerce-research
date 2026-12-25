import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import core
import report
import walk
from fakes import DEFAULT_SHOP, FakeDevice, item
from test_walk import fake_device
from xlsx import xlsx_bytes

try:
    import openpyxl
except Exception:  # pragma: no cover
    openpyxl = None


HELIKON_SHOP = {'slot': 1, 'name': 'Helikon-Tex 授权店', 'url': 'https://helikon-auth.taobao.com/?shop_id=777',
                'brand': 'Helikon-Tex', 'relation': '授权店（用户指定，待核实）', 'shop_id': '777'}


def _configure(db):
    walk.configure(db, {'name0': DEFAULT_SHOP['name'], 'url0': DEFAULT_SHOP['url'],
                        'name1': HELIKON_SHOP['name'], 'url1': HELIKON_SHOP['url']})


def _fill_replay(db):
    _configure(db)
    items0 = [
        item('龙牙战术外套男款', id='12345', article_no='LY-ABC-001'),
        item('龙牙战术长裤男款', id='22345', article_no='LY-P-002', review_entry=''),
    ]
    fake0 = FakeDevice(DEFAULT_SHOP, items0, per_screen=2)
    with fake_device(fake0):
        walk.walk(db, 0, limit=100, mode='回放')
    items1 = [
        item('Helikon-Tex 战术软壳裤', id='50001', article_no='HL-001', review_entry=''),
        item('Helikon-Tex 战术腰带', id='50002', article_no='', review_entry=''),
    ]
    fake1 = FakeDevice(HELIKON_SHOP, items1, per_screen=2)
    with fake_device(fake1):
        walk.walk(db, 1, limit=100, mode='回放')
    core.save(db, dict(brand='龙牙', store=DEFAULT_SHOP['name'], item='12345', title='龙牙战术外套男款',
                       category='外套', sku='黑色 L', terms='满300减30 包邮', sales='已售12件',
                       batch_label='账号A-批次1', region='中国大陆', source='详情页', list='399',
                       estimate='289', shipping='0'), '2099-01-01T00:00:00+08:00', ('预估到手价', 28900))
    return fake0, fake1


class TestReport(unittest.TestCase):
    def setUp(self):
        self.db = core.connect(':memory:')
        walk.init(self.db)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.db.close)

    def test_empty_report(self):
        paths = report.build(self.db, self.tmp.name)
        for key in ('html', 'xlsx', 'sources'):
            self.assertTrue(Path(paths[key]).is_file())
        html = Path(paths['html']).read_text(encoding='utf-8')
        self.assertIn('没有真机采集数据', html)
        self.assertIn('战术服装竞品调研报告', html)
        sources = json.loads(Path(paths['sources']).read_text(encoding='utf-8'))
        self.assertFalse(sources['data_source_status']['has_real_data'])
        self.assertTrue(any('没有真机采集批次' in g for g in sources['gaps']))
        self.assertTrue(any('尚未配置店铺' in g for g in sources['gaps']))
        data = Path(paths['xlsx']).read_bytes()
        self.assertTrue(data.startswith(b'PK'))
        if openpyxl:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
            self.assertIn('店铺核对', wb.sheetnames)

    def test_report_with_replay_samples_and_article_grouping(self):
        _fill_replay(self.db)
        paths = report.build(self.db, self.tmp.name)
        html = Path(paths['html']).read_text(encoding='utf-8')
        self.assertIn('没有真机采集数据', html)  # 回放不冒充真机
        self.assertIn('示例旗舰店', html)
        self.assertIn('Helikon-Tex 授权店', html)
        self.assertIn('授权店（用户指定，待核实）', html)
        self.assertIn('LY-ABC-001', html)
        self.assertIn('未知货号', html)
        self.assertIn('评论脱敏', html)
        self.assertIn('质量很好', html)
        self.assertIn('1**********', html)
        self.assertNotIn('13800138000', html)
        # 货号按 品牌+核实货号 归并，未知货号单列
        groups, unknown = report.article_groups(self.db)
        self.assertEqual({(g['brand'], g['article_no']) for g in groups},
                         {('龙牙', 'LY-ABC-001'), ('龙牙', 'LY-P-002'), ('Helikon-Tex', 'HL-001')})
        self.assertTrue(any(v['shop_name'] == HELIKON_SHOP['name'] and v['item_id'] == '50002' for v in unknown))
        self.assertFalse(any(v['article_no'] for v in unknown))
        cov = report.coverage(self.db)
        self.assertEqual(len(cov), 2)
        self.assertTrue(all(c['complete'] for c in cov))
        self.assertEqual(cov[0]['visited'], 2)
        self.assertEqual(cov[0]['unrecognized_id'], 0)
        # Excel 明细
        data = Path(paths['xlsx']).read_bytes()
        if openpyxl:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
            for name in ('说明', '店铺核对', '商品明细', '货号归并', '价格样本', '价格统计', '评论脱敏',
                         '批次', '列表覆盖', '分析记录'):
                self.assertIn(name, wb.sheetnames)
            rows = list(wb['价格样本'].iter_rows(values_only=True))
            header = list(rows[0])
            self.assertIn('金额¥', header)
            idx = header.index('金额¥')
            self.assertEqual(rows[1][idx], 289.0)
            self.assertEqual(len(rows), 2)
            cov_rows = list(wb['店铺核对'].iter_rows(values_only=True))
            self.assertEqual(len(cov_rows), 3)  # header + 2 shops
            self.assertEqual(cov_rows[1][2], DEFAULT_SHOP['name'])
            batches = list(wb['批次'].iter_rows(values_only=True))
            self.assertEqual(batches[1][4], '回放')
        sources = json.loads(Path(paths['sources']).read_text(encoding='utf-8'))
        self.assertFalse(sources['data_source_status']['has_real_data'])
        self.assertEqual(sources['data_source_status']['simulated_batches'], 2)
        self.assertEqual(sources['sample_sources'], {'详情页': 1})
        self.assertTrue(any('模拟/回放批次' in g for g in sources['gaps']))
        self.assertTrue(any('结算页' in g for g in sources['gaps']))
        # 新增本人核对结算样本后，缺口应更新
        core.save(self.db, dict(brand='龙牙', store=DEFAULT_SHOP['name'], item='12345',
                                title='龙牙战术外套男款', category='外套', sku='黑色 L',
                                terms='包邮 单件', source='结算页（本人核对）', shipping='0'),
                  '2099-01-02T00:00:00+08:00', ('应付金额', 29900))
        s2 = report.sources_payload(self.db)
        self.assertFalse(any('尚无本人核对的单件结算页样本' in g for g in s2['gaps']))
        self.assertEqual(s2['sample_sources'].get('结算页（本人核对）'), 1)

    def test_real_batch_banner_and_checkout_gap(self):
        _configure(self.db)
        self.db.execute("INSERT INTO batches(shop,shop_name,kind,mode,started,status,visited,discovered) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (DEFAULT_SHOP['url'], DEFAULT_SHOP['name'], '调查', '真机', core.now_iso(), '完成', 1, 1))
        core.save(self.db, dict(brand='龙牙', store=DEFAULT_SHOP['name'], item='12345', title='龙牙战术外套',
                                category='外套', sku='黑色 L', terms='运费到付', source='结算页（本人核对）'),
                  '2099', ('应付金额', 29900))
        self.db.commit()
        st = report.data_source_status(self.db)
        self.assertTrue(st['has_real_data'])
        html = report.report_html(self.db)
        self.assertIn('数据来源：真机启动批次 1 个', html)
        self.assertIn('有动作 1、有观测数据 0 个', html)
        gaps = report.gaps(self.db)
        self.assertTrue(any('未明确运费' in g for g in gaps))

    def test_article_group_cross_shop_same_brand(self):
        self.db.execute("INSERT INTO shops(slot,name,url,brand,relation) VALUES(0,?,?,?,?)",
                        ('示例旗舰店', 'https://a.tmall.com/', '龙牙', '官方直营（用户指定，待核实）'))
        self.db.execute("INSERT INTO shops(slot,name,url,brand,relation) VALUES(1,?,?,?,?)",
                        ('龙牙测试二店', 'https://b.tmall.com/', '龙牙', '用户指定'))
        for url, key, title in [('https://a.tmall.com/', '1', '龙牙外套 A'), ('https://b.tmall.com/', '2', '龙牙外套 B')]:
            self.db.execute("INSERT INTO visits(shop,item_key,item_id,title,article_no,state) VALUES(?,?,?,?,?,?)",
                            (url, key, key, title, 'LY-X-1', '已访问-待核价'))
        self.db.commit()
        groups, unknown = report.article_groups(self.db)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]['shops']), 2)
        self.assertEqual(groups[0]['article_no'], 'LY-X-1')
        self.assertEqual(unknown, [])

    def test_detail_section_and_price_stats_from_visits(self):
        _configure(self.db)
        self.db.execute(
            "INSERT INTO visits(shop,item_key,item_id,list_title,list_price,list_sales,title,prices,sales,state,"
            "sku_options,discounts,review_entry,shop_verified,title_verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (DEFAULT_SHOP['url'], '101', '101', '龙牙测试防风加', '¥299优惠后已售10万+', '已售10万+',
             '龙牙测试防风加绒战术软壳长裤', json.dumps([['优惠后', 29900], ['优惠前', 37900]], ensure_ascii=False),
             '已售 10万+', walk.STATE_PRICE,
             json.dumps(['颜色：极夜黑', '尺码：170/80A'], ensure_ascii=False),
             json.dumps(['官方立减80元'], ensure_ascii=False), '评价·1万+', 1, 1))
        self.db.execute(
            "INSERT INTO visits(shop,item_key,item_id,title,prices,state) VALUES(?,?,?,?,?,?)",
            (DEFAULT_SHOP['url'], '102', '102', '龙牙测试炽松', json.dumps([['优惠后', 49900], ['优惠前', 62900]],
                                                                           ensure_ascii=False), walk.STATE_PRICE))
        self.db.commit()
        stats = report.detail_price_stats(self.db)
        self.assertEqual(len(stats), 1)
        self.assertEqual(stats[0]['label'], '优惠后')
        self.assertEqual((stats[0]['n'], stats[0]['min'], stats[0]['median'], stats[0]['max']),
                         (2, 299.0, 399.0, 499.0))
        html = report.report_html(self.db)
        self.assertIn('逐件采集明细', html)
        self.assertIn('优惠后 ¥299.00；优惠前 ¥379.00', html)
        self.assertIn('已售 10万+', html)
        self.assertEqual(report.visits(self.db)[0]['list_sales'], '已售10万+')

    def test_survey_summary_contains_aggregates_not_raw_ids(self):
        _configure(self.db)
        self.db.execute(
            "INSERT INTO visits(shop,item_key,item_id,list_title,list_price,list_sales,title,prices,sales,state,"
            "sku_options,discounts,review_entry,shop_verified,title_verified,category) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (DEFAULT_SHOP['url'], '101', '101', '龙牙测试防风加', '¥299优惠后已售10万+', '已售10万+',
             '龙牙测试防风加绒战术软壳长裤', json.dumps([['优惠后', 29900], ['优惠前', 37900]], ensure_ascii=False),
             '已售 10万+', walk.STATE_PRICE, json.dumps(['颜色：极夜黑'], ensure_ascii=False),
             json.dumps(['官方立减80元'], ensure_ascii=False), '评价·1万+', 1, 1, '裤装'))
        self.db.commit()
        summary = report.survey_summary(self.db)
        self.assertEqual(len(summary['shops']), 2)
        s = [x for x in summary['shops'] if x['visited']][0]
        self.assertEqual(s['visited'], 1)
        self.assertEqual(s['category_counts'], {'裤装': 1})
        labels = [x['price_label'] for x in summary['detail_price_by_label']]
        self.assertEqual(labels, ['优惠后'])
        blob = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn('龙牙测试', blob)   # 不发送原始标题
        self.assertNotIn(DEFAULT_SHOP['url'], blob)

    def test_analyze_survey_refuses_unconfirmed_and_non_go_model(self):
        with self.assertRaises(ValueError):
            core.analyze_survey({'shops': []}, 'opencode-go/deepseek-v4.1-flash', False)
        with self.assertRaises(ValueError):
            core.analyze_survey({'shops': []}, 'other/model', True)
        with patch.object(core, '_run_go', side_effect=AssertionError('must not call')) as run:
            with self.assertRaises(ValueError):
                core.analyze_survey({'shops': []}, 'opencode-go/deepseek-v4.1-flash', True)
            run.assert_not_called()

    def test_review_masking_in_db_and_xlsx_writer_roundtrip(self):
        data = xlsx_bytes([('测试/表[1]', [['名称', '金额', '备注'], ['龙牙外套', 299.5, 'a<b&c'], ['bad\x01', True, 'x']]),
                           ('重复', [[1]]), ('重复', [[2]])])
        self.assertTrue(data.startswith(b'PK'))
        if openpyxl:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
            self.assertEqual(len(wb.sheetnames), 3)
            rows = list(wb[wb.sheetnames[0]].iter_rows(values_only=True))
            self.assertEqual(rows[1][0], '龙牙外套')
            self.assertEqual(rows[1][1], 299.5)
            self.assertEqual(rows[1][2], 'a<b&c')
            self.assertEqual(rows[2][2], 'x')
            self.assertEqual(rows[2][1], '是')


if __name__ == '__main__':
    unittest.main()
