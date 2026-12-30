"""Issue #205 回归测试：关注店铺进店 + 销量排序 + 纯列表扫描（纯离线，零真机）。

覆盖：
1. classify_page/SafetyGate 仅在显式 allow_nav_activities=True 时放行 Welcome/WeexV2Activity；
   UserLoginActivity / Ext2ContainerActivity / 验证与登录文案 / 非淘宝包名仍 100% 阻断；
2. 列表排序栏“销量”定位（含 Windows OCR 拆字“钅肖量”逐字 words 框合并），不误点“上新”；
3. --entry followed 全拟人状态机（我的淘宝 → 关注店铺 → 关注店铺列表 → 目标店铺 → 宝贝列表）
   全程零 start_url，且 --sort sales 点击销量后重 OCR 确认仍在列表页并落库 sort_mode='sales'；
4. 关注店铺列表找不到目标店铺时 fail-closed（paused_owner/shop_identity，零 start_url 回退）。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ocr import OcrLine, OcrResult
from ui import AccessBlocked
from research import cli, parsing
from research.device import (
    PAGE_NORMAL_NAV,
    PAGE_RELOGIN_AUTH,
    PAGE_SECURITY_VERIFY,
    PAGE_UNKNOWN,
    TAOBAO_PACKAGE,
    SafetyGate,
    classify_page,
)
from research.evidence import EvidenceStore
from research.runner import Runner
from research.store import Store
from tests.research_fakes import FakeClock, FakeDevice, FakeProduct, FakeShop


class TestNavActivityGateIssue205(unittest.TestCase):
    def test_allow_nav_activities_opens_only_regular_nav_pages(self):
        # 默认 fail-closed：导航 Activity 在非导航阶段仍视为 unknown_page 立即阻断
        for short in ('Welcome', 'TBMainActivity', 'WeexV2Activity'):
            default = classify_page(short, package=TAOBAO_PACKAGE)
            self.assertEqual(default['category'], PAGE_UNKNOWN)
            self.assertTrue(default['stop_required'])
            allowed = classify_page(short, package=TAOBAO_PACKAGE, allow_nav_activities=True)
            self.assertEqual(allowed['category'], PAGE_NORMAL_NAV)
            self.assertFalse(allowed['stop_required'])
        # 登录/验证 Activity 在 allow_nav_activities=True 下仍 100% 阻断
        for short in ('UserLoginActivity', 'AlibcLoginActivity', 'Ext2ContainerActivity',
                      'SecurityVerifyActivity', 'CaptchaActivity'):
            cls = classify_page(short, package=TAOBAO_PACKAGE, allow_nav_activities=True)
            self.assertTrue(cls['stop_required'], short)
            self.assertIn(cls['category'], (PAGE_RELOGIN_AUTH, PAGE_SECURITY_VERIFY), short)
        # 导航 Activity 上出现验证/登录文案仍立即阻断
        v = classify_page('Welcome', package=TAOBAO_PACKAGE, texts=['请拖动滑块完成验证'],
                          allow_nav_activities=True)
        self.assertEqual(v['category'], PAGE_SECURITY_VERIFY)
        l = classify_page('Welcome', package=TAOBAO_PACKAGE, texts=['请先登录'],
                          allow_nav_activities=True)
        self.assertEqual(l['category'], PAGE_RELOGIN_AUTH)
        # 非淘宝包名即使 allow_nav_activities=True 也阻断
        n = classify_page('Welcome', package='com.example.other', allow_nav_activities=True)
        self.assertEqual(n['category'], PAGE_UNKNOWN)
        self.assertTrue(n['stop_required'])

    def test_safety_gate_allows_nav_only_when_explicit_and_still_blocks_login(self):
        class _Dev:
            def __init__(self):
                self.info = {'package': TAOBAO_PACKAGE,
                             'activity': 'com.taobao.tao.welcome.Welcome',
                             'short': 'Welcome', 'intent': ''}

            def preflight_check(self, **kwargs):
                return dict(self.info)

            def act_info(self):
                return dict(self.info)

        dev = _Dev()
        gate = SafetyGate(dev)
        with self.assertRaises(AccessBlocked):
            gate.act_info()
        self.assertTrue(gate.blocked)
        # 新闸门显式允许导航阶段：放行 Welcome；仍受登录/验证阻断约束
        dev2 = _Dev()
        gate2 = SafetyGate(dev2)
        info = gate2.act_info(allow_nav_activities=True)
        self.assertEqual(info['short'], 'Welcome')
        self.assertFalse(gate2.blocked)
        dev2.info = {'package': TAOBAO_PACKAGE,
                     'activity': 'com.ali.user.mobile.login.ui.UserLoginActivity',
                     'short': 'UserLoginActivity', 'intent': ''}
        with self.assertRaises(AccessBlocked):
            gate2.act_info(allow_nav_activities=True)
        self.assertTrue(gate2.blocked)


class TestSortLocateIssue205(unittest.TestCase):
    def test_locate_sales_with_split_ocr_uses_word_boxes_not_other_sort_word(self):
        lines = [
            OcrLine('综合', 47, 380, 70, 35),
            OcrLine('钅 肖 量 上 新', 185, 380, 208, 35, words=[
                {'t': '钅', 'x': 185, 'y': 381, 'w': 12, 'h': 33},
                {'t': '肖', 'x': 197, 'y': 380, 'w': 20, 'h': 34},
                {'t': '量', 'x': 222, 'y': 382, 'w': 33, 'h': 32},
                {'t': '上', 'x': 323, 'y': 380, 'w': 33, 'h': 33},
                {'t': '新', 'x': 360, 'y': 380, 'w': 33, 'h': 35},
            ]),
            OcrLine('价格', 460, 380, 70, 35),
            OcrLine('¥299 优惠后 已售100+', 40, 800, 380, 38),
        ]
        self.assertTrue(parsing.is_list_ocr(lines))
        pos = parsing.locate_sort_word(lines, '销量')
        self.assertIsNotNone(pos)
        self.assertEqual(pos['x1'], 185)
        self.assertEqual(pos['x2'], 255)
        self.assertTrue(205 <= pos['x'] <= 235)  # 落在“销量”，绝不误点 x>=323 的“上新”
        self.assertTrue(390 <= pos['y'] <= 405)
        self.assertLess(pos['x2'], 323)  # 右边界止于“量”，未覆盖“上新”

    def test_locate_sales_plain_and_missing(self):
        lines = [OcrLine('销量', 140, 120, 80, 36), OcrLine('上新', 250, 120, 80, 36)]
        pos = parsing.locate_sort_word(lines, '销量')
        self.assertIsNotNone(pos)
        self.assertTrue(170 <= pos['x'] <= 190)
        self.assertIsNone(parsing.locate_sort_word([OcrLine('综合', 20, 120, 80, 36)], '销量'))


def _line_with_words(text: str, x: int, y: int, w: int, h: int, pieces: list[str]):
    words = []
    cx = x
    for p in pieces:
        ww = max(8, int(round(w * len(p) / max(1, len(text)))))
        words.append({'t': p, 'x': cx, 'y': y, 'w': ww, 'h': h})
        cx += ww
    return OcrLine(text, x, y, w, h, words=words)


class FollowedFakeDevice(FakeDevice):
    """关注店铺进店状态机：main → mytb → followed → shop(home) → list。"""

    def __init__(self, shop: FakeShop, products: list[FakeProduct], *, hide_target: bool = False):
        super().__init__(shop, products, per_screen=2)
        self.state = 'main'
        self.hide_target = bool(hide_target)
        self.sort_tapped = False
        self.sort_page = 0

    def act_info(self) -> dict:
        if self.state in ('main', 'mytb'):
            self._rec('act_info', self.state)
            return {'package': TAOBAO_PACKAGE,
                    'activity': 'com.taobao.tao.welcome.Welcome',
                    'short': 'Welcome', 'intent': ''}
        if self.state == 'followed':
            self._rec('act_info', self.state)
            return {'package': TAOBAO_PACKAGE,
                    'activity': 'com.taobao.weex.weexv2.page.WeexV2Activity',
                    'short': 'WeexV2Activity', 'intent': ''}
        return super().act_info()

    def capture_ocr(self) -> OcrResult:
        if self.state == 'main':
            self._rec('capture_ocr', self.state)
            return OcrResult(1080, 2400, [
                OcrLine('首页', 79, 2311, 57, 28),
                OcrLine('消息', 511, 2311, 57, 28),
                OcrLine('购物车', 711, 2311, 88, 29),
                OcrLine('我的淘宝', 912, 2311, 118, 28),
            ])
        if self.state == 'mytb':
            self._rec('capture_ocr', self.state)
            return OcrResult(1080, 2400, [
                OcrLine('我的订单', 48, 993, 168, 40),
                OcrLine('关注店铺', 596, 865, 144, 35),
                OcrLine('收藏', 376, 865, 69, 35),
                OcrLine('我的淘宝', 912, 2311, 118, 28),
                OcrLine('购物车', 711, 2311, 88, 29),
            ])
        if self.state == 'followed':
            self._rec('capture_ocr', self.state)
            lines = [
                OcrLine('关注', 45, 166, 245, 49),
                OcrLine('推荐 常逛 买过', 337, 167, 497, 48),
                OcrLine('管理', 854, 168, 81, 40),
                OcrLine('64 件新品 最近关注', 206, 645, 283, 29),
                OcrLine('进店', 862, 614, 65, 31),
                OcrLine('进店', 862, 1041, 65, 31),
            ]
            if not self.hide_target:
                lines.append(OcrLine(self.shop.name, 206, 588, 327, 38))
            return OcrResult(1080, 2400, lines)
        if self.state == 'shop':
            self._rec('capture_ocr', self.state)
            return OcrResult(1080, 2400, [
                OcrLine(self.shop.name, 173, 267, 297, 40),
                OcrLine('已关注', 907, 298, 99, 33),
                OcrLine('宝贝', 370, 2262, 90, 45),
                OcrLine('首页', 123, 2262, 91, 46),
            ])
        if self.state == 'list':
            self.list_ocr_calls += 1
            return OcrResult(1080, 2400, self._list_ocr_with_split_sort())
        return super().capture_ocr()

    def _list_ocr_with_split_sort(self):
        lines = [
            OcrLine('全部宝贝 (2)', 20, 40, 320, 44),
            OcrLine('综合', 47, 120, 70, 36),
            _line_with_words('钅 肖 量 上 新', 185, 120, 208, 36,
                             ['钅', '肖', '量', '上', '新']),
            OcrLine('价格', 460, 120, 70, 36),
        ]
        for pos, idx in enumerate(self._page_indices()):
            p = self.products[idx]
            row = pos // 2
            col = pos % 2
            x0 = 20 if col == 0 else 560
            y0 = 270 + row * 520
            lines.append(OcrLine(p.list_title or p.title_full[:14], x0 + 20, y0, 420, 56))
            lines.append(OcrLine(p.list_price_text, x0 + 20, y0 + 110, 200, 38))
            lines.append(OcrLine(p.list_sales, x0 + 250, y0 + 110, 200, 38))
        if self.page >= self._last_page():
            lines.append(OcrLine('没有更多了', 40, 2200, 320, 44))
        return lines

    def tap(self, x: int, y: int) -> None:
        if self.state == 'main' and y >= 2200 and '我的淘宝' in self._ocr_hit(x, y):
            self._rec('tap', f'{x},{y}')
            self.state = 'mytb'
            return
        if self.state == 'mytb':
            self._rec('tap', f'{x},{y}')
            if '关注店铺' in self._ocr_hit(x, y):
                self.state = 'followed'
            return
        if self.state == 'followed':
            self._rec('tap', f'{x},{y}')
            if not self.hide_target and 560 <= y <= 660 and 150 <= x <= 560:
                self.state = 'shop'
            return
        if self.state == 'shop':
            self._rec('tap', f'{x},{y}')
            if y >= 2100:
                self.state = 'list'
                self.page = 0
            return
        if self.state == 'list' and y < 260:
            # 排序栏点击：确认点在“销量”区域（不点“上新”）
            self._rec('tap', f'{x},{y}')
            if 150 <= x <= 260:
                self.sort_tapped = True
            return
        super().tap(x, y)

    @staticmethod
    def _ocr_hit(x: int, y: int) -> str:
        if y >= 2200:
            return '我的淘宝'
        if 700 <= y <= 1000:
            return '关注店铺'
        return ''

    def back(self) -> None:
        self._rec('back', self.state)
        if self.state == 'list':
            self.state = 'shop'
        elif self.state == 'shop':
            self.state = 'followed'
        elif self.state == 'followed':
            self.state = 'mytb'
        elif self.state == 'mytb':
            self.state = 'main'

    def drag_scroll(self, x: int = 540, y1: int = 1920, y2: int = 680) -> None:
        self._rec('drag_scroll', f'{x},{y1}->{y2}')
        if self.state == 'followed' and self.hide_target:
            return
        if self.state == 'list' and self.page < self._last_page():
            self.page += 1
            self.swipes += 1


class TestFollowedEntryAndSalesSortIssue205(unittest.TestCase):
    def setUp(self):
        self._old_scale = os.environ.get('ECOM_HUMAN_SCALE')
        os.environ['ECOM_HUMAN_SCALE'] = '0'

    def tearDown(self):
        if self._old_scale is None:
            os.environ.pop('ECOM_HUMAN_SCALE', None)
        else:
            os.environ['ECOM_HUMAN_SCALE'] = self._old_scale

    def _env(self, device: FollowedFakeDevice, *, entry='followed', sort='sales'):
        shop = device.shop
        store = Store.connect(':memory:')
        cid = store.create_campaign('Issue205 关注店铺销量排序')
        store.upsert_shop(0, shop.name, shop.url, shop.brand_target, relation=shop.relation,
                          brand_policy=shop.brand_policy, shop_id=shop.shop_id,
                          seller_id=shop.seller_id)
        ev = EvidenceStore(store, Path(tempfile.mkdtemp(prefix='issue205-')))
        clock = FakeClock()
        runner = Runner(store, ev, device, clock=clock,
                        now_fn=lambda: '2026-12-30T04:00:00+08:00',
                        sleep_fn=lambda _s: None, entry=entry, sort=sort)
        return store, ev, cid, runner

    def test_followed_entry_and_sales_sort_zero_start_url_end_to_end(self):
        shop = FakeShop(name='龙牙官方旗舰店', brand_target='龙牙')
        prods = [
            FakeProduct('9003001', '龙牙三代隐炽棉服外套男冬季保暖',
                        list_title='龙牙三代隐炽棉服外套', list_price_text='¥1194'),
            FakeProduct('9003002', '龙牙寒锋战术软壳夹克防风耐磨',
                        list_title='龙牙寒锋战术软壳夹克', list_price_text='¥499'),
        ]
        device = FollowedFakeDevice(shop, prods)
        store, ev, cid, runner = self._env(device)
        try:
            res = runner.run(cid, 0, max_products=10, max_seconds=600,
                             mode='l1_list', max_screens=200, resume=False)
            self.assertEqual(res['status'], 'completed_slice')
            self.assertEqual(res['stop_code'], 'list_completed')
            self.assertEqual(res['entry_mode'], 'followed')
            self.assertEqual(res['sort_mode'], 'sales')
            self.assertTrue(device.sort_tapped)
            # 全流程零 start_url、零 am start、零详情页
            call_names = [c[0] for c in device.calls]
            self.assertNotIn('start_url', call_names)
            self.assertEqual(device.detail_enters, 0)
            # 必须实际走过 我的淘宝 → 关注店铺 → 目标店铺 → 宝贝列表 → 销量排序 的拟人点击序列
            taps = [c[1] for c in device.calls if c[0] == 'tap']
            self.assertEqual(len(taps), 5)
            self.assertEqual(taps[0], '971,2325')  # 底部“我的淘宝”
            self.assertEqual(taps[1], '668,882')   # “关注店铺”入口
            self.assertEqual(taps[2], '369,607')   # 关注店铺列表中的目标店铺名
            self.assertEqual(taps[3], '415,2284')  # 店铺页底部“宝贝”
            self.assertLess(int(taps[4].split(',')[1]), 260)  # 排序栏“销量”
            self.assertTrue(any('capture_ocr' == c[0] and c[1] == 'followed' for c in device.calls))
            self.assertTrue(any('capture_ocr' == c[0] and c[1] == 'mytb' for c in device.calls))
            self.assertTrue(any('capture_ocr' == c[0] and c[1] == 'shop' for c in device.calls))
            # 证据落库：followed_shop_entry + sort_mode；列表卡全部 listed_only
            kinds = [r['kind'] for r in store.db.execute(
                'SELECT kind FROM raw_evidence ORDER BY id')]
            self.assertIn('followed_shop_entry', kinds)
            self.assertIn('sort_mode', kinds)
            cards = store.get_list_cards(res['scan_id'])
            self.assertEqual(len(cards), 2)
            self.assertTrue(all(c['status'] == 'listed_only' for c in cards))
        finally:
            store.close()

    def test_followed_entry_missing_target_fails_closed_without_start_url_fallback(self):
        shop = FakeShop(name='龙牙官方旗舰店', brand_target='龙牙')
        device = FollowedFakeDevice(shop, [], hide_target=True)
        store, ev, cid, runner = self._env(device)
        try:
            res = runner.run(cid, 0, max_products=5, max_seconds=600,
                             mode='l1_list', max_screens=10, resume=False)
            self.assertEqual(res['status'], 'paused_owner')
            self.assertEqual(res['stop_code'], 'shop_identity')
            self.assertNotIn('start_url', [c[0] for c in device.calls])
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()
