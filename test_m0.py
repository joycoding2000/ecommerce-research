import json
import sqlite3
import subprocess
import threading
import unittest
import urllib.parse as url
import urllib.request as req
from unittest.mock import patch

import app
import core
from core import *
from ui import AccessBlocked, hierarchy, node_xml

OPENPYXL = True
try:
    import openpyxl
except Exception:  # pragma: no cover
    OPENPYXL = False


def xml(*words):
    return ('<hierarchy>' + ''.join('<node package="com.taobao.taobao" text="' + s + '"/>' for s in words)
            + '</hierarchy>done').encode()


class TestScreen(unittest.TestCase):
    def test_prices(self):
        self.assertEqual(screen(xml('券后价', '¥', '199.90', '预计到手价 ¥209', '¥300')),
                         [('券后价', 19990), ('预计到手价', 20900)])

    def test_ranges(self):
        for w in ['¥98', '券后价99起', '券后价99-199', '券后价99.998', '合计¥998', '原价99', '到手价0']:
            self.assertEqual(screen(xml(w)), [], w)

    def test_gate(self):
        for w in ['登录后可见', '安全验证', '访问受限', '验证码', '账号异常', '人机验证']:
            with self.assertRaises(ValueError):
                screen(xml(w, '券后价 99'))
        with self.assertRaises(AccessBlocked) as cm:
            screen(xml('请拖动滑块完成验证'))
        self.assertIn('验证', str(cm.exception))

    def test_checkout(self):
        self.assertEqual(screen(xml('确认订单', '合计', '￥', '12.34')), [('合计', 1234)])
        self.assertEqual(screen(xml('商品详情', '合计', '￥', '12.34')), [])

    def test_other_package_and_password(self):
        raw = ('<hierarchy><node package="com.other" text="券后价 99"/>'
               '<node package="com.taobao.taobao" text="示例旗舰店"/></hierarchy>')
        self.assertEqual(screen(raw), [])
        raw_only_other = '<hierarchy><node package="com.other" text="券后价 99"/></hierarchy>'
        with self.assertRaises(ValueError):
            screen(raw_only_other)
        raw2 = ('<hierarchy><node package="com.taobao.taobao" password="true" text="券后价 99"/>'
                '</hierarchy>')
        with self.assertRaises(ValueError):
            screen(raw2)

    def test_split_sku_price_nodes(self):
        raw = hierarchy(node_xml('已选 黑色 L', bounds=(0, 0, 100, 40)),
                        node_xml('券后价', bounds=(0, 50, 100, 80)),
                        node_xml('¥', bounds=(110, 50, 130, 80)),
                        node_xml('299.00', bounds=(140, 50, 220, 80)),
                        node_xml('加入购物车', bounds=(0, 90, 100, 120)))
        self.assertEqual(screen(raw), [('券后价', 29900)])


class TestAdb(unittest.TestCase):
    def test_device_states(self):
        with patch('core.find_adb', return_value='adb'), \
             patch('core.subprocess.run') as run:
            run.return_value.stdout = b'List of devices attached\nSERIAL\tunauthorized\n'
            with self.assertRaises(ValueError) as cm:
                ensure_single_device()
            self.assertIn('未授权', str(cm.exception))
            run.return_value.stdout = b'List of devices attached\n'
            with self.assertRaises(ValueError) as cm:
                ensure_single_device()
            self.assertIn('未检测到', str(cm.exception))
            run.return_value.stdout = b'List of devices attached\nA\tdevice\nB\tdevice\n'
            with self.assertRaises(ValueError):
                ensure_single_device()
            run.return_value.stdout = b'List of devices attached\nA\tdevice product:mayfly\n'
            self.assertEqual(ensure_single_device(), 'adb')


