"""真机页面解析回归测试：使用脱敏后的真实结构夹具（OCR 行、Intent、XML 节点），不访问网络/设备。"""
import unittest
from urllib.parse import quote

import core
import ocr
import realwalk
import walk
from ocr import OcrLine, OcrResult
from ui import hierarchy, node_xml, parse_ui

SHOP0 = {'slot': 0, 'name': '示例旗舰店', 'url': 'https://shop900000001.taobao.com/', 'brand': '龙牙',
         'relation': '官方直营（用户指定，待核实）', 'shop_id': '900000001', 'seller_id': '9100000001'}
SHOP1 = {'slot': 1, 'name': '示例授权专营店', 'url': 'https://shop900000002.taobao.com/', 'brand': 'Helikon-Tex',
         'relation': '授权店（用户指定，待核实）', 'shop_id': '900000002', 'seller_id': '910000002'}

TITLE = '龙牙测试防风加绒战术软壳长裤秋冬通勤男裤弹力直筒修身男款'


def o(text, x=0, y=0, w=200, h=36):
    return OcrLine(text=text, x=x, y=y, w=w, h=h)


def ocr_res(lines, width=1080, height=2400):
    return OcrResult(width=width, height=height, lines=lines)


def detail_intent(item_id='900000000001', title=TITLE, price='299.00', seller='9100000001', sku='9000000000014'):
    pic = f'http%3A%2F%2Fg.search1.alicdn.com%2Fimg%2Fbao%2Fuploaded%2Fi4%2Fi2%2F{seller}%2FO1CN.jpg'
    return ('Intent { act=android.intent.action.VIEW dat=http://item.taobao.com/item.htm?&id=' + item_id +
            '&itemId=' + item_id + '&title=' + quote(title) + '&price=' + price + '&pic_path=' + pic +
            '&skuId=' + sku + ' }')


def detail_ui(title=TITLE, price_desc='店铺优惠后￥299优惠前￥379', sales='已售 10万+',
              extra=('官方立减80元',)):
    parts = [
        node_xml('宝贝', desc='宝贝按钮已选中', bounds=(123, 139, 211, 209)),
        node_xml('', desc=' ' + title, bounds=(46, 1693, 1034, 1820)),
        node_xml('', desc=price_desc, bounds=(46, 1503, 847, 1584)),
        node_xml('¥', bounds=(232, 1534, 256, 1578)),
        node_xml('299', bounds=(256, 1513, 368, 1584)),
    ]
    if sales:
        parts.append(node_xml('', desc=sales, bounds=(859, 1532, 1034, 1578)))
    y = 1769
    for line in extra:
        parts.append(node_xml(line, bounds=(97, y, 359, y + 45)))
        y += 50
    parts += [
        node_xml('加入购物车', bounds=(454, 2244, 669, 2302)),
        node_xml('领券购买', bounds=(806, 2244, 978, 2302)),
    ]
    return parse_ui(hierarchy(*parts))


def card(title='龙牙测试防风加', cents=29900, price_text='¥299优惠后已售10万+', sales='已售10万+'):
    return walk.Card(key='fp:test', item_id='', title=title, tap=(343, 1720), price_label='优惠后价',
                     price_cents=cents, price_text=price_text, sales=sales,
                     brand_state='target', brand_evidence='')


class TestIntents(unittest.TestCase):
    def test_detail_intent(self):
        info = realwalk.parse_detail_intent(detail_intent())
        self.assertEqual(info['item_id'], '900000000001')
        self.assertEqual(info['title'], TITLE)
        self.assertEqual(info['price'], '299.00')
        self.assertEqual(info['seller_id'], '9100000001')
        self.assertEqual(info['sku_id'], '9000000000014')

    def test_detail_intent_gw_pic_seller(self):
        intent = ('Intent { dat=http://item.taobao.com/item.htm?&id=900000000003&itemId=900000000003'
                  '&title=x&price=165.00&pic_path=https%3A%2F%2Fgw.alicdn.com%2Fimgextra%2F'
                  'O1CN01GBxKayCKnkD2vH2e_!!910000003-0-picasso.jpg }')
        info = realwalk.parse_detail_intent(intent)
        self.assertEqual(info['item_id'], '900000000003')
        self.assertEqual(info['seller_id'], '910000003')

    def test_detail_intent_without_id_not_guessed(self):
        info = realwalk.parse_detail_intent('Intent { dat=http://item.taobao.com/item.htm?id=abc }')
        self.assertEqual(info['item_id'], '')

    def test_shop_intent_and_url(self):
        intent = ('Intent { dat=https://m.duanqu.com?bizType=6&query=sellerId%3D9100000001%26shopId%3D900000001'
                  '&sellerId=9100000001&shopId=900000001 }')
        info = realwalk.parse_shop_intent(intent)
        self.assertEqual(info, {'shop_id': '900000001', 'seller_id': '9100000001'})
        self.assertEqual(walk._shop_id_from_url('https://shop900000001.taobao.com/'), '900000001')
        self.assertEqual(walk._shop_id_from_url('https://shop900000002.taobao.com/'), '900000002')
        self.assertEqual(walk._shop_id_from_url('https://longya.tmall.com/?shop_id=123456'), '123456')
        self.assertEqual(walk._shop_id_from_url('https://example.taobao.com/'), '')


