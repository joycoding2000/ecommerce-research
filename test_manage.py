import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import core
import manage
import walk


class TestManage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'test.sqlite')

    def test_add_shop_and_report(self):
        self.assertEqual(manage.main(['--db', self.db, 'add-shop', '--slot', '0',
                                      '--name', '示例旗舰店',
                                      '--url', 'https://longya.tmall.com/?shop_id=123456']), 0)
        self.assertEqual(manage.main(['--db', self.db, 'add-shop', '--slot', '1',
                                      '--name', 'Helikon-Tex 授权店',
                                      '--url', 'https://helikon-auth.taobao.com/?shop_id=777']), 0)
        db = core.connect(self.db)
        shops = db.execute('SELECT slot, name, brand, relation, shop_id FROM shops ORDER BY slot').fetchall()
        self.assertEqual(len(shops), 2)
        self.assertEqual(shops[1][2:], ('Helikon-Tex', '授权店（用户指定，待核实）', '777'))
        db.close()
        out = Path(self.tmp.name) / 'reports'
        self.assertEqual(manage.main(['--db', self.db, 'report', '--out', str(out)]), 0)
        self.assertTrue((out / 'report.html').is_file())
        self.assertTrue((out / 'details.xlsx').is_file())
        payload = json.loads((out / 'sources.json').read_text(encoding='utf-8'))
        self.assertEqual(len(payload['coverage']), 2)
        self.assertFalse(payload['data_source_status']['has_real_data'])

    def test_go_probe_refuses_without_confirmation(self):
        with patch('manage.core.go_probe', side_effect=AssertionError('must not call')) as probed:
            code = manage.main(['--db', self.db, 'go-probe', '--model', 'opencode-go/deepseek-v4.1-flash'])
        self.assertEqual(code, 2)
        probed.assert_not_called()

    def test_go_probe_invalid_model_rejected_before_call(self):
        with patch('manage.core.go_probe', side_effect=ValueError('bad')) as probed:
            code = manage.main(['--db', self.db, 'go-probe', '--model', 'other/model', '--confirm-no-balance'])
        self.assertEqual(code, 2)
        probed.assert_not_called()

    def test_inspect_failure_is_clean(self):
        with patch('manage.walk.read', side_effect=ValueError('需要一台已授权设备')):
            self.assertEqual(manage.main(['--db', self.db, 'inspect']), 1)


if __name__ == '__main__':
    unittest.main()
