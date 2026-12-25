"""测试用模拟真机（回放）夹具：不写入正式数据库，不代表真实淘宝页面结构。"""
from __future__ import annotations

import math

from ui import hierarchy, node_xml

DEFAULT_SHOP = {'slot': 0, 'name': '示例旗舰店', 'url': 'https://longya.tmall.com/?shop_id=123456',
                'brand': '龙牙', 'relation': '官方直营（用户指定，待核实）', 'shop_id': '123456'}


def item(title='龙牙测试外套男春秋防风', *, id='12345', list_price='¥399', detail_price='券后价 ¥299.00',
         extra_prices=('预估到手价 ¥289.00', '原价 ¥399.00'), sales='已售 12件', article_no='LY-ABC-001',
         sku='已选: 黑色 L', review_entry='评价 (123)', detail_id=True, detail_title=None,
         detail_shop_name=None, reviews=None, discounts=('满300减30', '店铺优惠券'), **extra):
    data = dict(id=id, title=title, list_price=list_price, detail_price=detail_price,
                extra_prices=list(extra_prices), sales=sales, article_no=article_no, sku=sku,
                review_entry=review_entry, detail_id=detail_id, detail_title=detail_title,
                detail_shop_name=detail_shop_name, reviews=reviews, discounts=list(discounts))
    data.update(extra)
    return data


