"""Issue #199 回归测试：全流程拟人化改造与 5 项提效优化（纯离线，零设备触碰）。

覆盖：
1. human.swipe_params 独立 x1 != x2 自然斜向弧度 + read_pause 长尾停留 + AdbDevice.drag_scroll
   不再发送 motionevent、统一走拟人化 input swipe；
2. AdbDevice.capture_ocr_fast 裁剪后正确还原屏幕绝对纵坐标与整屏尺寸；
3. 同轮滚屏重叠卡点击前去重（零多余 tap、不消耗 max_products、不按标题合并数据库实体，
   且同屏同标题不同商品仍各自进入详情核验）；
4. _run_impl / _return_to_list 启用 capture_ocr_fast、复用 res_back 与已确认 ShopActivity 状态
   减少多余 OCR 与冗余 act_info；
5. _wait_detail_activity 动画过渡等待 + 详情页 read_pause 与 35% 概率轻滑（SCALE=0 确定关闭）。
"""
from __future__ import annotations

import gzip
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import human
from ocr import OcrLine, OcrResult
from research.device import AdbDevice, DEVICE_COUNTER_KEYS
from research.evidence import EvidenceStore
from research.runner import Runner, _match_visited_overlap, _same_title_anchor
from research.store import Store
from tests.research_fakes import (
    FakeClock,
    FakeDevice,
    FakeProduct,
    FakeShop,
    dims_simple,
)


def _make_product(item_id: str, title: str, *, price_text: str = '¥299',
                  list_title: str | None = None) -> FakeProduct:
    return FakeProduct(
        item_id=item_id,
        title_full=title,
        list_title=list_title or title[:14],
        list_price_text=price_text,
        detail_prices=[f'店铺优惠后{price_text}', '优惠前¥399'],
    )


