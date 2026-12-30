"""页面解析：列表 OCR 聚类、详情 XML/Intent 解析、规格选项合法性校验。

只做纯解析，不触碰设备与数据库；原始证据由调用方先落库再进入这里。
"""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import util

# 店铺/列表/详情固定词
SORT_WORDS = ('综合', '销量', '上新', '价格', '尺码')
NAV_WORDS = ('首页', '宝贝', '直播', '新品', '会员', '导购', '客服')
LIST_END_RE = re.compile(r'没有更多了|没有更多|已经到底|到底了|全部加载完|已加载全部|到底啦')
LIST_TOTAL_RE = re.compile(r'(?:全部宝贝|宝贝)\s*[（(]?\s*(\d+)\s*[）)]?')
ITEMS_RE = re.compile(r'[¥￥]\s*([0-9０-９]{1,7}(?:[.．][0-9０-９]{1,2})?)')
SALES_FIND_RE = re.compile(r'(?:已售|月销|已卖|销量)\s*[0-9.万千wW+]+[件人]?|[0-9.万千+]+\s*人付款')
REAL_SALES_RE = re.compile(r'(?:全网热销|热销|已售|月销|已卖|销量)\s*[0-9.万千wW+]+[件人]?|[0-9.万千+]+\s*人付款')
REVIEW_ENTRY_RE = re.compile(r'(?:评价|评论)[·.]?\s*\d+(?:\.\d+)?\s*[万wW]?\s*\+?')
DETAIL_ID_RE = re.compile(r'(?:商品ID|商品id|宝贝ID|itemId|item_id)\s*[:：]?\s*(\d{5,24})')
ARTICLE_RE = re.compile(r'货号\s*[:：]?\s*([A-Za-z0-9\-_]{2,40})')
DISCOUNT_RE = re.compile(
    r'官方立减|立减|满\s*\d+\s*减|跨店|优惠券|券后|直降|补贴|淘金币|红包|多件|第.件|折扣|'
    r'(?<![\d.])\d+(?:\.\d+)?\s*折(?!扣)')
PROMO_RE = re.compile(
    r'双旦|双12|双十一|双11|礼遇|大促|狂欢|爆款|榜单|热销榜|热卖榜|TOP|第\d+名|官方立减|立减|满减|补贴|包邮|'
    r'运费险|顺丰|直邮|发货|入会|无门槛|领券|领\d|券|直降|折扣|下单|活动|距结束|开抢|时间|限量|限时|'
    r'赠|秒杀|抢购|预售|已补|加购|收藏|好评|返现|会员|积分|新人|到手|降价|全店|折起|'
    r'人已买|已售|月销|已卖|销量|回头客|人付款|人逛|人关注|人种草|分享|复购|'
    r'本店|本周|近\d+天|近半年|近一年|近30天|小时|天内|元起|元无门槛|两件|多件|更优惠|任选|组合装|搭配|'
    r'部分品|官方立.|立[减臧滅]|热钅肖|钅肖|近期热|送运|运.{0,2}险|全网低价|低价', re.I)
TITLE_HINT_RE = re.compile(
    r'龙牙|鹰爪|dragon\s*tooth|helikon|he[l1i]+k[o0]n|赫利[肯啃]|爱默生|emerson|突鹰|马格南|magnum|卡伦西亚|carinthia|'
    r'kidon|5\.11|探路者|凯乐石|始祖鸟|北面|哥伦比亚|骆驼|迪卡侬|狼爪|三夫|salewa|toread|kailas|'
    r'衣|裤|衫|裙|鞋|靴|包|袋|帽|手套|袜|腰带|围巾|面罩|护具|背心|内衣|打底|马甲|外套|夹克|羽绒|棉服|棉衣|'
    r'卫衣|T恤|POLO|衬衫|西[服装]|大衣|风衣|头灯|水壶|水杯|手电|帐篷|睡袋|眼镜|墨镜|毛巾|'
    r'刀|钳|伞|徽章|贴纸', re.I)
BAD_TITLE_CHARS = re.compile(r'[《》丿、@\[\]{}]|^[^\u4e00-\u9fffA-Za-z]+$')
# 列表页活动/说明文案（不是商品标题）：例如“满量源于龙牙线上线下…系列累计销量，统计截至2026年12月20日。”
# 这类长句含品牌词+品类词，会被 TITLE_HINT_RE 命中；必须在标题候选阶段拒绝，否则会被当作卡片标题。
NOTICE_TITLE_RE = re.compile(
    r'统计截至|统计时间|累计销量|累计洎量|活动说明|活动时间|温馨提示|数据来源|最终解释|'
    r'线上线下|满量|截至\s*\d{4}\s*年|\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日')

BRAND_ALIASES = {
    '龙牙': ('龙牙', 'dragon tooth', 'dragontooth'),
    'helikon-tex': ('helikon', 'helikon-tex', 'helikon tex', '赫利肯', '赫利肯-tex'),
}
OTHER_BRANDS = (
    '爱默生', 'emerson', '探路者', 'toread', '凯乐石', 'kailas', '始祖鸟', 'arcteryx',
    '北面', 'thenorthface', '哥伦比亚', 'columbia', '骆驼', 'camel', '迪卡侬', 'decathlon',
    '狼爪', 'jackwolfskin', '5.11', '马格南', 'magnum', '卡伦西亚', 'carinthia', '突鹰',
    '三夫', 'salewa', '沙乐华', '萨洛蒙', 'salomon', '迈乐', 'merrell', '耐克', 'nike',
    '阿迪达斯', 'adidas', '优衣库', 'uniqlo', '小米', '华为',
    '龙牙', 'dragon tooth', 'helikon', 'helikon-tex', '赫利肯',
)
KNOWN_DIMS = ('颜色', '尺码', '款式', '版型', '裤长', '规格', '型号', '套装', '包规', '材质')
DIM_ALIASES = {
    '颜色分类': '颜色', '颜色': '颜色',
    '尺码': '尺码',
    '商品款式': '款式', '款式分类': '款式', '款式': '款式',
    '版型': '版型', '裤长': '裤长', '规格': '规格', '型号': '型号',
    '套装': '套装', '包规': '包规', '材质': '材质',
}
DIM_HEADER_RE = re.compile(
    r'^(?P<name>颜色(?:分类)?|尺码|商品款式|款式(?:分类)?|版型|裤长|规格|型号|套装|包规|材质)'
    r'(?:\s*[（(]\s*(?P<count>\d+)\s*[）)])?$')
NOISE_LABEL_RE = re.compile(
    r'区别概览|区别速览|速览|千人加|万人加购|万人加|人加购|人已买|近期热销|近期热|回头客|'
    r'热销榜|热卖榜|好评榜|好评如潮|榜单|买家认为|尺码推荐|推荐\s*\d|创建档案|'
    r'加入购物车|找相似|领券购买|立即购买|结算|全选|列表|大图|已选|缺货|到货提醒|'
    r'^买家|^\d+%|%买家|购买习惯|尺码助手|客服|收藏|关注|评价|宝贝|详情|推荐|'
    r'^[¥￥\d.]+$|^[0-9.]+%?$')
SIZE_CODE_RE = re.compile(r'^(?P<code>\d{2,3}/\d{2,3}[A-Za-z]?)(?:[（(].*[）)])?$')
SIZE_ANY_RE = re.compile(r'\d{2,3}/\d{2,3}[A-Za-z]?')
SIZE_LETTERS = {'XXXS', 'XXS', 'XS', 'S', 'M', 'L', 'XL', 'XXL', 'XXXL', '4XL', '5XL',
                '6XL', '均码', 'F', '加大码', '中码', '大码', '小码'}


# ---------------------------------------------------------------------------
# Intent / 店铺 / 品牌
# ---------------------------------------------------------------------------

def _raw_query_value(query: str, key: str) -> str:
    for part in (query or '').split('&'):
        if '=' not in part:
            continue
        k, v = part.split('=', 1)
        if k == key or unquote(k) == key:
            return v
    return ''


def parse_shop_intent(intent: str) -> dict[str, str]:
    dec = unquote(intent or '')
    out = {'shop_id': '', 'seller_id': ''}
    for key, target in (('shopId', 'shop_id'), ('shop_id', 'shop_id'),
                        ('sellerId', 'seller_id'), ('seller_id', 'seller_id')):
        m = re.search(key + r'=(\d{3,24})', dec)
        if m and not out[target]:
            out[target] = m.group(1)
    return out


def parse_detail_intent(intent: str) -> dict[str, str]:
    """解析详情页 Intent 中公开链接参数（查询串只解码一次）。"""
    out = {'item_id': '', 'title': '', 'title_raw': '', 'title_decoded_once': '',
           'price': '', 'seller_id': '', 'sku_id': '', 'url': '', 'pic_path': ''}
    m = re.search(r'\bdat=(\S+)', intent or '')
    if not m:
        return out
    url = m.group(1)
    out['url'] = url[:500]
    if '?' not in url:
        return out
    query = urlsplit(url).query
    q = parse_qs(query, keep_blank_values=True)

    def first(key: str) -> str:
        vals = q.get(key) or []
        return (vals[0] or '').strip() if vals else ''

    item_id = first('id') or first('itemId') or first('item_id')
    if re.fullmatch(r'\d{5,24}', item_id or ''):
        out['item_id'] = item_id
    out['title_raw'] = _raw_query_value(query, 'title')
    out['title'] = first('title')
    out['title_decoded_once'] = out['title']
    out['price'] = first('price')[:60]
    sku = first('skuId') or first('sku_id')
    if re.fullmatch(r'\d{5,24}', sku or ''):
        out['sku_id'] = sku
    pic = first('pic_path')
    out['pic_path'] = pic[:400]
    ms = re.search(r'/(\d{5,20})/', pic) or re.search(r'!!(\d{5,20})(?:-|\.|_)', pic)
    if ms:
        out['seller_id'] = ms.group(1)
    return out


def target_brand_aliases(brand: str) -> tuple[str, ...]:
    b = (brand or '').strip().lower()
    if b in BRAND_ALIASES:
        return BRAND_ALIASES[b]
    return (b,) if b else ()


def classify_brand(title: str, shop: dict) -> tuple[str, str]:
    """返回 (target|other|unknown, 证据说明)。"""
    t = (title or '').lower()
    if not t:
        return 'unknown', ''
    for alias in target_brand_aliases(shop.get('brand_target', '')):
        if alias and alias.lower() in t:
            return 'target', f'标题命中目标品牌词：{alias}'
    for bw in OTHER_BRANDS:
        if bw.lower() in t:
            # 目标品牌词优先，已在上面检查
            return 'other', f'标题命中其他品牌词：{bw}'
    return 'unknown', '标题未见品牌词'