class TestOcrCards(unittest.TestCase):
    def setUp(self):
        # 真实首屏结构（脱敏）：排序栏 + 筛选项 + 两列大卡 + 底部导航
        self.lines = [
            o('21 ： 34 灬', 77, 37, 185, 31),
            o('示 例 旗 舰 店', 173, 267, 297, 40),
            o('宝 贝', 253, 629, 79, 40),
            o('分 类', 746, 629, 81, 40),
            o('钅 肖 量 上 新', 185, 741, 208, 35),
            o('价 格 ．', 460, 741, 92, 35),
            o('尺 码 ·', 620, 743, 97, 33),
            o('双 旦 礼 遇 季', 190, 828, 181, 35),
            o('官 方 立 减', 741, 828, 143, 35),
            # 左卡
            o('送 运 险', 36, 1612, 110, 26),
            o('入 会 领 5 元 无 门', 347, 1623, 139, 19),
            o('顺 丰 直 邮', 36, 1645, 110, 26),
            o('部 分 品 官 方 立 臧 12 ％ 起 12 15 一 12 ． 25', 187, 1655, 322, 18),
            o('龙 牙 测 试 防 风 加', 203, 1701, 280, 38),
            o('双 旦 礼 遇 季', 42, 1707, 142, 27),
            o('. 24 小 时 内 800 + 人 已 买', 36, 1762, 355, 30),
            o('¥ 299 优 惠 后 已 售 10 万 +', 34, 1818, 385, 38),
            o('官 方 立 减 80 元', 42, 1886, 176, 26),
            # 右卡
            o('二 代 龙 牙 测 试 防', 734, 1701, 283, 38),
            o('双 旦 礼 遇 季', 574, 1707, 142, 27),
            o('. 24 小 时 内 500 + 人 已 买', 568, 1762, 354, 30),
            o('¥ 529 优 惠 后 已 售 3 万 +', 566, 1818, 370, 39),
            o('官 方 立 减 100 元', 574, 1886, 187, 26),
            # 底部导航
            o('宝 贝', 295, 2262, 90, 45),
            o('直 播', 464, 2262, 147, 46),
            o('新 品', 691, 2262, 86, 45),
            o('没 有 更 多 了', 360, 2180, 360, 32),
        ]

    def test_list_screen_and_end_marker(self):
        res = ocr_res(self.lines[:-1])
        self.assertTrue(realwalk.is_list_ocr(res))
        self.assertFalse(realwalk.list_end_marker(res.lines))
        self.assertTrue(realwalk.list_end_marker(self.lines))

    def test_extract_two_cards(self):
        res = ocr_res(self.lines[:-1])
        cards, unrecognized = realwalk.extract_cards_ocr(res.lines, SHOP0)
        self.assertEqual(len(cards), 2)
        self.assertEqual(unrecognized, 0)
        by_title = {c.title: c for c in cards.values()}
        left = by_title['龙牙测试防风加']
        right = by_title['二代龙牙测试防']
        self.assertEqual((left.price_cents, left.price_label, left.sales), (29900, '优惠后价', '已售10万+'))
        self.assertEqual((right.price_cents, right.sales), (52900, '已售3万+'))
        self.assertEqual(left.brand_state, 'target')
        self.assertEqual(left.tap, (343, 1720))
        self.assertEqual(right.tap, (875, 1720))
        self.assertTrue(any('官方立减80元' in x for x in left.lines))
        self.assertTrue(all(c.key.startswith('fp:') and c.item_id == '' for c in cards.values()))

    def test_promo_and_service_lines_are_not_titles(self):
        for s in ('送运费险', '顺丰直邮', '双旦礼遇季', '本店内衣裤套装热销第1名', '官方立减15%热销爆款',
                  '活动时间：12月4日20点开抢', '全店85折起。狂欢大促', '已加购官方立减15%', '24小时内800+人已买',
                  '¥165优惠后已售2000+'):
            self.assertFalse(realwalk.is_title_candidate(s), s)
        for s in ('Helikon赫利肯L', '爱默生新品秋冬', 'KIDON户外抓绒', '马格南户外弹力', '龙牙测试骑行春'):
            self.assertTrue(realwalk.is_title_candidate(s), s)
        for s in ('送运夔险', '0攆溜孬]', '送运险', '部分品官方立臧12％起1215一12．25',
                  '碰@挝谲孬', '0攆涸鄯1', '立体剪裁硬有型', '全网低价', 'Cordura双面织耐磨抗造', '冰爽纤维透气面料',
                  '战术软壳户外防护'):
            self.assertFalse(realwalk.is_title_candidate(s), s)
        for s in ('KIDON户外抓绒', '爱默生新品秋冬', '马格南户外弹力'):
            self.assertTrue(realwalk.is_title_candidate(s), s)

    def test_ocr_fold_title_match_and_promo_tag(self):
        self.assertTrue(walk._titles_match('龙牙测试速干保暖', '龙牙测试速干保暖内衣男款'))
        self.assertTrue(walk._titles_match('龙牙测试BI级速干', '龙牙测试B1级速干衣'))
        self.assertTrue(walk._titles_match('〖龙牙〗测试五代', '【龙牙】测试五代战术软壳立领夹克休闲拉链男士外套户外运动'))
        self.assertTrue(walk._titles_match('〖冰爽裤〗0', '【冰爽裤】【龙牙】测试夏季男士薄款战术户外休闲裤透气凉感'))
        self.assertFalse(walk._titles_match('龙牙测试26号抗', '龙牙测试27号B型保暖立领抓绒衣'))
        self.assertFalse(realwalk.is_title_candidate('〖两件更优惠〗'))
        self.assertTrue(realwalk.is_title_candidate('〖龙牙〗测试/系列防风加'))

    def test_topmost_title_line_preferred_over_selling_point_badge(self):
        # 真实结构（脱敏）：左卡“标题”下方还有一行卖点徽标，价格在徽标下方
        lines = [
            o('宝 贝', 253, 268, 79, 40),
            o('钅 肖 量', 185, 380, 70, 34),
            o('上 新', 323, 380, 70, 35),
            o('价 格', 460, 380, 70, 35),
            o('尺 码', 620, 382, 69, 33),
            o('部 分 品 官 方 立 减 12 ％ 起 12 15 一 12 ． 25', 187, 849, 322, 18),
            o('〖 龙 牙 × 测 试 火', 226, 895, 266, 38),
            o('立 体 剪 裁 硬 有 型', 35, 956, 260, 30),
            o('¥ 729 优 惠 后 已 售 800 +', 34, 1012, 374, 38),
            o('二 代 龙 牙 测 试 G', 734, 791, 271, 38),
            o('本 店 羽 绒 服 热 销 第 2 名', 567, 852, 314, 30),
            o('¥ 699 优 惠 后 已 售 3000 +', 566, 908, 399, 39),
            o('宝 贝', 295, 2262, 90, 45),
        ]
        cards, unrecognized = realwalk.extract_cards_ocr(lines, SHOP0)
        self.assertEqual(unrecognized, 0)
        titles = {c.title: c for c in cards.values()}
        self.assertIn('〖龙牙×测试火', titles)
        self.assertNotIn('立体剪裁硬有型', titles)
        self.assertIn('二代龙牙测试G', titles)
        self.assertEqual(titles['〖龙牙×测试火'].price_cents, 72900)
        self.assertEqual(titles['二代龙牙测试G'].sales, '已售3000+')

    def test_helikon_brand_ocr_tolerance(self):
        c = walk.Card(key='fp:x', item_id='', title='HeIikon赫利肯L', tap=(345, 1462), price_label='优惠后价',
                      price_cents=16500, price_text='', sales='已售1000+', brand_state='target', brand_evidence='')
        state, _ = walk.classify_brand(c.title, SHOP1)
        self.assertEqual(state, 'target')
        state2, ev = walk.classify_brand('爱默生新品秋冬', SHOP1)
        self.assertEqual(state2, 'other')
        self.assertIn('爱默生', ev)