class TestHumanSwipeAndNoMotionevent(unittest.TestCase):
    def setUp(self):
        self._old_scale = os.environ.get('ECOM_HUMAN_SCALE')

    def tearDown(self):
        if self._old_scale is None:
            os.environ.pop('ECOM_HUMAN_SCALE', None)
        else:
            os.environ['ECOM_HUMAN_SCALE'] = self._old_scale

    def test_swipe_params_independent_oblique_x_and_read_pause(self):
        # 竖向滑屏：x1/x2 独立抖动，带 ±15..35px 自然拇指微斜弧度，绝不强制 x1 == x2
        diffs = set()
        for _ in range(60):
            x1, y1, x2, y2, d = human.swipe_params(540, 1920, 540, 680, 470)
            self.assertTrue(520 <= x1 <= 560)
            self.assertNotEqual(x1, x2)
            self.assertTrue(15 <= abs(x2 - x1) <= 35)
            self.assertTrue(1900 <= y1 <= 1940)
            self.assertTrue(660 <= y2 <= 700)
            self.assertTrue(395 <= d <= 615)
            diffs.add(x2 - x1)
        self.assertGreater(len(diffs), 4)

        # SCALE=0 时 read_pause 立即返回 0.0
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        self.assertEqual(human.read_pause(), 0.0)

        # SCALE=1 时 read_pause 按长尾分支触发（mock sleep 不真实阻塞）
        os.environ['ECOM_HUMAN_SCALE'] = '1.0'
        slept = []
        with mock.patch.object(human.time, 'sleep', side_effect=lambda s: slept.append(s)):
            with mock.patch.object(human.random, 'random', return_value=0.05):
                dur_long = human.read_pause()
            with mock.patch.object(human.random, 'random', return_value=0.80):
                dur_short = human.read_pause()
        self.assertTrue(3.5 <= dur_long <= 6.0)
        self.assertTrue(1.4 <= dur_short <= 3.2)
        self.assertEqual(len(slept), 2)

    def test_adb_drag_scroll_uses_humanized_input_swipe_without_motionevent(self):
        dev = object.__new__(AdbDevice)
        dev.adb = 'adb'
        dev.counters = {k: 0 for k in DEVICE_COUNTER_KEYS}
        cmds: list[list[str]] = []
        dev._text = lambda args, timeout=25: (cmds.append(list(args)) or '')  # type: ignore[method-assign]

        # SCALE=0：零抖动/零等待，仍走 input swipe，严禁 motionevent
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        dev.drag_scroll(540, 1920, 680)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0][:3], ['shell', 'input', 'swipe'])
        self.assertEqual(cmds[0][3:7], ['540', '1920', '540', '680'])
        self.assertFalse(any('motionevent' in ' '.join(c) for c in cmds))
        self.assertEqual(dev.counters['drag_scroll'], 1)
        self.assertEqual(dev.counters['swipe'], 1)

        # SCALE=1：斜向拟人 input swipe（x1 != x2），零 motionevent
        os.environ['ECOM_HUMAN_SCALE'] = '1.0'
        cmds.clear()
        with mock.patch.object(human.time, 'sleep', lambda _s: None):
            dev.drag_scroll(540, 1920, 680)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0][:3], ['shell', 'input', 'swipe'])
        self.assertFalse(any('motionevent' in ' '.join(c) for c in cmds))
        x1, y1, x2, y2, dur = [int(v) for v in cmds[0][3:8]]
        self.assertNotEqual(x1, x2)
        self.assertTrue(15 <= abs(x2 - x1) <= 35)
        self.assertTrue(1900 <= y1 <= 1940)
        self.assertTrue(660 <= y2 <= 700)
        self.assertTrue(395 <= dur <= 615)

    def test_capture_ocr_fast_restores_screen_y_coordinates(self):
        dev = object.__new__(AdbDevice)
        dev.adb = 'adb'
        dev.counters = {k: 0 for k in DEVICE_COUNTER_KEYS}
        dev.width = 1080
        dev.height = 2400
        # 构造 1080x2020 原始 RGBA 并 gzip 压缩，模拟 dd skip=240 count=2020 输出
        raw = b'\x80\x80\x80\xff' * (1080 * 2020)
        gz = gzip.compress(raw, compresslevel=1)
        dev._run = lambda args, timeout=20: gz  # type: ignore[method-assign]

        fake_ocr_res = OcrResult(
            width=1080,
            height=2020,
            lines=[
                OcrLine('综合销量上新价格', 100, 120, 400, 36,
                        words=[{'t': '销量', 'x': 150, 'y': 120, 'w': 60, 'h': 36}]),
                OcrLine('鹰爪四代天行者软壳裤', 40, 800, 420, 50,
                        words=[{'t': '鹰爪', 'x': 40, 'y': 800, 'w': 80, 'h': 50}]),
            ],
        )
        import ocr
        with mock.patch.object(ocr, 'recognize_file', return_value=fake_ocr_res):
            res = dev.capture_ocr_fast()
        self.assertEqual(res.width, 1080)
        self.assertEqual(res.height, 2400)
        # 裁剪偏移 top=240 已还原到整屏绝对坐标
        self.assertEqual(res.lines[0].y, 360)
        self.assertEqual(res.lines[0].words[0]['y'], 360)
        self.assertEqual(res.lines[1].y, 1040)
        self.assertEqual(res.lines[1].words[0]['y'], 1040)
        self.assertEqual(dev.counters['fast_capture'], 1)