class TestSamples(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')

    def tearDown(self):
        self.db.close()

    def test_save_and_fields(self):
        f = dict(brand='龙牙', store='测试旗舰店', item='123456', title='龙牙战术外套', category='外套',
                 sku='黑色 L', terms='包邮 满300减30', sales='已售12件', batch_label='账号A-批次1',
                 region='中国大陆', source='详情页', list='399', estimate='289', shipping='0')
        save(self.db, f, '2099-01-01T00:00:00+08:00', ('预估到手价', 28900))
        save(self.db, f, '2099-01-01T00:00:00+08:00', ('预估到手价', 28900))
        row = self.db.execute('SELECT * FROM samples').fetchone()
        self.assertEqual(len(self.db.execute('SELECT * FROM samples').fetchall()), 1)
        self.assertEqual(row[9:11], ('预估到手价', 28900))
        self.assertEqual(row[12:17], ('账号A-批次1', '中国大陆', '详情页', 39900, None))
        self.assertEqual(row[17:20], (28900, None, 0))
        with self.assertRaises(ValueError):
            save(self.db, dict(f, item='abc'), '2099', ('券后价', 100))
        with self.assertRaises(ValueError):
            save(self.db, f, '2099', ('券后价', 0))
        with self.assertRaises(ValueError):
            save(self.db, dict(f, list='12.345'), '2099', ('券后价', 19900))

    def test_checkout_auto_payable(self):
        f = dict(brand='Helikon-Tex', store='赫利肯授权店', item='654321', title='Helikon 战术裤',
                 category='裤装', sku='卡其 M', terms='包邮 单件', source='结算页（本人核对）', shipping='0')
        save(self.db, f, '2099', ('应付金额', 39900))
        row = self.db.execute('SELECT payable_cents, shipping_cents, label FROM samples').fetchone()
        self.assertEqual(tuple(row), (39900, 0, '应付金额'))
        rows = self.db.execute('SELECT * FROM samples ORDER BY stamp').fetchall()
        self.assertEqual(summary(rows), [['Helikon-Tex', '赫利肯授权店', '裤装', '应付金额', 1, 399.0, 399.0, 399.0]])


class TestHttp(unittest.TestCase):
    def setUp(self):
        app.db = sqlite3.connect(':memory:', check_same_thread=False)
        schema_db = connect(':memory:')
        ddl = schema_db.execute("SELECT sql FROM sqlite_master WHERE name='samples'").fetchone()[0]
        schema_db.close()
        app.db.execute(ddl)
        app.db.commit()
        app.pending = None
        app.answer = ''
        app.go_note = ''
        self.server = app.HTTPServer(('127.0.0.1', 0), app.Handler)
        t = threading.Thread(target=self.server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:' + str(self.server.server_port)

    def tearDown(self):
        app.db.close()

    def post(self, path, **f):
        return req.urlopen(req.Request(self.base + path, url.urlencode(dict(token=app.token, **f)).encode(),
                                       {'Origin': self.base})).read().decode()

    def test_full_flow(self):
        self.assertIn('龙牙', req.urlopen(self.base).read().decode())
        html = self.post('/shops', name0='示例旗舰店', url0='https://longya.tmall.com/?shop_id=123456')
        self.assertIn('店铺已保存', html)
        self.assertIn('官方直营', html)
        self.assertIn('123456', html)
        with patch('app.capture', return_value=[('券后价', 19990)]):
            self.assertIn('199.90', self.post('/capture'))
        save_form = dict(nonce=app.pending[0], ok='on', brand='龙牙', store='测试旗舰店', item='123456',
                         title='=sample', category='裤', sku='黑L', terms='未知', sales='', hit='0',
                         batch_label='A1', region='中国大陆', source='详情页')
        self.assertIn('已保存', self.post('/save', **save_form))
        self.assertIn('重新读取', self.post('/save', **save_form))
        csv_text = req.urlopen(self.base + '/csv').read().decode('utf-8-sig')
        self.assertIn("'=sample", csv_text)
        # 报告与 Excel 明细
        report_html = req.urlopen(self.base + '/report').read().decode()
        self.assertIn('战术服装竞品调研报告', report_html)
        self.assertIn('没有真机采集数据', report_html)
        xlsx_data = req.urlopen(self.base + '/details.xlsx').read()
        self.assertTrue(xlsx_data.startswith(b'PK'))
        if OPENPYXL:
            import io
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_data), read_only=True)
            self.assertIn('价格样本', wb.sheetnames)
            self.assertIn('店铺核对', wb.sheetnames)
        sources = json.loads(req.urlopen(self.base + '/sources').read().decode())
        self.assertIn('gaps', sources)
        # 巡查入口调用 walk.walk（此处 mock）
        with patch('app.walk.walk', return_value='示例旗舰店：已见列表末尾') as mocked:
            page = self.post('/walk', ok='on')
            self.assertIn('末尾', page)
            mocked.assert_called_once()
        # 两家店时遇到访问验证立即停止其余店铺
        self.post('/shops', name0='示例旗舰店', url0='https://longya.tmall.com/',
                  name1='Helikon-Tex 授权店', url1='https://helikon-auth.taobao.com/')
        with patch('app.walk.walk', side_effect=AccessBlocked('安全验证')) as mocked2:
            page = self.post('/walk', ok='on')
            self.assertIn('停止全部店铺调度', page)
            mocked2.assert_called_once()
        self.post('/shops', name0='示例旗舰店', url0='https://longya.tmall.com/?shop_id=123456')
        # Go 失败不切换供应商，并记录失败
        with patch('app.analyze', side_effect=core.GoError('quota', core.classify_go_error('429 rate limit')[1])):
            html = self.post('/go', model='opencode-go/deepseek-v4.1-flash', ok='on')
            self.assertIn('订阅额度', html)
            self.assertIn('Go 分析未完成', html)
        kind = app.db.execute("SELECT kind, status FROM analyses ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(kind, ('quota', '失败'))
        with patch('app.analyze', return_value='仅基于样本的观察'):
            html = self.post('/go', model='opencode-go/deepseek-v4.1-flash', ok='on')
            self.assertIn('仅基于样本的观察', html)
        rows = app.db.execute('SELECT * FROM samples ORDER BY stamp').fetchall()
        save(app.db, dict(brand='龙牙', store='测试旗舰店', item='123456', title='=sample', category='裤',
                         sku='黑L', terms='未知'), '2099', ('券后价', 18900))
        save(app.db, dict(brand='龙牙', store='测试旗舰店', item='123456', title='=sample', category='裤',
                         sku='黑L', terms='未知'), '2099', ('券后价', 18900))
        rows = app.db.execute('SELECT * FROM samples ORDER BY stamp').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(summary(rows)[0][4:], [1, 189.0, 189.0, 189.0])
        # 大小写来源校验
        with self.assertRaises(Exception):
            req.urlopen(req.Request(self.base + '/shops', b'x', {'Origin': 'http://evil'}))


if __name__ == '__main__':
    unittest.main()