class TestDetailBuild(unittest.TestCase):
    def test_normal_detail_from_intent_and_ui(self):
        d = realwalk.build_detail(detail_ui(), card(), SHOP0, realwalk.parse_detail_intent(detail_intent()))
        self.assertEqual(d['item_id'], '900000000001')
        self.assertEqual(d['id_status'], '已识别')
        self.assertEqual(d['title'], TITLE)
        self.assertEqual((d['shop_verified'], d['title_verified']), (1, 1))
        self.assertIn(['优惠后', 29900], d['prices'])
        self.assertIn(['优惠前', 37900], d['prices'])
        self.assertEqual(d['sales'], '已售 10万+')
        self.assertEqual(d['discounts'], ['官方立减80元'])
        self.assertEqual(d['category'], '裤装')
        self.assertEqual(d['state'], '已访问-待核价')
        self.assertIn('详情链接卖家ID与店铺一致', d['brand_evidence'])
        self.assertEqual(d['note'], '')

    def test_seller_mismatch_is_pending_verify(self):
        intent = realwalk.parse_detail_intent(detail_intent(seller='999999'))
        d = realwalk.build_detail(detail_ui(), card(), SHOP0, intent)
        self.assertEqual(d['shop_verified'], 0)
        self.assertEqual(d['state'], '已访问-待核实')
        self.assertIn('卖家ID与所选店铺不一致', d['note'])

    def test_title_mismatch_pending_verify(self):
        d = realwalk.build_detail(detail_ui(), card(title='完全不同的商品名称示例'), SHOP0,
                                  realwalk.parse_detail_intent(detail_intent()))
        self.assertEqual(d['title_verified'], 0)
        self.assertEqual(d['state'], '已访问-待核实')
        self.assertIn('详情标题与列表不一致', d['note'])

    def test_other_brand_and_unknown_brand(self):
        intent = realwalk.parse_detail_intent(detail_intent(title='5.11 战术长裤男款加厚'))
        ui = detail_ui(title='5.11 战术长裤男款加厚')
        d = realwalk.build_detail(ui, card(title='5.11战术长裤男款'), SHOP0, intent)
        self.assertEqual(d['brand_state'], 'other')
        self.assertEqual(d['state'], '其他品牌')
        # Helikon 授权店：标题无目标品牌词 → 疑似项待核实
        intent2 = realwalk.parse_detail_intent(detail_intent(title='户外通勤长裤男款'))
        d2 = realwalk.build_detail(detail_ui(title='户外通勤长裤男款'), card(title='户外通勤长裤男款'), SHOP1, intent2)
        self.assertEqual(d2['state'], '已访问-待核实')
        self.assertIn('疑似项', d2['note'])

    def test_limited_subsidy_price_label(self):
        prices = realwalk._extract_prices_real(['限时补贴后￥749优惠前￥999', '官方立减200元', '限时9.3折'])
        self.assertIn(['限时补贴后', 74900], prices)
        self.assertIn(['优惠前', 99900], prices)
        self.assertEqual(sum(1 for p in prices if p[0] not in ('优惠前', '优惠前起')), 1)
        prices2 = realwalk._extract_prices_real(['店铺优惠后￥299起优惠前￥379起'])
        self.assertIn(['优惠后起', 29900], prices2)
        self.assertIn(['优惠前起', 37900], prices2)
        # 配件无优惠标签：独立价格行
        prices3 = realwalk._extract_prices_real(['￥49', '¥', '49', '已售 200+', '新人红包', '确认领取535元券'])
        self.assertEqual(prices3, [['详情价', 4900]])
        # 已有标签价格时不启用无标签兜底
        self.assertNotIn(['详情价', 53500], realwalk._extract_prices_real(['优惠后￥299', '确认领取535元券']))

    def test_only_original_price_not_counted_as_sale_price(self):
        ui = detail_ui(price_desc='优惠前￥379')
        d = realwalk.build_detail(ui, card(), SHOP0, realwalk.parse_detail_intent(detail_intent()))
        self.assertEqual(d['prices'], [['优惠前', 37900]])
        self.assertEqual(d['state'], '已访问-未读到价格')
        self.assertIn('未读到价格', d['note'])

    def test_sales_network_label(self):
        self.assertEqual(realwalk._extract_sales_real(['全网热销10万+']), '全网热销10万+')
        self.assertEqual(realwalk._extract_sales_real(['已售 10万+']), '已售 10万+')
        self.assertEqual(realwalk._extract_sales_real(['24小时内800+人已买']), '')

    def test_x11_platform_ad_not_in_discounts(self):
        ui = detail_ui(extra=('官方立减80元', '大额商品95折，开88VIP一单回本,去开通'))
        d = realwalk.build_detail(ui, card(), SHOP0, realwalk.parse_detail_intent(detail_intent()))
        self.assertEqual(d['discounts'], ['官方立减80元'])