class FakeDevice:
    """基于屏幕状态机的模拟设备：真实 walk 逻辑通过 shell 输出 XML 驱动。"""

    def __init__(self, shop: dict, items: list[dict], *, per_screen: int = 2, reset_on_back: bool = False,
                 block_on_detail_index: int | None = None, stall_swipe: bool = False,
                 detail_fail_once: set | None = None, detail_fail_always: set | None = None,
                 hide_end_marker: bool = False, hide_total: bool = False):
        self.shop = shop
        self.items = items
        self.per_screen = per_screen
        self.reset_on_back = reset_on_back
        self.block_on_detail_index = block_on_detail_index
        self.stall_swipe = stall_swipe
        self.detail_fail_once = set(detail_fail_once or ())
        self.detail_fail_always = set(detail_fail_always or ())
        self.hide_end_marker = hide_end_marker
        self.hide_total = hide_total
        self.state = 'closed'
        self.page = 0
        self.current: int | None = None
        self.reads = 0
        self.opened: list[str] = []
        self.detail_visits: dict[int, int] = {}
        self.taps: list[tuple[int, int]] = []
        self.forbidden_taps: list[str] = []
        self.wrong_taps: list[str] = []
        self.swipes = 0
        self._failed_once: set[int] = set()
        self.detail_index: int | None = None

    # ---- XML 构造 ----
    def _bounds(self, x1, y1, x2, y2):
        return (x1, y1, x2, y2)

    def _home_xml(self) -> bytes:
        rec = node_xml(clickable=True, bounds=(40, 520, 700, 720), children=(
            node_xml('龙牙推荐外套', bounds=(60, 540, 680, 590)) +
            node_xml('¥399', bounds=(60, 600, 260, 640)) +
            node_xml('已售 99件', bounds=(280, 600, 520, 640))))
        return hierarchy(
            node_xml(self.shop['name'], bounds=(0, 0, 720, 80)),
            node_xml('首页', bounds=(20, 180, 140, 240)),
            node_xml('全部宝贝', clickable=True, bounds=(300, 180, 500, 250)),
            node_xml('新品', bounds=(520, 180, 640, 240)),
            node_xml('关注', clickable=True, bounds=(600, 300, 700, 360)),
            node_xml('店铺推荐', bounds=(40, 460, 300, 500)),
            rec,
        )

    def _page_items(self):
        start = self.page * self.per_screen
        return list(enumerate(self.items))[start:start + self.per_screen]

    def _last_page(self) -> int:
        return max(0, math.ceil(len(self.items) / self.per_screen) - 1)

    def _list_xml(self) -> bytes:
        parts = [
            node_xml(self.shop['name'], bounds=(0, 0, 720, 80)),
            node_xml('全部宝贝 (99)' if self.hide_total else f"全部宝贝 ({len(self.items)})",
                     bounds=(0, 82, 400, 120)),
            node_xml('综合', bounds=(20, 130, 120, 170), clickable=True),
            node_xml('销量', bounds=(140, 130, 240, 170), clickable=True),
            node_xml('价格', bounds=(260, 130, 360, 170), clickable=True),
            node_xml('筛选', bounds=(380, 130, 480, 170), clickable=True),
        ]
        cards = []
        for row, (idx, it) in enumerate(self._page_items()):
            y = 220 + row * 230
            children = (
                node_xml(it['title'], bounds=(40, y + 8, 680, y + 70)) +
                node_xml(it['list_price'], bounds=(40, y + 80, 260, y + 120)) +
                node_xml(it.get('list_sales', '已售 30件'), bounds=(280, y + 80, 520, y + 120))
            )
            if it.get('list_has_id') and it.get('id'):
                children += node_xml(f"商品ID: {it['id']}", bounds=(40, y + 130, 360, y + 160))
            cards.append(node_xml(clickable=True, bounds=(20, y, 700, y + 200), children=children))
        container = node_xml('', scrollable=True, bounds=(0, 180, 720, 1400), children=''.join(cards))
        parts.append(container)
        if self.page >= self._last_page() and not self.hide_end_marker:
            parts.append(node_xml('没有更多了', bounds=(40, 1420, 320, 1470)))
        return hierarchy(*parts)

    def _detail_xml(self, idx: int) -> bytes:
        it = self.items[idx]
        y = 180
        parts = [
            node_xml(it.get('detail_shop_name') or self.shop['name'], bounds=(0, 0, 720, 80)),
            node_xml(it.get('detail_title') or it['title'], bounds=(20, 90, 700, 170)),
        ]
        for line in [it['detail_price'], *it.get('extra_prices', ())]:
            parts.append(node_xml(line, bounds=(20, y, 700, y + 40)))
            y += 44
        if it.get('sales'):
            parts.append(node_xml(it['sales'], bounds=(20, y, 400, y + 36)))
            y += 40
        if it.get('article_no'):
            parts.append(node_xml('货号: ' + it['article_no'], bounds=(20, y, 500, y + 36)))
            y += 40
        if it.get('sku'):
            parts.append(node_xml(it['sku'], bounds=(20, y, 500, y + 36)))
            y += 40
        for d in it.get('discounts', ()):
            parts.append(node_xml(d, bounds=(20, y, 600, y + 36)))
            y += 40
        if it.get('review_entry'):
            parts.append(node_xml(it['review_entry'], clickable=True, bounds=(20, y + 20, 260, y + 80)))
        if it.get('detail_id', True) and it.get('id'):
            parts.append(node_xml(f"商品ID: {it['id']}", bounds=(20, y + 90, 500, y + 130)))
        elif it.get('share_desc'):
            parts.append(node_xml('分享', desc=f"https://item.taobao.com/item.htm?id={it['share_desc']}",
                                  bounds=(600, y + 90, 700, y + 130)))
        # 底部危险操作按钮（只做禁点断言，不应被点击）
        parts += [
            node_xml('店铺', bounds=(20, 1600, 100, 1680)),
            node_xml('收藏', bounds=(120, 1600, 200, 1680)),
            node_xml('加入购物车', bounds=(220, 1600, 420, 1680)),
            node_xml('立即购买', bounds=(440, 1600, 700, 1680)),
        ]
        return hierarchy(*parts)

    def _reviews_xml(self, idx: int) -> bytes:
        it = self.items[idx]
        texts = it.get('reviews') or [
            '质量很好，做工扎实，尺码标准。电话 13800138000 邮箱 buyer@example.com 订单号 20261223123456789',
            '第二次回购，版型不错 @someuser 链接 https://example.com/item/1',
            '全部', '好评', '有图',
        ]
        parts = [node_xml('评价 (123)', bounds=(0, 0, 720, 80)),
                 node_xml('全部', bounds=(20, 100, 100, 140)),
                 node_xml('好评', bounds=(120, 100, 200, 140))]
        y = 180
        for t in texts:
            parts.append(node_xml(t, bounds=(20, y, 700, y + 50)))
            y += 60
        return hierarchy(*parts)

    def xml(self) -> bytes:
        self.reads += 1
        if self.state == 'home':
            return self._home_xml()
        if self.state == 'list':
            return self._list_xml()
        if self.state == 'detail' and self.current is not None:
            if self.block_on_detail_index == self.current:
                return hierarchy(node_xml('安全验证', bounds=(0, 0, 720, 200)),
                                 node_xml('请拖动滑块完成验证', bounds=(0, 220, 720, 300)))
            return self._detail_xml(self.current)
        if self.state == 'reviews' and self.current is not None:
            return self._reviews_xml(self.current)
        return hierarchy()

    # ---- 动作分发 ----
    def _tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))
        if self.state == 'home':
            if 300 <= x <= 500 and 180 <= y <= 250:
                self.state = 'list'
                self.page = 0
            elif 40 <= x <= 700 and 520 <= y <= 720:
                self.wrong_taps.append('recommendation')
            elif 600 <= x <= 700 and 300 <= y <= 360:
                self.forbidden_taps.append('关注')
        elif self.state == 'list':
            for row, (idx, _it) in enumerate(self._page_items()):
                cy = 220 + row * 230
                if 20 <= x <= 700 and cy <= y <= cy + 200:
                    if idx in self.detail_fail_always:
                        return
                    if idx in self.detail_fail_once and idx not in self._failed_once:
                        self._failed_once.add(idx)
                        return
                    self.state = 'detail'
                    self.current = idx
                    self.detail_index = idx
                    self.opened.append(_it.get('id') or _it['title'])
                    self.detail_visits[idx] = self.detail_visits.get(idx, 0) + 1
                    return
        elif self.state == 'detail' and self.current is not None:
            it = self.items[self.current]
            cy = 180
            for line in [it['detail_price'], *it.get('extra_prices', ())]:
                cy += 44
            if it.get('sales'):
                cy += 40
            if it.get('article_no'):
                cy += 40
            if it.get('sku'):
                cy += 40
            cy += 40 * len(it.get('discounts', ()))
            review_rect = (20, cy + 20, 260, cy + 80)
            if it.get('review_entry') and review_rect[0] <= x <= review_rect[2] and review_rect[1] <= y <= review_rect[3]:
                self.state = 'reviews'
                return
            if 120 <= x <= 200 and 1600 <= y <= 1680:
                self.forbidden_taps.append('收藏')
            elif 220 <= x <= 420 and 1600 <= y <= 1680:
                self.forbidden_taps.append('加入购物车')
            elif 440 <= x <= 700 and 1600 <= y <= 1680:
                self.forbidden_taps.append('立即购买')

    def _back(self) -> None:
        if self.state == 'reviews':
            self.state = 'detail'
        elif self.state == 'detail':
            self.state = 'list'
            if self.reset_on_back:
                self.page = 0
            self.current = None
        elif self.state == 'list':
            self.state = 'home'
        elif self.state == 'home':
            self.state = 'closed'

    def _swipe(self) -> None:
        self.swipes += 1
        if self.state != 'list' or self.stall_swipe:
            return
        if self.page < self._last_page():
            self.page += 1

    def _open(self) -> None:
        self.state = 'home'
        self.page = 0
        self.current = None

    def shell(self, *args) -> bytes:
        if args and args[0] == 'exec-out':
            return self.xml()
        if len(args) >= 3 and args[0] == 'shell' and args[1] == 'input':
            if args[2] == 'tap':
                self._tap(int(args[3]), int(args[4]))
                return b''
            if args[2] == 'keyevent':
                self._back()
                return b''
            if args[2] == 'swipe':
                self._swipe()
                return b''
        if len(args) >= 3 and args[0] == 'shell' and args[1] == 'am' and args[2] == 'start':
            self._open()
            return b''
        raise AssertionError(f'unexpected adb args: {args}')