# ---------------------------------------------------------------------------
# 列表 OCR
# ---------------------------------------------------------------------------

def _nfkc(s: str) -> str:
    return util.nfkc(s)


def _clean_line(s: str) -> str:
    return re.sub(r'^[.．·•,，:;；\-—_~]+|[.．·•,，:;；\-—_~]+$', '', util.compact(s)).strip()


def _sort_line_text(text: str) -> str:
    """排序栏 OCR 归一化：Windows OCR 将“销”拆成“钅肖”，仅用于排序词判定。"""
    return util.compact(text).replace('钅肖', '销')


def locate_sort_word(lines, word: str = '销量') -> dict[str, Any] | None:
    """在列表页顶部排序栏定位目标排序词（默认“销量”）的点击中心。

    兼容 Windows OCR 将“销”拆成“钅肖”（如“钅 肖 量 上 新”）；优先用逐字 words 框
    精确合并“钅+肖”为目标字，只有缺失 words 时才按行框比例估算。返回中心坐标/框/原行文本。
    """
    target = _sort_line_text(word)
    if not target:
        return None
    for ln in lines or []:
        cy = getattr(ln, 'cy', 0)
        if cy > 1100:
            continue
        line_text = _sort_line_text(getattr(ln, 'text', ''))
        if target not in line_text:
            continue
        pos = line_text.index(target)
        words = list(getattr(ln, 'words', None) or [])
        folded: list[tuple[str, int, int, int, int]] = []
        for w in words:
            t = util.compact(w.get('t', ''))
            if not t:
                continue
            x = int(w.get('x', 0)); y = int(w.get('y', 0))
            ww = int(w.get('w', 0)); h = int(w.get('h', 0))
            for ch in t:
                folded.append((ch, x, y, x + ww, y + h))
        # 折叠“钅肖”为“销”并合并两字框
        merged: list[tuple[str, int, int, int, int]] = []
        i = 0
        while i < len(folded):
            ch = folded[i][0]
            if ch == '钅' and i + 1 < len(folded) and folded[i + 1][0] == '肖':
                a, b = folded[i], folded[i + 1]
                merged.append(('销', min(a[1], b[1]), min(a[2], b[2]),
                               max(a[3], b[3]), max(a[4], b[4])))
                i += 2
            else:
                merged.append(folded[i])
                i += 1
        norm_chars = ''.join(m[0] for m in merged)
        if target in norm_chars:
            p = norm_chars.index(target)
            seg = merged[p:p + len(target)]
            x1 = min(s[1] for s in seg); y1 = min(s[2] for s in seg)
            x2 = max(s[3] for s in seg); y2 = max(s[4] for s in seg)
            return {'word': word, 'x': (x1 + x2) // 2, 'y': (y1 + y2) // 2,
                    'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'line_text': line_text}
        # fallback：无逐字框或词序缺失时按行框与归一化字符位置比例估算
        ln_x = int(getattr(ln, 'x', 0)); ln_y = int(getattr(ln, 'y', 0))
        ln_w = int(getattr(ln, 'w', 0)); ln_h = int(getattr(ln, 'h', 0))
        n = max(1, len(line_text))
        x1 = ln_x + int(round(ln_w * pos / n))
        x2 = ln_x + int(round(ln_w * (pos + len(target)) / n))
        y1 = ln_y; y2 = ln_y + ln_h
        return {'word': word, 'x': (x1 + x2) // 2, 'y': (y1 + y2) // 2,
                'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'line_text': line_text}
    return None


def list_geometry(lines, height: int = 2400) -> tuple[int, int]:
    sort_bottom = 0
    for ln in lines:
        if ln.cy > 1100:
            continue
        c = _sort_line_text(ln.text)
        if any(w in c for w in SORT_WORDS) and len(c) <= 24:
            sort_bottom = max(sort_bottom, ln.y2)
    top = (sort_bottom + 80) if sort_bottom else 880
    nav_top = 0
    for ln in lines:
        if ln.cy < height * 0.85:
            continue
        if util.compact(ln.text) in NAV_WORDS:
            nav_top = ln.y if nav_top == 0 else min(nav_top, ln.y)
    bottom = (nav_top - 40) if nav_top else (height - 250)
    return top, bottom


def is_title_candidate(text: str) -> bool:
    c = util.compact(text)
    if len(c) < 4 or len(c) > 80:
        return False
    if not re.search(r'[\u4e00-\u9fffA-Za-z]{3}', c):
        return False
    if BAD_TITLE_CHARS.search(c):
        return False
    if NOTICE_TITLE_RE.search(c):
        return False
    if len(c) > 28 and re.search(r'[。，,；;]', c):
        return False
    if re.fullmatch(r'[〖【\[(（].{1,12}[〗】\])）]', c):
        return False
    if ITEMS_RE.search(c) or c.startswith(('¥', '￥')):
        return False
    if PROMO_RE.search(c):
        return False
    if not TITLE_HINT_RE.search(c):
        return False
    if re.fullmatch(r'[0-9A-Za-z+/%.\-]+', c) and not re.search(r'[A-Za-z]{4,}', c):
        return False
    return True


def is_list_ocr(lines) -> bool:
    sort_hits: set[str] = set()
    price_hits = 0
    for ln in lines or []:
        c = _sort_line_text(ln.text)
        if ln.cy < 1100 and len(c) <= 24:
            sort_hits.update(w for w in SORT_WORDS if w in c)
        if ITEMS_RE.search(c):
            price_hits += 1
    return len(sort_hits) >= 2 and price_hits >= 1


def list_end_marker(lines) -> bool:
    joined = ' '.join(util.compact(ln.text) for ln in lines or [])
    return bool(LIST_END_RE.search(joined))


def parse_total_ocr(lines) -> tuple[str, int | None]:
    for ln in lines or []:
        c = util.compact(ln.text)
        m = LIST_TOTAL_RE.search(c)
        if m:
            return c, int(m.group(1))
    return '', None


def list_signature(lines) -> str:
    items = sorted((ln for ln in lines or [] if ln.cy > 110), key=lambda n: (n.y, n.x))
    return '\x1f'.join(f'{util.compact(ln.text)}@{ln.x},{ln.y}' for ln in items)


def build_cards_anchor(cards: list[dict]) -> list[dict[str, Any]]:
    """从已解析列表卡片构造结构化屏内锚点（仅卡片内容与位置，不受搜索框轮播占位词影响）。"""
    out: list[dict[str, Any]] = []
    for c in cards or []:
        out.append({
            'card_key': str(c.get('card_key') or ''),
            'col': str(c.get('col') or ''),
            'title_raw': str(c.get('title_raw') or ''),
            'title_norm': util.norm_label(c.get('title_raw', '')),
            'price_cents': c.get('price_cents'),
            'tap_y': int(c.get('tap_y') or 0),
        })
    return out


def list_anchor_matches(saved_anchor: dict | None, cand_lines, shop: dict | None = None,
                        *, max_y_delta: int = 25) -> tuple[bool, str]:
    """严格判定当前列表页是否与已保存断点锚点处于同一静止屏。

    1) 优先完全匹配 `screen_sig`；
    2) 真机淘宝“全部宝贝”页顶部搜索框占位词会随时间轮播（如 y≈145 词条变化），
       当 `screen_sig` 因非商品卡片噪声变化时，按结构化 `cards_anchor` 逐卡核对：
       必须同时满足列表页特征、end_marker 一致、卡片数量一致、逐卡列(L/R)一致、
       价格一致、标题兼容且纵向坐标偏差 <= max_y_delta 像素；任一不符均拒绝（fail-closed）。
    """
    anchor = saved_anchor if isinstance(saved_anchor, dict) else {}
    saved_sig = str(anchor.get('screen_sig') or '')
    cur_sig = list_signature(cand_lines)
    if saved_sig and cur_sig == saved_sig:
        return True, 'exact_sig'
    saved_cards = anchor.get('cards_anchor') or []
    if not saved_cards or not is_list_ocr(cand_lines):
        return False, 'sig_mismatch'
    if bool(anchor.get('end_marker')) != bool(list_end_marker(cand_lines)):
        return False, 'end_marker_mismatch'
    shop_cfg = shop or {'brand_target': ''}
    cand_cards, _ = extract_list_cards(
        cand_lines, shop_cfg, screen_no=anchor.get('screen_no'))
    if len(cand_cards) != len(saved_cards):
        return False, 'card_count_mismatch'
    s_sorted = sorted(saved_cards, key=lambda x: (str(x.get('col') or ''), int(x.get('tap_y') or 0)))
    c_sorted = sorted(cand_cards, key=lambda x: (str(x.get('col') or ''), int(x.get('tap_y') or 0)))
    for sc, cc in zip(s_sorted, c_sorted):
        if str(sc.get('col') or '') != str(cc.get('col') or ''):
            return False, 'col_mismatch'
        sp = sc.get('price_cents')
        cp = cc.get('price_cents')
        if (sp is None) != (cp is None):
            return False, 'price_mismatch'
        if sp is not None and int(sp) != int(cp):
            return False, 'price_mismatch'
        if abs(int(cc.get('tap_y') or 0) - int(sc.get('tap_y') or 0)) > int(max_y_delta):
            return False, 'position_shifted'
        sn = str(sc.get('title_norm') or util.norm_label(sc.get('title_raw', '')))
        cn = util.norm_label(cc.get('title_raw', ''))
        if not (sn and cn and (sn == cn or _titles_compatible(str(sc.get('title_raw') or sn),
                                                             str(cc.get('title_raw') or cn)))):
            return False, 'title_mismatch'
    return True, 'cards_anchor_match'


def extract_list_cards(lines, shop: dict, width: int = 1080, height: int = 2400,
                       screen_no: int | None = None) -> tuple[list[dict], int]:
    """从列表截图 OCR 行聚类出卡片（双列，标题在价格上方，销量同行/邻近）。

    卡片键是“观测位置键”（屏幕/列/价格行 y），只用于遍历与待核实观察，绝不按标题或
    标题哈希合并不同商品；标题/价格/销量指纹仅作非身份线索保存在 fingerprint 字段。
    只有进入详情取得真实 item_id + 店铺身份确证后，才可按 (shop_id, item_id) 合并实体。
    """
    top, bottom = list_geometry(lines, height)
    col_mid = width // 2
    cols: dict[int, list] = {0: [], 1: []}
    for ln in lines or []:
        if ln.cy < top or ln.cy > bottom:
            continue
        if ln.h < 10 or ln.w < 8:
            continue
        cols[0 if ln.cx < col_mid else 1].append(ln)
    cards: list[dict] = []
    unrecognized = 0
    seen_pos: dict[str, int] = {}
    scr = int(screen_no) if screen_no is not None else 0
    for col, items in cols.items():
        items.sort(key=lambda n: (n.y, n.x))
        price_lines = [ln for ln in items if ITEMS_RE.search(_nfkc(ln.compact()))]
        for pl in price_lines:
            parsed_price = util.parse_list_price_line(pl.text)
            if not parsed_price:
                continue
            cents = parsed_price['cents']
            label = parsed_price['label']
            pl_c = _nfkc(pl.compact())
            cands = []
            for ln in items:
                if ln is pl:
                    continue
                if not (pl.cy - 250 <= ln.cy <= pl.cy - 15):
                    continue
                c = _clean_line(ln.text)
                if is_title_candidate(c):
                    cands.append((ln, c))
            if not cands:
                unrecognized += 1
                continue
            cands.sort(key=lambda x: (x[0].cy, x[0].x))
            tl, title = cands[0]
            sales = ''
            ms = SALES_FIND_RE.search(pl_c)
            if ms:
                sales = util.compact(ms.group(0))
            else:
                for ln in items:
                    if pl.cy - 100 <= ln.cy <= pl.cy + 5:
                        m2 = SALES_FIND_RE.search(ln.compact())
                        if m2:
                            sales = util.compact(m2.group(0))
                            break
            extras: list[str] = []
            rank = ''
            for ln in items:
                if pl.cy + 5 < ln.cy <= pl.cy + 130:
                    ec = _clean_line(ln.text)
                    if len(ec) <= 40 and re.search(r'官方立减|立减|满\d+减|券后|直降|补贴|折扣|赠|折', ec):
                        extras.append(ec)
            for ln in items:
                if pl.cy - 250 <= ln.cy <= pl.cy - 15:
                    ec = _clean_line(ln.text)
                    if re.search(r'本店.*第\d+名|热销第\d+名|热卖榜|热销榜', ec):
                        rank = ec
                        break
            col_tag = 'L' if col == 0 else 'R'
            sig = '|'.join((util.norm_label(title), str(cents), util.norm_label(sales),
                            util.norm_label(rank), util.norm_label(extras[0] if extras else '')))
            fp = hashlib.sha1(sig.encode('utf-8')).hexdigest()[:12]
            # 非身份线索（仅用于审计/推进辅助），不参与实体合并或跨屏去重
            fingerprint = 'fp:' + fp
            # 观测位置键：同一屏同一列同一价格行才是同一观测；跨屏/换位不复用标题哈希
            obs_base = f'obs:{scr}:{col_tag}:{int(pl.y)}'
            seen_pos[obs_base] = seen_pos.get(obs_base, 0) + 1
            occurrence = seen_pos[obs_base]
            key = obs_base if occurrence == 1 else f'{obs_base}#{occurrence}'
            brand_state, brand_ev = classify_brand(title, shop)
            raw_lines = []
            for ln in sorted(items, key=lambda n: (n.y, n.x)):
                if pl.cy - 320 <= ln.cy <= pl.cy + 140:
                    raw_lines.append({'text': ln.text, 'compact': util.compact(ln.text),
                                      'x': ln.x, 'y': ln.y, 'w': ln.w, 'h': ln.h})
            cards.append({
                'card_key': key, 'fingerprint': fingerprint,
                'screen_no': scr, 'occurrence': occurrence, 'col': col_tag,
                'title_raw': title, 'price_text': parsed_price['text'],
                'price_label': label, 'price_cents': cents, 'sales_raw': sales,
                'extras': extras[:6], 'rank_raw': rank,
                'brand_hint': brand_state, 'brand_evidence': brand_ev,
                'tap_x': int(tl.cx), 'tap_y': int(tl.cy),
                'raw_lines': raw_lines[:80],
                'raw_candidates': [
                    {'text': ln.text, 'compact': util.compact(ln.text), 'x': ln.x, 'y': ln.y}
                    for ln in items if pl.cy - 390 <= ln.cy <= pl.cy - 15
                    and len(util.compact(ln.text)) >= 3][:30],
            })
    return cards, unrecognized


def cards_advanced(before_cards, cand_cards, *, before_end: bool = False,
                   cand_end: bool = False) -> bool:
    """已解析卡片序列的推进判定（纯函数，供 OCR 复用解析结果时避免重复聚类）。

    仅认“出现归一化标题不同于上一屏卡片的新卡”或“新出现末页标记”；不做模糊相似合并，
    避免把相似标题的另一页商品误判为未前进（不同标题一律视为新卡，身份仍需详情页 ID 核实）。
    """
    if cand_end and not before_end:
        return True
    if not cand_cards:
        return False
    before_norms = {util.norm_label(c.get('title_raw', '')) for c in before_cards}
    before_norms.discard('')
    for c in cand_cards:
        norm = util.norm_label(c.get('title_raw', ''))
        if norm and norm not in before_norms:
            return True
    return False


def list_advanced(before_lines, cand_lines, shop: dict | None = None) -> bool:
    """滑动后是否真正前进：仅认新卡标题或新出现末页标记，忽略 OCR 抖动与促销动态。"""
    if list_end_marker(cand_lines) and not list_end_marker(before_lines):
        return True
    shop = shop or {'brand_target': ''}
    before_cards, _ = extract_list_cards(before_lines, shop)
    cand_cards, _ = extract_list_cards(cand_lines, shop)
    return cards_advanced(before_cards, cand_cards)


# ---------------------------------------------------------------------------
# 详情页
# ---------------------------------------------------------------------------

def _node_entry(node) -> dict:
    return {'text': getattr(node, 'text', '') or '',
            'desc': getattr(node, 'desc', '') or '',
            'raw_text': getattr(node, 'raw_text', getattr(node, 'text', '')) or '',
            'raw_desc': getattr(node, 'raw_desc', getattr(node, 'desc', '')) or '',
            'bounds': list(node.bounds) if getattr(node, 'bounds', None) else None}


def _title_candidates(ui, shop_name: str) -> list[tuple[Any, str]]:
    out: list[tuple[Any, str]] = []
    for n in getattr(ui, 'taobao', []):
        raws = [x for x in (getattr(n, 'raw_text', ''), getattr(n, 'raw_desc', '')) if x and x.strip()]
        if not raws:
            continue
        text = raws[0].strip()
        if text == shop_name or len(text) < 5 or len(text) > 220:
            continue
        if re.search(r'[¥￥]|已售|全网热销|月销|人付款|评价|评论|货号|优惠|立减|满\d+减|'
                     r'确认领取|领取|领券|开通|去开通|一单回本|88VIP|查看优惠', text):
            continue
        if not re.search(r'[\u4e00-\u9fffA-Za-z]{3}', text):
            continue
        out.append((n, text))
    return out


def _titles_compatible(a: str, b: str) -> bool:
    na, nb = util.norm_label(a), util.norm_label(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    sm = SequenceMatcher(None, na, nb, autojunk=False)
    if sm.ratio() >= 0.82:
        return True
    # 列表 OCR 标题常被截断或漏识别 1~2 个字；若较短标题的字符几乎按序全部出现在
    # 较长标题中（长公共子序列覆盖率≥0.88 且至少有一段≥4字的连续匹配），视为兼容。
    # 不同商品仅共享品牌/品类前缀时覆盖率低，不会误通过。
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) < 6:
        return False
    blocks = SequenceMatcher(None, shorter, longer, autojunk=False).get_matching_blocks()
    matched = sum(block.size for block in blocks)
    longest = max((block.size for block in blocks), default=0)
    return matched >= 6 and longest >= 4 and matched / len(shorter) >= 0.88


def titles_compatible(a: str, b: str) -> bool:
    """公开的标题兼容比较（供库层恢复关联时复用同一判定）。"""
    return _titles_compatible(a, b)


# ---------------------------------------------------------------------------
# 详情主价语义：主商品/主价区域关联，禁止按节点先后选主价
# ---------------------------------------------------------------------------
PRICE_RECOMMEND_HEADER_RE = re.compile(
    r'猜你喜欢|为你推荐|看了又看|相似推荐|相关推荐|搭配推荐|店铺推荐|精选好物|更多好物|'
    r'你可能还喜欢|大家都在买|热卖推荐|同款推荐|相似宝贝')
PRICE_RECOMMEND_CONTEXT_RE = re.compile(
    PRICE_RECOMMEND_HEADER_RE.pattern + r'|推荐位|搭配购|凑单|换购|加购|本店热销|热销榜|热卖榜|猜你')
PRICE_ADDITIONAL_CONTEXT_RE = re.compile(
    r'运费|服务费|安装费|定金|尾款|订金|月供|每期|分期|手续费|加购价|换购价|凑单价|'
    r'搭配价|赠品价|附加价|配件价|延保|以旧换新|升级服务|税费')
SALES_SCOPE_RULES = (
    ('全网热销', 'platform_hot_label'),
    ('热销', 'hot_sales_label'),
    ('已售', 'sold_label'),
    ('月销', 'monthly_sold_label'),
    ('已卖', 'sold_label'),
    ('销量', 'sales_label'),
    ('人付款', 'paid_people_label'),
)


def sales_scope_for(raw: str) -> str:
    """销量原文的统计口径标签；只标注口径，不换算成交/库存。"""
    text = util.compact(raw or '')
    for word, scope in SALES_SCOPE_RULES:
        if word in text:
            return scope
    return 'unknown_label' if text else ''


# ---------------------------------------------------------------------------
# 列表 OCR 规范化与销量口径隔离（确定性纯函数；只产出派生字段，不覆写原始字段）
# ---------------------------------------------------------------------------
# 规则仅收录在实库样本（#205 龙牙 / #207 战术老王 / #203 鹰爪列表库）中确证的噪声：
# 1) 英文/品牌混淆：HeIikon / He1ikon / helikon / HE凵KON 等 -> Helikon；
# 2) 中文偏旁拆字：Windows OCR 把“销”拆成“钅肖”、“恤”拆成“忄血”；
# 3) 截断/未知文本一律保留原样，不猜测补字；排序栏“钅肖量”已由既有排序定位逻辑处理。
HELIKON_OCR_RE = re.compile(r'he[l1i|凵]+kon', re.I)
LIST_OCR_REPLACEMENTS = (
    ('钅肖', '销'),
    ('忄血', '恤'),
)
LIST_SALES_SCOPES = (
    ('全网热销', 'platform_hot'),
    ('热销', 'platform_hot'),
    ('已售', 'sold'),
    ('已卖', 'sold'),
    ('月销', 'sold'),
    ('销量', 'sold'),
    ('人付款', 'sold'),
)
LIST_SALES_AMOUNT_RE = re.compile(
    r'(?:' + '|'.join(re.escape(w) for w, _ in LIST_SALES_SCOPES) + r')'
    r'\s*[:：]?\s*(?P<num>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>万|w|W)?\s*(?P<plus>[+＋])?'
)
SALES_TIER_ORDER = ('0', '1-9', '10-49', '50-99', '100+', 'unknown')


def normalize_list_ocr_text(text: Any) -> str:
    """列表 OCR 文本确定性规范化（纯函数；不改写调用方原始字段）。"""
    s = '' if text is None else str(text)
    if not s:
        return ''
    out = HELIKON_OCR_RE.sub('Helikon', s)
    for bad, good in LIST_OCR_REPLACEMENTS:
        out = out.replace(bad, good)
    return out


def count_list_ocr_noise(text: Any) -> dict[str, int]:
    """统计原始列表文本中已确证 OCR 噪声命中次数（只计数，不改文本）。"""
    s = '' if text is None else str(text)
    helikon = sum(1 for m in HELIKON_OCR_RE.finditer(s) if m.group(0) != 'Helikon')
    return {
        'helikon_variant': helikon,
        'split_xiao': s.count('钅肖'),
        'split_xu': s.count('忄血'),
    }


def normalize_list_rank(rank_raw: Any) -> str:
    """规范化列表榜单标签（如“本店抓绒衣热钅肖第1名”->“本店抓绒衣热销第1名”）。"""
    return normalize_list_ocr_text(rank_raw)


def list_sales_tier(amount: float | int | None) -> str:
    """将可见销量数值归入展示梯队；无法解析记为 unknown。"""
    if amount is None:
        return 'unknown'
    try:
        val = float(amount)
    except (TypeError, ValueError):
        return 'unknown'
    if val <= 0:
        return '0'
    if val < 10:
        return '1-9'
    if val < 50:
        return '10-49'
    if val < 100:
        return '50-99'
    return '100+'


def parse_list_sales(raw: Any) -> dict[str, Any]:
    """列表可见销量口径隔离解析（纯函数，绝不混算 `已售` 与 `全网热销`，不推算 GMV/成交额）。

    - scope: sold(已售/已卖/月销/销量/人付款) | platform_hot(全网热销/热销) | unknown；
    - amount: 可见数值（万/w 折算为数值；带“+”仅表示页面截断下限，is_lower_bound=True）；
    - tier: 0 / 1-9 / 10-49 / 50-99 / 100+ / unknown；未知或无法解析一律 unknown。
    """
    original = '' if raw is None else str(raw)
    text = util.compact(normalize_list_ocr_text(original))
    base = {
        'raw': original,
        'normalized': text,
        'scope': 'unknown',
        'scope_label': 'unknown',
        'keyword': '',
        'amount_text': '',
        'amount': None,
        'is_lower_bound': False,
        'tier': 'unknown',
    }
    if not text:
        return base
    for word, scope in LIST_SALES_SCOPES:
        if word in text:
            base['scope'] = scope
            base['keyword'] = word
            base['scope_label'] = '已售' if scope == 'sold' else '全网热销'
            break
    if base['scope'] == 'unknown':
        return base
    m = LIST_SALES_AMOUNT_RE.search(text)
    if not m:
        return base
    unit = m.group('unit') or ''
    try:
        num = float(m.group('num'))
    except (TypeError, ValueError):
        return base
    scale = 10000 if unit in ('万', 'w', 'W') else 1
    val = num * scale
    amount = int(val) if float(val).is_integer() else val
    base['amount'] = amount
    base['amount_text'] = f"{m.group('num')}{unit}{'+' if (m.group('plus') or '') else ''}"
    base['is_lower_bound'] = bool(m.group('plus'))
    base['tier'] = list_sales_tier(amount)
    return base


def _price_node_lines(node) -> list[str]:
    if isinstance(node, dict):
        vals = [node.get('raw_text'), node.get('text'), node.get('raw_desc'), node.get('desc')]
    else:
        vals = [getattr(node, 'raw_text', ''), getattr(node, 'text', ''),
                getattr(node, 'raw_desc', ''), getattr(node, 'desc', '')]
    out: list[str] = []
    for v in vals:
        s = str(v or '').strip()
        if s and s not in out:
            out.append(s)
    return out


def _price_node_bounds(node) -> tuple[int, int, int, int] | None:
    b = node.get('bounds') if isinstance(node, dict) else getattr(node, 'bounds', None)
    if not b or len(b) != 4:
        return None
    try:
        return tuple(int(x) for x in b)  # type: ignore[return-value]
    except (TypeError, ValueError):
        return None


def _price_node_context(node, max_depth: int = 4) -> str:
    """自身与祖先容器的文字上下文（仅用于识别推荐位/附加价区域）。"""
    parts: list[str] = []
    seen: set[int] = set()
    cur = node
    for _ in range(max_depth + 1):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        parts.extend(_price_node_lines(cur))
        if isinstance(cur, dict):
            break
        cur = getattr(cur, 'parent', None)
    return ' '.join(parts)


def _iter_price_nodes(ui_or_nodes):
    if ui_or_nodes is None:
        return []
    if isinstance(ui_or_nodes, (list, tuple)):
        return list(ui_or_nodes)
    nodes = getattr(ui_or_nodes, 'taobao', None)
    return list(nodes or [])


def _node_cy(bounds) -> float | None:
    return None if not bounds else (bounds[1] + bounds[3]) / 2.0


def _near_bounds_band(bounds, anchor, above: int, below: int) -> bool:
    cy = _node_cy(bounds)
    if cy is None or not anchor:
        return True
    return float(anchor[1]) - above <= cy <= float(anchor[3]) + below


def _recommend_space_excluded(bounds, title_bounds, markers: list[tuple[tuple | None, str]],
                              sales_bounds=None) -> bool:
    """空间上位于主商品头部之后的推荐区：仅当推荐标题在主商品锚点之下，且候选在其下方。"""
    if not bounds or not title_bounds:
        return False
    anchors = [b for b in (title_bounds, sales_bounds) if b]
    main_bottom = max(float(b[3]) for b in anchors)
    for mb, _text in markers:
        if not mb:
            continue
        if float(mb[1]) >= main_bottom + 40 and float(bounds[1]) >= float(mb[1]) - 10:
            return True
    return False


def _detail_region_markers(nodes) -> list[tuple[tuple | None, str]]:
    markers: list[tuple[tuple | None, str]] = []
    for node in nodes:
        b = _price_node_bounds(node)
        for line in _price_node_lines(node):
            c = util.compact(line)
            if 1 < len(c) <= 20 and PRICE_RECOMMEND_HEADER_RE.search(c):
                markers.append((b, c))
                break
    return markers


def extract_detail_price_candidates(ui_or_nodes, *, title_bounds=None,
                                    sales_bounds=None) -> list[dict[str, Any]]:
    """从详情 UI/白名单原始节点提取主价候选（保留候选、原文、排除原因，顺序无关）。

    - 价格候选只来自主商品/主价区域；推荐位、附加价/运费/分期等按上下文/区域排除，
      分别保留 `excluded=True` 与 `exclude_reason`，不丢弃证据；
    - 输出按内在字段确定性排序，不依赖节点先后；
    - 货币固定 CNY（详情页 ¥/￥），展示价不是成交价。
    """
    nodes = _iter_price_nodes(ui_or_nodes)
    markers = _detail_region_markers(nodes)
    anchors = bool(title_bounds or sales_bounds)
    out: dict[tuple, dict[str, Any]] = {}
    for node in nodes:
        own_lines = _price_node_lines(node)
        if not own_lines:
            continue
        bounds = _price_node_bounds(node)
        context = _price_node_context(node)
        combined = ' '.join(own_lines) + ' ' + context
        for line in own_lines:
            entries = util.extract_price_entries([line], include_zero=True)
            for e in entries:
                reason = ''
                if PRICE_ADDITIONAL_CONTEXT_RE.search(combined):
                    reason = 'additional'
                elif PRICE_RECOMMEND_CONTEXT_RE.search(combined):
                    reason = 'recommendation'
                elif _recommend_space_excluded(bounds, title_bounds, markers, sales_bounds):
                    reason = 'recommendation'
                elif anchors and bounds:
                    near = False
                    if title_bounds and _near_bounds_band(bounds, title_bounds, 520, 260):
                        near = True
                    if sales_bounds and _near_bounds_band(bounds, sales_bounds, 320, 320):
                        near = True
                    if not near:
                        reason = 'outside_main_region'
                cand = {
                    'label': e.get('label', ''),
                    'price_type': e.get('price_type', ''),
                    'conditional': bool(e.get('conditional') or e.get('price_type') == 'conditional'),
                    'cents': int(e.get('cents') or 0),
                    'text': e.get('text', ''),
                    'starting': bool(e.get('starting')),
                    'range': bool(e.get('range')),
                    'discount_suffix': bool(e.get('discount_suffix')),
                    'currency': e.get('currency', 'CNY'),
                    'zero': bool(e.get('zero') or int(e.get('cents') or 0) == 0),
                    'source': 'detail_ui_excluded_region' if reason else 'detail_ui_main_region',
                    'source_level': 'detail_ui_intent_whitelist',
                    'excluded': bool(reason),
                    'exclude_reason': reason,
                    'main_candidate': False,
                }
                if bounds:
                    cand['bounds'] = list(bounds)
                key = (cand['label'], cand['price_type'], cand['cents'], cand['text'],
                       cand['starting'], cand['range'], cand['excluded'], cand['exclude_reason'],
                       cand['currency'], tuple(cand.get('bounds') or ()))
                if key not in out:
                    out[key] = cand
    candidates = list(out.values())
    candidates.sort(key=_price_candidate_sort_key)
    return candidates


def _price_candidate_sort_key(c: dict[str, Any]) -> tuple:
    type_rank = {'pre': 0, 'discount': 1, 'normal': 2, 'conditional': 3}.get(c.get('price_type', ''), 4)
    return (1 if c.get('excluded') else 0, type_rank, int(c.get('cents') or 0),
            str(c.get('label', '')), str(c.get('text', '')),
            bool(c.get('starting')), bool(c.get('range')),
            str(c.get('exclude_reason', '')), str(c.get('source', '')))


def _pick_price_group(entries: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
    if not entries:
        return None
    complete = [e for e in entries
                if not e.get('starting') and not e.get('range')
                and int(e.get('cents') or 0) > 0]
    other_forms = [e for e in entries if e.get('starting') or e.get('range')]
    values = sorted({int(e['cents']) for e in complete})
    if complete:
        other_values = {int(e.get('cents') or 0) for e in other_forms
                        if int(e.get('cents') or 0) > 0}
        if len(values) > 1:
            return {'cents': None, 'label': '', 'status': 'conflict',
                    'reason': f'multiple_distinct_{kind}_candidates',
                    'conflict': True, 'candidate_values': values}
        if other_values and other_values != set(values):
            return {'cents': None, 'label': '', 'status': 'conflict',
                    'reason': 'mixed_price_forms_conflict',
                    'conflict': True,
                    'candidate_values': sorted(set(values) | other_values)}
        order = (util.DISCOUNT_LABELS if kind == 'discount'
                 else (util.CONDITIONAL_LABELS if kind == 'conditional' else util.NORMAL_LABELS))

        def _label_pref(e: dict[str, Any]):
            lab = str(e.get('label', ''))
            idx = order.index(lab) if lab in order else len(order)
            return (idx, lab, str(e.get('text', '')))

        best = min(complete, key=_label_pref)
        return {'cents': int(best['cents']), 'label': str(best['label']),
                'status': 'conditional' if kind == 'conditional' else 'ok',
                'reason': f'unique_{kind}_candidate',
                'conflict': False, 'candidate_values': values}
    if other_forms:
        ranged = [e for e in other_forms if e.get('range')]
        starting = [e for e in other_forms if e.get('starting')]
        if ranged:
            return {'cents': None, 'label': '', 'status': 'range',
                    'reason': f'range_{kind}_candidate', 'conflict': False,
                    'candidate_values': sorted({int(e.get('cents') or 0) for e in other_forms})}
        if starting:
            return {'cents': None, 'label': '', 'status': 'starting',
                    'reason': f'starting_{kind}_candidate', 'conflict': False,
                    'candidate_values': sorted({int(e.get('cents') or 0) for e in other_forms})}
    return None


def select_detail_display_price(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """确定性主价选择：优惠后/正常价/条件价/冲突/未知/0/起价/区间分开表示，保留候选与原因。"""
    main = [c for c in candidates if not c.get('excluded')]
    discounts = [c for c in main if c.get('price_type') == 'discount']
    normals = [c for c in main if c.get('price_type') == 'normal']
    conditionals = [c for c in main if c.get('price_type') == 'conditional']
    pre = [c for c in main if c.get('price_type') == 'pre']
    picked = _pick_price_group(discounts, 'discount')
    if picked is None:
        picked = _pick_price_group(normals, 'normal')
    if picked is None:
        picked = _pick_price_group(conditionals, 'conditional')
    if picked is not None:
        return picked
    zeros = [c for c in main
             if c.get('price_type') in ('discount', 'normal', 'conditional') and int(c.get('cents') or 0) == 0]
    if zeros:
        zero_best = min(zeros, key=lambda e: (str(e.get('label', '')), str(e.get('text', ''))))
        return {'cents': 0, 'label': str(zero_best.get('label', '')), 'status': 'zero',
                'reason': 'explicit_zero_price', 'conflict': False,
                'candidate_values': [0]}
    if pre:
        return {'cents': None, 'label': '', 'status': 'unknown',
                'reason': 'pre_price_only', 'conflict': False,
                'candidate_values': sorted({int(c.get('cents') or 0) for c in pre})}
    reason = 'only_excluded_candidates' if candidates and not main else 'no_main_price_candidate'
    return {'cents': None, 'label': '', 'status': 'unknown', 'reason': reason,
            'conflict': False, 'candidate_values': []}


def extract_main_sales(ui_or_nodes, *, title_bounds=None,
                       sales_raw_hint: str = '') -> tuple[str, str, tuple | None, list[str]]:
    """主商品区域的销量原文与口径（保留原文，不换算成交/库存，不按节点先后选择）。"""
    nodes = _iter_price_nodes(ui_or_nodes)
    markers = _detail_region_markers(nodes)
    found: dict[str, tuple[str, tuple | None]] = {}
    for node in nodes:
        own_lines = _price_node_lines(node)
        if not own_lines:
            continue
        bounds = _price_node_bounds(node)
        context = _price_node_context(node)
        combined = ' '.join(own_lines) + ' ' + context
        if PRICE_RECOMMEND_CONTEXT_RE.search(combined) or PRICE_ADDITIONAL_CONTEXT_RE.search(combined):
            continue
        if _recommend_space_excluded(bounds, title_bounds, markers):
            continue
        if title_bounds and bounds and not _near_bounds_band(bounds, title_bounds, 520, 260):
            continue
        for line in own_lines:
            m = REAL_SALES_RE.search(util.nfkc(line))
            if m:
                raw = m.group(0).strip()[:80]
                if raw and raw not in found:
                    found[raw] = (raw, bounds)
    if found:
        # 多个候选时优先包含明确“已售/全网热销”等口径的确定性排序；不按节点先后
        ordered = sorted(found.values(), key=lambda x: (x[0], tuple(x[1] or ())))
        raw, bounds = ordered[0]
        return raw, sales_scope_for(raw), bounds, [x[0] for x in ordered]
    if sales_raw_hint:
        return sales_raw_hint, sales_scope_for(sales_raw_hint), None, [sales_raw_hint]
    return '', '', None, []


def collect_detail_evidence(ui, intent: dict, card: dict | None, shop: dict) -> dict[str, Any]:
    """白名单收集详情页原始节点文本与 Intent 参数（解析前调用、不含整页/账号信息）。"""
    title_nodes: list[dict] = []
    price_nodes: list[dict] = []
    sales_nodes: list[dict] = []
    spec_nodes: list[dict] = []
    discount_nodes: list[dict] = []
    review_nodes: list[dict] = []
    attribute_nodes: list[dict] = []
    shop_nodes: list[dict] = []
    title_candidates: list[str] = []

    def add(lst: list, node, cap: int) -> None:
        if len(lst) < cap:
            lst.append(_node_entry(node))

    shop_norm = util.norm_label(shop.get('name', ''))
    for n in getattr(ui, 'taobao', []):
        raws = [x for x in (getattr(n, 'raw_text', ''), getattr(n, 'raw_desc', '')) if x and x.strip()]
        if not raws:
            continue
        joined = ' '.join(raws)
        stripped = joined.strip()
        c = util.compact(stripped)
        if shop_norm and shop_norm in util.norm_label(stripped) and len(c) <= 60:
            add(shop_nodes, n, 10)
        if (len(stripped) >= 4 and len(stripped) <= 220 and re.search(r'[\u4e00-\u9fffA-Za-z]', stripped)
                and not ITEMS_RE.search(_nfkc(stripped)) and not REAL_SALES_RE.search(stripped)
                and not re.search(r'优惠|立减|满\d+减|已售|评价|评论', stripped)):
            add(title_nodes, n, 80)
            title_candidates.append(stripped)
        if re.search(r'[¥￥]|优惠后|优惠前|补贴后|券后|到手价|立减|满\d+减|折扣|预计到手|入会后|入会价|会员价', joined):
            add(price_nodes, n, 120)
        if re.search(r'已售|全网热销|月销|已卖|销量|人付款', joined):
            add(sales_nodes, n, 40)
        if re.search(r'已选|选择规格|选择颜色|选择尺码|颜色|尺码|规格|型号|款式|版型|裤长|包规|加入购物车|领券购买|立即购买', joined):
            add(spec_nodes, n, 80)
        if re.search(r'优惠|立减|满\s*\d+\s*减|补贴|券|红包|淘金币|折扣|赠', joined):
            add(discount_nodes, n, 80)
        if REVIEW_ENTRY_RE.search(c):
            add(review_nodes, n, 20)
        if re.search(r'货号|型号|材质|面料|功能|品牌|系列|适用|厚度|里料|填充', joined):
            add(attribute_nodes, n, 60)
    intent_title = (intent.get('title_decoded_once') or intent.get('title') or '').strip()
    return {
        'source': 'detail_ui_xml_and_intent_whitelist',
        'collected_before_parse': True,
        'intent_whitelist': {
            'item_id': intent.get('item_id') or '',
            'title_raw': intent.get('title_raw') or '',
            'title_decoded_once': intent_title,
            'price': intent.get('price') or '',
            'sku_id': intent.get('sku_id') or '',
            'seller_id': intent.get('seller_id') or '',
            'pic_path': intent.get('pic_path') or '',
        },
        'title_nodes_raw': title_nodes,
        'title_candidates_raw': title_candidates[:120],
        'price_nodes_raw': price_nodes,
        'sales_nodes_raw': sales_nodes,
        'spec_nodes_raw': spec_nodes,
        'discount_nodes_raw': discount_nodes,
        'review_entry_nodes_raw': review_nodes,
        'attribute_nodes_raw': attribute_nodes,
        'shop_nodes_raw': shop_nodes,
        'note': '仅白名单商品字段原文；不保存完整 Intent/账号/凭据/整屏内容',
    }


def parse_detail(ui, intent: dict, card: dict | None, shop: dict, *, direct: bool = False,
                 direct_shop_verified: bool = False) -> dict[str, Any]:
    """解析详情页并给出身份判定；不写库。

    direct=True 仅用于“定向商品直连详情”模式：Intent 可能只有商品 ID（无列表卡、无 Intent title），
    页面标题以详情页 UI 节点中“最长候选”为准；店铺身份需由 direct_shop_verified=True 证明
    （详情页“店铺”按钮进入的店铺页 OCR/UI 匹配配置店铺名或 shopId/sellerId）。
    """
    lines = list(getattr(ui, 'words', lambda: [])())
    joined = ' '.join(lines)
    shop_name = shop.get('name', '')
    cands = _title_candidates(ui, shop_name)
    intent_title = (intent.get('title_decoded_once') or intent.get('title') or '').strip()
    title_source = 'intent_title'
    title_ui = ''
    page_title_matches = False
    if intent_title:
        title_full = intent_title
        for _, t in cands:
            if _titles_compatible(t, intent_title):
                title_ui = t
                page_title_matches = True
                break
        if not title_ui and cands:
            title_ui = cands[0][1]
    else:
        best, best_score = '', -1.0
        for _, t in cands:
            score = SequenceMatcher(None, util.norm_label(card.get('title_raw', '') if card else ''),
                                    util.norm_label(t)).ratio()
            if score > best_score:
                best, best_score = t, score
        if direct and cands:
            # 无 Intent/列表卡标题时：取最长的标题候选（已过滤优惠券/按钮/价格/销量文案）
            best = max((t for _, t in cands), key=lambda t: len(util.norm_label(t)), default=best)
        title_full = best or (card.get('title_raw', '') if card else '')
        title_ui = best
        title_source = 'ui_title' if best else 'card_title'
        if direct:
            page_title_matches = bool(best) and len(util.norm_label(best)) >= 6
        else:
            page_title_matches = bool(best) and best_score >= 0.75
    list_title = (card or {}).get('title_raw', '')
    title_matches_list = _titles_compatible(list_title, title_full) if list_title else True
    title_quality = 'full_intent_title' if title_source == 'intent_title' else (
        'page_title' if title_source == 'ui_title' else 'list_only')
    # 标题区域截图 bounds：优先与 intent 标题匹配的节点
    title_bounds = None
    for n, t in cands:
        if _titles_compatible(t, title_full) and getattr(n, 'bounds', None):
            title_bounds = tuple(n.bounds)
            break
    if title_bounds is None and cands and getattr(cands[0][0], 'bounds', None):
        title_bounds = tuple(cands[0][0].bounds)

    # 商品 ID
    intent_item = (intent.get('item_id') or '').strip()
    if not re.fullmatch(r'\d{5,24}', intent_item or ''):
        intent_item = ''
    page_ids = list(dict.fromkeys(DETAIL_ID_RE.findall(joined)))
    id_conflict = False
    if intent_item:
        item_id = intent_item
        item_id_source = 'intent_id'
        if page_ids and intent_item not in page_ids:
            id_conflict = True
        if len(page_ids) > 1:
            id_conflict = True
        if card and card.get('item_id') and card['item_id'] != intent_item:
            id_conflict = True
    elif page_ids:
        item_id = page_ids[0]
        item_id_source = 'page_ui_id'
        if len(page_ids) > 1:
            id_conflict = True
    else:
        item_id = ''
        item_id_source = ''
    if not re.fullmatch(r'\d{5,24}', item_id or ''):
        item_id = ''
        item_id_source = ''

    # 店铺/卖家核对
    seller_id = (intent.get('seller_id') or '').strip()
    shop_name_ui = shop_name and util.norm_label(shop_name) in util.norm_label(joined)
    if shop_name_ui is False and shop_name:
        # 节点 desc 也可能含店名
        shop_name_ui = any(util.norm_label(shop_name) in util.norm_label(l) for l in lines)
    if shop.get('seller_id'):
        shop_identity_ok = bool(seller_id and str(seller_id) == str(shop['seller_id']))
        seller_mismatch = bool(seller_id and str(seller_id) != str(shop['seller_id']))
        if direct and direct_shop_verified and not seller_id and not seller_mismatch:
            # 定向模式：详情页“店铺”按钮进入的店铺页已核对配置店铺；明确在原始证据中记录该来源
            shop_identity_ok = True
            seller_id = str(shop.get('seller_id') or '')
        elif direct and direct_shop_verified and seller_mismatch:
            shop_identity_ok = False
    else:
        shop_identity_ok = False
        seller_mismatch = False
    if card and card.get('item_id') and item_id and card['item_id'] != item_id:
        id_conflict = True

    # 品牌
    target_brand_state, target_ev = classify_brand(title_full, shop)
    list_brand_state, list_ev = classify_brand(list_title, shop) if list_title else ('unknown', '')
    brand_state, brand_evidence = target_brand_state, target_ev
    if brand_state == 'unknown' and list_brand_state != 'unknown':
        brand_state, brand_evidence = list_brand_state, list_ev

    sales_hint = ''
    for line in lines:
        m = REAL_SALES_RE.search(util.nfkc(line))
        if m:
            sales_hint = m.group(0).strip()[:80]
            break
    sales_raw, sales_scope, sales_bounds, sales_candidates = extract_main_sales(
        ui, title_bounds=title_bounds, sales_raw_hint=sales_hint)
    prices = extract_detail_price_candidates(
        ui, title_bounds=title_bounds, sales_bounds=sales_bounds)
    if not prices and lines:
        # 兼容仅提供 words()、无 UI 节点对象的旧式解析桩：仍保留候选与排除信息
        for line in lines:
            for e in util.extract_price_entries([line], include_zero=True):
                prices.append({
                    'label': e.get('label', ''), 'price_type': e.get('price_type', ''),
                    'cents': int(e.get('cents') or 0), 'text': e.get('text', line),
                    'starting': bool(e.get('starting')), 'range': bool(e.get('range')),
                    'discount_suffix': bool(e.get('discount_suffix')),
                    'currency': 'CNY', 'zero': bool(int(e.get('cents') or 0) == 0),
                    'source': 'detail_ui_main_region',
                    'source_level': 'detail_ui_intent_whitelist',
                    'excluded': False, 'exclude_reason': '', 'main_candidate': False,
                })
        prices.sort(key=_price_candidate_sort_key)
    display = select_detail_display_price(prices)
    if display.get('status') in ('ok', 'conditional'):
        for c in prices:
            if (not c.get('excluded') and c.get('label') == display.get('label')
                    and int(c.get('cents') or 0) == int(display.get('cents') or 0)
                    and not c.get('starting') and not c.get('range')
                    and c.get('price_type') in ('discount', 'normal', 'conditional')):
                c['main_candidate'] = True
    elif display.get('status') in ('starting', 'range'):
        for c in prices:
            if (not c.get('excluded') and c.get('price_type') in ('discount', 'normal', 'conditional')
                    and (c.get('starting') or c.get('range'))
                    and int(c.get('cents') or 0) in set(display.get('candidate_values') or [])):
                c['main_candidate'] = True
    elif display.get('status') == 'zero':
        for c in prices:
            if (not c.get('excluded') and c.get('price_type') in ('discount', 'normal', 'conditional')
                    and int(c.get('cents') or 0) == 0):
                c['main_candidate'] = True
    review_entry = ''
    for line in lines:
        c = util.compact(line)
        m = REVIEW_ENTRY_RE.search(c)
        if m:
            review_entry = m.group(0)
            break
    discounts: list[str] = []
    for line in lines:
        t = line.strip()
        if t == title_full or len(t) > 50 or len(t) < 2:
            continue
        if re.search(r'确认领取|领取|开通|去开通|查看优惠|88VIP|一单回本|大额商品', t):
            continue
        if DISCOUNT_RE.search(t) and t not in discounts:
            discounts.append(t)
        if len(discounts) >= 8:
            break
    am = ARTICLE_RE.search(joined)
    article_no = am.group(1).strip() if am else ''
    attributes: list[str] = []
    attr_re = re.compile(r'^(?:货号|型号|材质|面料|功能|品牌|系列|适用场景|适用季节|厚度|里料|填充物|版型|工艺)\s*[:：]')
    for line in lines:
        t = util.compact(line)
        if attr_re.match(t) and 3 <= len(t) <= 80 and t not in attributes:
            attributes.append(t)
        elif re.match(r'^货号\s*[:：]?', t) and t not in attributes:
            attributes.append(t)
    sku_hints: list[str] = []
    for line in lines:
        t = util.compact(line)
        if re.match(r'^(?:已选|选择规格|选择颜色|选择尺码)', t) and len(t) <= 80 and t not in sku_hints:
            sku_hints.append(t)
    review_entry = review_entry
    # 身份状态
    reasons: list[str] = []
    if id_conflict:
        reasons.append('商品ID与页面/列表冲突')
    if seller_mismatch:
        reasons.append('详情卖家ID与店铺配置不一致')
    if not shop_identity_ok and not seller_mismatch:
        reasons.append('未取得与店铺配置一致的卖家ID证据')
    if not item_id:
        reasons.append('未识别商品ID')
    if not page_title_matches:
        reasons.append('页面标题未能与 Intent 标题核对')
    if not title_matches_list and list_title:
        reasons.append('详情标题与列表标题不一致')
    if brand_state == 'other':
        reasons.append('命中其他品牌：' + brand_evidence)
    if id_conflict or seller_mismatch:
        identity_status = 'conflict'
    elif brand_state == 'other':
        identity_status = 'other_brand'
    elif (item_id and shop_identity_ok and page_title_matches
          and title_matches_list and brand_state == 'target'):
        identity_status = 'verified'
    elif (item_id and shop_identity_ok and page_title_matches and title_matches_list
          and brand_state == 'unknown' and shop.get('brand_policy') == 'official'):
        identity_status = 'verified'
        brand_evidence = '官方旗舰店策略（Owner 指定）+ 店铺身份已核实；标题未见其他品牌词'
        reasons = []
    else:
        identity_status = 'pending'
        if brand_state == 'unknown':
            reasons.append('品牌归属不明，进入身份核实')
    if identity_status == 'verified':
        reasons = []
    return {
        'item_id': item_id,
        'item_id_source': item_id_source,
        'intent_item_id': intent_item,
        'page_item_ids': page_ids,
        'identity_status': identity_status,
        'identity_reasons': reasons,
        'brand_state': brand_state,
        'brand_evidence': brand_evidence,
        'seller_id': seller_id,
        'shop_identity_ok': shop_identity_ok,
        'shop_name_ui': bool(shop_name_ui),
        'title_full': title_full,
        'title_intent_raw': intent.get('title_raw') or '',
        'title_source': title_source,
        'title_ui': title_ui,
        'title_quality': title_quality,
        'title_page_matches_intent': page_title_matches,
        'title_matches_list': title_matches_list,
        'title_bounds': title_bounds,
        'prices': prices,
        'display_price_cents': display.get('cents'),
        'display_price_label': display.get('label') or '',
        'display_price_status': display.get('status', 'unknown'),
        'display_price_reason': display.get('reason', ''),
        'display_price_conflict': bool(display.get('conflict')),
        'display_price_currency': 'CNY',
        'display_price_source': 'detail_ui_main_region',
        'price_scope': 'l1_detail_display_price_only',
        'quantity_spec_scope': 'L2',
        'intent_price_raw': str(intent.get('price') or '')[:60],
        'intent_price_role': 'auxiliary_only',
        'sales_raw': sales_raw,
        'sales_scope': sales_scope,
        'sales_candidates': sales_candidates,
        'sales_source': 'detail_ui_main_region',
        'review_entry_raw': review_entry,
        'discounts': discounts,
        'price_conditions': discounts,
        'attributes': attributes,
        'article_no': article_no,
        'sku_hint': '；'.join(sku_hints[:4]),
        'image_ref': (intent.get('pic_path') or '')[:400],
        'raw_title_nodes': len(cands),
    }


# ---------------------------------------------------------------------------
# 详情页有限滚动补采（评价数量/页面参数/详情图文卖点原文）
# ---------------------------------------------------------------------------
REVIEW_COUNT_RE = re.compile(r'评价\s*[·.．:：]?\s*(?P<count>[0-9]+(?:\.[0-9]+)?\s*[万千百]?\+?)')
REVIEW_DETAIL_RE = re.compile(r'近\s*\d+\s*个月好评率|好评率\s*\d+(?:\.\d+)?%')
DETAIL_ATTR_RE = re.compile(
    r'^(?P<key>品牌|货号|型号|系列|面料|材质|成分|功能|适用季节|上市年份|产地|版型|厚度|工艺|洗涤方式)'
    r'\s*[:：]\s*(?P<val>.{1,60})$')
DETAIL_SELLING_RE = re.compile(
    r'℃|单穿|套穿|温区|适穿季节|区别速览|区别概览|摇粒绒|抓绒|软壳休闲裤|软壳战术裤'
    r'|直筒/修身|春、秋、冬|防风|防泼|耐磨|弹力|保暖')


def parse_detail_scroll_extras(ui_words: list[str], ocr_lines: list[str]) -> dict:
    """从详情页有限滚动后的 UI/OCR 文本提取 L1 可复核字段。

    - 评价数量：取 UI 节点“评价·1万+,查看全部”或 OCR “评价．1万+近5个月好评率…”；
    - 商品参数：仅接受“键：值”结构化行（如 品牌：龙牙、材质：棉），不猜测；
    - 详情图文卖点：仅保留含强特征词（温区/单穿/套穿/区别速览等）的 OCR 行原文。
    不保存用户评价正文/昵称/地址等敏感内容。
    """
    review_raw = ''
    review_detail = ''
    for w in list(ui_words or []) + list(ocr_lines or []):
        c = util.compact(w or '')
        if not c or len(c) > 80:
            continue
        m = REVIEW_COUNT_RE.search(c)
        if m and not review_raw:
            review_raw = f"评价·{re.sub(r'\s+', '', m.group('count'))}"
        if REVIEW_DETAIL_RE.search(c) and not review_detail:
            review_detail = c[:80]
    attributes: list[str] = []
    selling: list[str] = []
    for raw in ocr_lines or []:
        c = util.compact(raw or '')
        if not c or len(c) > 80:
            continue
        m = DETAIL_ATTR_RE.match(c)
        if m:
            item = f"{m.group('key')}：{m.group('val')}"
            if item not in attributes:
                attributes.append(item)
            continue
        if (len(c) <= 40 and DETAIL_SELLING_RE.search(c)
                and not re.search(r'昵称|评论|已购|回答|领取|优惠券|客服', c)):
            if c not in selling and len(selling) < 20:
                selling.append(c)
    return {'review_entry_raw': review_raw, 'review_detail_raw': review_detail,
            'attributes': attributes[:20], 'selling_point_lines': selling}


# ---------------------------------------------------------------------------
# 规格面板：维度/选项合法性、OCR 冲突、外部营销噪声拒绝
# ---------------------------------------------------------------------------

def normalize_dim_name(raw: str) -> str | None:
    name = re.sub(r'[（(]\s*\d+\s*[）)]', '', util.compact(raw or '')).strip()
    return DIM_ALIASES.get(name)


def parse_dim_header(text: str) -> dict | None:
    c = util.compact(text)
    if not c or len(c) > 20:
        return None
    m = DIM_HEADER_RE.match(c)
    if not m:
        return None
    name = normalize_dim_name(m.group('name'))
    if not name:
        return None
    return {'dim': name, 'count': int(m.group('count')) if m.group('count') else None}


def is_noise_label(raw: str) -> bool:
    c = util.compact(raw)
    if not c:
        return True
    if NOISE_LABEL_RE.search(c):
        return True
    if re.search(r'[【\[]?[^【\]]{0,8}区别[^】\]]{0,4}[】\]]?', c) and len(c) <= 24:
        return True
    return False


def validate_option_label(dim: str, raw: str) -> tuple[str | None, str, str]:
    """严格选项校验：返回 (规整 label 或 None, 原因码, 说明)。不猜、不模糊归并。"""
    if not dim or dim not in KNOWN_DIMS:
        return None, 'unknown_dimension', '维度名未确认'
    c = util.compact(raw or '')
    if not c:
        return None, 'empty', '空标签'
    if len(c) > 40:
        return None, 'too_long', '标签过长'
    if is_noise_label(c):
        return None, 'noise_marketing', '营销/界面噪声，不是规格选项'
    if dim == '尺码':
        if SIZE_ANY_RE.search(c) and not SIZE_CODE_RE.match(c):
            return None, 'size_concat_or_deformed', '尺码畸形或相邻尺码拼接'
        m = SIZE_CODE_RE.match(c)
        if m:
            return m.group('code'), '', ''
        m2 = re.match(r'^([0-9A-Za-z+]{1,5}|均码|加大码|中码|大码|小码)(?:[（(].*[）)])?$', c)
        if m2 and m2.group(1).upper() in SIZE_LETTERS:
            return m2.group(1).upper(), '', ''
        return None, 'invalid_size', '尺码格式未确认'
    # 非尺码维度
    if SIZE_ANY_RE.search(c):
        return None, 'size_in_non_size_dim', '非尺码维度出现尺码码型'
    if c.startswith(('（', '(')):
        return None, 'leading_bracket', '括号残片/OCR 变形'
    if re.search(r'[丿忄|\\]|�', c):
        return None, 'ocr_deformed', 'OCR 残字/变形字符'
    if re.match(r'^[a-z][\u4e00-\u9fff]', c) or re.match(r'^[0-9]+[\u4e00-\u9fff]', c):
        return None, 'ocr_deformed', 'OCR 首字符变形'
    if c.count('（') != c.count('）') or c.count('(') != c.count(')'):
        return None, 'unbalanced_bracket', '括号不闭合（疑似 OCR 截断/变形）'
    if not re.search(r'[\u4e00-\u9fffA-Za-z]', c):
        return None, 'invalid_label', '不含中文/字母'
    if re.fullmatch(r'[0-9.]+%?', c):
        return None, 'noise_marketing', '数字/百分比不是规格选项'
    if len(c) < 2:
        return None, 'too_short', '标签过短'
    if len(c) > 24:
        return None, 'too_long', '规格选项标签过长（疑似句子/营销文案）'
    return c, '', ''


def parse_panel_inventory(lines, *, current_dim: str = '') -> dict[str, Any]:
    """解析规格面板 OCR 行，产出严格校验后的原始维度与问题清单。

    lines: ocr.OcrLine 列表（或具 text/x/y/w/h/compact 方法的对象）。
    返回 dimensions=[{name, options:[{label, raw_label, enabled, state, selected, ...}]}],
    expected_counts, issues, noise_rejected, raw_events, unconfirmed_dim_rows。
    注意：此处只做维度/选项清点与合法性；是否选中/可售仍需后续读取状态与像素证据。
    """
    from ocr import OcrLine  # 仅类型/回退用，不触发设备

    def as_line(ln):
        if isinstance(ln, OcrLine):
            return ln
        return OcrLine(str(ln.get('text', '')), int(ln.get('x', 0)), int(ln.get('y', 0)),
                       int(ln.get('w', 10)), int(ln.get('h', 10)))

    ocr_lines = [as_line(ln) for ln in (lines or [])]
    dims_order: list[str] = []
    dim_opts: dict[str, dict[str, dict]] = {}
    expected: dict[str, int] = {}
    issues: list[dict] = []
    noise_rejected: list[dict] = []
    raw_events: list[dict] = []
    cur = normalize_dim_name(current_dim) or ''
    seen_dims = set()

    # 先按 y 聚合行，再按 x<540 分左右列
    rows: list[dict] = []
    for ln in sorted(ocr_lines, key=lambda n: (n.cy, n.x)):
        c = util.compact(ln.text)
        if not c or ln.h < 10 or ln.w < 6:
            continue
        placed = None
        for row in rows:
            if abs(row['y'] - ln.cy) <= 26:
                placed = row
                break
        if placed is None:
            placed = {'y': ln.cy, 'lines': []}
            rows.append(placed)
        placed['lines'].append(ln)
    rows.sort(key=lambda r: r['y'])

    for row in rows:
        # 标题行优先：整行任一单元格是维度头
        header = None
        for ln in sorted(row['lines'], key=lambda n: n.x):
            h = parse_dim_header(ln.text)
            if h:
                header = h
                break
        if header:
            cur = header['dim']
            seen_dims.add(cur)
            if cur not in dim_opts:
                dim_opts[cur] = {}
                dims_order.append(cur)
            if header.get('count') is not None:
                old = expected.get(cur)
                if old is not None and old != header['count']:
                    issues.append({'code': 'count_conflict', 'dim': cur,
                                   'detail': f'同一维度标题计数不一致：{old} vs {header["count"]}'})
                expected[cur] = int(header['count'])
            raw_events.append({'kind': 'header', 'dim': cur, 'count': header.get('count'),
                               'y': row['y']})
            continue
        cols = {0: [], 1: []}
        for ln in row['lines']:
            cols[0 if ln.x < 540 else 1].append(ln)
        for col, seg in cols.items():
            if not seg:
                continue
            seg.sort(key=lambda n: n.x)
            raw = ''.join(util.compact(n.text) for n in seg)
            if not raw:
                continue
            # 界面按钮/噪声（如 缺货/列表/大图/加入购物车）
            if is_noise_label(raw):
                noise_rejected.append({'dim': cur or '', 'raw': raw[:60],
                                       'reason': 'noise_marketing', 'col': col, 'y': row['y']})
                raw_events.append({'kind': 'noise', 'dim': cur, 'raw': raw[:80],
                                   'y': row['y']})
                continue
            if not cur:
                issues.append({'code': 'unknown_dimension', 'raw': raw[:80],
                               'detail': '选项未处于已确认维度标题之下'})
                noise_rejected.append({'dim': '', 'raw': raw[:60], 'reason': 'unknown_dimension',
                                       'col': col, 'y': row['y']})
                continue
            label, reason, detail = validate_option_label(cur, raw)
            if not label:
                if reason == 'noise_marketing':
                    noise_rejected.append({'dim': cur, 'raw': raw[:60], 'reason': reason,
                                           'detail': detail})
                else:
                    issues.append({'code': reason, 'dim': cur, 'raw': raw[:80],
                                   'detail': detail})
                    noise_rejected.append({'dim': cur, 'raw': raw[:60], 'reason': reason,
                                           'detail': detail})
                raw_events.append({'kind': 'rejected', 'dim': cur, 'raw': raw[:80],
                                   'reason': reason, 'y': row['y']})
                continue
            key = util.norm_label(label)
            rec = dim_opts[cur].get(key)
            x1 = min(n.x for n in seg); y1 = min(n.y for n in seg)
            x2 = max(n.x2 for n in seg); y2 = max(n.y2 for n in seg)
            if rec is None:
                rec = {'label': label, 'raw_labels': [], 'enabled': True,
                       'state': '可选', 'selected': False, 'attr_id': '',
                       'bbox': [x1, y1, x2, y2],
                       'center': [(x1 + x2) // 2, (y1 + y2) // 2]}
                dim_opts[cur][key] = rec
            if raw not in rec['raw_labels']:
                rec['raw_labels'].append(raw)
            # 同一规范标签出现多个不同原文 → OCR 冲突（不静默归并）
            distinct_raw = {util.compact(x) for x in rec['raw_labels']}
            if len(distinct_raw) > 1:
                issues.append({'code': 'ocr_conflict', 'dim': cur, 'label': label,
                               'raws': sorted(distinct_raw)[:5],
                               'detail': '同一选项出现不同 OCR 原文，未静默归并'})
            raw_events.append({'kind': 'option', 'dim': cur, 'label': label, 'raw': raw[:80],
                               'col': col, 'y': row['y'], 'bbox': [x1, y1, x2, y2]})

    dimensions: list[dict] = []
    for name in dims_order:
        opts = list(dim_opts.get(name, {}).values())
        for o in opts:
            o['raw_label'] = o['raw_labels'][0] if o['raw_labels'] else o['label']
        dimensions.append({'name': name, 'options': opts})
        exp = expected.get(name)
        if exp is not None and exp != len(opts):
            issues.append({'code': 'count_mismatch', 'dim': name,
                           'detail': f'标题计数 {exp} 与合法选项数 {len(opts)} 不一致（可能含噪声/漏读/OCR冲突）'})
        if not opts:
            issues.append({'code': 'empty_dimension', 'dim': name, 'detail': '维度下没有合法选项'})
    if not dimensions:
        issues.append({'code': 'no_dimensions', 'detail': '未读取到已确认的规格维度'})
    # 未确认维度/未知维度来自 raw 事件（未命名规格等）
    for ev in raw_events:
        if ev.get('kind') == 'rejected' and ev.get('reason') == 'unknown_dimension':
            break
    return {
        'dimensions': dimensions,
        'expected_counts': expected,
        'issues': issues,
        'noise_rejected': noise_rejected,
        'raw_events': raw_events,
    }


# ---------------------------------------------------------------------------
# “已选”回显严格解析（真机适配器与选中证据共用；禁止子串匹配）
# ---------------------------------------------------------------------------

_ECHO_PREFIX_RE = re.compile(r'^已选(?:\s*[:：]\s*|\s+|$|(?=[（(]))')
_ECHO_TOKEN_SPLIT_RE = re.compile(r'[\s,，;；、|]+')


def _echo_dimensions(dimensions) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for d in dimensions or []:
        if isinstance(d, dict):
            name = str(d.get('name') or '')
            labels = []
            for o in d.get('options') or []:
                labels.append(str(o.get('label') if isinstance(o, dict) else o))
        elif isinstance(d, (tuple, list)) and len(d) >= 2:
            name = str(d[0] or '')
            labels = [str(o.get('label') if isinstance(o, dict) else o) for o in (d[1] or [])]
        else:
            name = str(getattr(d, 'name', '') or '')
            labels = [str(getattr(o, 'label', o)) for o in (getattr(d, 'options', None) or [])]
        if name:
            out.append((name, [x for x in labels if x]))
    return out


def _echo_tokenize(body: str) -> list[str]:
    """按空白/常用分隔符切词；括号内空格不拆；冒号/等号仅在明确结构时拆分。"""
    s = util.nfkc(body or '').strip()
    # 括号说明内部的空格不构成分隔（如 “160/78B （高160 重105-129斤）”）
    def _tight(m):
        return re.sub(r'\s+', '', m.group(0))
    s = re.sub(r'[（(][^）)]*[）)]', _tight, s)
    tokens: list[str] = []
    for tok in _ECHO_TOKEN_SPLIT_RE.split(s):
        tok = tok.strip()
        if not tok:
            continue
        # “颜色：黑色 / 颜色=黑色” 拆成维度 token 与值 token；避免误伤时间/尺码中的斜杠
        if re.search(r'[=:：]', tok):
            parts = [p for p in re.split(r'[=:：]+', tok) if p]
            tokens.extend(parts or [tok])
        else:
            tokens.append(tok)
    return tokens


def parse_echo_selection(lines, dimensions) -> dict[str, Any]:
    """严格解析页面“已选...”回显行，禁止子串匹配。

    规则：
    - 仅识别以“已选”开头的 OCR 行；多个内容不同的“已选”行视为歧义。
    - 值必须与某个选项的完整规范标签精确相等（归一化后整 token 相等），
      不做包含/相似/形近匹配（L 不会匹配 XL/XXL）。
    - 支持“维度 值 / 维度：值 / 维度=值”显式限定维度；若值不属于该维度则记为问题。
    - token 命中多个维度选项、同一维度出现不同值、未知 token 均记入 problems，
      且该歧义/冲突不会写入 active。
    - 返回 active（仅无歧义确认的维度）、evidence、problems、found、echo_text、
      complete（无 problems 且完整覆盖所有已知维度）。
    """
    dims = _echo_dimensions(dimensions)
    dim_order = [n for n, _ in dims]
    dim_opts: dict[str, dict[str, str]] = {}
    token_index: dict[str, list[tuple[str, str]]] = {}
    for name, labels in dims:
        bucket: dict[str, str] = {}
        for lab in labels:
            nl = util.norm_label(lab)
            if not nl:
                continue
            bucket[nl] = lab
            token_index.setdefault(nl, []).append((name, lab))
        dim_opts[name] = bucket

    found_lines: list[str] = []
    for raw in lines or []:
        text = raw.text if hasattr(raw, 'text') else str(raw)
        s = util.nfkc(text or '').strip()
        if _ECHO_PREFIX_RE.match(s):
            found_lines.append(s)
    if not found_lines:
        return {'found': False, 'echo_text': '', 'active': {}, 'evidence': [],
                'problems': [], 'complete': False}

    problems: list[dict] = []
    # 去重完全相同的行；内容不同则记录歧义，仅以第一条解析（complete 必为 False）
    uniq: list[str] = []
    seen_norm: set[str] = set()
    for s in found_lines:
        key = re.sub(r'\s+', '', s)
        if key not in seen_norm:
            seen_norm.add(key)
            uniq.append(s)
    if len(uniq) > 1:
        problems.append({'code': 'multiple_echo_lines', 'count': len(uniq),
                         'detail': '出现多条内容不同的“已选”回显，存在歧义'})
    first = uniq[0]
    body = _ECHO_PREFIX_RE.sub('', first, count=1)
    tokens = _echo_tokenize(body)

    active: dict[str, str] = {}
    evidence: list[dict] = []
    dim_norm = {util.norm_label(n): n for n in dim_order}

    def assign(dim: str, label: str) -> None:
        if dim in active:
            if util.norm_label(active[dim]) != util.norm_label(label):
                problems.append({'code': 'conflicting_echo_value', 'dim': dim,
                                 'values': [active[dim], label]})
            return
        active[dim] = label
        evidence.append({'dim': dim, 'value': label, 'source': 'echo_text',
                         'selected': True, 'raw': first[:160]})

    pending_dim: str | None = None
    for tok in tokens:
        nt = util.norm_label(tok)
        if not nt:
            continue
        if nt in dim_norm:
            if pending_dim is not None:
                problems.append({'code': 'dimension_without_value', 'dim': pending_dim})
            pending_dim = dim_norm[nt]
            continue
        if pending_dim is not None:
            label = dim_opts.get(pending_dim, {}).get(nt)
            if label is None:
                problems.append({'code': 'dimension_value_mismatch', 'dim': pending_dim,
                                 'token': tok[:40],
                                 'detail': '回显值不属于该维度或不是完整规范选项'})
            else:
                assign(pending_dim, label)
            pending_dim = None
            continue
        cands = token_index.get(nt, [])
        if not cands:
            problems.append({'code': 'unknown_echo_token', 'token': tok[:40],
                             'detail': '回显片段不是任何已知选项的完整值'})
        elif len(cands) > 1:
            problems.append({'code': 'ambiguous_echo_token', 'token': tok[:40],
                             'candidates': [f'{d}={l}' for d, l in cands][:6],
                             'detail': '回显片段同时命中多个维度/选项'})
        else:
            assign(cands[0][0], cands[0][1])
    if pending_dim is not None:
        problems.append({'code': 'dimension_without_value', 'dim': pending_dim})

    complete = bool(dims) and not problems and all(d in active for d in dim_order)
    return {'found': True, 'echo_text': first[:200], 'active': active,
            'evidence': evidence, 'problems': problems, 'complete': complete,
            'token_count': len(tokens)}


def parse_echo_pairs(text: str) -> list[tuple[str, str]]:
    """从兼容回显文本（如“橙色高亮选中：颜色=黑色；尺码=M”）提取显式 维度=值 对。

    只接受完整 token 的 维度=值/维度：值 结构；普通包含文本不产生配对。
    """
    s = util.nfkc(text or '').strip()
    s = _ECHO_PREFIX_RE.sub('', s, count=1)
    pairs: list[tuple[str, str]] = []
    for tok in re.split(r'[；;，,|\s]+', s):
        tok = tok.strip()
        if not tok:
            continue
        left = right = ''
        if '=' in tok:
            left, right = tok.split('=', 1)
            left = re.split(r'[:：]', left)[-1]
        elif re.search(r'[:：]', tok):
            parts = re.split(r'[:：]', tok)
            if len(parts) >= 2:
                left, right = parts[-2], parts[-1]
        left, right = left.strip(), right.strip()
        if util.norm_label(left) and util.norm_label(right):
            pairs.append((left, right))
    return pairs