class TestReviewsAndSku(unittest.TestCase):
    def test_reviews_from_real_desc_structure_and_masking(self):
        ui = parse_ui(hierarchy(
            node_xml('评价·1万+,查看全部', desc='评价·1万+,查看全部', bounds=(46, 320, 1034, 429)),
            node_xml('', desc='昵称测试用户甲评论这是回购的以后还会，电话13800138000，已购 示例蓝（测试版）；180/88B[（高180重153-175斤）]',
                     bounds=(46, 534, 1034, 783)),
            node_xml('', desc='昵称测试用户乙评论裤子还是相当不错的买三条了 @someuser，已购 示例绿；175/84B', bounds=(46, 783, 1034, 969)),
        ))
        entry, reviews = realwalk.parse_reviews_ui(ui)
        self.assertEqual(entry, '评价·1万+')
        self.assertEqual(len(reviews), 2)
        joined = ' '.join(r['text_masked'] for r in reviews)
        self.assertNotIn('13800138000', joined)
        self.assertNotIn('测试用户甲', joined)
        self.assertNotIn('测试用户乙', joined)
        self.assertNotIn('someuser', ' '.join(r['spec'] for r in reviews))
        self.assertIn('1**********', joined)
        self.assertEqual(reviews[0]['spec'], '示例蓝（测试版）；180/88B[（高180重153-175斤）]')

    def test_sku_list_mode_filters_noise(self):
        lines = [
            o('户 外 羽 绒 夹 克 热 卖 榜 ． 第 5 名', 111, 353, 446, 37),
            o('. 成 都 花 园 翠 雍 华 庭 菜 鸟 驿 站 《 包 邮 预 计 明 天 发 货', 50, 464, 837, 36),
            o('. 店 铺 优 惠 后 ¥ 1199 《 优 惠 前 ¥ 1499', 196, 576, 717, 52),
            o('官 方 立 减 300 元', 322, 662, 232, 33),
            o('（ 限 购 10 件 ） 有 货', 596, 747, 263, 38),
            o('颜 色 （ 7 ）', 48, 863, 166, 40),
            o('88 大 图', 886, 865, 125, 38),
            o('万 人 加 购', 174, 942, 110, 26),
            o('极 夜 黑', 151, 977, 109, 35),
            o('谍 影 灰', 426, 977, 108, 35),
            o('深 灰 绿', 700, 977, 108, 35),
            o('赤 焰 黄', 700, 1098, 108, 35),
            o('深 渊 监', 153, 1221, 107, 33),
            o('尺 码', 48, 1354, 81, 39),
            o('87 ％ 买 家 认 为 尺 码 标 准 推 荐 175 / 96A', 48, 1446, 611, 35),
            o('创 建 档 案 >', 833, 1446, 174, 34),
            o('165 / 88A', 77, 1561, 144, 27),
            o('165 / 100B', 311, 1559, 159, 29),
            o('175 / 96A', 77, 1680, 138, 29),
            o('180 / 112B', 800, 1680, 151, 29),
            o('185 / 104A', 77, 1916, 159, 29),
            o('185 / 124C', 566, 1916, 155, 29),
            o('190 / 108B', 811, 1916, 161, 29),
            o('加 入 购 物 车', 427, 2234, 226, 44),
        ]
        opts = realwalk.parse_sku_screens([ocr_res(lines)], list_mode=True)
        colors = {x[3:] for x in opts if x.startswith('颜色：')}
        sizes = {x[3:] for x in opts if x.startswith('尺码：')}
        self.assertEqual(colors, {'极夜黑', '谍影灰', '深灰绿', '赤焰黄', '深渊监'})
        self.assertEqual(sizes, {'165/88A', '165/100B', '175/96A', '180/112B', '185/104A', '185/124C', '190/108B'})
        self.assertFalse(any('加入购物车' in x or '尺码标准' in x or '店铺优惠后' in x for x in opts))

    def test_sku_letter_sizes_and_ocr_title_jitter(self):
        lines = [
            o('颜 色 分 类 （ 2 ）', 48, 863, 254, 41),
            o('绿 色 （ 衣 服 + 裤 子', 152, 977, 255, 34),
            o('黑 色 （ 衣 服 + 裤 子', 574, 977, 255, 35),
            o('88 大 图', 886, 865, 125, 38),
            o('千 人 加 购', 745, 942, 111, 26),
            o('尺 码', 48, 1112, 81, 39),
            o('根 据 您 的 购 买 习 惯 推 荐 M', 163, 1113, 425, 35),
            o('创 建 档 案 >', 833, 1113, 174, 34),
            o('X S', 87, 1228, 44, 29),
            o('S', 254, 1228, 20, 29),
            o('M', 407, 1229, 27, 27),
            o('L', 568, 1229, 18, 27),
            o('X X L', 853, 1229, 68, 27),
            o('X X X L', 76, 1350, 91, 27),
            o('加 入 购 物 车', 427, 2234, 226, 44),
        ]
        opts = realwalk.parse_sku_screens([ocr_res(lines)], list_mode=True)
        colors = {x[3:] for x in opts if x.startswith('颜色：')}
        sizes = {x[3:] for x in opts if x.startswith('尺码：')}
        self.assertEqual(colors, {'绿色（衣服+裤子）', '黑色（衣服+裤子）'})
        self.assertEqual(sizes, {'XS', 'S', 'M', 'L', 'XXL', 'XXXL'})
        self.assertEqual(walk.norm_text('HeIikon 赫 利 肯 L'), 'helikon赫利肯l')
        full = 'Helikon赫利肯L1级测试保暖透气训练服薄款排汗速干微孔打底套装包邮'
        self.assertTrue(walk._titles_match('HeIikon赫利肯L', full))

    def test_price_jitter_fp_not_merged_by_title(self):
        import sqlite3
        db = sqlite3.connect(':memory:')
        walk.init(db)
        db.execute("INSERT INTO shops(slot,name,url,brand,relation) VALUES(0,'示例旗舰店',?,?,?)",
                   (SHOP0['url'], '龙牙', '官方直营'))
        db.execute("""INSERT INTO visits(shop,item_key,item_id,title,list_title,state) VALUES(?,?,?,?,?,?)""",
                   (SHOP0['url'], '9000000000001', '9000000000001', '三代龙牙测试轻量立领棉服', '三代龙牙测试轻',
                    '已访问-待核价'))
        c1 = walk.Card(key='fp:newprice1', item_id='', title='三代龙牙测试轻', tap=(200, 1400), price_label='补贴后价',
                       price_cents=41757, price_text='¥417.57补贴后已售900+', sales='已售900+',
                       brand_state='target', brand_evidence='')
        c2 = walk.Card(key='fp:other', item_id='', title='龙牙测试26号抗', tap=(800, 1400), price_label='优惠后价',
                       price_cents=29900, price_text='¥299优惠后已售400+', sales='已售400+',
                       brand_state='target', brand_evidence='')
        out = realwalk._canonicalize_real_cards(db, SHOP0['url'], {'fp:newprice1': c1, 'fp:other': c2})
        # 短标题/模糊匹配不能决定身份：两张无 ID 卡都保留独立临时键
        self.assertEqual(set(out), {'fp:newprice1', 'fp:other'})
        self.assertEqual(out['fp:newprice1'].title, '三代龙牙测试轻')
        hints = out['fp:newprice1'].raw_evidence.get('weak_association_candidates', [])
        self.assertTrue(any(h['item_id'] == '9000000000001' for h in hints))

    def test_sku_style_rows_panel(self):
        lines = [
            o('店 铺 优 惠 后 ¥ 299 《 优 惠 前 ¥ 379', 307, 576, 576, 46),
            o('（ 限 购 10 件 ） 有 货', 596, 747, 263, 38),
            o('商 品 款 式 （ 26 ）', 49, 863, 279, 40),
            o('寒 锋 修 身 版 系 列 （ 7 ）', 48, 974, 342, 35),
            o('极 夜 黑 （ 寒 锋 修 身 版 ）', 151, 1061, 348, 35),
            o('〖 冬 季 薄 绒 〗', 558, 1061, 178, 34),
            o('¥ 299', 780, 1065, 76, 28),
            o('谍 影 灰 （ 寒 锋 修 身 版 ）', 152, 1182, 347, 34),
            o('〖 冬 季 薄 绒 〗', 559, 1182, 177, 34),
            o('¥ 379', 783, 1187, 73, 27),
            o('0 § 一 苍 灰 绿', 46, 1423, 214, 57),
            o('（ 寒 锋 修 身 版 ）', 288, 1424, 211, 34),
            o('〖 冬 季 薄 绒 〗', 559, 1424, 177, 34),
            o('寒 锋 直 筒 版 系 列 （ 7 ）', 48, 1904, 342, 35),
            o('极 夜 黑 （ 寒 锋 直 筒 版 ）', 152, 1991, 347, 34),
            o('根 据 您 的 购 买 习 惯 推 荐 170 / 80 B', 48, 2100, 600, 35),
            o('B （ 高 160 重 105 一 129 斤 ）', 152, 2160, 400, 34),
            o('加 入 购 物 车', 427, 2234, 226, 44),
        ]
        opts = realwalk.parse_sku_screens([ocr_res(lines)], list_mode=False)
        styles = [x[3:] for x in opts if x.startswith('款式：')]
        self.assertEqual(styles, ['极夜黑（寒锋修身版）〖冬季薄绒〗', '谍影灰（寒锋修身版）〖冬季薄绒〗',
                                  '苍灰绿（寒锋修身版）〖冬季薄绒〗', '极夜黑（寒锋直筒版）'])
        self.assertFalse(any(x.startswith('颜色：') for x in opts))

    def test_sku_grid_mode_groups_variant_lines(self):
        lines = [
            o('颜 色 （ 3 ）', 48, 863, 166, 40),
            o('极 夜 黑', 66, 1291, 109, 35),
            o('（ 直 筒 版', 213, 1291, 122, 35),
            o('沙 暴 棕 （ 修 身 加', 67, 1908, 256, 35),
            o('强 版 ）', 67, 1960, 85, 35),
            o('加 入 购 物 车', 427, 2234, 226, 44),
        ]
        opts = realwalk.parse_sku_screens([ocr_res(lines)], list_mode=False)
        colors = {x[3:] for x in opts if x.startswith('颜色：')}
        self.assertEqual(colors, {'极夜黑（直筒版）', '沙暴棕（修身加强版）'})


