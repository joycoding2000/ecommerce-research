"""真机（Android 淘宝 App）巡查实现。

真机页面结构（2026-12 实测，小米 12S / Android 15 / 淘宝 10.58）：
- 店铺页 ShopActivity：顶部店名/标签、排序栏（综合/销量/上新/价格/尺码）通常可由
  uiautomator 读到；但“全部宝贝”两列商品卡由自绘容器渲染，节点无文字，必须本机 OCR。
- 商品详情页 TTDetailActivity：无障碍节点可读标题、优惠后/优惠前价、销量、优惠、评价；
  商品 ID / 标题 / 价格 / 默认 SKU / 卖家 ID 来自 Activity 的 Intent（item.htm?...id=&pic_path=）。
- 详情页上滑出现“宝贝/评价/尺码/详情/推荐”锚点；点“评价”即可读评价卡片。
- SKU 面板：只通过明确无写入的规格入口（已选/选择规格）打开并读取颜色/尺码等选项；
  不点加入购物车/领券/购买/结算，不写入购物车或订单。
- 任何验证/登录/访问限制立即抛 AccessBlocked，由 walk.walk 记录断点并停止。
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from difflib import SequenceMatcher
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

import core
import human
import ocr
import panel_ocr
import walk
from core import AccessBlocked, now_iso, price_hits
from ocr import OcrLine, OcrResult, compact
from ui import BLOCK_RE, TAOBAO_PACKAGE, UI, parse_ui

SORT_WORDS = ('综合', '销量', '上新', '价格', '尺码')
NAV_WORDS = ('首页', '宝贝', '直播', '新品', '会员', '导购', '客服')
ACTIVITY_DETAIL = 'TTDetailActivity'
ACTIVITY_SHOP = 'ShopActivity'

# 列表卡里的促销/服务/销量/榜单文字：不当作标题
PROMO_RE = re.compile(
    r'双旦|双12|双十一|双11|礼遇|大促|狂欢|爆款|榜单|热销榜|热卖榜|TOP|第\d+名|官方立减|立减|满减|补贴|包邮|'
    r'运费险|顺丰|直邮|发货|入会|无门槛|领券|领\d|券|直降|折扣|下单|活动|距结束|开抢|时间|限量|限时|'
    r'赠|秒杀|抢购|预售|已补|加购|收藏|好评|返现|会员|积分|新人|到手|降价|全店|折起|'
    r'人已买|已售|月销|已卖|销量|回头客|人付款|人逛|人关注|人种草|分享|复购|'
    r'本店|本周|近\d+天|近半年|近一年|近30天|小时|天内|元起|元无门槛|两件|多件|更优惠|任选|组合装|搭配|'
    r'部分品|官方立.|立[减臧滅]|热钅肖|钅肖|近期热|送运|运.{0,2}险|全网低价|低价', re.I)
DISCOUNT_RE = re.compile(
    r'官方立减|立减|满\s*\d+\s*减|跨店|优惠券|券后|直降|补贴|淘金币|红包|多件|第.件|折扣|'
    r'(?<![\d.])\d+(?:\.\d+)?\s*折(?!扣)')
BAD_TITLE_CHARS = re.compile(r'[《》丿、@\[\]{}]|^[^\u4e00-\u9fffA-Za-z]+$')
# 商品标题应含品牌词或品类名词；只含营销卖点（如“立体剪裁硬有型”“冰爽纤维透气面料”）的行视为徽标
TITLE_HINT_RE = re.compile(
    r'龙牙|dragon\s*tooth|helikon|he[l1i]+k[o0]n|赫利[肯啃]|爱默生|emerson|突鹰|马格南|magnum|卡伦西亚|carinthia|'
    r'kidon|5\.11|探路者|凯乐石|始祖鸟|北面|哥伦比亚|骆驼|迪卡侬|狼爪|三夫|salewa|toread|kailas|'
    r'衣|裤|衫|裙|鞋|靴|包|袋|帽|手套|袜|腰带|围巾|面罩|护具|背心|内衣|打底|马甲|外套|夹克|羽绒|棉服|棉衣|'
    r'卫衣|T恤|POLO|衬衫|西[服装]|大衣|风衣|头灯|水壶|水杯|手电|帐篷|睡袋|眼镜|墨镜|毛巾|'
    r'刀|钳|伞|徽章|贴纸', re.I)
REVIEW_DESC_RE = re.compile(r'^昵称.*?评论(.*?)[，,]已购\s*(.*)$')
REVIEW_ENTRY_RE = re.compile(r'(?:评价|评论)[·.]?\s*\d+(?:\.\d+)?\s*[万wW]?\s*\+?')
ITEMS_RE = re.compile(r'[¥￥]\s*([0-9０-９]{1,6}(?:[.．][0-9０-９]{1,2})?)')
SALES_FIND_RE = re.compile(r'(?:已售|月销|已卖|销量)\s*[0-9.万千wW+]+[件人]?')
SIZE_CODE_RE = re.compile(r'(\d{3}/\d{2,3}[A-Z])')
SKU_NOISE_RE = re.compile(
    r'买家尺码参考|店铺优惠后|优惠前|限购|有货|加入购物车|创建档案|尺码标准|本周|人已买|'
    r'龙牙冬季裤装|龙牙保暖裤|区别速览|区别|颜色\d*|尺码\d*|店铺优惠|客服|列表|尺码助手|'
    r'^0+$|^\d+(?:\.\d+)?%?$|^[¥￥\d.]+$')


# ---------------------------------------------------------------------------
# ADB / 活动 / 意图
# ---------------------------------------------------------------------------

def _text(*args: str) -> str:
    return walk.shell(*args).decode('utf-8', 'replace')


def act_info() -> dict:
    """当前栈顶 Activity 与它的 Intent。"""
    out = _text('shell', 'dumpsys', 'activity', 'activities')
    lines = out.splitlines()
    pkg = act = intent = ''
    for i, line in enumerate(lines):
        m = re.search(r'topResumedActivity=ActivityRecord\{\S+ \S+ ([^/\s]+)/([^\s}]+)', line)
        if not m:
            continue
        pkg, act = m.group(1), m.group(2)
        for j in range(i + 1, min(len(lines), i + 40)):
            s = lines[j].strip()
            if s.startswith('Intent {'):
                intent = s
                break
            if s.startswith('* Hist') and j > i + 1:
                break
        break
    return {'package': pkg, 'activity': act, 'short': act.rsplit('.', 1)[-1], 'intent': intent}


def _raw_query_value(query: str, key: str) -> str:
    """原始 query 字符串里某参数的一次编码值（不二次解码）。"""
    for part in (query or '').split('&'):
        if '=' not in part:
            continue
        k, v = part.split('=', 1)
        if k == key or unquote(k) == key:
            return v
    return ''


def parse_detail_intent(intent: str) -> dict:
    """从 TTDetailActivity Intent 提取公开链接参数（单次解码；不二次 unquote）。"""
    out = {'item_id': '', 'title': '', 'price': '', 'seller_id': '', 'sku_id': '', 'url': '',
           'title_raw': '', 'title_decoded_once': ''}
    m = re.search(r'\bdat=(\S+)', intent or '')
    if not m:
        return out
    url = m.group(1)
    out['url'] = url
    if '?' not in url:
        return out
    query = urlsplit(url).query
    q = parse_qs(query, keep_blank_values=True)  # parse_qs 已做一次 URL 解码

    def first(key: str) -> str:
        vals = q.get(key) or []
        return (vals[0] or '').strip() if vals else ''

    item_id = first('id') or first('itemId') or first('item_id')
    if re.fullmatch(r'\d{5,24}', item_id or ''):
        out['item_id'] = item_id
    out['title_raw'] = _raw_query_value(query, 'title')
    out['title'] = first('title')                   # 单次解码结果
    out['title_decoded_once'] = out['title']
    out['price'] = first('price')
    sku = first('skuId') or first('sku_id')
    if re.fullmatch(r'\d{5,24}', sku or ''):
        out['sku_id'] = sku
    pic = first('pic_path')
    ms = re.search(r'/(\d{5,20})/', pic) or re.search(r'!!(\d{5,20})(?:-|\.|_)', pic)
    if ms:
        out['seller_id'] = ms.group(1)
    return out


def parse_shop_intent(intent: str) -> dict:
    """从 ShopActivity Intent 提取 shopId / sellerId。"""
    dec = unquote(intent or '')
    out = {'shop_id': '', 'seller_id': ''}
    for key, target in (('shopId', 'shop_id'), ('shop_id', 'shop_id'),
                        ('sellerId', 'seller_id'), ('seller_id', 'seller_id')):
        m = re.search(key + r'=(\d{3,24})', dec)
        if m and not out[target]:
            out[target] = m.group(1)
    return out


# ---------------------------------------------------------------------------
# 计时钩子：底层动作（XML读取/OCR/导航）按阶段拆分，由 walk_shop/listscan 注入落库
# ---------------------------------------------------------------------------

_TIMING_SINK = None
_PHASE_DEPTH: dict[str, int] = {}


def set_timing_sink(sink):
    global _TIMING_SINK
    old = _TIMING_SINK
    _TIMING_SINK = sink
    return old


@contextmanager
def timing_sink(sink):
    old = set_timing_sink(sink)
    try:
        yield
    finally:
        set_timing_sink(old)


def _emit_timing(phase: str, seconds: float, note: str = '') -> None:
    sink = _TIMING_SINK
    if sink is None:
        return
    try:
        sink(phase, float(seconds), note)
    except Exception:
        pass


def timed_phase(phase: str, note: str = ''):
    """装饰器：记录动作耗时；同阶段嵌套调用只记最外层一次，避免重复计时。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            depth = _PHASE_DEPTH.get(phase, 0)
            _PHASE_DEPTH[phase] = depth + 1
            t0 = time.time()
            try:
                return fn(*args, **kwargs)
            finally:
                elapsed = time.time() - t0
                _PHASE_DEPTH[phase] = depth
                if depth == 0:
                    _emit_timing(phase, elapsed, note)
        return wrapper
    return deco


# ---------------------------------------------------------------------------
# 页面读取：XML + OCR + 活动
# ---------------------------------------------------------------------------

@timed_phase('xml_read')
def dump_ui(tries: int = 2) -> UI | None:
    """uiautomator dump 到设备临时文件再读回，读完即删；失败重试，不读旧文件。"""
    for i in range(max(1, tries)):
        raw = b''
        try:
            out = walk.shell('shell', 'uiautomator', 'dump', '/sdcard/window_dump.xml')
            if b'dumped to' in out.lower():
                raw = walk.shell('exec-out', 'cat', '/sdcard/window_dump.xml')
            else:
                err = out.decode('utf-8', 'replace').strip()[:120]
                time.sleep(0.45)
                continue
        except ValueError:
            time.sleep(0.45)
            continue
        finally:
            try:
                walk.shell('shell', 'rm', '-f', '/sdcard/window_dump.xml')
            except Exception:
                pass
        if b'<hierarchy' in raw:
            try:
                return parse_ui(raw)
            except ValueError:
                pass
        time.sleep(0.35)
    return None


@timed_phase('ocr')
def capture_ocr() -> OcrResult:
    png = walk.shell('exec-out', 'screencap', '-p')
    res = ocr.recognize_png(png)
    res.image_png = png  # 仅内存用于高亮/灰显/数量像素判定，不落库
    return res


def check_blocked_ocr(res: OcrResult) -> None:
    joined = ''.join(compact(ln.text) for ln in res.lines)
    m = BLOCK_RE.search(joined)
    if m:
        raise AccessBlocked(m.group(0))


def check_blocked_ui(ui: UI) -> None:
    words = ui.words()
    if not words:
        return
    m = BLOCK_RE.search(' '.join(words))
    if m:
        raise AccessBlocked(m.group(0))


def tap_xy(x: int, y: int, wait: float = 0.0) -> None:
    """拟人点击：落指前停顿 + 坐标微抖动 + 抬手后短暂停顿。"""
    jx, jy = human.jitter(x, y, 5)
    human.pause(0.25, 0.75)
    walk.shell('shell', 'input', 'tap', str(jx), str(jy))
    human.pause(0.2, 0.5)
    if wait:
        human.pause(wait, wait * 1.4)


@timed_phase('navigation', 'swipe')
def swipe(x1: int, y1: int, x2: int, y2: int, duration: int = 400) -> None:
    """拟人滑动：端点/时长随机抖动 + 滑前滑后自然停顿。"""
    ax, ay, bx, by, d = human.swipe_params(x1, y1, x2, y2, duration)
    human.pause(0.3, 0.8)
    walk.shell('shell', 'input', 'swipe', str(ax), str(ay), str(bx), str(by), str(d))
    human.pause(0.35, 0.8)


def human_back() -> None:
    human.pause(0.35, 0.9)
    walk.press_back()


def wait_activity(short: str, timeout: float = 6.0, poll: float = 0.35) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            info = act_info()
        except ValueError:
            info = {'short': '', 'package': '', 'activity': '', 'intent': ''}
        if info.get('short') == short:
            return info
        time.sleep(poll)
    return None


# ---------------------------------------------------------------------------
# 列表 OCR 解析
# ---------------------------------------------------------------------------

def list_geometry(lines: list[OcrLine], height: int = 2400) -> tuple[int, int]:
    """返回卡片区域上下边界：排序栏下方 80px 至底部导航上方 40px。"""
    sort_bottom = 0
    for ln in lines:
        if ln.y > 1100:
            continue
        c = ln.compact()
        if any(w in c for w in SORT_WORDS) and len(c) <= 12:
            sort_bottom = max(sort_bottom, ln.y2)
    top = (sort_bottom + 80) if sort_bottom else 880
    nav_top = 0
    for ln in lines:
        if ln.cy < height * 0.85:
            continue
        if ln.compact() in NAV_WORDS:
            nav_top = ln.y if nav_top == 0 else min(nav_top, ln.y)
    bottom = (nav_top - 40) if nav_top else (height - 250)
    return top, bottom


def is_title_candidate(text: str) -> bool:
    c = compact(text)
    if len(c) < 4 or len(c) > 80:
        return False
    if not re.search(r'[\u4e00-\u9fffA-Za-z]{3}', c):
        return False
    if BAD_TITLE_CHARS.search(c):
        return False
    if re.fullmatch(r'[〖【\[(（].{1,12}[〗】\])）]', c):
        return False  # 纯促销标签，如“〖两件更优惠〗”
    if ITEMS_RE.search(c) or c.startswith('¥') or c.startswith('￥'):
        return False
    if PROMO_RE.search(c):
        return False
    if not TITLE_HINT_RE.search(c):
        return False
    if re.fullmatch(r'[0-9A-Za-z+/%.\-]+', c) and not re.search(r'[A-Za-z]{4,}', c):
        return False
    return True


def _clean_line(s: str) -> str:
    """去掉 OCR 行首尾的标点噪声，保留正文。"""
    return re.sub(r'^[.．·•,，:;；\-—_~]+|[.．·•,，:;；\-—_~]+$', '', compact(s)).strip()