class OverlappingListFakeDevice(FakeDevice):
    """模拟真机滚屏重叠：第 2 屏顶部重复出现第 1 屏的尾部商品卡。"""

    def __init__(self, shop: FakeShop, screen_product_indices: list[list[int]],
                 products: list[FakeProduct], **kwargs):
        super().__init__(shop, products, per_screen=max(len(s) for s in screen_product_indices), **kwargs)
        self._screens = screen_product_indices

    def _page_indices(self) -> list[int]:
        idx = min(self.page, len(self._screens) - 1)
        return list(self._screens[idx])

    def _last_page(self) -> int:
        return len(self._screens) - 1

    def tap(self, x: int, y: int) -> None:
        if self.state == 'list':
            row = max(0, (y - 270) // 520)
            col = 0 if x < 540 else 1
            pos = row * 2 + col
            indices = self._page_indices()
            if pos >= len(indices):
                self._rec('tap', f'{x},{y}')
                return
            self._rec('tap', f'{x},{y}')
            self._clock_tick(0.02)
            idx = indices[pos]
            p = self.products[idx]
            self.state = 'detail'
            self.current = idx
            self.panel_open = False
            self.detail_enters += 1
            self.detail_visits[p.item_id] = self.detail_visits.get(p.item_id, 0) + 1
            return
        super().tap(x, y)


class ShiftedReturnFakeDevice(FakeDevice):
    """模拟详情返回列表后，_return_to_list 拍回的 res_back 已经推进到下一屏视口。"""

    def __init__(self, shop: FakeShop, products: list[FakeProduct], **kwargs):
        super().__init__(shop, products, per_screen=2, **kwargs)
        self._shifted_once = False

    def back(self) -> None:
        was_detail = self.state == 'detail' and not self.panel_open
        super().back()
        # 在第 1 屏第 2 张卡返回时，模拟视口直接落在第 2 屏
        if was_detail and self.page == 0 and self.detail_enters == 2 and not self._shifted_once:
            self._shifted_once = True
            self.page = 1


class TestOverlapSkipAndResBackReuse(unittest.TestCase):
    def setUp(self):
        self._old_scale = os.environ.get('ECOM_HUMAN_SCALE')
        os.environ['ECOM_HUMAN_SCALE'] = '0'

    def tearDown(self):
        if self._old_scale is None:
            os.environ.pop('ECOM_HUMAN_SCALE', None)
        else:
            os.environ['ECOM_HUMAN_SCALE'] = self._old_scale

    def test_overlap_card_skipped_before_tap_and_no_entity_merge(self):
        shop = FakeShop(name='鹰爪行动旗舰店', brand_target='鹰爪', seller_id='3057272048')
        p1 = _make_product('9001001', '鹰爪四代天行者软壳裤户外防风男装', price_text='¥247')
        p2 = _make_product('9001002', '鹰爪铁臂防寒棉服冬季户外加厚外套', price_text='¥699')
        p3 = _make_product('9001003', '鹰爪隐韧考杜拉战术长裤男工装裤', price_text='¥399')
        # 第 1 屏：[p1, p2]；第 2 屏：[p2(滚屏重叠), p3]
        device = OverlappingListFakeDevice(shop, [[0, 1], [1, 2]], [p1, p2, p3])
        store = Store.connect(':memory:')
        with tempfile.TemporaryDirectory() as td:
            try:
                cid = store.create_campaign('重叠去重测试')
                store.upsert_shop(0, shop.name, shop.url, shop.brand_target,
                                  relation=shop.relation, brand_policy=shop.brand_policy,
                                  shop_id=shop.shop_id, seller_id=shop.seller_id)
                ev = EvidenceStore(store, Path(td) / 'ev')
                clock = FakeClock()
                r = Runner(store, ev, device, clock=clock,
                           now_fn=lambda: '2026-12-30T09:00:00+08:00',
                           sleep_fn=lambda _s: None)
                res = r.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(res['status'], 'completed_slice')
                self.assertEqual(res['stop_code'], 'list_completed')
                # 3 款不同商品只进了 3 次详情，重叠卡 p2 零多余 tap！
                self.assertEqual(device.detail_enters, 3)
                self.assertEqual(device.detail_visits, {'9001001': 1, '9001002': 1, '9001003': 1})
                self.assertEqual(res['counters'].get('overlap_card_skipped'), 1)
                self.assertEqual(len(store.list_products()), 3)
                # 数据库中重叠卡状态为 overlap_skipped 且 product_id 为 NULL（不按标题合并实体）
                cards = store.get_list_cards(res['scan_id'])
                skipped = [c for c in cards if c['status'] == 'overlap_skipped']
                self.assertEqual(len(skipped), 1)
                self.assertIsNone(skipped[0]['product_id'])
                # _run_impl 与 _return_to_list 使用了 capture_ocr_fast
                self.assertTrue(any(c[0] == 'capture_ocr_fast' for c in device.calls))
            finally:
                store.close()

    def test_overlap_anchor_rejects_different_model_numbers(self):
        self.assertTrue(_same_title_anchor('鹰爪四代天行者软壳裤', '鹰爪四代天行者软壳'))
        self.assertFalse(_same_title_anchor('鹰爪防寒L7级棉服外套', '鹰爪防寒L5级棉服外套'))
        # 同屏绝不匹配
        anchors = [{'screen_no': 1, 'card_id': 1, 'title_norm': '鹰爪同标题战术外套',
                    'detail_title_norm': '', 'price_cents': 29900}]
        same_screen_card = {'screen_no': 1, 'title_raw': '鹰爪同标题战术外套', 'price_cents': 29900}
        self.assertIsNone(_match_visited_overlap(same_screen_card, anchors))
        next_screen_card = {'screen_no': 2, 'title_raw': '鹰爪同标题战术外套', 'price_cents': 29900}
        self.assertIsNotNone(_match_visited_overlap(next_screen_card, anchors))

    def test_res_back_reused_as_next_screen_reduces_ocr_and_known_shop_saves_act_info(self):
        shop = FakeShop(name='鹰爪行动旗舰店', brand_target='鹰爪', seller_id='3057272048')
        prods = [
            _make_product('9002001', '鹰爪防风软壳外套男秋冬户外冲锋衣', price_text='¥359'),
            _make_product('9002002', '鹰爪加厚抓绒内胆保暖开衫男款', price_text='¥199'),
            _make_product('9002003', '鹰爪考杜拉工装战术长裤耐磨款', price_text='¥399'),
            _make_product('9002004', '鹰爪户外防水徒步鞋防滑耐磨款', price_text='¥499'),
        ]
        device = ShiftedReturnFakeDevice(shop, prods)
        store = Store.connect(':memory:')
        with tempfile.TemporaryDirectory() as td:
            try:
                cid = store.create_campaign('res_back 复用测试')
                store.upsert_shop(0, shop.name, shop.url, shop.brand_target,
                                  relation=shop.relation, brand_policy=shop.brand_policy,
                                  shop_id=shop.shop_id, seller_id=shop.seller_id)
                ev = EvidenceStore(store, Path(td) / 'ev')
                r = Runner(store, ev, device, clock=FakeClock(),
                           now_fn=lambda: '2026-12-30T09:05:00+08:00',
                           sleep_fn=lambda _s: None)
                res = r.run(cid, 0, max_products=10, max_seconds=600, mode='l1_only')
                self.assertEqual(res['status'], 'completed_slice')
                self.assertEqual(res['stop_code'], 'list_completed')
                self.assertEqual(len(store.list_products()), 4)
                # 第 2 张卡返回时 res_back 已推进到第 2 屏，直接复用，无需额外翻页与额外 OCR！
                self.assertEqual(res['counters'].get('res_back_reused_as_next_screen'), 1)
                self.assertEqual(device.swipes, 0)
                # 确认已知 ShopActivity 透传生效：4 张卡全程 act_info 总数显著低于旧版密轮询
                act_calls = sum(1 for c in device.calls if c[0] == 'act_info')
                self.assertLessEqual(act_calls, 18)
            finally:
                store.close()

    def test_detail_browse_swipe_only_runs_when_human_scale_positive(self):
        shop = FakeShop(name='鹰爪行动旗舰店', brand_target='鹰爪', seller_id='3057272048')
        p1 = _make_product('9003001', '鹰爪防风软壳外套男款户外冲锋衣', price_text='¥359')

        # 1) SCALE=0：详情页不执行概率轻滑
        os.environ['ECOM_HUMAN_SCALE'] = '0'
        dev0 = FakeDevice(shop, [p1], per_screen=2)
        store0 = Store.connect(':memory:')
        with tempfile.TemporaryDirectory() as td:
            try:
                cid = store0.create_campaign('scale0')
                store0.upsert_shop(0, shop.name, shop.url, shop.brand_target,
                                   relation=shop.relation, brand_policy=shop.brand_policy,
                                   shop_id=shop.shop_id, seller_id=shop.seller_id)
                r0 = Runner(store0, EvidenceStore(store0, Path(td) / 'ev0'), dev0,
                            clock=FakeClock(), now_fn=lambda: '2026-12-30T09:10:00+08:00',
                            sleep_fn=lambda _s: None)
                res0 = r0.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(res0['counters'].get('detail_browse_swipe', 0), 0)
            finally:
                store0.close()

        # 2) SCALE=1.0 且 random < 0.35：执行一次详情轻滑 + read_pause + _wait_detail_activity 等待
        os.environ['ECOM_HUMAN_SCALE'] = '1.0'
        dev1 = FakeDevice(shop, [p1], per_screen=2)
        store1 = Store.connect(':memory:')
        with tempfile.TemporaryDirectory() as td:
            try:
                cid = store1.create_campaign('scale1')
                store1.upsert_shop(0, shop.name, shop.url, shop.brand_target,
                                   relation=shop.relation, brand_policy=shop.brand_policy,
                                   shop_id=shop.shop_id, seller_id=shop.seller_id)
                r1 = Runner(store1, EvidenceStore(store1, Path(td) / 'ev1'), dev1,
                            clock=FakeClock(), now_fn=lambda: '2026-12-30T09:10:00+08:00',
                            sleep_fn=lambda _s: None)
                with mock.patch.object(human.time, 'sleep', lambda _s: None), \
                        mock.patch('research.runner.random.random', return_value=0.10):
                    res1 = r1.run(cid, 0, max_products=5, max_seconds=600, mode='l1_only')
                self.assertEqual(res1['counters'].get('detail_browse_swipe', 0), 1)
                self.assertTrue(any(c[0] == 'swipe' for c in dev1.calls))
            finally:
                store1.close()


if __name__ == '__main__':
    unittest.main()
