"""拟人化节奏回归测试：不访问设备，只验证随机抖动范围与 ADB 输入参数。"""
import os
import time
import unittest
from unittest.mock import patch

import human
import realwalk
import walk


class TestHumanize(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get('ECOM_HUMAN_SCALE')

    def tearDown(self):
        if self._old is None:
            os.environ.pop('ECOM_HUMAN_SCALE', None)
        else:
            os.environ['ECOM_HUMAN_SCALE'] = self._old

    def test_jitter_bounds_and_swipe_params(self):
        for _ in range(50):
            x, y = human.jitter(100, 200, 5)
            self.assertTrue(95 <= x <= 105 and 195 <= y <= 205)
        for _ in range(50):
            ax, ay, bx, by, d = human.swipe_params(540, 1900, 540, 800, 400)
            self.assertTrue(520 <= ax <= 560)
            self.assertTrue(15 <= abs(bx - ax) <= 35)
            self.assertNotEqual(ax, bx)  # 竖向滑动带独立微斜拇指弧度，不再强制 x1 == x2
            self.assertTrue(1880 <= ay <= 1920 and 780 <= by <= 820)
            self.assertTrue(340 <= d <= 520)

    def test_pause_zero_scale_returns_immediately(self):
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        t0 = time.time()
        human.pause(3, 4)
        self.assertLess(time.time() - t0, 0.2)

    def test_tap_and_swipe_send_jittered_input(self):
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        calls = []
        pressed = []

        def fake_shell(*args):
            calls.append(args)
            return b''

        with patch.object(walk, 'shell', side_effect=fake_shell), \
                patch.object(walk, 'press_back', side_effect=lambda: pressed.append(1)):
            for _ in range(12):
                realwalk.tap_xy(500, 1200)
            realwalk.swipe(540, 1900, 540, 800, 400)
            realwalk.human_back()
        self.assertEqual(len(calls), 13)
        self.assertEqual(calls[0][:3], ('shell', 'input', 'tap'))
        xs = {int(c[3]) for c in calls[:12]}
        ys = {int(c[4]) for c in calls[:12]}
        self.assertTrue(all(495 <= x <= 505 for x in xs) and all(1195 <= y <= 1205 for y in ys))
        self.assertGreater(len(xs) + len(ys), 2)  # 坐标不是固定值
        sw = calls[-1]
        self.assertEqual(sw[:3], ('shell', 'input', 'swipe'))
        self.assertEqual(len(sw), 8)
        self.assertTrue(340 <= int(sw[7]) <= 520)
        self.assertEqual(len(pressed), 1)

    def test_micro_break_scale_zero_is_noop(self):
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        t0 = time.time()
        for i in range(1, 30):
            human.micro_break_if_due(i)
        self.assertLess(time.time() - t0, 0.2)


if __name__ == '__main__':
    unittest.main()