def extract_cards_ocr(lines: list[OcrLine], shop: dict, width: int = 1080,
                      height: int = 2400) -> tuple[dict[str, walk.Card], int]:
    """从“全部宝贝”列表截图 OCR 行聚类出商品卡（双列，标题在价格上方，销量在价格行）。"""
    top, bottom = list_geometry(lines, height)
    col_mid = width // 2
    cols: dict[int, list[OcrLine]] = {0: [], 1: []}
    for ln in lines:
        if ln.cy < top or ln.cy > bottom:
            continue
        if ln.h < 10 or ln.w < 8:
            continue
        cols[0 if ln.cx < col_mid else 1].append(ln)

    cards: dict[str, walk.Card] = {}
    unrecognized = 0
    seen_fp: dict[str, int] = {}
    for col, items in cols.items():
        items.sort(key=lambda n: (n.y, n.x))
        price_lines = [ln for ln in items if ITEMS_RE.search(_nfkc(ln.compact()))]
        for pl in price_lines:
            pc = _nfkc(pl.compact())
            # 价格：NFKC 后优先“¥金额”首次出现（全角小数点不丢位）
            mp = ITEMS_RE.search(pc)
            if not mp:
                continue
            cents = round(float(_nfkc(mp.group(1))) * 100)
            if cents <= 0:
                continue
            if '券后' in pc:
                label = '券后价'
            elif '到手' in pc or '预估' in pc or '预计' in pc:
                label = '到手价'
            elif '优惠后' in pc:
                label = '优惠后价'
            elif '活动' in pc:
                label = '活动价'
            else:
                label = '列表价'
            cands = []
            for ln in items:
                if ln is pl:
                    continue
                if not (pl.cy - 250 <= ln.cy <= pl.cy - 15):
                    continue
                c = _clean_line(ln.text)
                if not is_title_candidate(c):
                    continue
                cands.append((ln, c))
            if not cands:
                unrecognized += 1
                continue
            # 标题在卡片最上方，卖点/徽标/榜单行在标题与价格之间：取最靠上的候选行
            cands.sort(key=lambda x: (x[0].cy, x[0].x))
            tl, title = cands[0]
            sales = ''
            ms = SALES_FIND_RE.search(pc)
            if ms:
                sales = compact(ms.group(0))
            else:
                for ln in items:
                    if pl.cy - 100 <= ln.cy <= pl.cy + 5:
                        m2 = SALES_FIND_RE.search(ln.compact())
                        if m2:
                            sales = compact(m2.group(0))
                            break
            extras: list[str] = []
            rank = ''
            for ln in items:
                if pl.cy + 5 < ln.cy <= pl.cy + 130:
                    ec = _clean_line(ln.text)
                    if re.search(r'官方立减|立减|满\d+减|券后|直降|补贴|折扣|赠|折', ec) and len(ec) <= 40:
                        extras.append(ec)
            for ln in items:
                if pl.cy - 250 <= ln.cy <= pl.cy - 15:
                    ec = _clean_line(ln.text)
                    if re.search(r'本店.*第\d+名|热销第\d+名|热卖榜|热销榜', ec):
                        rank = ec
                        break
            col_tag = 'L' if col == 0 else 'R'
            # 可见签名做临时键：标题+价格+销量+榜单+首条优惠，降低同名截断标题碰撞；
            # 列位置只在证据中保留，不参与键（换列不生成新品）；真正 item_id 以详情页 Intent 为准。
            sig = '|'.join((walk.norm_text(title), str(cents), walk.norm_text(sales),
                            walk.norm_text(rank), walk.norm_text(extras[0] if extras else '')))
            fp = hashlib.sha1(sig.encode('utf-8')).hexdigest()[:12]
            fp_key = 'fp:' + fp
            seen_fp[fp_key] = seen_fp.get(fp_key, 0) + 1
            key = fp_key if seen_fp[fp_key] == 1 else f'{fp_key}#{seen_fp[fp_key]}'
            if key in cards:
                continue
            brand_state, brand_ev = walk.classify_brand(title, shop)
            raw_lines = []
            for ln in sorted(items, key=lambda n: (n.y, n.x)):
                if pl.cy - 320 <= ln.cy <= pl.cy + 140:
                    raw_lines.append({'text': ln.text, 'compact': compact(ln.text),
                                      'x': ln.x, 'y': ln.y, 'w': ln.w, 'h': ln.h})
            raw_ev = {
                'source': 'list_card_ocr', 'col': col_tag,
                'raw_lines': raw_lines[:80],
                'all_title_candidates_before_filter': [
                    {'text': ln.text, 'compact': compact(ln.text), 'x': ln.x, 'y': ln.y}
                    for ln in items
                    if pl.cy - 390 <= ln.cy <= pl.cy - 15 and len(compact(ln.text)) >= 3
                ][:30],
                'selected_title': title, 'price_line_raw': pl.text,
                'note': '列表卡自绘区域 OCR 原文与位置；标题可能被页面截断，保留所有候选行，不据语义补全全文',
            }
            cards[key] = walk.Card(
                key=key, item_id='', title=title, tap=(tl.cx, tl.cy),
                price_label=label, price_cents=cents, price_text=_clean_line(pl.text),
                sales=sales, brand_state=brand_state, brand_evidence=brand_ev,
                lines=[title, _clean_line(pl.text)] + ([rank] if rank else []) + extras,
                raw_evidence=raw_ev,
            )
    return cards, unrecognized


def is_list_ocr(res: OcrResult) -> bool:
    sort_hits = 0
    price_hits_n = 0
    for ln in res.lines:
        c = ln.compact()
        if ln.cy < 1100 and any(w in c for w in SORT_WORDS) and len(c) <= 12:
            sort_hits += 1
        if ITEMS_RE.search(c):
            price_hits_n += 1
    return sort_hits >= 2 and price_hits_n >= 1


def list_end_marker(lines: list[OcrLine]) -> bool:
    joined = ' '.join(compact(ln.text) for ln in lines)
    return bool(walk.LIST_END_RE.search(joined))


def parse_total_ocr(lines: list[OcrLine]) -> tuple[str, int | None]:
    words = [compact(ln.text) for ln in lines if ln.cy > 106]
    return walk.parse_list_total(words)


def ocr_list_signature(res: OcrResult) -> str:
    items = sorted((ln for ln in res.lines if ln.cy > 110), key=lambda n: (n.y, n.x))
    return '\x1f'.join(f'{compact(ln.text)}@{ln.x},{ln.y}' for ln in items)


def ocr_text_signature(res: OcrResult) -> str:
    items = sorted((ln for ln in res.lines if ln.cy > 110), key=lambda n: (n.y, n.x))
    return '\x1f'.join(compact(ln.text) for ln in items)


def _screen_card_anchors(res: OcrResult) -> list[dict]:
    shop = {'slot': -1, 'brand': '', 'name': '', 'url': '', 'relation': '', 'shop_id': '', 'seller_id': ''}
    cards, _ = extract_cards_ocr(res.lines, shop)
    ordered = sorted(cards.values(), key=lambda c: (c.tap[1], c.tap[0]))
    return [{'title': c.title, 'norm': walk.ocr_fold(c.title), 'cents': c.price_cents} for c in ordered]