class TestListAdvanceAndBlocks(unittest.TestCase):
    def test_list_advanced_ignores_position_jitter_and_detects_end(self):
        base = [o('龙 牙 测 试 防 风 加', 203, 1701, 280, 38),
                o('¥ 299 优 惠 后 已 售 10 万 +', 34, 1818, 385, 38),
                o('宝 贝', 295, 2262, 90, 45)]
        moved = [o('龙 牙 测 试 防 风 加', 203, 1688, 280, 38),
                 o('¥ 299 优 惠 后 已 售 10 万 +', 34, 1805, 385, 38),
                 o('宝 贝', 295, 2262, 90, 45)]
        self.assertFalse(realwalk.list_advanced(ocr_res(base), ocr_res(moved)))
        end = base + [o('没 有 更 多 内 容 啦', 360, 2180, 360, 32)]
        self.assertTrue(realwalk.list_advanced(ocr_res(base), ocr_res(end)))
        new = [o('二 代 龙 牙 测 试 防', 734, 1701, 283, 38),
               o('¥ 529 优 惠 后 已 售 3 万 +', 566, 1818, 370, 39),
               o('宝 贝', 295, 2262, 90, 45)]
        self.assertTrue(realwalk.list_advanced(ocr_res(base), ocr_res(new)))

    def test_verify_activity_and_captcha_text_are_access_blocked(self):
        self.assertTrue(realwalk.is_verify_activity('Ext2ContainerActivity'))
        self.assertFalse(realwalk.is_verify_activity('ShopActivity'))
        with self.assertRaises(core.AccessBlocked):
            realwalk.check_blocked_ocr(ocr_res([o('将 满 足 描 述 的 所 有 图 片 拖 放 到 指 定 区 域 后 提 交')]))


if __name__ == '__main__':
    unittest.main()