def _same_title_anchor(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.86


def list_advanced(before: OcrResult, cand: OcrResult, shop: dict | None = None) -> bool:
    """滑动后列表是否真正前进：只看商品卡标题序列的新增卡/末页标记，
    忽略促销动态文案、坐标抖动、列位置互换与 OCR 个别字符抖动。"""
    if list_end_marker(cand.lines) and not list_end_marker(before.lines):
        return True
    before_cards = _screen_card_anchors(before)
    cand_cards = _screen_card_anchors(cand)
    if not cand_cards:
        return False
    if not before_cards:
        # 起点未读到任何卡：不能凭单屏认定推进或完整
        return False
    before_titles = [c['norm'] for c in before_cards]
    for c in cand_cards:
        if not any(_same_title_anchor(c['norm'], bt) for bt in before_titles):
            return True
    return False


def is_verify_activity(short: str) -> bool:
    """淘宝安全验证容器（如滑块/拖拽验证 Ext2ContainerActivity）。"""
    return short in ('Ext2ContainerActivity', 'AlibcLoginActivity') or 'Security' in (short or '')


# ---------------------------------------------------------------------------
# 店铺打开 / 进入全部宝贝
# ---------------------------------------------------------------------------

def _ocr_text(res: OcrResult) -> str:
    return ''.join(compact(ln.text) for ln in res.lines)


def _norm_text(s: str) -> str:
    return re.sub(r'[\s\u3000·•,，。.!！?？:：;；\-_/\\|()（）\[\]【】]+', '', str(s or '')).lower()


@timed_phase('navigation', 'open shop')
def open_shop_real(db: sqlite3.Connection | None, shop: dict, timeout: float = 18.0) -> dict:
    """用配置的 HTTPS 店铺地址打开店铺页，核对店名与店铺ID/卖家ID，并写回数据库。"""
    url = shop['url']
    human.pause(1.0, 2.4)  # 打开店铺前像人一样停顿
    walk.shell('shell', 'am', 'start', '-a', 'android.intent.action.VIEW', '-d', url, '-p', TAOBAO_PACKAGE)
    human.pause(1.8, 3.0)
    deadline = time.time() + timeout
    info: dict | None = None
    while time.time() < deadline:
        info = act_info()
        if info['short'] == ACTIVITY_SHOP:
            break
        human.pause(0.8, 1.4)
    if not info or info['short'] != ACTIVITY_SHOP:
        if info and is_verify_activity(info['short']):
            raise AccessBlocked('安全验证页面：' + info['short'])
        raise ValueError('打开店铺后未进入淘宝店铺页（' + ((info or {}).get('short') or '未知') +
                         '），请确认手机已解锁、淘宝已登录且网络正常。')
    si = parse_shop_intent(info.get('intent', ''))
    matched = False
    last_joined = ''
    for i in range(6):
        res = capture_ocr()
        check_blocked_ocr(res)
        last_joined = _ocr_text(res)
        if walk.norm_text(shop['name']) in walk.norm_text(last_joined):
            matched = True
            break
        ui = dump_ui(tries=1)
        if ui:
            check_blocked_ui(ui)
            if walk.name_in_ui(ui, shop['name']):
                matched = True
                break
        human.pause(1.0, 1.8)
    if not matched:
        raise ValueError('店铺全名未匹配，请核对链接与淘宝页面（未找到：' + shop['name'] + '）')
    if si.get('shop_id'):
        if shop.get('shop_id') and str(shop['shop_id']) != si['shop_id']:
            raise ValueError('店铺ID与配置不一致，已暂停：配置=' + str(shop['shop_id']) + ' 页面=' + si['shop_id'])
        shop['shop_id'] = si['shop_id']
    if si.get('seller_id'):
        if shop.get('seller_id') and str(shop['seller_id']) != si['seller_id']:
            raise ValueError('卖家ID与已记录不一致，已暂停：已记录=' + str(shop['seller_id']) + ' 页面=' + si['seller_id'])
        shop['seller_id'] = si['seller_id']
    if db is not None and (shop.get('shop_id') or shop.get('seller_id')):
        db.execute('UPDATE shops SET shop_id=?, seller_id=? WHERE slot=?',
                   (shop.get('shop_id', ''), shop.get('seller_id', ''), shop['slot']))
        db.commit()
    return info


@timed_phase('navigation', 'gate all items')
def gate_all_items(shop: dict, db: sqlite3.Connection | None = None) -> OcrResult:
    """在店铺页点“宝贝”标签直到出现排序栏与商品卡（全部宝贝）。OCR 优先，避免慢速 dump。"""
    deadline = time.time() + 22
    last_err = ''
    taps = 0
    while time.time() < deadline:
        info = act_info()
        if info['short'] != ACTIVITY_SHOP:
            if is_verify_activity(info['short']):
                raise AccessBlocked('安全验证页面：' + info['short'])
            raise ValueError('当前不在店铺页（' + (info['short'] or '未知') + '），无法进入全部宝贝')
        res = capture_ocr()
        check_blocked_ocr(res)
        if is_list_ocr(res):
            return res
        cands = [ln for ln in res.lines if ln.compact() == '宝贝' and 500 <= ln.cy <= 2300]
        top_tabs = sorted([ln for ln in cands if ln.cy < 1000], key=lambda n: n.x)
        bottom_nav = sorted([ln for ln in cands if ln.cy > 2000], key=lambda n: n.x)
        pick = (top_tabs or bottom_nav or sorted(cands, key=lambda n: n.cy) or [None])[0]
        target: tuple[int, int] | None = pick.center() if pick is not None else None
        if target is None and taps == 0:
            ui = dump_ui(tries=1)
            if ui:
                check_blocked_ui(ui)
                if walk.name_in_ui(ui, shop['name']) is False:
                    last_err = '店铺页未匹配店名'
                for n in ui.taobao:
                    if not n.bounds or not any(compact(x) == '宝贝' for x in n.own_lines()):
                        continue
                    t = walk.safe_clickable(n)
                    if t is not None and '已选中' in (t.desc or ''):
                        continue
                    target = n.center() or (t.center() if t else None)
                    break
        if target is None:
            human.pause(0.8, 1.4)
            continue
        tap_xy(*target)
        taps += 1
        last_err = f'已点“宝贝”{taps}次但未出现排序栏'
        human.pause(1.6, 2.4)
    raise ValueError('未找到店铺的“宝贝”标签页，需校准页面结构。' + ((' ' + last_err) if last_err else ''))


# ---------------------------------------------------------------------------
# 详情页解析
# ---------------------------------------------------------------------------

def _dedupe_prices(prices: list[list]) -> list[list]:
    out: list[list] = []
    for p in prices:
        if p not in out:
            out.append(p)
    return out


REAL_PRICE_RE = re.compile(
    r'(限时补贴后|补贴后|预估到手价|预计到手价|券后价|到手价|活动价|优惠后|券后|特价|秒杀价|折后价)'
    r'\s*[:：]?\s*[¥￥]?\s*([0-9]{1,6}(?:\.[0-9]{1,2})?)')
REAL_SALES_RE = re.compile(
    r'(?:全网热销|热销|已售|月销|已卖|销量)\s*[0-9.万千wW+]+[件人]?|[0-9.万千+]+\s*人付款')


def _nfkc(s: str) -> str:
    return unicodedata.normalize('NFKC', str(s or ''))


def _extract_prices_real(lines: list[str]) -> list[list]:
    """详情页价格：兼容“店铺优惠后￥1199优惠前￥1499”与全角小数点；不同口径保留。"""
    norm_lines = [_nfkc(s) for s in lines]
    out: list[list] = [[label, cents] for label, cents in price_hits(norm_lines)]
    for s in norm_lines:
        for m in REAL_PRICE_RE.finditer(s):
            tail = s[m.end():]
            if re.match(r'\s*(?:至|[-~～—]|折|%|万|千|/|每|满|\+)', tail):
                continue
            label = m.group(1)
            if re.match(r'\s*起', tail):
                label += '起'  # 多 SKU 价格区间：明确标记“起”，不与单一 SKU 价混淆
            try:
                cents = round(float(m.group(2)) * 100)
            except ValueError:
                continue
            if cents > 0 and [label, cents] not in out:
                out.append([label, cents])
        for m in re.finditer(r'优惠前\s*[¥￥]?\s*([0-9]{1,6}(?:\.[0-9]{1,2})?)\s*(起?)', s):
            try:
                cents = round(float(m.group(1)) * 100)
            except ValueError:
                continue
            label = '优惠前起' if m.group(2) else '优惠前'
            if cents > 0 and [label, cents] not in out:
                out.append([label, cents])
    if not any(p[0] not in ('优惠前', '优惠前起') for p in out):
        # 无“优惠后/券后”标签的配件（如臂章）：详情页仅显示独立的 ￥49 / ¥ 49
        for s in norm_lines:
            m = re.fullmatch(r'[¥￥](\d{1,6}(?:\.\d{1,2})?)', compact(s))
            if m:
                try:
                    cents = round(float(m.group(1)) * 100)
                except ValueError:
                    continue
                if cents > 0:
                    out.append(['详情价', cents])
                    break
    return _dedupe_prices(out)


def _extract_sales_real(lines: list[str]) -> str:
    base = walk.extract_sales(lines)
    if base:
        return base
    for s in lines:
        m = REAL_SALES_RE.search(compact(_nfkc(s)))
        if m:
            return compact(m.group(0))
    return ''


def _raw_node_lines(node) -> list[str]:
    vals = [getattr(node, 'raw_text', '') or '', getattr(node, 'raw_desc', '') or '']
    return [v for v in vals if v and v.strip()]


def collect_detail_raw_evidence(ui: UI, intent: dict, card: walk.Card, shop: dict) -> dict:
    """在修剪/判定/分类/截断之前收集白名单商品原文证据。

    只保存商品标题/价格/销量/规格/优惠相关节点原文与 Intent 白名单参数；
    不保存完整 Intent、账号、Cookie、令牌、买家资料、收货信息或整屏内容。
    """
    def entry(node) -> dict:
        return {'raw_text': getattr(node, 'raw_text', node.text) or '',
                'raw_desc': getattr(node, 'raw_desc', node.desc) or '',
                'bounds': list(node.bounds) if node.bounds else None}

    title_nodes: list[dict] = []
    price_nodes: list[dict] = []
    sales_nodes: list[dict] = []
    spec_nodes: list[dict] = []
    discount_nodes: list[dict] = []
    review_nodes: list[dict] = []
    candidate_lines: list[str] = []
    seen_title: set[tuple] = set()
    intent_title = intent.get('title_decoded_once') or intent.get('title') or ''
    intent_norm = walk.norm_text(intent_title)
    card_norm = walk.norm_text(card.title)
    for n in ui.taobao:
        raws = _raw_node_lines(n)
        if not raws:
            continue
        joined = ' '.join(raws)
        stripped = ' '.join(x.strip() for x in raws)
        if (len(stripped) >= 4 and re.search(r'[\u4e00-\u9fffA-Za-z]', stripped)
                and not ITEMS_RE.search(_nfkc(stripped)) and not REAL_SALES_RE.search(stripped)
                and len(stripped) <= 500):
            sig = (raws[0], raws[1] if len(raws) > 1 else '', tuple(n.bounds or ()))
            cands = walk._title_candidates([stripped])
            stripped_norm = walk.norm_text(stripped)
            overlap = bool((intent_norm and (intent_norm in stripped_norm or stripped_norm in intent_norm))
                           or (card_norm and (card_norm in stripped_norm or stripped_norm in card_norm)))
            if (cands or overlap) and sig not in seen_title:
                seen_title.add(sig)
                title_nodes.append(entry(n))
                candidate_lines.extend(raws)
        if re.search(r'[¥￥]|优惠后|优惠前|补贴后|券后|到手价|立减|满\d+减|折扣|预计到手', joined):
            price_nodes.append(entry(n))
        if re.search(r'已售|全网热销|月销|已卖|销量|人付款', joined):
            sales_nodes.append(entry(n))
        if re.search(r'已选|选择规格|颜色|尺码|规格|型号|款式|版型|裤长|包规|加入购物车|领券购买|立即购买', joined):
            spec_nodes.append(entry(n))
        if re.search(r'优惠|立减|满\s*\d+\s*减|补贴|券|红包|淘金币|折扣|赠', joined):
            discount_nodes.append(entry(n))
        if REVIEW_ENTRY_RE.search(compact(stripped)):
            review_nodes.append(entry(n))
    return {
        'source': 'real_detail_xml_and_intent_whitelist',
        'collected_before_parse': True,
        'intent_whitelist': {
            'item_id': intent.get('item_id') or '',
            'title_raw': intent.get('title_raw') or '',
            'title_decoded_once': intent_title,
            'price': intent.get('price') or '',
            'sku_id': intent.get('sku_id') or '',
            'seller_id': intent.get('seller_id') or '',
        },
        'title_nodes_raw': title_nodes[:80],
        'title_candidates_raw': candidate_lines[:120],
        'price_nodes_raw': price_nodes[:120],
        'sales_nodes_raw': sales_nodes[:40],
        'spec_nodes_raw': spec_nodes[:80],
        'discount_nodes_raw': discount_nodes[:80],
        'review_entry_nodes_raw': review_nodes[:20],
        'note': '只含白名单商品字段原文；去除空白前原文保留；不保存完整 Intent/账号/凭据/整屏内容',
    }


def build_detail(ui: UI, card: walk.Card, shop: dict, intent: dict) -> dict:
    """把详情页 XML 与 Activity Intent 合成与 walk.parse_detail 相同结构的字典。"""
    check_blocked_ui(ui)
    raw_evidence = collect_detail_raw_evidence(ui, intent, card, shop)
    lines = ui.words()
    joined = ' '.join(lines)
    cands = [t for t in walk._title_candidates(lines) if walk.norm_text(t) != walk.norm_text(shop['name'])]
    intent_title = (intent.get('title_decoded_once') if intent.get('title_decoded_once') is not None
                    else (intent.get('title') or '')).strip()
    title_source = 'ui_title'
    title_ok = False
    if intent_title:
        title = intent_title
        title_source = 'intent_title'
        ui_match = next((t for t in cands
                         if walk._titles_match(t, intent_title) or walk.norm_text(intent_title) in walk.norm_text(t)), '')
        # 页面标题需与 Intent 标题一致（页面核对），且 Intent 标题需与列表卡标题一致（列表核对）
        title_ok = bool(ui_match) and walk._titles_match(card.title, intent_title)
    else:
        best, ratio = '', -1.0
        for t in cands:
            r = SequenceMatcher(None, walk.norm_text(card.title), walk.norm_text(t)).ratio()
            if walk._titles_match(card.title, t):
                r = max(r, 0.9)
            if r > ratio:
                best, ratio = t, r
        title = best or card.title
        title_source = 'ui_title' if best else 'card_title'
        title_ok = bool(best) and walk._titles_match(card.title, best)

    detail_ids = walk._extract_ids(joined)
    intent_id = intent.get('item_id') or ''
    id_mismatch = False
    if intent_id:
        item_id = intent_id
        if card.item_id and card.item_id != intent_id:
            id_mismatch = True
        if detail_ids and intent_id not in detail_ids:
            id_mismatch = True
    elif detail_ids:
        item_id = detail_ids[0]
        if card.item_id and card.item_id != item_id:
            id_mismatch = True
        if len(detail_ids) > 1:
            id_mismatch = True
    elif card.item_id:
        item_id = card.item_id
    else:
        item_id = ''
    id_status = '已识别' if item_id else '未识别'

    prices = _extract_prices_real(lines)
    sales = _extract_sales_real(lines)
    m = walk.ARTICLE_RE.search(joined)
    article_no = m.group(1).strip() if m else ''
    sku_options: list[str] = []
    for s in lines:
        t = s.strip()
        if re.match(r'^(?:已选|选择)\s*[:：]?\s*\S', t) and len(t) <= 80:
            if t not in sku_options:
                sku_options.append(t)
        elif re.match(r'^(?:颜色分类|尺码|规格|型号)\s*[:：]', t) and len(t) <= 60:
            if t not in sku_options:
                sku_options.append(t)
    discounts: list[str] = []
    for s in lines:
        t = s.strip()
        if t == title or len(t) > 50 or len(t) < 2:
            continue
        if re.search(r'确认领取|领取|开通|去开通|查看优惠|88VIP|一单回本|大额商品', t):
            continue
        if DISCOUNT_RE.search(t) and t not in discounts:
            discounts.append(t)
        if len(discounts) >= 8:
            break
    review_entry = _review_entry_from_words(lines)

    category = walk.classify_category(title)
    brand_state, brand_ev = walk.classify_brand(title, shop)
    if brand_state == 'unknown':
        alt_state, alt_ev = walk.classify_brand(card.title, shop)
        if alt_state != 'unknown':
            brand_state, brand_ev = alt_state, alt_ev

    issues: list[str] = []
    shop_name_ok = walk.name_in_ui(ui, shop['name'])
    seller = intent.get('seller_id') or ''
    seller_mismatch = False
    if seller and shop.get('seller_id'):
        if str(seller) == str(shop['seller_id']):
            shop_ok = True
            brand_ev = (brand_ev + '；' if brand_ev else '') + '详情链接卖家ID与店铺一致'
        else:
            shop_ok = False
            seller_mismatch = True
            issues.append('详情页卖家ID与所选店铺不一致')
    else:
        shop_ok = shop_name_ok
    if not shop_ok and not seller_mismatch:
        issues.append('详情页未见店铺全名或卖家ID证据')
    if not title_ok:
        issues.append('详情标题与列表不一致')
    if id_mismatch:
        issues.append('商品ID存在多个或与列表不一致')
    if id_status == '未识别':
        issues.append('商品ID未识别')
    if brand_state == 'other':
        state = walk.STATE_OTHER
        issues.append('详情命中其他品牌：' + brand_ev)
    else:
        if brand_state == 'unknown':
            if shop['slot'] == 0:
                brand_ev = '用户指定的官方旗舰店；标题未含品牌词'
            else:
                issues.append('疑似项：未识别目标品牌词')
        hard = (not shop_ok or not title_ok or id_mismatch
                or (brand_state == 'unknown' and shop['slot'] != 0))
        has_sale_price = any(p[0] not in ('优惠前', '优惠前起') for p in prices)
        if hard:
            state = walk.STATE_VERIFY
        elif not has_sale_price:
            state = walk.STATE_NO_PRICE
            issues.append('未读到价格（仅有优惠前价）' if prices else '详情页未读到价格')
        else:
            state = walk.STATE_PRICE
    return {
        'title': title, 'shop_verified': int(shop_ok), 'title_verified': int(title_ok),
        'item_id': item_id, 'id_status': id_status, 'prices': prices, 'sales': sales,
        'article_no': article_no, 'category': category, 'sku_options': sku_options,
        'discounts': discounts, 'review_entry': review_entry, 'brand_state': brand_state,
        'brand_evidence': brand_ev, 'state': state, 'note': '；'.join(issues),
        'raw_evidence': raw_evidence, 'title_source': title_source,
        'requested_fields': {'title', 'prices', 'sales', 'article_no', 'category', 'sku_options',
                             'discounts', 'review_entry'},
    }


def ensure_static_gallery(force: bool = False) -> bool:
    """详情页若在播放讲解视频，点“图集”切静态图，避免 uiautomator dump 等 idle 超时。"""
    try:
        res = capture_ocr()
        check_blocked_ocr(res)
        comp = [ln.compact() for ln in res.lines]
        tuji = next((ln for ln in res.lines
                     if '图集' in ln.compact() and ln.cy < 1700 and ln.cx > 450), None)
        if tuji is None:
            tuji = next((ln for ln in res.lines
                         if 1200 <= ln.cy <= 1650 and ln.cx > 650 and '集' in ln.compact()
                         and len(ln.compact()) <= 8), None)
        has_video = any(('视频' in c or '讲解' in c or '宝贝讲' in c) for c in comp)
        if tuji and (has_video or force):
            tap_xy(*tuji.center())
            human.pause(0.6, 1.1)
            return True
    except AccessBlocked:
        raise
    except ValueError:
        pass
    return False


def wait_detail_ui(timeout: float = 32.0) -> UI | None:
    """等详情页渲染出可读文字（出现详情标记或优惠文案），超时返回最后一次可读结果。"""
    deadline = time.time() + timeout
    last: UI | None = None
    ensure_static_gallery()
    dump_fails = 0
    while time.time() < deadline:
        try:
            info = act_info()
        except ValueError:
            info = {'short': ''}
        if info.get('short') != ACTIVITY_DETAIL:
            return last
        ui = dump_ui(tries=1)
        if ui is not None:
            check_blocked_ui(ui)
            words = ui.words()
            if words:
                last = ui
                joined = ' '.join(words)
                if any(m in joined for m in walk.DETAIL_MARKERS) or '优惠' in joined or '已售' in joined:
                    return ui
        else:
            # dump 超时多为视频/动画未 idle：切静态图集再试
            dump_fails += 1
            ensure_static_gallery(force=dump_fails >= 2)
        time.sleep(0.4)
    return last


def find_node_center(ui: UI, label: str, *, bottom_only: bool = False, top_max_y: int = 0):
    for n in ui.taobao:
        if not n.bounds:
            continue
        if not any(compact(x) == label for x in n.own_lines()):
            continue
        if bottom_only and n.bounds[1] < 1900:
            continue
        if top_max_y and n.bounds[1] > top_max_y:
            continue
        t = walk.safe_clickable(n) or n
        c = t.center() or n.center()
        if c:
            return c
    return None


def _review_entry_from_words(words: list[str]) -> str:
    for w in words:
        c = compact(w)
        if len(c) > 40:
            continue
        m = REVIEW_ENTRY_RE.search(c)
        if m:
            return m.group(0)
    return ''


def parse_reviews_ui(ui3: UI, max_reviews: int = 30) -> tuple[str, list[dict]]:
    """解析脱敏评价卡片：保留短评，记录位置/原字数/规则元数据，不按字数丢弃。"""
    entry = _review_entry_from_words(ui3.words())
    reviews: list[dict] = []
    seen: set[str] = set()
    position = 0
    for n in ui3.taobao:
        m = REVIEW_DESC_RE.match((n.desc or '').strip())
        if not m:
            continue
        text = m.group(1).strip()
        if not text:
            position += 1
            continue
        masked = walk.mask_text(text)
        if not masked or masked in seen:
            position += 1
            continue
        seen.add(masked)
        reviews.append({
            'text_masked': masked, 'spec': walk.mask_text(m.group(2).strip())[:120],
            'position': position, 'raw_len': len(text),
            'source_rule': 'review_card_desc; 页面可见有限卡片截取，短评不丢弃，仅按脱敏文本去重',
        })
        position += 1
        if len(reviews) >= max_reviews:
            break
    return entry, reviews


def capture_reviews_from_detail(ui: UI, shop: dict | None = None,
                                item_id: str = '') -> tuple[str, list[dict], UI | None]:
    """上滑出现锚点→点“评价”→解析评价数与脱敏评价卡片。返回 (entry, reviews, latest_ui)。"""
    if shop is not None:
        check_detail_context(shop, item_id)
    latest = ui
    anchor = None
    human.pause(1.2, 2.4)  # 看详情/评价前的自然停留
    for _ in range(2):
        swipe(540, 1850, 540, 750, 350)
        human.pause(1.0, 1.8)
        if shop is not None:
            check_detail_context(shop, item_id)
        ui2 = dump_ui(tries=2)
        if not ui2:
            continue
        latest = ui2
        for n in ui2.taobao:
            if n.clickable and compact(n.text) == '评价' and n.bounds and 180 <= n.bounds[1] <= 380:
                anchor = n.center()
                break
        if anchor:
            break
    if not anchor:
        return '', [], latest
    if shop is not None:
        check_detail_context(shop, item_id)
    tap_xy(*anchor)
    human.pause(1.3, 2.2)
    ui3 = dump_ui(tries=2) or latest
    check_blocked_ui(ui3)
    entry, reviews = parse_reviews_ui(ui3)
    return entry, reviews, ui3


# ---------------------------------------------------------------------------
# SKU 面板 OCR 解析
# ---------------------------------------------------------------------------

LETTER_SIZE_RE = re.compile(r'^(?:XXXS|XXS|XS|S|M|L|XL|XXL|XXXL|4XL|5XL|F|均码)$')
STYLE_HEADER_RE = re.compile(r'^(?:商品款式|款式分类|款式|规格|型号)\s*[（(]\s*\d+\s*[）)]')
SERIES_RE = re.compile(r'系列\s*[（(]\s*\d+\s*[）)]\s*$')


def _parse_style_rows(lines: list[OcrLine], style_hdr: int) -> list[str]:
    """解析“商品款式（N）”竖排样式面板：每行 款式名（版型）+ 标签 + 价格。"""
    rows: list[dict] = []
    for ln in sorted((n for n in lines if n.cy > style_hdr + 30 and n.cy < 2180), key=lambda n: (n.cy, n.x)):
        c = compact(ln.text)
        if not c or len(c) > 30 or ln.w < 20 or ln.h < 20:
            continue
        if re.search(r'根据您的购买|购买习惯|创建档案|尺码推荐|^[ABC][（(]高\d+重', c):
            break  # 款式列表之后是“尺码推荐/买家档案”，不再计入款式
        if SERIES_RE.search(c):
            rows.append({'cy': ln.cy, 'kind': 'series', 'text': c})
            continue
        if ITEMS_RE.search(c) or re.fullmatch(r'[¥￥\d.]+', c):
            continue
        if ln.cx >= 700:
            continue
        if c.startswith('〖') or c.startswith('【'):
            tag = c.strip('〖〗【】')
            if tag and rows and rows[-1]['kind'] == 'item' and abs(ln.cy - rows[-1]['cy']) <= 40:
                rows[-1]['tag'] = tag
            continue
        if SKU_NOISE_RE.search(c) or PROMO_RE.search(c) or BAD_TITLE_CHARS.search(c):
            continue
        if not re.search(r'[\u4e00-\u9fffA-Za-z]', c):
            continue
        # 同一行可能被 OCR 拆成多块（左片段 + （版型）片段），按 cy 合并、按 x 排序
        if rows and rows[-1]['kind'] == 'item' and abs(ln.cy - rows[-1]['cy']) <= 26 and ln.cx < 560:
            rows[-1]['parts'].append((ln.x, c))
            continue
        rows.append({'cy': ln.cy, 'kind': 'item', 'parts': [(ln.x, c)], 'tag': ''})
    out: list[str] = []
    for r in rows:
        if r['kind'] != 'item':
            continue
        name = ''.join(c for _, c in sorted(r['parts'], key=lambda p: p[0]))
        name = re.sub(r'^[^A-Za-z\u4e00-\u9fff]+', '', name)
        name = re.sub(r'^[一丨|]+(?=[\u4e00-\u9fff]{3,})', '', name)
        if '（' in name and not name.endswith('）'):
            name += '）'
        if len(name) < 2:
            continue
        opt = name + ('〖' + r['tag'] + '〗' if r['tag'] and r['tag'] not in name else '')
        if opt not in out:
            out.append(opt)
    return out


def parse_sku_screens(results: list[OcrResult], list_mode: bool = False,
                      style_mode: bool = False) -> list[str]:
    """从 SKU 面板 OCR 结果提取颜色/尺码/款式选项（去噪；列表模式按行读取）。"""
    colors: list[str] = []
    sizes: list[str] = []
    styles: list[str] = []
    for res in results:
        lines = [ln for ln in res.lines if ln.cy > 100]
        size_hdr = min((ln.y for ln in lines if ln.compact() == '尺码'), default=None)
        color_hdr = min((ln.y for ln in lines if ln.compact().startswith('颜色') and len(ln.compact()) <= 10),
                        default=None)
        style_hdr = min((ln.cy for ln in lines
                         if STYLE_HEADER_RE.match(ln.compact()) and len(ln.compact()) <= 16), default=None)
        if style_hdr is not None or style_mode:
            for opt in _parse_style_rows(lines, style_hdr if style_hdr is not None else 840):
                if opt not in styles:
                    styles.append(opt)
            continue
        screen_list = list_mode and any(ln.compact() == '大图' and ln.cx > 650 for ln in lines)
        for ln in lines:
            c = ln.compact()
            for m in SIZE_CODE_RE.finditer(c):
                code = m.group(1)
                if code not in sizes:
                    sizes.append(code)
            if size_hdr is not None and size_hdr + 40 <= ln.cy <= 2170:
                clean = c.replace(' ', '')
                if LETTER_SIZE_RE.fullmatch(clean):
                    if clean not in sizes:
                        sizes.append(clean)
                elif re.fullmatch(r'\d{2,3}(?:码)?', clean) and 20 <= int(clean.rstrip('码')) <= 60:
                    if clean not in sizes:
                        sizes.append(clean)
        if not screen_list and color_hdr is None:
            # 网格模式且“颜色”标题已滚出屏幕：顶部内容被固定头部裁切，OCR 噪声大，整屏跳过颜色
            continue
        color_lines: list[OcrLine] = []
        for ln in lines:
            c = compact(ln.text)
            if not c or ln.y < 850 or ln.cy > 2170:
                continue
            if size_hdr is not None and ln.cy >= size_hdr - 12:
                continue
            if color_hdr is not None and ln.cy <= color_hdr + 4:
                continue
            if SKU_NOISE_RE.search(c) or PROMO_RE.search(c):
                continue
            if re.search(r'人说|质感|很好|热卖榜|收藏第|加购|优惠|赠品|已买|推荐|热销|热钅肖|钅肖|近期热|购买习惯|低价', c):
                continue
            if SIZE_CODE_RE.search(c) or re.search(r'\d', c):
                continue
            if not re.search(r'[\u4e00-\u9fff]', c) or len(c) < 2 or len(c) > 22:
                continue
            if BAD_TITLE_CHARS.search(c):
                continue
            color_lines.append(ln)
        if screen_list:
            for ln in sorted(color_lines, key=lambda n: (n.cy, n.cx)):
                c = compact(ln.text)
                if '（' in c and not c.endswith('）'):
                    c += '）'
                if c not in colors:
                    colors.append(c)
        else:
            groups: list[dict] = []
            for ln in sorted(color_lines, key=lambda n: (n.cy, n.cx)):
                col = min(2, max(0, (ln.cx * 3) // 1080))
                placed = False
                for g in reversed(groups):
                    if g['col'] == col and 0 <= ln.cy - g['last_y'] <= 78:
                        g['parts'].append(ln.compact())
                        g['last_y'] = ln.cy
                        placed = True
                        break
                if not placed:
                    groups.append({'col': col, 'y0': ln.cy, 'last_y': ln.cy, 'parts': [ln.compact()]})
            for g in sorted(groups, key=lambda x: (x['y0'], x['col'])):
                s = ''.join(g['parts'])
                if s.startswith('（') or s.startswith('('):
                    continue
                if '（' in s and not s.endswith('）'):
                    s += '）'
                if s not in colors and len(s) >= 3:
                    colors.append(s)
    return (['颜色：' + c for c in colors[:40]] + ['尺码：' + s for s in sizes[:40]]
            + ['款式：' + s for s in styles[:60]])


SPEC_ENTRY_RE = re.compile(
    r'^(?:选择规格|选择颜色|选择尺码|选择款式|选择分类|选择型号|选择参数|'
    r'已选.{0,40})$')
# 真机校准：详情页图集下方的“尺码/款式1,可选”是媒体标签，不是规格入口；
# 裸“尺码/颜色/款式”也可能是参数表/尺码表，禁止当作无写入规格入口点击。
# Owner 确认：详情页底部“加入购物车”在未选规格时会先弹出 SKU 面板（不直接加购）；
# 因此仅将其作为无明确“选择规格/已选”入口时的兜底开面板入口，面板内的确认加购绝不点击。
CART_PANEL_ENTRY_RE = re.compile(r'^加入购物车$')
FORBIDDEN_ENTRY_RE = re.compile(r'领券购买|立即购买|立即领券|领券|购买|结算|提交订单|确认订单|去结算|下单|支付|确认|可选|已选中')


def find_spec_entry(ui: UI) -> tuple[tuple[int, int] | None, str]:
    """定位规格入口：优先明确“选择规格/已选”，其次详情页“加入购物车”开面板；绝不返回领券/购买/结算/确认。"""
    best = None
    cart_best = None
    for n in ui.taobao:
        lines = [compact(x) for x in n.own_lines() if compact(x)]
        for line in lines:
            if len(line) > 40:
                continue
            if CART_PANEL_ENTRY_RE.match(line):
                t = walk.safe_clickable(n) or n
                c = t.center() or n.center()
                if c and cart_best is None:
                    cart_best = (0, c, line)
                continue
            if FORBIDDEN_ENTRY_RE.search(line):
                continue
            if SPEC_ENTRY_RE.match(line):
                t = walk.safe_clickable(n) or n
                c = t.center() or n.center()
                if c:
                    score = 3 if line.startswith(('选择规格', '选择颜色', '选择尺码')) else (
                        2 if line.startswith('已选') else 1)
                    if best is None or score > best[0]:
                        best = (score, c, line)
    if best:
        return best[1], best[2]
    if cart_best:
        return cart_best[1], cart_best[2]
    return None, ''


def check_detail_context(shop: dict | None = None, item_id: str = '') -> dict:
    """任何规格/评价动作前核对页面身份；失去页面上下文立即停，不误触。"""
    info = act_info()
    short = info.get('short', '')
    if is_verify_activity(short):
        raise AccessBlocked('安全验证页面：' + short)
    if short != ACTIVITY_DETAIL:
        raise ValueError('当前不在商品详情页（' + (short or '未知') + '），停止规格/评价采集')
    intent = parse_detail_intent(info.get('intent', ''))
    if item_id and intent.get('item_id') and intent['item_id'] != item_id:
        raise ValueError('详情页商品ID与当前任务不一致，停止采集')
    if shop and intent.get('seller_id') and shop.get('seller_id') and \
            str(intent['seller_id']) != str(shop['seller_id']):
        raise ValueError('详情页卖家ID与所选店铺不一致，停止采集')
    return intent


PANEL_DIM_HEADER_RE = re.compile(
    r'^(?P<name>颜色(?:分类)?|尺码|商品款式|款式分类|款式|版型|裤长|规格|型号|套装|包规)\s*[（(]\s*\d+\s*[）)]?$|'
    r'^(?P<name2>颜色分类|颜色|尺码|商品款式|款式|版型|裤长|规格|型号|套装|包规)$')


def _dim_name(raw: str) -> str:
    name = re.sub(r'[（(]\s*\d+\s*[）)]', '', raw or '').strip()
    return '颜色' if name in ('颜色分类', '颜色') else ('款式' if name in ('商品款式', '款式分类', '款式') else name)


def parse_panel_dimensions_ocr(res: OcrResult) -> list[dict]:
    """OCR 规格面板保守解析：只取标题、选项原文与坐标，不猜测选中/可售数。"""
    lines = sorted((ln for ln in res.lines if ln.cy > 100), key=lambda n: (n.cy, n.x))
    headers: list[tuple[int, str, OcrLine]] = []
    for ln in lines:
        c = ln.compact()
        if len(c) <= 16:
            m = PANEL_DIM_HEADER_RE.match(c)
            if m:
                name = _dim_name(m.group('name') or m.group('name2') or c)
                headers.append((ln.cy, name, ln))
    dims: list[dict] = []
    for i, (hy, name, hln) in enumerate(headers):
        next_y = headers[i + 1][0] if i + 1 < len(headers) else min(2180, hy + 1100)
        options: list[dict] = []
        seen: set[str] = set()
        last_opt: dict | None = None
        for ln in lines:
            if not (hy + 20 <= ln.cy < next_y):
                continue
            c = compact(ln.text)
            if not c or len(c) > 30 or ln.w < 12 or ln.h < 14:
                continue
            if ITEMS_RE.search(_nfkc(c)) or re.fullmatch(r'[¥￥\d.]+', c):
                continue
            if SKU_NOISE_RE.search(c) or PROMO_RE.search(c) or BAD_TITLE_CHARS.search(c):
                continue
            if re.search(r'根据您的购买|购买习惯|创建档案|尺码推荐|推荐\s*\d|买家尺码|列表|大图|切换|关闭|确定|取消|已选', c):
                continue
            # 同一选项换行（常见于括号版型/说明续行）：仅把紧邻的“（…”续行并入上一项；
            # 同一行并排的色/码选项各自独立，不把相邻选项拼成一个。
            if c.startswith(('（', '(')) and last_opt is not None and ln.cy - last_opt['_cy'] <= 90:
                merged = last_opt['label'] + c
                if merged not in seen:
                    seen.discard(last_opt['label'])
                    seen.add(merged)
                    last_opt['label'] = merged
                continue
            if c in seen:
                continue
            seen.add(c)
            opt = {'label': c, 'enabled': True, 'state': '未知选中态（OCR）',
                   'attr_id': '', 'center': [int(ln.cx), int(ln.cy)], '_cy': ln.cy}
            options.append(opt)
            last_opt = opt
        for opt in options:
            opt.pop('_cy', None)
            if '（' in opt['label'] and not opt['label'].endswith('）'):
                opt['label'] += '）'
        if options:
            dims.append({'name': name, 'options': options, 'header_y': hy})
    return dims


PANEL_LIST_HEADER_RE = re.compile(
    r'^(?P<name>颜色(?:分类)?|尺码|款式(?:分类)?|版型|裤长|规格|型号|套装|包规)'
    r'(?:\s*[（(]\s*(?P<count>\d+)\s*[）)])?$')
PANEL_SIZE_OPTION_RE = re.compile(r'^(?P<code>\d{2,3}/\d{2,3}[A-Za-z]?)(?P<rest>.*)$')
PANEL_OPTION_NOISE_RE = re.compile(
    r'^(?:缺货|到货提醒|列表|大图|全选|加入购物车|找相似|确定|关闭|创建档案>?|'
    r'90[%％].*|.*买家认为.*|.*购买习惯.*|.*概览.*|.*区别.*|.*速览.*|.*人加购.*|.*人已买.*|'
    r'.*榜单.*|.*好评榜.*|.*收藏.*|.*购买.*|.*推荐.*)$')


def _open_panel_image(png: bytes | None):
    if not png:
        return None
    try:
        from io import BytesIO
        from PIL import Image
        return Image.open(BytesIO(png)).convert('RGB')
    except Exception:
        return None


def _bbox_pixel_class(image, bbox: tuple[int, int, int, int] | None) -> dict:
    """仅用本地截图判断选中橙色高亮/缺货灰显，不保存截图。"""
    out = {'selected': False, 'enabled': True, 'orange': 0.0, 'dark': 0.0, 'gray': 0.0}
    if image is None or not bbox:
        return out
    x1, y1, x2, y2 = [int(v) for v in bbox]
    x1 = max(0, x1)
    y1 = max(0, y1)
    x2 = min(image.width, x2)
    y2 = min(image.height, y2)
    if x2 <= x1 or y2 <= y1:
        return out
    crop = image.crop((x1, y1, x2, y2))
    getter = getattr(crop, 'get_flattened_data', None)
    px = list(getter() if callable(getter) else crop.getdata())
    n = len(px) or 1
    orange = dark = gray = 0
    for r, g, b in px:
        if r > 180 and 50 <= g <= 190 and b < 130 and r - b > 80:
            orange += 1
        if r < 120 and g < 120 and b < 120:
            dark += 1
        if abs(r - g) < 15 and abs(g - b) < 15 and 100 <= r < 225:
            gray += 1
    out.update(orange=orange / n, dark=dark / n, gray=gray / n)
    out['selected'] = out['orange'] >= 0.015
    out['enabled'] = not (out['dark'] < 0.035 and out['gray'] >= 0.08 and out['orange'] < 0.015)
    return out


def _panel_quantity_one(png: bytes | None, width: int = 1080, height: int = 2400) -> int | None:
    """识别数量控件中的 1（Windows OCR 会漏掉孤立数字，改用像素字形轮廓核对）。"""
    image = _open_panel_image(png)
    if image is None:
        return None
    w = width or image.width or 1080
    h = height or image.height or 2400
    sx, sy = image.width / w, image.height / h
    box = (int(330 * sx), int(640 * sy), int(500 * sx), int(830 * sy))
    crop = image.crop(box)
    getter = getattr(crop, 'get_flattened_data', None)
    px = list(getter() if callable(getter) else crop.getdata())
    cw, ch = crop.size
    xs = []
    ys = []
    cnt = 0
    for idx, (r, g, b) in enumerate(px):
        if r < 110 and g < 110 and b < 110:
            cnt += 1
            x = idx % cw
            y = idx // cw
            xs.append(x)
            ys.append(y)
    if cnt < 20 or not xs:
        return None
    bw = max(xs) - min(xs) + 1
    bh = max(ys) - min(ys) + 1
    # 数字 1 为单竖画（窄而高）；排除 + 号/文字行
    if 20 <= bh <= 130 and bw <= max(12, int(bh * 0.55)) and cnt >= max(20, int(bw * bh * 0.15)):
        return 1
    return None


def parse_panel_list_ocr(res: OcrResult, current_dim: str = '') -> dict:
    """解析新版 SKU 底部弹层（列表/大图紧凑行）当前屏。

    返回 {'events': [...], 'current_dim': str}；event 为 header 或 option。
    只依赖当前屏 OCR + 本地截图像素判定选中/灰显，不读取个人内容。
    """
    image = _open_panel_image(getattr(res, 'image_png', b''))
    current = current_dim or ''
    lines = []
    for ln in res.lines or []:
        if not (800 <= ln.cy <= 2180):
            continue
        c = compact(ln.text)
        if c and ln.h >= 18 and ln.w >= 20:
            lines.append((ln, c))
    rows: list[dict] = []
    for ln, c in sorted(lines, key=lambda z: (z[0].cy, z[0].x)):
        placed = False
        for row in rows:
            if abs(row['y'] - ln.cy) <= 20:
                row['lines'].append(ln)
                row['y'] = min(row['y'], ln.cy)
                placed = True
                break
        if not placed:
            rows.append({'y': ln.cy, 'lines': [ln]})
    rows.sort(key=lambda r: r['y'])
    events: list[dict] = []
    for row in rows:
        row_lines = sorted(row['lines'], key=lambda n: n.x)
        segs: list[tuple[int, list]] = [(0, []), (1, [])]
        for ln in row_lines:
            col = 1 if ln.x >= 540 else 0
            segs[col][1].append(ln)
        for col, seg_lines in segs:
            if not seg_lines:
                continue
            seg_lines.sort(key=lambda n: n.x)
            raw = ''.join(compact(n.text) for n in seg_lines)
            if not raw:
                continue
            raw = raw.strip()
            hm = PANEL_LIST_HEADER_RE.match(raw)
            if hm and len(raw) <= 18:
                name = hm.group('name')
                if name == '颜色分类':
                    name = '颜色'
                if name.startswith('款式'):
                    name = '款式'
                current = name
                events.append({'kind': 'header', 'dim': name,
                               'count': int(hm.group('count')) if hm.group('count') else None,
                               'y': row['y']})
                continue
            if PANEL_OPTION_NOISE_RE.match(raw) or raw in ('宝贝', '评价', '详情', '推荐'):
                continue
            if '列表' in raw or '大图' in raw:
                continue
            sm = PANEL_SIZE_OPTION_RE.match(raw)
            if sm:
                dim = '尺码'
                label = sm.group('code')
                raw_label = raw
            else:
                if current == '尺码':
                    # 尺码区间内的说明/标签行，非选项
                    continue
                if not re.search(r'[\u4e00-\u9fffA-Za-z]', raw):
                    continue
                if len(raw) > 36:
                    continue
                dim = current or '颜色'
                label = raw
                if '（' in label and not label.endswith('）'):
                    label += '）'
                raw_label = raw
            x1 = min(n.x for n in seg_lines)
            y1 = min(n.y for n in seg_lines)
            x2 = max(n.x2 for n in seg_lines)
            y2 = max(n.y2 for n in seg_lines)
            bbox = (x1, y1, x2, y2)
            cls = _bbox_pixel_class(image, bbox)
            enabled = bool(cls['enabled'])
            events.append({
                'kind': 'option', 'dim': dim, 'label': label, 'raw_label': raw_label,
                'enabled': enabled, 'state': '可选' if enabled else '灰显禁选',
                'selected': bool(cls['selected']), 'bbox': bbox,
                'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
            })
    return {'events': events, 'current_dim': current}


def _panel_price_header(res: OcrResult) -> dict:
    """解析底部弹层固定头部：主价/参考价/库存/数量/优惠条件/底部按钮。

    Owner 确认：规格选项右上角“缺货”仍可点选；选中颜色+尺码后，若底部操作区从
    “加入购物车”变为两个按钮“加入购物车”“找相似”，即判定该 SKU 组合缺货。
    """
    lines = res.lines or []
    price_lines = []
    stock_lines = []
    promo_lines = []
    action_lines = []
    for ln in lines:
        c = compact(ln.text)
        if not c:
            continue
        if 450 <= ln.cy <= 700 and re.search(r'优惠后|补贴后|券后|到手|活动|预估|优惠前|¥|￥', c):
            price_lines.append(c)
        if 700 <= ln.cy <= 825 and re.search(r'有货|无货|到货提醒|限购|缺货', c):
            stock_lines.append(c)
        if 450 <= ln.cy <= 825 and re.search(r'立减|满\s*\d+\s*减|优惠券|补贴|折扣|淘金币|红包', c):
            promo_lines.append(c)
        if ln.cy >= 2110 and re.search(r'加入购物车|找相似|领券购买|立即购买|结算|确定|关闭', c):
            action_lines.append(c)
        elif ln.cy >= 2110 and re.search(r'找相似', c):
            action_lines.append(c)
    prices = _extract_prices_real(price_lines)
    nonref = [p for p in prices if p[0] not in ('优惠前', '优惠前起')]
    if not nonref:
        nonref = [p for p in prices if p[0] == '详情价']
    price_label = nonref[0][0] if nonref else ''
    price_cents = nonref[0][1] if nonref else None
    price_text = ' '.join(compact(x) for x in price_lines)[:200]
    distinct_vals = {(p[0], p[1]) for p in nonref}
    action_text = '；'.join(action_lines)[:160]
    has_similar = any('找相似' in c for c in action_lines)
    nodata = (any(('无货' in c or '到货提醒' in c) for c in stock_lines)
              or has_similar or (not nonref and '预估' in price_text))
    if nodata:
        price_label = ''
        price_cents = None
    starting = bool(price_label and (price_label.endswith('起') or re.search(r'起\s*$', price_text)))
    price_range = bool(re.search(r'[¥￥]\s*[\d.]+.*?(?:至|[-~～—]).*?[¥￥]?\s*[\d.]+', price_text))
    qty = None
    mq = re.search(r'数量\s*[:：]?\s*(\d+)(?!\d)', ' '.join(compact(ln.text) for ln in lines))
    if mq:
        qty = int(mq.group(1))
    if qty is None:
        qty = _panel_quantity_one(getattr(res, 'image_png', b''), res.width, res.height)
    return {
        'prices': prices, 'price_label': price_label, 'price_cents': price_cents,
        'price_text': price_text, 'price_starting': starting, 'price_range': price_range,
        'price_conflict': len(distinct_vals) > 1, 'quantity': qty,
        'quantity_text': ('数量 ' + str(qty)) if qty is not None else '数量控件未识别',
        'stock_text': '；'.join(stock_lines)[:120], 'action_text': action_text,
        'has_similar': has_similar, 'nodata': nodata,
        'discount_condition': '；'.join(promo_lines)[:200],
        'main_price_present': bool(price_lines) and not nodata,
        'out_of_stock': nodata,
    }


class OcrSkuPanelAdapter:
    """真机 OCR 适配器（新版淘宝 SKU 底部弹层）。

    Owner 确认：详情页“加入购物车”仅弹出 SKU 面板时可在无“选择规格/已选”时作为开面板兜底；
    面板内只点击可用规格项，绝不点击底部“加入购物车/找相似/领券购买/结算”等按钮。
    灰显/缺货规格不点击；选中态通过本地截图像素识别，不保存截图，不把像素状态伪装为界面文字“已选”。
    """

    prefer_reverse_last_options = True
    # 真机面板：灰显/“缺货”角标选项仍可点选；选中颜色+尺码后按底部“加入购物车/找相似”判断缺货
    attempt_all_spec_options = True

    def __init__(self, detail_ui: UI, shop: dict, item_id: str = '', entry: tuple[int, int] | None = None,
                 entry_label: str = '', max_screens: int = 14):
        self.detail_ui = detail_ui
        self.shop = shop
        self.item_id = item_id
        self.entry = entry
        self.entry_label = entry_label
        self.max_screens = max(14, int(max_screens or 14))
        self._opened = False
        self._res: OcrResult | None = None
        self._dims: list = []          # 兼容旧测试：dict 形式维度
        self._canonical_dims: list = []  # SpecDimension（顺序=面板出现顺序）
        self._canonical_order: list[str] = []
        self._expected_counts: dict[str, int] = {}
        self._spec_dims: list = []     # 当前上下文维度与状态
        self._active: dict[str, str] = {}
        self._needs_refresh = True
        self._stale_remaining = 0
        self._list_mode = False
        self._scan_screens = 0
        self._scan_refine_used = False
        self._scan_problem = ''
        self._last_light_problem: list[str] = []

    # ------------------------------------------------------------------ 基础
    def _capture(self) -> OcrResult:
        res = capture_ocr()
        check_blocked_ocr(res)
        self._res = res
        return res

    @staticmethod
    def _panel_visible(res: OcrResult) -> bool:
        joined = _ocr_text(res)
        if re.search(r'(?:颜色(?:分类)?|尺码|款式(?:分类)?|版型|裤长|规格|型号|套装|包规)\s*[（(]\s*\d+', joined):
            return True
        for ln in res.lines or []:
            c = compact(ln.text)
            if ('列表' in c or '大图' in c) and ln.cx > 650 and 760 <= ln.cy <= 1080:
                return True
        return bool(re.search(r'店铺优惠后|优惠前|预估', joined)) and bool(
            re.search(r'颜色|尺码|款式|找相似', joined))

    def _scroll_to_top(self, res: OcrResult | None = None) -> OcrResult:
        res = res or self._res or self._capture()
        prev_sig = None
        for _ in range(9):
            joined = _ocr_text(res)
            if re.search(r'颜色(?:分类)?\s*[（(]\s*\d+', joined):
                return res
            sig = res.signature()
            if prev_sig is not None and sig == prev_sig:
                return res
            prev_sig = sig
            human.pause(0.18, 0.4)
            swipe(540, 950, 540, 1900, 420)
            human.pause(0.55, 0.95)
            res = self._capture()
        return res

    def _switch_to_list_mode(self, res: OcrResult | None = None) -> OcrResult:
        res = res or self._res or self._capture()
        joined = _ocr_text(res)
        if '大图' in joined and '列表' not in joined:
            self._list_mode = True
            return res
        toggle = None
        for ln in list(res.lines or []) + panel_ocr.panel_ocr_lines(res, 'normal'):
            c = compact(ln.text)
            if '列表' in c and ln.cx > 650 and 730 <= ln.cy <= 1080:
                toggle = ln
                break
        if toggle is not None:
            tap_xy(*toggle.center())
            human.pause(0.85, 1.35)
            res = self._capture()
        self._list_mode = bool('大图' in _ocr_text(res))
        return res

    def open_spec_panel(self) -> bool:
        if self._opened:
            return True
        if self.entry is None:
            return False
        check_detail_context(self.shop, self.item_id)
        tap_xy(*self.entry)
        human.pause(1.15, 1.85)
        res = self._capture()
        if not self._panel_visible(res):
            return False
        self._opened = True
        res = self._scroll_to_top(res)
        res = self._switch_to_list_mode(res)
        res = self._scroll_to_top(res)
        self._res = res
        self._needs_refresh = True
        return True

    def wait_refresh(self, timeout: float = 5.0) -> None:
        human.pause(0.12, 0.26)

    # ------------------------------------------------------------------ 匹配
    @staticmethod
    def _match_canonical(dim, parsed_label: str, *, min_ratio: float = 0.80) -> str | None:
        import sku_capture
        from difflib import SequenceMatcher
        n = sku_capture._norm_label(parsed_label)
        if not n:
            return None
        labels = [o.label for o in dim.options]
        normed = [(sku_capture._norm_label(x), x) for x in labels]
        for nn, lab in normed:
            if nn == n:
                return lab
        # 尺码编码必须精确匹配，避免 170/80B 与 170/86B 等相邻尺码误并
        if dim.name == '尺码' or re.fullmatch(r'\d{2,3}/\d{2,3}[a-z]?', n):
            return None
        scored = sorted(((SequenceMatcher(None, n, nn).ratio(), lab) for nn, lab in normed), reverse=True)
        if scored and scored[0][0] >= min_ratio:
            if len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.06:
                return scored[0][1]
        if len(n) >= 3:
            pref = [lab for nn, lab in normed if nn.startswith(n)]
            if len(pref) == 1:
                return pref[0]
        return None

    def _match_dim_label(self, dim_name: str, parsed_label: str) -> str | None:
        for d in self._canonical_dims:
            if d.name == dim_name:
                return self._match_canonical(d, parsed_label)
        return None

    def _resolve_canonical_target(self, dim: str, value: str) -> str:
        for d in self._canonical_dims:
            if d.name == dim:
                m = self._match_canonical(d, value)
                if m:
                    return m
                return value
        return value

    # ------------------------------------------------------------------ 屏幕轻解析
    def _visible_cells(self, res: OcrResult) -> list[dict]:
        """只对已有整屏 OCR 文本做行/列匹配（不额外 OCR），用于定位与回显更新。"""
        import sku_capture
        image = panel_ocr._open_image(getattr(res, 'image_png', b''))
        raw_lines = res.lines or []
        badge_lines = [ln for ln in raw_lines
                       if ('缺货' in compact(ln.text) or '到货提醒' in compact(ln.text))]
        rows = panel_ocr.parse_cells(raw_lines, source='full')
        out: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            row_cols = list((row.get('cells') or {}).keys())
            for col, cell in (row.get('cells') or {}).items():
                for d in self._canonical_dims:
                    parsed = panel_ocr.clean_option_label(cell.raw, d.name)
                    if not parsed:
                        continue
                    label, raw_label = parsed
                    match = self._match_canonical(d, label)
                    if not match:
                        continue
                    key = (d.name, match)
                    if key in seen:
                        continue
                    seen.add(key)
                    x1, y1, x2, y2 = cell.bbox
                    cy = (y1 + y2) // 2
                    if not (925 <= cy <= 2120):
                        continue
                    cls = panel_ocr._bbox_pixel_class(image, cell.bbox)
                    raw_c = compact(cell.raw)
                    badge = ('缺货' in raw_c or '到货提醒' in raw_c)
                    if not badge and badge_lines:
                        for bl in badge_lines:
                            if abs(bl.cy - cy) > 62:
                                continue
                            if len(row_cols) <= 1 or ((bl.cx < 540) == (col == 0)):
                                badge = True
                                break
                    out.append({
                        'dim': d.name, 'label': match, 'raw_label': raw_label,
                        'center': ((x1 + x2) // 2, cy), 'bbox': cell.bbox,
                        'enabled': bool(cls['enabled']), 'selected': bool(cls['selected']),
                        'stockout_badge': bool(badge), 'pixels': cls,
                    })
                    break
        return out

    def _enhanced_cells(self, res: OcrResult) -> list[dict]:
        """多路增强 OCR 兜底定位灰显/缺货角标选项（仅在快路径漏项或复核时使用）。"""
        try:
            parsed = panel_ocr.parse_screen(res, current_dim='', refine=False)
        except Exception:
            return []
        dim_names = {d.name for d in self._canonical_dims}
        out: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for ev in parsed.get('events') or []:
            if ev.get('kind') != 'option':
                continue
            dim = str(ev.get('dim') or '')
            label = str(ev.get('label') or '')
            match = None
            target_dim = None
            if dim in dim_names:
                m = self._match_dim_label(dim, label)
                if m:
                    match, target_dim = m, dim
            if match is None:
                cands = []
                for d in self._canonical_dims:
                    m = self._match_canonical(d, label)
                    if m:
                        cands.append((d.name, m))
                if len(cands) == 1:
                    target_dim, match = cands[0]
            if match is None or target_dim is None:
                continue
            key = (target_dim, match)
            if key in seen:
                continue
            seen.add(key)
            selected = bool(ev.get('selected', False))
            enabled = bool(ev.get('enabled', True)) or selected
            badge = bool(ev.get('stockout_badge', False))
            out.append({
                'dim': target_dim, 'label': match, 'raw_label': ev.get('raw_label') or label,
                'center': tuple(ev.get('center') or (0, 0)),
                'bbox': tuple(ev.get('bbox') or (0, 0, 0, 0)),
                'enabled': enabled, 'selected': selected,
                'stockout_badge': badge, 'pixels': ev.get('pixels') or {},
            })
        return out

    def _update_active_from_screen(self, res: OcrResult) -> None:
        try:
            cells = self._visible_cells(res)
        except Exception:
            return
        for ev in cells:
            dim, label = ev['dim'], ev['label']
            if ev.get('selected'):
                self._active[dim] = label
            elif self._active.get(dim) == label:
                # 当前选项在屏且已不是高亮态：清除旧回显，避免沿用过期选中状态
                self._active.pop(dim, None)

    # ------------------------------------------------------------------ 全量扫描
    def _scan_raw(self, refine: bool) -> tuple[list[dict], dict, OcrResult, int]:
        res = self._scroll_to_top(self._res or self._capture())
        res = self._switch_to_list_mode(res)
        res = self._scroll_to_top(res)
        current_dim = ''
        raw_events: list[dict] = []
        expected: dict[str, int] = {}
        prev_sig = None
        empty_run = 0
        screens = 0
        for i in range(self.max_screens):
            parsed = panel_ocr.parse_screen(res, current_dim=current_dim, refine=refine)
            screens += 1
            current_dim = parsed.get('current_dim') or current_dim
            for ev in parsed.get('events') or []:
                ev = dict(ev)
                ev['screen'] = i
                if ev.get('kind') == 'header':
                    if ev.get('count') and ev.get('dim'):
                        expected[ev['dim']] = int(ev['count'])
                else:
                    raw_events.append(ev)
            if parsed.get('current_dim'):
                current_dim = parsed['current_dim']
            sig = tuple((ev.get('dim'), ev.get('label'), bool(ev.get('enabled')), bool(ev.get('selected')))
                        for ev in (parsed.get('events') or []) if ev.get('kind') == 'option')
            if not sig:
                empty_run += 1
            else:
                empty_run = 0
            if prev_sig is not None and sig == prev_sig:
                break
            if empty_run >= 2:
                break
            prev_sig = sig
            human.pause(0.16, 0.36)
            swipe(540, 1880, 540, 930, 430)
            human.pause(0.55, 0.95)
            res = self._capture()
        return raw_events, expected, res, screens

    @staticmethod
    def _clone_dims(dims, active: dict[str, str] | None = None) -> list:
        import sku_capture
        out = []
        for d in dims:
            opts = []
            for o in d.options:
                opts.append(sku_capture.SpecOption(
                    label=o.label, enabled=o.enabled, state=o.state, attr_id=o.attr_id,
                    selected=(active or {}).get(d.name) == o.label,
                    raw_label=getattr(o, 'raw_label', '') or o.label,
                    stockout_badge=bool(getattr(o, 'stockout_badge', False))))
            out.append(sku_capture.SpecDimension(name=d.name, options=opts, attr_id=d.attr_id))
        return out

    def _build_canonical(self, raw_events: list[dict], expected: dict[str, int]):
        import sku_capture
        import panel_ocr
        order: list[str] = []
        buckets: dict[str, list[dict]] = {}
        problems: list[str] = []
        known_dims = set(panel_ocr.KNOWN_DIM_NAMES)
        for ev in raw_events:
            dim = str(ev.get('dim') or '')
            label = str(ev.get('label') or '')
            if not label:
                continue
            if dim not in known_dims:
                msg = f'未确认规格维度：{dim or "空"}（不采信）'
                if msg not in problems:
                    problems.append(msg)
                continue
            if not panel_ocr.is_plausible_option_label(dim, label):
                msg = f'疑似OCR变形/非法选项：{dim}={label[:20]}'
                if msg not in problems:
                    problems.append(msg)
                continue
            if dim not in buckets:
                order.append(dim); buckets[dim] = []
            bucket = buckets[dim]
            matched = None
            n = sku_capture._norm_label(label)
            for rec in bucket:
                if sku_capture._norm_label(rec['label']) == n:
                    matched = rec; break
            if matched is None and bucket:
                # 不再静默模糊合并 OCR 变形；疑似形近/前缀变体只记录问题，不采信为选项
                variant = None
                for rec in bucket:
                    rn = sku_capture._norm_label(rec['label'])
                    if (SequenceMatcher(None, n, rn).ratio() >= 0.86
                            or (len(n) >= 3 and (n.startswith(rn) or rn.startswith(n)))):
                        variant = rec
                        break
                if variant is not None:
                    msg = f'疑似OCR变形/冲突选项：{dim}={label[:20]}（近似已有 {variant["label"][:20]}）'
                    if msg not in problems:
                        problems.append(msg)
                    continue
            if matched is None:
                matched = {'label': label, 'raw_label': ev.get('raw_label') or label,
                           'enabled': [], 'selected': [], 'badge': []}
                bucket.append(matched)
            matched['enabled'].append(bool(ev.get('enabled', True)))
            matched['selected'].append(bool(ev.get('selected', False)))
            matched.setdefault('badge', []).append(bool(ev.get('stockout_badge', False)))
        dims = []
        active: dict[str, str] = {}
        for dim in order:
            opts = []
            for rec in buckets[dim]:
                sel = any(rec['selected'])
                enabled = any(rec['enabled']) or sel
                badge = any(rec.get('badge') or [])
                state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
                opts.append(sku_capture.SpecOption(
                    label=rec['label'], enabled=enabled, state=state, attr_id='',
                    selected=sel, raw_label=rec.get('raw_label') or rec['label'],
                    stockout_badge=badge))
            dims.append(sku_capture.SpecDimension(name=dim, options=opts, attr_id=''))
            sel_labels = [o.label for o in opts if o.selected]
            if len(sel_labels) == 1:
                active[dim] = sel_labels[0]
            elif len(sel_labels) > 1:
                problems.append(f'{dim} 同时识别到多个高亮选中：{sel_labels[:3]}')
        for dim, exp in (expected or {}).items():
            got = len(buckets.get(dim, []))
            if exp and got != exp:
                problems.append(f'{dim} 标题计数 {exp} 与实际读取 {got} 不一致')
        if not dims:
            problems.append('未读取到规格维度')
        return dims, active, problems

    def _apply_light_events(self, raw_events: list[dict]):
        import sku_capture
        stats: dict[str, dict[str, dict]] = {
            d.name: {o.label: {'enabled': [], 'selected': [], 'badge': []} for o in d.options}
            for d in self._canonical_dims}
        unmatched: list[str] = []
        for ev in raw_events:
            label = str(ev.get('label') or '')
            if not label:
                continue
            dim = str(ev.get('dim') or '')
            match = None
            target_dim = None
            if dim in stats:
                m = self._match_dim_label(dim, label)
                if m:
                    match, target_dim = m, dim
            if match is None:
                # 标题被 OCR 漏读时，按各维度标签尝试唯一匹配
                cands = []
                for d in self._canonical_dims:
                    m = self._match_canonical(d, label)
                    if m:
                        cands.append((d.name, m))
                if len(cands) == 1:
                    target_dim, match = cands[0]
            if match is None or target_dim is None:
                unmatched.append(f'{dim}:{label}')
                continue
            stats[target_dim][match]['enabled'].append(bool(ev.get('enabled', True)))
            stats[target_dim][match]['selected'].append(bool(ev.get('selected', False)))
            stats[target_dim][match]['badge'].append(bool(ev.get('stockout_badge', False)))
        dims = []
        active: dict[str, str] = {}
        missing: list[str] = []
        for d in self._canonical_dims:
            opts = []
            for o in d.options:
                rec = stats[d.name].get(o.label)
                if not rec or not rec['enabled']:
                    missing.append(f'{d.name}={o.label}')
                    opts.append(sku_capture.SpecOption(
                        label=o.label, enabled=False, state='未知', attr_id='',
                        selected=False, raw_label=getattr(o, 'raw_label', '') or o.label,
                        stockout_badge=bool(getattr(o, 'stockout_badge', False))))
                    continue
                sel = any(rec['selected'])
                en_list = rec['enabled']
                true_n = sum(1 for x in en_list if x)
                enabled = true_n * 2 >= len(en_list)
                if sel:
                    enabled = True
                badge = any(rec.get('badge') or []) or bool(getattr(o, 'stockout_badge', False))
                state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
                opts.append(sku_capture.SpecOption(
                    label=o.label, enabled=enabled, state=state,
                    attr_id='', selected=sel, raw_label=getattr(o, 'raw_label', '') or o.label,
                    stockout_badge=badge))
            dims.append(sku_capture.SpecDimension(name=d.name, options=opts, attr_id=''))
            sel_labels = [o.label for o in opts if o.selected]
            if len(sel_labels) == 1:
                active[d.name] = sel_labels[0]
        return dims, active, missing, unmatched

    def _scan_full(self, refine: bool = False) -> tuple[list, dict, OcrResult]:
        self._scan_problem = ''
        if refine or not self._canonical_dims:
            raw, expected, res, screens = self._scan_raw(refine=True)
            dims, active, problems = self._build_canonical(raw, expected)
            self._canonical_dims = self._clone_dims(dims)
            self._canonical_order = [d.name for d in self._canonical_dims]
            self._expected_counts = dict(expected or {})
            self._scan_screens = screens
            self._scan_refine_used = True
            self._res = res
            if problems:
                self._scan_problem = '；'.join(problems[:4])
            self._spec_dims = self._clone_dims(self._canonical_dims, active)
            self._active = dict(active)
            return self._spec_dims, self._active, res
        # 轻量重扫（已缓存规范标签，仅更新可用/选中态）；若有漏项则退回高分辨率重扫
        raw, expected, res, screens = self._scan_raw(refine=False)
        dims, active, missing, unmatched = self._apply_light_events(raw)
        self._scan_screens = screens
        self._last_light_problem = (missing + unmatched)[:20]
        if missing or unmatched:
            # 少数灰显/错字漏读：做一次 refine 重扫并以 ref canvas 更新规范
            raw2, expected2, res2, screens2 = self._scan_raw(refine=True)
            dims2, active2, problems2 = self._build_canonical(raw2, expected2)
            if not problems2:
                self._canonical_dims = self._clone_dims(dims2)
                self._canonical_order = [d.name for d in self._canonical_dims]
                self._expected_counts = dict(expected2 or {})
                self._scan_refine_used = True
                self._res = res2
                self._spec_dims = self._clone_dims(self._canonical_dims, active2)
                self._active = dict(active2)
                self._scan_problem = ''
                return self._spec_dims, self._active, res2
            self._scan_problem = ('轻量重扫漏项：' + '；'.join((missing + unmatched)[:4]) +
                                  ('；高分辨率重扫问题：' + '；'.join(problems2[:3]) if problems2 else ''))
        else:
            self._scan_refine_used = False
            self._res = res
            self._spec_dims = self._clone_dims(self._canonical_dims, active)
            self._active = dict(active)
        return self._spec_dims, self._active, res

    # ------------------------------------------------------------------ 状态
    def read_state(self):
        import sku_capture
        try:
            info = act_info()
        except ValueError:
            info = {'short': ''}
        if is_verify_activity(info.get('short', '')):
            raise AccessBlocked('安全验证页面：' + info.get('short', ''))
        item_match = info.get('short') == ACTIVITY_DETAIL
        intent = parse_detail_intent(info.get('intent', '')) if item_match else {}
        if self.item_id and intent.get('item_id') and intent['item_id'] != self.item_id:
            item_match = False
        if self._needs_refresh:
            dims, active, res = self._scan_full(refine=False)
            self._needs_refresh = False
            self._spec_dims = dims
            self._active = active
            self._res = res
        else:
            res = self._capture()
            if self._spec_dims:
                self._update_active_from_screen(res)
                if any(d.name not in self._active for d in self._spec_dims):
                    for ev in self._enhanced_cells(res):
                        if ev.get('selected'):
                            self._active[ev['dim']] = ev['label']
            else:
                dims, active, res = self._scan_full(refine=False)
                self._spec_dims = dims
                self._active = active
                self._res = res
        dims = self._spec_dims
        joined = _ocr_text(res)
        loading = bool(re.search(r'加载中|正在加载|loading', joined, re.I))
        stale = self._stale_remaining > 0
        if stale:
            self._stale_remaining -= 1
        header = _panel_price_header(res)
        if self._scan_problem:
            return sku_capture.SpecState(
                dimensions=self._clone_dims(dims, self._active), active=dict(self._active),
                echo_text='', echo_complete=False, price_text=header['price_text'],
                price_label=header['price_label'], price_cents=header['price_cents'],
                error='规格面板解析不完整：' + self._scan_problem,
                item_match=item_match, raw={'scan_problem': self._scan_problem})
        active = {d.name: self._active[d.name] for d in dims if self._active.get(d.name)}
        echo = ''
        if active:
            echo = '橙色高亮选中（无界面已选文字）：' + '；'.join(
                f'{d.name}={active[d.name]}' for d in dims if d.name in active)
        echo_complete = bool(dims) and len(active) == len(dims)
        package = active.get('包规') or active.get('套装') or ''
        dims_out = self._clone_dims(dims, active)
        raw = {
            'ocr_lines': len(res.lines), 'echo_line': echo,
            'price_text': header['price_text'], 'stock_text': header['stock_text'],
            'action_text': header.get('action_text', ''), 'has_similar': header.get('has_similar', False),
            'list_mode': self._list_mode, 'selected_source': 'orange_highlight_pixels',
            'quantity_source': ('ocr' if re.search(r'数量\s*[:：]?\s*1(?!\d)', joined)
                                else 'pixel_glyph'),
            'scan_screens': self._scan_screens, 'scan_refine': self._scan_refine_used,
            'canonical_dims': [{'name': d.name, 'count': len(d.options)} for d in dims],
            'out_of_stock': header.get('out_of_stock', False),
            'light_problem': self._last_light_problem[:5] if self._last_light_problem else [],
        }
        return sku_capture.SpecState(
            dimensions=dims_out, active=active, echo_text=echo,
            echo_complete=echo_complete, price_text=header['price_text'],
            price_label=header['price_label'], price_cents=header['price_cents'],
            price_starting=header['price_starting'], price_range=header['price_range'],
            price_conflict=header['price_conflict'], price_sources=header['prices'],
            quantity=header['quantity'], quantity_text=header['quantity_text'],
            package_spec=package, discount_condition=header['discount_condition'],
            sku_id='', loading=loading, stale=stale, item_match=item_match,
            main_price_present=header['main_price_present'],
            out_of_stock=bool(header.get('out_of_stock')),
            no_spec_confirmed=False, error='', raw=raw)

    # ------------------------------------------------------------------ 选择
    def _locate(self, res: OcrResult, dim: str, target: str) -> dict | None:
        for ev in self._visible_cells(res):
            if ev['dim'] == dim and ev['label'] == target:
                return ev
        return None

    def select(self, dim: str, value: str) -> None:
        check_detail_context(self.shop, self.item_id)
        target = self._resolve_canonical_target(dim, value)
        dim_obj = next((d for d in self._canonical_dims if d.name == dim), None)
        if dim_obj is None:
            raise ValueError(f'规格面板未找到维度：{dim}')
        target_idx = next((i for i, o in enumerate(dim_obj.options) if o.label == target), None)
        if target_idx is None:
            raise ValueError(f'规格面板未找到选项：{dim}={value}')
        dim_order = self._canonical_order.index(dim) if dim in self._canonical_order else 0
        res = self._res or self._capture()
        found = None
        prev_sig = None
        for step in range(12):
            cells = self._visible_cells(res)
            found = next((e for e in cells if e['dim'] == dim and e['label'] == target), None)
            if found is not None and not (found.get('enabled', True) or found.get('stockout_badge', False)):
                # 快路径判为灰显：用多路增强 OCR 复核缺货角标/可点性
                enh = self._enhanced_cells(res)
                ef = next((e for e in enh if e['dim'] == dim and e['label'] == target), None)
                if ef is not None:
                    cells = enh
                    found = ef
            if found is None:
                enh = self._enhanced_cells(res)
                ef = next((e for e in enh if e['dim'] == dim and e['label'] == target), None)
                if ef is not None:
                    cells = enh
                    found = ef
            if found is not None:
                break
            idxs = []
            for e in cells:
                if e['dim'] != dim:
                    continue
                for i, o in enumerate(dim_obj.options):
                    if e['label'] == o.label:
                        idxs.append(i); break
            direction = 0  # +1 向下滚（看后面的选项），-1 向上滚
            if idxs:
                if target_idx > max(idxs):
                    direction = 1
                elif target_idx < min(idxs):
                    direction = -1
                else:
                    # 目标索引位于当前可见索引之间但未识别：高概率是 OCR 漏字，尝试轻量面板再解析已做过
                    direction = 1 if target_idx > max(idxs) else -1
            else:
                other_orders = [self._canonical_order.index(e['dim']) for e in cells
                                if e['dim'] in self._canonical_order and e['dim'] != dim]
                if other_orders:
                    if min(other_orders) < dim_order:
                        direction = 1
                    elif max(other_orders) > dim_order:
                        direction = -1
                if direction == 0:
                    # 屏上没有任何可匹配项（如仅剩灰显项）：先向上找已启用项
                    direction = -1
            if direction > 0:
                swipe(540, 1850, 540, 980, 430)
            else:
                swipe(540, 980, 540, 1850, 430)
            human.pause(0.55, 0.95)
            res = self._capture()
            sig = res.signature()
            if prev_sig is not None and sig == prev_sig:
                break
            prev_sig = sig
        if found is None:
            raise ValueError(f'规格面板未定位选项：{dim}={target}')
        cx, cy = found['center']
        # 兜底保护：绝不点击底部操作区（加入购物车/找相似/领券购买/结算）
        if cy >= 2150 or cy < 900:
            raise ValueError('拒绝点击规格区外/底部操作区')
        check_detail_context(self.shop, self.item_id)
        tap_xy(cx, cy)
        human.pause(0.42, 0.72)
        self._stale_remaining = 0
        self._active.pop(dim, None)
        last_dim = self._canonical_order[-1] if self._canonical_order else dim
        if dim != last_dim:
            self._needs_refresh = True
        self._res = None

    def restore_active_values(self, targets: dict[str, str]) -> bool:
        """物理面板恢复到指定上级选中值（仅点击当前可用项），供引擎在切换同级选项前复位。"""
        if not targets:
            return True
        for dim, val in reversed(list(targets.items())):
            cur = self._active.get(dim)
            if cur and _norm_text(cur) == _norm_text(val):
                continue
            try:
                self.select(dim, val)
            except Exception:
                return False
            if self._needs_refresh:
                # 非末级维度的恢复需要整屏重扫确认；本轮 2 维商品不会走到这里
                try:
                    self._scan_full(refine=False)
                    self._needs_refresh = False
                except Exception:
                    return False
            else:
                # 末级维度点击后已清空 active，用当前屏 OCR+像素确认高亮
                res = self._capture()
                self._res = res
                self._update_active_from_screen(res)
                if _norm_text(self._active.get(dim, '')) != _norm_text(val):
                    return False
        return True

    def close_panel(self) -> None:
        if self._opened:
            try:
                human_back()
                human.pause(0.5, 1.0)
            finally:
                self._opened = False

    def _echo_state(self, res: OcrResult) -> tuple[dict[str, str], str, bool]:
        """兼容旧夹具（面板显示“已选 …”文本时）的选中回显判断。"""
        joined = _ocr_text(res)
        if re.search(r'加载中|正在加载|loading', joined, re.I):
            return {}, '', False
        echo_line = ''
        for ln in res.lines:
            c = compact(ln.text)
            if c.startswith('已选') and len(c) <= 120:
                echo_line = c
                break
        active: dict[str, str] = {}
        if echo_line:
            for d in self._dims:
                for opt in d.get('options', []):
                    if opt['label'] and opt['label'] in echo_line:
                        active[d['name']] = opt['label']
                        break
        return active, echo_line, bool(echo_line) and bool(self._dims) and len(active) == len(self._dims)


def capture_sku_from_detail(ui: UI, *, db: sqlite3.Connection | None = None,
                            survey_id: int | None = None, task_id: int | None = None,
                            shop: dict | None = None, item_id: str = '',
                            batch_id: int | None = None, session_key: str = 'sku',
                            adapter: Any = None, ctx: dict | None = None,
                            entry_label: str = '', account_batch: str = '未记录',
                            login_state: str = '未记录', max_combos: int = 500) -> tuple[list[str], bool]:
    """全量 SKU 采价：只用明确无写入的规格入口；逐组合落库/取证；禁止加购/领券/下单/结算。

    兼容旧 2 元组返回 (已读规格选项条目, 是否完整)；明细写 ctx['sku_capture_result']（若提供）。
    """
    import sku_capture
    shop = shop or {'slot': -1, 'name': '', 'url': '', 'brand': '', 'seller_id': ''}
    if adapter is None:
        entry, found_label = find_spec_entry(ui)
        adapter = OcrSkuPanelAdapter(ui, shop, item_id=item_id, entry=entry,
                                     entry_label=found_label or entry_label)
        entry_label = found_label or entry_label
    if db is not None and survey_id is not None and task_id is not None:
        row = db.execute('SELECT shop,item_id,temp_key FROM survey_tasks WHERE id=? AND survey_id=?',
                         (task_id, survey_id)).fetchone()
        rec = sku_capture.DBRecorder(
            db, survey_id, task_id, batch_id=batch_id, session_key=session_key,
            entry_method=entry_label or '', account_batch=account_batch, login_state=login_state,
            shop=row['shop'] if row else shop.get('url', ''), item_id=row['item_id'] if row else item_id,
            temp_key=row['temp_key'] if row else (item_id or ''))
    else:
        rec = sku_capture.MemoryRecorder()
    stats = sku_capture.enumerate_sku_panel(adapter, rec, max_combos=max_combos)
    if isinstance(rec, sku_capture.MemoryRecorder):
        opts = []
        for d in rec.dimensions:
            for o in d.get('options', []):
                s = f"{d.get('name')}：{o.get('label')}"
                if s not in opts:
                    opts.append(s)
    else:
        opts = sku_capture.options_from_dimensions(getattr(rec, 'dimensions', []))
    ok = stats.get('status') in (sku_capture.ENUM_COMPLETE, sku_capture.ENUM_NO_SPEC)
    if ctx is not None:
        ctx['sku_capture_result'] = stats
    return opts, ok


# ---------------------------------------------------------------------------
# 导航辅助
# ---------------------------------------------------------------------------

@timed_phase('navigation', 'open detail')
def open_detail_real(card: walk.Card, shop: dict) -> dict | None:
    for _ in range(2):
        tap_xy(*card.tap)
        info = wait_activity(ACTIVITY_DETAIL, timeout=6.0)
        if info:
            try:
                ensure_static_gallery()
            except AccessBlocked:
                raise
            return info
        human.pause(0.7, 1.3)
    return None


@timed_phase('navigation', 'back to list')
def back_to_list(db: sqlite3.Connection | None, shop: dict, timeout: float = 6.0) -> OcrResult | None:
    human_back()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            info = act_info()
        except ValueError:
            info = {'short': ''}
        short = info.get('short', '')
        if short == ACTIVITY_SHOP:
            human.pause(0.4, 0.8)
            res = capture_ocr()
            check_blocked_ocr(res)
            if is_list_ocr(res):
                return res
            try:
                return gate_all_items(shop, db)
            except ValueError:
                return None
        if short not in (ACTIVITY_DETAIL, ACTIVITY_SHOP, ''):
            return None
        time.sleep(0.35)
    return None


@timed_phase('navigation', 'recover to list')
def recover_to_list(db: sqlite3.Connection | None, shop: dict) -> OcrResult:
    last = ''
    for _ in range(3):
        try:
            info = act_info()
            short = info.get('short', '')
            if short == ACTIVITY_DETAIL:
                human_back()
                human.pause(1.0, 1.7)
                continue
            if short == ACTIVITY_SHOP:
                return gate_all_items(shop, db)
            open_shop_real(db, shop)
            return gate_all_items(shop, db)
        except AccessBlocked:
            raise
        except ValueError as exc:
            last = str(exc)
            human.pause(1.0, 1.6)
    raise ValueError('无法恢复到店铺全部宝贝列表，已暂停并保留断点。' + ((' ' + last) if last else ''))


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def load_walk_state(db: sqlite3.Connection, shop_url: str) -> dict:
    try:
        row = db.execute('SELECT last_text_sig, batch, updated FROM walk_state WHERE shop=?',
                         (shop_url,)).fetchone()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    return {'last_text_sig': row[0] or '', 'batch': row[1], 'updated': row[2] or ''}


def save_walk_state(db: sqlite3.Connection, shop_url: str, batch_id: int, res: OcrResult | None) -> None:
    if db is None or res is None:
        return
    try:
        db.execute('''INSERT INTO walk_state(shop, updated, batch, last_text_sig, note) VALUES(?,?,?,?,?)
                      ON CONFLICT(shop) DO UPDATE SET updated=excluded.updated, batch=excluded.batch,
                      last_text_sig=excluded.last_text_sig''',
                   (shop_url, core.now_iso(), batch_id, ocr_text_signature(res), ''))
        db.commit()
    except sqlite3.Error:
        pass


def clear_walk_state(db: sqlite3.Connection, shop_url: str) -> None:
    try:
        db.execute('DELETE FROM walk_state WHERE shop=?', (shop_url,))
        db.commit()
    except sqlite3.Error:
        pass


def can_resume_screen(saved_text_sig: str, res: OcrResult | None) -> bool:
    """断点续采：当前列表屏与上批保存的屏文本高度一致（容忍 OCR 个别字符抖动）才原地续采，避免回到顶部重扫。"""
    if not saved_text_sig or res is None:
        return False
    cur = ocr_text_signature(res)
    if cur == saved_text_sig:
        return True
    return SequenceMatcher(None, cur, saved_text_sig).ratio() >= 0.88


def _canonicalize_real_cards(db: sqlite3.Connection, shop_url: str,
                             cards: dict[str, walk.Card]) -> dict[str, walk.Card]:
    """只应用历史已验证别名；删除按标题前缀/模糊相似度自动合并。

    列表卡无商品 ID 时保留独立临时指纹与弱关联候选（仅展示/提示，不决定商品身份）；
    有冲突 ID、同名多 ID 的禁止按标题归一，缺 ID 不计入已核 ID 数。"""
    out: dict[str, walk.Card] = {}
    rows = db.execute('''SELECT item_id, list_title, title, list_sales FROM visits
                         WHERE shop=? AND item_id<>'' ''', (shop_url,)).fetchall()
    for key, card in cards.items():
        card.key = key
        if key.startswith('fp:'):
            nt = walk.norm_text(card.title)
            hints = []
            if len(nt) >= 4:
                for item_id, lt, title, ls in rows:
                    for cand in (lt or '', title or ''):
                        nc = walk.norm_text(cand)
                        if not nc:
                            continue
                        if nc == nt:
                            hints.append({'item_id': item_id, 'method': 'exact_norm_title',
                                          'confidence': 0.5, 'note': '仅弱线索，不合并'})
                            break
                        ratio = SequenceMatcher(None, nt, nc).ratio()
                        if ratio >= 0.86:
                            hints.append({'item_id': item_id, 'method': 'fuzzy_title',
                                          'confidence': round(ratio, 3),
                                          'sales_raw': ls or '',
                                          'note': '仅弱线索，不合并；同名多ID/无ID均保留独立观测'})
                            break
            if hints:
                raw = dict(card.raw_evidence or {})
                raw['weak_association_candidates'] = hints[:10]
                raw['identity_rule'] = '列表无 ID 不得按标题/短标题/价格/销量单独决定商品身份；不自动合并'
                card.raw_evidence = raw
            row = db.execute('''SELECT a.item_key FROM aliases a JOIN visits v ON v.item_key=a.item_key
                                WHERE a.shop=? AND a.alias=? AND v.item_id<>'' ''',
                             (shop_url, key)).fetchone()
            if row:
                target = row[0]
                if target in out:
                    raw = dict(card.raw_evidence or {})
                    raw['alias_conflict'] = {'alias': key, 'target': target,
                                             'note': '别名目标已被另一张卡占用，保留原临时键不合并'}
                    card.raw_evidence = raw
                else:
                    card.key = target
        if card.key in out:
            # 同键冲突：保留后一张的独立临时键，不静默丢弃/合并
            raw = dict(card.raw_evidence or {})
            raw['identity_conflict_with'] = card.key
            card.raw_evidence = raw
            alt = key if key not in out else f'{key}#conflict'
            card.key = alt
        out[card.key] = card
    return out


def _register_cards(db: sqlite3.Connection, shop: dict, cards: dict[str, walk.Card],
                    batch_id: int, ctx: dict) -> None:
    for key, card in cards.items():
        ctx['cards_seen'].add(key)
        exists = db.execute('SELECT state, item_id FROM visits WHERE shop=? AND item_key=?',
                            (shop['url'], key)).fetchone()
        if not exists:
            state = walk.STATE_OTHER if card.brand_state == 'other' else walk.PENDING
            note = card.brand_evidence if state == walk.STATE_OTHER else ''
            db.execute('''INSERT OR IGNORE INTO visits(shop,item_key,item_id,title,list_title,list_price,list_sales,
                state,note,id_status,brand_evidence,first_batch,stamp)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)''',
                       (shop['url'], key, card.item_id, card.title, card.title, card.price_text, card.sales,
                        state, note, '已识别' if card.item_id else '未识别', card.brand_evidence, batch_id))
            ctx['discovered'] += 1
        elif exists[0] in (walk.PENDING, walk.STATE_FAILED):
            db.execute('''UPDATE visits SET list_title=?, list_price=?, list_sales=?,
                title=CASE WHEN state=? THEN ? ELSE title END,
                item_id=CASE WHEN item_id='' AND ?<>'' THEN ? ELSE item_id END,
                id_status=CASE WHEN item_id='' AND ?<>'' THEN '已识别' ELSE id_status END
                WHERE shop=? AND item_key=?''',
                       (card.title, card.price_text, card.sales, walk.PENDING, card.title,
                        card.item_id, card.item_id, card.item_id, shop['url'], key))
    db.commit()


def _cleanup_stale_placeholders(db: sqlite3.Connection, shop: dict, card: walk.Card,
                                final_key: str, batch_id: int, attempted: set) -> None:
    """归档清理往批遗留的同款占位行；同名多商品时不清理，先留存原始记录再删除占位。"""
    rows = db.execute('''SELECT item_key, list_title, list_price, list_sales, first_batch FROM visits
                         WHERE shop=? AND item_key LIKE 'fp:%' AND item_key<>? AND state IN (?,?)''',
                      (shop['url'], final_key, walk.PENDING, walk.STATE_FAILED)).fetchall()
    norm_title = walk.norm_text(card.title)
    # 同名多 ID/多真实商品时禁止清理占位，避免误删同款不同 ID 的历史记录
    same_title_n = sum(
        1 for r in db.execute("SELECT item_key, title, list_title FROM visits WHERE shop=? AND item_id<>''",
                              (shop['url'],))
        if r[0] != final_key and (walk.norm_text(r[1] or '') == norm_title
                                  or walk.norm_text(r[2] or '') == norm_title))
    if same_title_n:
        return
    for key, lt, lp, ls, fb in rows:
        if key in attempted or (fb is not None and fb >= batch_id):
            continue
        if lp != card.price_text or ((ls or '') and (ls or '') != (card.sales or '')):
            continue
        if walk.norm_text(lt or '') == norm_title:
            row = db.execute('SELECT * FROM visits WHERE shop=? AND item_key=?', (shop['url'], key)).fetchone()
            cols = walk._table_cols(db, 'visits')
            if row:
                walk._archive_history(db, 'visit_placeholder', shop['url'], key,
                                      dict(zip(cols, row)), '同款占位清理（归档后删除，保留原始观测）')
            db.execute('DELETE FROM visits WHERE shop=? AND item_key=?', (shop['url'], key))
    db.commit()


class DetailContextLost(ValueError):
    """采集途中失去详情页上下文：立即停止，不误触其他页面。"""


def v2_card_completed(db: sqlite3.Connection, survey_id: int | None, shop_url: str,
                      item_id: str, key: str) -> bool:
    """v2 任务完成只看本轮 SKU 状态，不按旧 visits.state 跳过；不存在任务视为待访。"""
    if survey_id is None:
        return False
    try:
        import skuv2
        if not skuv2.has_v2(db):
            return False
        task = None
        if item_id:
            task = db.execute(
                'SELECT status, enumeration_status FROM survey_tasks WHERE survey_id=? AND shop=? AND item_id=?',
                (survey_id, shop_url, item_id)).fetchone()
        if task is None:
            task = db.execute(
                'SELECT status, enumeration_status FROM survey_tasks WHERE survey_id=? AND shop=? AND temp_key=?',
                (survey_id, shop_url, key)).fetchone()
        if task is None:
            return False
        return (task[0] in (skuv2.TASK_SUCCESS, skuv2.TASK_OUT, skuv2.TASK_DISABLED)
                and task[1] in (skuv2.ENUM_COMPLETE, skuv2.ENUM_NO_SPEC))
    except Exception:
        return False


def walk_shop(db: sqlite3.Connection, shop: dict, batch_id: int, ctx: dict, limit: int,
              refresh: bool, capture_reviews: bool, with_sku: bool = True, resume: bool = True,
              survey_id: int | None = None, diagnostic_only: bool = False) -> str:
    """公开入口：解析调查批次、注入计时钩子，并阻止正式任务在未迁移库静默降级。"""
    shop_d = dict(shop)
    shop_d.setdefault('seller_id', '')
    sid = survey_id
    if sid is None:
        try:
            import skuv2
            if skuv2.has_v2(db):
                sid = skuv2.active_survey_id(db)
        except Exception:
            sid = None
    if with_sku and not diagnostic_only and sid is None:
        raise ValueError('尚未初始化 SKU v2 调查批次：正式任务禁止在未迁移库上静默降级；'
                         '请先制作隔离副本并迁移，诊断请显式 --diagnostic-only')

    def _sink(phase: str, seconds: float, note: str = '') -> None:
        try:
            import skuv2
            if sid is not None:
                skuv2.record_timing(db, phase, seconds, survey_id=sid, batch_id=batch_id,
                                    shop=shop_d.get('url', ''), note=note)
        except Exception:
            pass

    with timing_sink(_sink):
        return _walk_shop_impl(db, shop_d, batch_id, ctx, limit, refresh, capture_reviews,
                               with_sku=with_sku, resume=resume, survey_id=sid,
                               diagnostic_only=diagnostic_only)


def _walk_shop_impl(db: sqlite3.Connection, shop: dict, batch_id: int, ctx: dict, limit: int,
                    refresh: bool, capture_reviews: bool, with_sku: bool = True, resume: bool = True,
                    survey_id: int | None = None, diagnostic_only: bool = False) -> str:
    shop = dict(shop)
    shop.setdefault('seller_id', '')
    sid = survey_id
    ctx['survey_id'] = sid

    def _time_phase(phase: str, t0: float, note: str = ''):
        try:
            import skuv2
            skuv2.record_timing(db, phase, time.time() - t0, survey_id=sid, batch_id=batch_id,
                                shop=shop['url'], note=note)
        except Exception:
            pass

    res: OcrResult | None = None
    if resume and not refresh:
        try:
            info = act_info()
            if info.get('short') == ACTIVITY_SHOP:
                cur = capture_ocr()
                check_blocked_ocr(cur)
                saved = load_walk_state(db, shop['url'])
                if is_list_ocr(cur) and can_resume_screen(saved.get('last_text_sig', ''), cur):
                    res = cur
                    ctx['resumed_screen'] = True
        except AccessBlocked:
            raise
        except ValueError:
            res = None
    if res is None:
        open_shop_real(db, shop)
        res = gate_all_items(shop, db)
    save_walk_state(db, shop['url'], batch_id, res)
    cards: dict[str, walk.Card] = {}
    cards_sig = ''
    visited_taps: set[tuple[int, int]] = set()
    consecutive_failures = 0
    end_here = False
    try:
        while True:
            if ctx['steps'] >= limit:
                ctx['final_status'] = '达到批次上限'
                ctx['stop_reason'] = f'本批达到 {limit} 步上限，已保留断点，可继续。'
                save_walk_state(db, shop['url'], batch_id, res)
                return f"{shop['name']}：本批达到 {limit} 步上限，已保留进度，可继续。"
            if not is_list_ocr(res):
                res = recover_to_list(db, shop)
                save_walk_state(db, shop['url'], batch_id, res)
                cards, cards_sig, visited_taps = {}, '', set()
            sig_now = ocr_text_signature(res)
            if not cards or sig_now != cards_sig:
                t0 = time.time()
                raw_cards, unrecognized = extract_cards_ocr(res.lines, shop)
                _time_phase('ocr_extract', t0, 'list screen extract')
                if sig_now not in ctx['screen_sigs']:
                    ctx['screen_sigs'].add(sig_now)
                    ctx['unrecognized'] += unrecognized
                t0 = time.time()
                cards = _canonicalize_real_cards(db, shop['url'], raw_cards)
                _time_phase('duplicate', t0, 'canonicalize aliases only')
                cards_sig = sig_now
                visited_taps = set()
                total_text, total = parse_total_ocr(res.lines)
                if total is not None:
                    ctx['list_total'] = total
                    ctx['list_total_text'] = total_text
                elif total_text:
                    ctx['list_total_text'] = total_text
                end_here = list_end_marker(res.lines)
                if end_here:
                    ctx['end_marker'] = True
                _register_cards(db, shop, cards, batch_id, ctx)

            done_batch = {r[0] for r in db.execute(
                'SELECT DISTINCT item_key FROM observations WHERE batch=? AND shop=?', (batch_id, shop['url']))}
            todo: list[walk.Card] = []
            for key, card in cards.items():
                row = db.execute('SELECT state, item_id FROM visits WHERE shop=? AND item_key=?',
                                 (shop['url'], key)).fetchone()
                state = row[0] if row else walk.PENDING
                known_item_id = (row[1] if row else '') or card.item_id or ''
                if state == walk.STATE_OTHER or key in done_batch or key in ctx['attempted']:
                    continue
                if card.tap in visited_taps:
                    continue
                if refresh:
                    todo.append(card)
                    continue
                need_visit = state in (walk.PENDING, walk.STATE_FAILED)
                if not need_visit and sid is not None:
                    # 正式 v2 调查：旧 visits.state 不抵扣新任务；完成与否只按本轮 SKU 状态判断
                    need_visit = not v2_card_completed(db, sid, shop['url'], known_item_id, key)
                if need_visit:
                    todo.append(card)

            if todo:
                card = todo[0]
                ctx['steps'] += 1
                human.pause(1.2, 2.8)  # 像人一样在列表上稍作停留再点开商品
                info = open_detail_real(card, shop)
                if info is None:
                    consecutive_failures += 1
                    ctx['attempted'].add(card.key)
                    visited_taps.add(card.tap)
                    walk._mark_failed(db, shop, card, batch_id, '详情页未打开（临时加载失败或页面改版）', refresh)
                    ctx['note'].append('详情页未打开：' + card.title[:24])
                    if consecutive_failures >= 2:
                        raise ValueError('连续详情页打开失败，页面可能改版或加载异常，已暂停并保留断点。')
                    human.pause(1.0, 1.8)
                    res = recover_to_list(db, shop)
                    save_walk_state(db, shop['url'], batch_id, res)
                    cards, cards_sig, visited_taps = {}, '', set()
                    continue
                # 基础详情读取：失败计数在成功落库基础证据后才清零
                try:
                    t0 = time.time()
                    ui = wait_detail_ui()
                    _time_phase('page_wait', t0, 'detail render')
                    if ui is None or not ui.words():
                        raise ValueError('详情页结构读取失败')
                    intent = parse_detail_intent(info.get('intent', ''))
                    t0 = time.time()
                    detail = build_detail(ui, card, shop, intent)
                    # 基础证据 & 基础详情先落库提交，再进入耗时的 SKU/评论阶段
                    base_detail = dict(detail)
                    base_detail['requested_fields'] = {
                        'title', 'prices', 'sales', 'article_no', 'category', 'discounts', 'review_entry'}
                    final_key = walk._persist_result(db, shop, card.key, card, base_detail, [], batch_id,
                                                     survey_id=sid)
                    _time_phase('basic_detail', t0, 'build+persist base detail')
                    consecutive_failures = 0
                except (AccessBlocked, DetailContextLost):
                    raise
                except ValueError as exc:
                    consecutive_failures += 1
                    ctx['attempted'].add(card.key)
                    visited_taps.add(card.tap)
                    walk._mark_failed(db, shop, card, batch_id, '详情页读取失败：' + str(exc)[:120], refresh)
                    ctx['note'].append('详情页读取失败：' + card.title[:24])
                    if consecutive_failures >= 2:
                        raise ValueError('连续详情页读取失败，页面可能改版或加载异常，已暂停并保留断点。') from exc
                    res = recover_to_list(db, shop)
                    save_walk_state(db, shop['url'], batch_id, res)
                    cards, cards_sig, visited_taps = {}, '', set()
                    continue
                task_id = None
                if sid is not None:
                    try:
                        import skuv2
                        if skuv2.has_v2(db):
                            if detail.get('item_id'):
                                row = db.execute(
                                    'SELECT id FROM survey_tasks WHERE survey_id=? AND shop=? AND item_id=?',
                                    (sid, shop['url'], detail['item_id'])).fetchone()
                            else:
                                row = db.execute(
                                    'SELECT id FROM survey_tasks WHERE survey_id=? AND shop=? AND temp_key=?',
                                    (sid, shop['url'], final_key)).fetchone()
                            if row:
                                task_id = int(row[0])
                            else:
                                task_id = skuv2.create_task(
                                    db, sid, shop['url'], shop['name'], detail.get('item_id') or '',
                                    final_key, source='list_new', title=detail.get('title') or card.title,
                                    title_source='raw_evidence_derived')
                    except Exception:
                        task_id = None
                human.pause(1.6, 3.4)  # 详情页阅读停留（基础已保存，不因下游中断丢基础数据）
                reviews: list[dict] = []
                # SKU 全量采价（正式任务默认必须执行；诊断模式不得计入完成）
                if with_sku and not diagnostic_only:
                    t0 = time.time()
                    try:
                        check_detail_context(shop, detail.get('item_id') or '')
                        sku_opts, _sku_ok = capture_sku_from_detail(
                            ui, db=db, survey_id=sid, task_id=task_id, shop=shop,
                            item_id=detail.get('item_id') or '', batch_id=batch_id,
                            session_key=f'b{batch_id}-{final_key}', ctx=ctx,
                            account_batch=f'b{batch_id}', login_state='已登录（页面未登出）')
                        if sku_opts:
                            db.execute('UPDATE visits SET sku_options=? WHERE shop=? AND item_key=?',
                                       (json.dumps(sku_opts, ensure_ascii=False), shop['url'], final_key))
                            db.commit()
                    except (AccessBlocked, DetailContextLost):
                        _time_phase('spec', t0, 'context lost/blocked')
                        raise
                    except ValueError as exc:
                        msg = str(exc)
                        if msg.startswith(('当前不在商品详情页', '详情页商品ID', '详情页卖家ID')):
                            _time_phase('spec', t0, 'context lost')
                            raise DetailContextLost(msg) from exc
                        ctx['note'].append('SKU 枚举缺口：' + msg[:80])
                    finally:
                        _time_phase('spec', t0, 'sku enumeration')
                    human.pause(0.8, 1.7)
                elif diagnostic_only or not with_sku:
                    ctx['note'].append('诊断批次未采集 SKU；不计入正式完成')
                # 评价单独排队：正式模式仅对入队商品进入评价页；先记录入口
                should_review = bool(capture_reviews and detail.get('review_entry') and
                                     ctx['steps'] + 2 <= limit)
                if should_review and sid is not None:
                    try:
                        import skuv2
                        if task_id and not db.execute(
                                'SELECT 1 FROM review_queue WHERE survey_id=? AND task_id=?',
                                (sid, task_id)).fetchone():
                            skuv2.rebuild_review_queue(db, sid)
                        should_review = bool(task_id and skuv2.review_selected_for_task(db, sid, task_id))
                    except Exception:
                        should_review = False
                if should_review:
                    t0 = time.time()
                    try:
                        check_detail_context(shop, detail.get('item_id') or '')
                        entry, reviews, _ui3 = capture_reviews_from_detail(
                            ui, shop=shop, item_id=detail.get('item_id') or '')
                        if entry:
                            detail['review_entry'] = entry
                        ctx['steps'] += 2
                    except (AccessBlocked, DetailContextLost):
                        _time_phase('review', t0, 'context lost/blocked')
                        raise
                    except ValueError as exc:
                        msg = str(exc)
                        if msg.startswith(('当前不在商品详情页', '详情页商品ID', '详情页卖家ID')):
                            _time_phase('review', t0, 'context lost')
                            raise DetailContextLost(msg) from exc
                        ctx['note'].append('评价读取缺口：' + msg[:80])
                    finally:
                        _time_phase('review', t0, 'review capture')
                # 评论独立提交（legacy + v2 脱敏样本）
                if reviews:
                    for rv in reviews:
                        db.execute('''INSERT OR IGNORE INTO reviews(shop,item_key,item_id,text_masked,spec,date,batch,stamp)
                                      VALUES(?,?,?,?,?,?,?,?)''',
                                   (shop['url'], final_key, detail.get('item_id') or '', rv['text_masked'],
                                    rv.get('spec', ''), rv.get('date', ''), batch_id, core.now_iso()))
                    db.commit()
                    if sid is not None and task_id:
                        try:
                            import skuv2
                            skuv2.record_review_samples(db, sid, task_id, reviews, batch_id=batch_id)
                        except Exception:
                            pass
                _cleanup_stale_placeholders(db, shop, card, final_key, batch_id, ctx['attempted'])
                ctx['attempted'].add(card.key)
                ctx['attempted'].add(final_key)
                visited_taps.add(card.tap)
                ctx['visited'] += 1
                ctx['cards_done'] += 1
                res2 = back_to_list(db, shop)
                if res2 is None:
                    res = recover_to_list(db, shop)
                    cards, cards_sig, visited_taps = {}, '', set()
                elif ocr_text_signature(res2) == cards_sig:
                    res = res2  # 同一屏：沿用 cards 与 visited_taps
                else:
                    res = res2
                    cards, cards_sig, visited_taps = {}, '', set()
                save_walk_state(db, shop['url'], batch_id, res)
                human.micro_break_if_due(ctx['visited'])
                continue

            if end_here:
                ctx['final_status'] = '完成'
                ctx['stop_reason'] = ''
                clear_walk_state(db, shop['url'])
                return (f"{shop['name']}：已见列表末尾，本批访问 {ctx['visited']} 件，"
                        f"本批新发现 {ctx['discovered']} 件，列表未识别卡片 {ctx['unrecognized']} 个。")
            ctx['steps'] += 1
            new_res: OcrResult | None = None
            # 连续两次无有效进展（滑动+读取为一次）即暂停退出外层，不再第三次空滑
            for attempt in range(2):
                t0 = time.time()
                human.pause(0.6, 1.4)
                swipe(540, 1900, 540, 800, 420)
                human.pause(1.4 + attempt * 0.4, 2.1 + attempt * 0.5)
                try:
                    cand = capture_ocr()
                    check_blocked_ocr(cand)
                except AccessBlocked:
                    raise
                except ValueError:
                    human.pause(0.6, 1.0)
                    _time_phase('empty_scroll', t0, f'capture failed attempt {attempt + 1}')
                    continue
                t1 = time.time()
                advanced = list_advanced(res, cand, shop=shop)
                _time_phase('ocr_extract', t1, 'list card advance check')
                if advanced:
                    new_res = cand
                    break
                _time_phase('empty_scroll', t0, f'no verifiable new card attempt {attempt + 1}')
            if new_res is None:
                raise ValueError('列表连续两次无有效进展且未见末页标记，无法认定全店完成，已暂停并保留断点。')
            res = new_res
            cards, cards_sig, visited_taps = {}, '', set()
            save_walk_state(db, shop['url'], batch_id, res)
    except AccessBlocked:
        if res is not None:
            save_walk_state(db, shop['url'], batch_id, res)
        raise
    except DetailContextLost:
        if res is not None:
            save_walk_state(db, shop['url'], batch_id, res)
        raise
