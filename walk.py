"""Android 淘宝店铺逐店逐件巡查：一次一页、缓存去重、遇验证即停、支持断点续采与刷新。

说明：真机页面节点启发式需要真实设备校准。所有模拟/回放场景只在测试中运行，
不会写入正式数据库；真实设备运行会以 batches.mode='真机' 留痕。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urlsplit

from core import (
    BRANDS, POSTAGE_LABELS, AccessBlocked, ensure_columns, ensure_single_device,
    find_adb, now_iso, price_hits,
)
from ui import (
    TAOBAO_PACKAGE, UI, UINode, clickable_descendant, parse_ui, safe_clickable,
)

# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------

SHOP_COLUMNS = [
    ('brand', "TEXT DEFAULT ''"),
    ('relation', "TEXT DEFAULT ''"),
    ('shop_id', "TEXT DEFAULT ''"),
    ('seller_id', "TEXT DEFAULT ''"),
    ('note', "TEXT DEFAULT ''"),
]
VISIT_COLUMNS = [
    ('item_id', "TEXT DEFAULT ''"),
    ('list_title', "TEXT DEFAULT ''"),
    ('list_price', "TEXT DEFAULT ''"),
    ('list_sales', "TEXT DEFAULT ''"),
    ('note', "TEXT DEFAULT ''"),
    ('article_no', "TEXT DEFAULT ''"),
    ('category', "TEXT DEFAULT ''"),
    ('sku_options', "TEXT DEFAULT '[]'"),
    ('discounts', "TEXT DEFAULT '[]'"),
    ('review_entry', "TEXT DEFAULT ''"),
    ('id_status', "TEXT DEFAULT '未识别'"),
    ('shop_verified', 'INTEGER DEFAULT 0'),
    ('title_verified', 'INTEGER DEFAULT 0'),
    ('brand_evidence', "TEXT DEFAULT ''"),
    ('first_batch', 'INTEGER'),
    ('last_batch', 'INTEGER'),
]
PENDING = '待访问'
STATE_PRICE = '已访问-待核价'
STATE_NO_PRICE = '已访问-未读到价格'
STATE_VERIFY = '已访问-待核实'
STATE_OTHER = '其他品牌'
STATE_FAILED = '失败'
VISITED_STATES = (STATE_PRICE, STATE_NO_PRICE, STATE_VERIFY)


def init(db: sqlite3.Connection) -> None:
    cols = {r[1] for r in db.execute('PRAGMA table_info(visits)')}
    legacy = bool(cols) and 'item_key' not in cols
    if legacy:
        db.execute('ALTER TABLE visits RENAME TO visits_legacy')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS shops(
      slot INTEGER PRIMARY KEY, name TEXT, url TEXT, brand TEXT DEFAULT '',
      relation TEXT DEFAULT '', shop_id TEXT DEFAULT '', note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS visits(
      shop TEXT NOT NULL, item_key TEXT NOT NULL, item_id TEXT DEFAULT '', title TEXT DEFAULT '',
      list_title TEXT DEFAULT '', list_price TEXT DEFAULT '', list_sales TEXT DEFAULT '', prices TEXT DEFAULT '[]', sales TEXT DEFAULT '',
      state TEXT DEFAULT '待访问', note TEXT DEFAULT '', article_no TEXT DEFAULT '', category TEXT DEFAULT '',
      sku_options TEXT DEFAULT '[]', discounts TEXT DEFAULT '[]', review_entry TEXT DEFAULT '',
      id_status TEXT DEFAULT '未识别', shop_verified INTEGER DEFAULT 0, title_verified INTEGER DEFAULT 0,
      brand_evidence TEXT DEFAULT '', first_batch INTEGER, last_batch INTEGER,
      stamp TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(shop,item_key));
    CREATE TABLE IF NOT EXISTS batches(
      id INTEGER PRIMARY KEY AUTOINCREMENT, shop TEXT, shop_name TEXT, kind TEXT DEFAULT '调查',
      mode TEXT DEFAULT '真机', started TEXT, finished TEXT, status TEXT DEFAULT '运行中',
      stop_reason TEXT DEFAULT '', steps INTEGER DEFAULT 0, discovered INTEGER DEFAULT 0,
      visited INTEGER DEFAULT 0, note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS observations(
      id INTEGER PRIMARY KEY AUTOINCREMENT, batch INTEGER, shop TEXT, item_key TEXT,
      stamp TEXT, prices TEXT DEFAULT '[]', sales TEXT DEFAULT '', state TEXT DEFAULT '', note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS list_meta(
      shop TEXT, batch INTEGER, list_total_text TEXT DEFAULT '', list_total INTEGER,
      end_marker INTEGER DEFAULT 0, screens INTEGER DEFAULT 0, unrecognized INTEGER DEFAULT 0,
      cards_seen INTEGER DEFAULT 0, cards_done INTEGER DEFAULT 0, note TEXT DEFAULT '',
      PRIMARY KEY(shop,batch));
    CREATE TABLE IF NOT EXISTS reviews(
      id INTEGER PRIMARY KEY AUTOINCREMENT, shop TEXT, item_key TEXT, item_id TEXT DEFAULT '',
      text_masked TEXT, spec TEXT DEFAULT '', date TEXT DEFAULT '', batch INTEGER, stamp TEXT,
      UNIQUE(shop,item_key,text_masked));
    CREATE TABLE IF NOT EXISTS aliases(
      shop TEXT, alias TEXT, item_key TEXT, PRIMARY KEY(shop,alias));
    CREATE TABLE IF NOT EXISTS walk_state(
      shop TEXT PRIMARY KEY, updated TEXT DEFAULT '', batch INTEGER,
      last_text_sig TEXT DEFAULT '', card_titles TEXT DEFAULT '[]', note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS scan_state(
      shop TEXT PRIMARY KEY, scan_id INTEGER, screens INTEGER DEFAULT 0,
      last_text_sig TEXT DEFAULT '', updated TEXT DEFAULT '', note TEXT DEFAULT '',
      status TEXT DEFAULT '', anchor_json TEXT DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS list_scans(
      id INTEGER PRIMARY KEY AUTOINCREMENT, shop TEXT, shop_name TEXT, started TEXT, finished TEXT,
      status TEXT DEFAULT '运行中', stop_reason TEXT DEFAULT '', screens INTEGER DEFAULT 0,
      cards_seen INTEGER DEFAULT 0, cards_unique INTEGER DEFAULT 0, unrecognized INTEGER DEFAULT 0,
      end_marker INTEGER DEFAULT 0, elapsed_s REAL DEFAULT 0, resume_used INTEGER DEFAULT 0,
      note TEXT DEFAULT '', reliable_start INTEGER DEFAULT 0, gap_detected INTEGER DEFAULT 0,
      last_screen_sig TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS list_items(
      shop TEXT NOT NULL, list_key TEXT NOT NULL, title TEXT DEFAULT '', col TEXT DEFAULT '',
      price_text TEXT DEFAULT '', price_label TEXT DEFAULT '', price_cents INTEGER,
      sales TEXT DEFAULT '', extras TEXT DEFAULT '[]', brand_state TEXT DEFAULT '',
      brand_evidence TEXT DEFAULT '', item_id TEXT DEFAULT '',
      first_scan INTEGER, last_scan INTEGER, first_seen TEXT, last_seen TEXT,
      status_vs_prev TEXT DEFAULT '', prev_price_cents INTEGER, prev_sales TEXT DEFAULT '',
      missing_since_scan INTEGER, seen_count INTEGER DEFAULT 1,
      PRIMARY KEY(shop, list_key));
    CREATE TABLE IF NOT EXISTS list_snapshots(
      id INTEGER PRIMARY KEY AUTOINCREMENT, scan_id INTEGER, shop TEXT, list_key TEXT,
      title TEXT, col TEXT, price_text TEXT, price_label TEXT, price_cents INTEGER,
      sales TEXT, extras TEXT, brand_state TEXT, seen_count INTEGER, stamp TEXT,
      screen_no INTEGER DEFAULT 0, raw_json TEXT DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS history_archive(
      id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, shop TEXT, item_key TEXT DEFAULT '',
      alias TEXT DEFAULT '', data_json TEXT DEFAULT '{}', reason TEXT DEFAULT '',
      archived_at TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS timing_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, batch_id INTEGER,
      scan_id INTEGER, shop TEXT DEFAULT '', task_id INTEGER, phase TEXT,
      seconds REAL DEFAULT 0, note TEXT DEFAULT '', stamp TEXT DEFAULT '');
    ''')
    # 旧库升级需要补齐的新列/索引（仅当调用 init 时执行）
    ensure_columns(db, 'observations', [('raw_item_key', "TEXT DEFAULT ''")])
    ensure_columns(db, 'scan_state', [('status', "TEXT DEFAULT ''"), ('anchor_json', "TEXT DEFAULT '{}'")])
    ensure_columns(db, 'list_scans', [('reliable_start', 'INTEGER DEFAULT 0'),
                                      ('gap_detected', 'INTEGER DEFAULT 0'),
                                      ('last_screen_sig', "TEXT DEFAULT ''")])
    ensure_columns(db, 'list_snapshots', [('screen_no', 'INTEGER DEFAULT 0'),
                                          ('raw_json', "TEXT DEFAULT '{}'")])
    try:
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_list_snapshots_scan_key ON list_snapshots(scan_id,list_key)')
    except sqlite3.Error:
        pass
    if legacy:
        db.execute('''INSERT OR IGNORE INTO visits(shop,item_key,item_id,title,list_title,list_price,prices,sales,state,id_status,stamp)
                      SELECT shop, item, CASE WHEN item GLOB '[0-9]*' THEN item ELSE '' END, title, title, '', prices, sales, state,
                             CASE WHEN item GLOB '[0-9]*' THEN '已识别' ELSE '未识别' END, stamp FROM visits_legacy''')
        db.execute('DROP TABLE visits_legacy')
    ensure_columns(db, 'shops', SHOP_COLUMNS)
    ensure_columns(db, 'visits', VISIT_COLUMNS)
    db.commit()


def _shop_id_from_url(url: str) -> str:
    try:
        q = parse_qs(urlsplit(url).query)
    except ValueError:
        return ''
    for key in ('shop_id', 'seller_id', 'user_number_id', 'sellerId', 'shopId'):
        if q.get(key) and re.fullmatch(r'\d{3,24}', q[key][0]):
            return q[key][0]
    m = re.search(r'(?:shop_id|seller_id|user_number_id)=(\d{3,24})', url)
    if m:
        return m.group(1)
    # 形如 https://shop103989379.taobao.com/ 的店铺子域名
    m = re.match(r'^shop(\d{3,24})\.(?:taobao|tmall)\.com$', (urlsplit(url).hostname or '').lower())
    return m.group(1) if m else ''


def configure(db: sqlite3.Connection, f: dict[str, str]) -> None:
    init(db)
    rows = []
    for i in range(4):
        name, url = ((f.get(k + str(i)) or '').strip() for k in ('name', 'url'))
        if not name and not url:
            continue
        p = urlsplit(url)
        if (not name or not re.fullmatch(r'https://[a-zA-Z0-9.-]+/[a-zA-Z0-9_./?=&%+~-]*', url)
                or not (p.hostname or '').endswith(('.taobao.com', '.tmall.com'))):
            raise ValueError('每行填写完整店名和淘宝或天猫 HTTPS 店铺地址，空行可留空')
        if any(name == n or url == u for _, n, u, *_ in rows):
            raise ValueError('店名或地址重复')
        brand = BRANDS[0] if i == 0 else BRANDS[1]
        relation = '官方直营（用户指定，待核实）' if i == 0 else '授权店（用户指定，待核实）'
        rows.append((i, name, url, brand, relation, _shop_id_from_url(url), ''))
    if not rows:
        raise ValueError('至少输入一家店')
    with db:
        db.execute('delete from shops')
        db.executemany('INSERT INTO shops(slot,name,url,brand,relation,shop_id,note) VALUES(?,?,?,?,?,?,?)', rows)


def get_shop(db: sqlite3.Connection, slot: int) -> dict:
    row = db.execute('SELECT slot,name,url,brand,relation,shop_id,seller_id FROM shops WHERE slot=?',
                     (slot,)).fetchone()
    if not row:
        raise ValueError(f'店铺槽位 {slot} 尚未配置')
    slot, name, url, brand, relation, shop_id, seller_id = row
    if brand not in BRANDS:
        brand = BRANDS[0] if slot == 0 else BRANDS[1]
    return {'slot': slot, 'name': name, 'url': url, 'brand': brand,
            'relation': relation or ('官方直营（用户指定，待核实）' if slot == 0 else '授权店（用户指定，待核实）'),
            'shop_id': shop_id or _shop_id_from_url(url), 'seller_id': seller_id or ''}


# ---------------------------------------------------------------------------
# ADB 与页面读取
# ---------------------------------------------------------------------------

def shell(*args: str) -> bytes:
    adb = find_adb()
    if not adb:
        raise ValueError('未找到 adb。请安装 Android SDK Platform-Tools 并加入 PATH，或设置 ADB_PATH。')
    try:
        return subprocess.run([adb, *args], capture_output=True, check=True, timeout=25).stdout
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or b'').decode('utf-8', 'replace').strip()[:200]
        raise ValueError('ADB 命令失败：' + (err or '请检查 USB 连接与设备授权')) from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError('ADB 命令超时，请检查手机状态后重试。') from exc


def ensure_device() -> str:
    return ensure_single_device()


def read() -> UI:
    raw = shell('exec-out', 'uiautomator', 'dump', '/dev/tty')
    ui = parse_ui(raw)
    ui.assert_usable()
    return ui


def tap_xy(x: int, y: int) -> None:
    shell('shell', 'input', 'tap', str(int(x)), str(int(y)))
    time.sleep(1.0)


def press_back() -> None:
    shell('shell', 'input', 'keyevent', 'KEYCODE_BACK')


def swipe_up(ui: UI) -> None:
    scrollables = [n for n in ui.taobao if n.scrollable and n.bounds]
    panel = None
    if scrollables:
        vertical = [n for n in scrollables if (n.bounds[3] - n.bounds[1]) > (n.bounds[2] - n.bounds[0])]
        pool = vertical or scrollables
        panel = max(pool, key=lambda n: n.area())
    if panel and panel.bounds:
        x1, y1, x2, y2 = panel.bounds
    else:
        max_x, max_y = ui.max_extent()
        x1, y1, x2, y2 = 0, 0, max_x or 1080, max_y or 2400
    if y2 - y1 <= x2 - x1:
        raise ValueError('未识别竖向列表滚动区域，已暂停。')
    mid = str((x1 + x2) // 2)
    shell('shell', 'input', 'swipe', mid, str(y1 + (y2 - y1) * 72 // 100),
          mid, str(y1 + (y2 - y1) * 30 // 100), '550')


# ---------------------------------------------------------------------------
# 文本归一化、品牌与字段识别
# ---------------------------------------------------------------------------

def norm_text(s: str) -> str:
    t = re.sub(r'[\s\u3000·•,，.。!！?？:：;；\-_/\\|()（）\[\]【】〖〗"“”\'‘’]+', '', (s or '').lower())
    # 已实测的 OCR 形近误读：Helikon→HeIikon/Helikon、一牙→龙牙、战木→战术
    t = re.sub(r'^一牙', '龙牙', t)
    t = t.replace('战木', '战术')
    # OCR 常把 Helikon 识成 HeIikon/Helikon/He1ikon，统一后再比较/做指纹
    return re.sub(r'he[l1i]+k[o0]n', 'helikon', t)


TARGET_BRAND_RE = {
    '龙牙': re.compile(r'龙牙|dragon\s*tooth|dragontooth', re.I),
    # OCR 可能把 Helikon 识别成 HeIikon/Helikon，中文“赫利肯”兜底
    'Helikon-Tex': re.compile(r'helikon|he[l1i]+k[o0]n|赫利[肯啃]', re.I),
}
COMPETING_BRAND_RE = re.compile(
    r'(?<![0-9])5\.?11(?![0-9])|探路者|toread|凯乐石|kailas|骆驼牌|camel|拓路者|pioneer\s*camp|'
    r'三夫|sanfo|迪卡侬|decathlon|始祖鸟|arc.?teryx|北面|the\s*north\s*face|狼爪|jack\s*wolf|'
    r'哥伦比亚|columbia|沙乐华|salewa|爱默生|emerson|突鹰|马格南|magnum|卡伦西亚|carinthia|'
    r'uf\s*pro|ufpro|clawgear|龙牙|dragon\s*tooth|helikon|赫利[肯啃]', re.I)


def classify_brand(title: str, shop: dict) -> tuple[str, str]:
    target = TARGET_BRAND_RE.get(shop['brand'])
    if target and target.search(title or ''):
        return 'target', '标题命中品牌词：' + shop['brand']
    m = COMPETING_BRAND_RE.search(title or '')
    if m:
        return 'other', '标题命中其他品牌词：' + m.group(0)
    return 'unknown', ''


SALES_RE = re.compile(r'(?:已售|月销|已卖|销量)\s*[0-9.万千wW+]+[件人]?|[0-9.万千+]+\s*人付款')
PRICE_NODE_RE = re.compile(r'[¥￥]\s*([0-9]{1,6}(?:\.[0-9]{1,2})?)(?![\d.])')
ID_RE = re.compile(
    r'(?:商品ID|商品id|商品\s*Id|itemId|item_id|宝贝ID)\s*[:：=]?\s*(\d{5,24})'
    r'|[?&](?:id|itemId|item_id)=(\d{5,24})(?!\d)')
LIST_END_RE = re.compile(r'没有更多了|没有更多|已经到底|到底了|已显示全部|加载完了|已经到底啦')
TOTAL_RES = (
    re.compile(r'(?:全部宝贝|全部商品|宝贝|商品)\s*[\(（]\s*(\d+)\s*[\)）]'),
    re.compile(r'共\s*(\d+)\s*件'),
    re.compile(r'(?:全部宝贝|全部商品)\s*(\d+)'),
)
ALL_ITEMS_RE = re.compile(r'全部宝贝|全部商品|查看全部(?:宝贝|商品)?|全部\s*[\(（]\s*\d+\s*[\)）]')
DETAIL_MARKERS = ('加入购物车', '立即购买', '领券购买', '立即领券', '宝贝详情', '商品详情')
ARTICLE_RE = re.compile(r'(?:货号|款号|型号|商品编号|产品编号|Art\.?\s*No\.?)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9._/-]{2,30})', re.I)
# 分类只看标题派生规则，不使用商品 ID 硬编码；功能/面料/场景另存标签，不冒充用户画像。
CATEGORY_RULES = (
    (re.compile(r'臂章|徽章|贴纸|腰带|皮带|手套|围巾|袜|面罩|护具|头灯|水壶|水杯|手电|帐篷|睡袋|'
                r'眼镜|墨镜|毛巾|雨伞|折叠伞|钥匙扣|工具钳|钳子|小刀|鞋垫|鞋带|'
                r'帽子|鸭舌帽|棒球帽|渔夫帽|毛线帽|遮阳帽|防晒帽|军帽|奔尼帽|贝雷帽|针织帽|战术帽|户外帽|速干帽', re.I), '配饰'),
    (re.compile(r'背包|腰包|挎包|手提包|收纳包|包袋|双肩包|单肩包|胸包|战术包', re.I), '包袋'),
    (re.compile(r'内裤|平角裤|三角裤|打底裤|秋裤|安全裤|保暖内裤|保暖打底裤', re.I), '内衣裤'),
    (re.compile(r'鞋|靴|shoe|boot', re.I), '鞋靴'),
    (re.compile(r'裤|pants|trouser|cargo', re.I), '裤装'),
    (re.compile(r'外套|夹克|冲锋衣|羽绒|棉服|棉衣|大衣|风衣|马甲|软壳|硬壳|抓绒衣|抓绒裤?|'
                r'抓绒开衫|抓绒夹克|开衫抓绒|连帽开衫.*抓绒|派克|parka|西装|西服|皮肤衣|防晒衣|'
                r'jacket|shell|coat|fleece', re.I), '外套'),
    (re.compile(r'T恤|t恤|短袖|POLO|衬衫|衬衣|卫衣|毛衣|针织|打底衫|上衣|衫|shirt|hoodie|sweater', re.I), '上衣'),
)
TAG_RULES = {
    'function_tags': (
        ('防风', r'防风'), ('防水', r'防水|防泼水|EVENT|GORE'),
        ('保暖', r'保暖|防寒|加厚|加绒|抓绒|羽绒|棉服|棉衣'),
        ('透气', r'透气'), ('速干', r'速干|COOLMAX'), ('防晒', r'防晒|抗UV'),
        ('耐磨', r'耐磨|Cordura'), ('弹力', r'弹力|弹性'), ('抗静电', r'抗静电'),
        ('轻量', r'轻量|轻薄'), ('抗菌', r'银离子|抗菌'), ('吸湿', r'吸湿'),
    ),
    'fabric_tags': (
        ('Polartec', r'polartec'), ('Cordura', r'cordura'), ('COOLMAX', r'coolmax'),
        ('美丽诺羊毛', r'美丽诺|羊毛'), ('抓绒', r'抓绒'), ('羽绒', r'羽绒|鹅绒'),
        ('软壳', r'软壳'), ('硬壳', r'硬壳'), ('棉服', r'棉服|棉衣'),
        ('针织', r'针织'), ('牛仔', r'牛仔'),
    ),
    'scene_tags': (
        ('战术', r'战术'), ('户外', r'户外'), ('通勤', r'通勤'), ('商务', r'商务'),
        ('徒步登山', r'徒步|登山'), ('运动训练', r'运动|训练'),
        ('秋冬', r'秋冬|冬季'), ('夏季', r'夏季|春夏|薄款|凉感'),
        ('骑行摩托', r'骑行|摩托'), ('执勤外勤', r'执勤|外勤'),
    ),
}
TITLE_BLACKLIST = re.compile(
    r'^(?:全部宝贝|全部商品|查看全部|店铺|首页|新品|上新|销量|价格|筛选|综合|收藏|加购|加入购物车|'
    r'立即购买|领券|领券购买|客服|分享|进店|关注|进店逛逛|联系客服|包邮|预售|广告|推荐|直播|'
    r'旗舰店|专营店|授权店|宝贝|商品|评价|详情|参数|规格|服务|保障|运费|发货|配送|优惠|活动|'
    r'券后|到手价|已售.*|月销.*|¥.*|￥.*|[\d\s.,%+¥￥-]+|[0-9]+人.*|.*旗舰店|.*专营店|.*授权店)$')


def _extract_ids(text: str) -> list[str]:
    ids: list[str] = []
    for m in ID_RE.finditer(text or ''):
        value = m.group(1) or m.group(2)
        if value and value not in ids:
            ids.append(value)
    return ids


def _title_candidates(lines: list[str]) -> list[str]:
    result: list[str] = []
    for s in lines:
        t = (s or '').strip()
        if len(t) < 6 or not re.search(r'[\u4e00-\u9fffA-Za-z]', t):
            continue
        if PRICE_NODE_RE.search(t) or SALES_RE.search(t):
            continue
        if TITLE_BLACKLIST.match(t):
            continue
        if t.startswith('http') or 'item.htm' in t or 'detail.tmall' in t:
            continue
        if re.match(r'^(?:收藏|加购|加入购物车|立即购买|领券|进店|关注|客服|分享|广告|推荐|直播)', t):
            continue
        if t not in result:
            result.append(t)
    return result


def _card_prices(lines: list[str]) -> tuple[dict | None, list[dict]]:
    joined = ' '.join(lines)
    found: list[dict] = []
    for line in lines:
        for m in PRICE_NODE_RE.finditer(line):
            rest = line[m.end():]
            if re.match(r'\s*(?:起|至|[-~～—]|/|每|万|千)', rest):
                continue
            cents = round(float(m.group(1)) * 100)
            if cents <= 0:
                continue
            context = line[:m.start()] + ' ' + joined
            if '券后' in context:
                label = '券后价'
            elif '预估' in context or '预计' in context or '到手' in context:
                label = '到手价'
            elif '活动' in context:
                label = '活动价'
            else:
                label = '列表价'
            found.append({'label': label, 'cents': cents, 'text': line.strip()})
    if not found:
        return None, []
    labeled = [p for p in found if p['label'] != '列表价']
    if labeled:
        labeled.sort(key=lambda p: p['cents'])
        return labeled[0], found
    found.sort(key=lambda p: p['cents'])
    return found[0], found


def extract_sales(lines: list[str]) -> str:
    for i, s in enumerate(lines):
        t = s.strip()
        m = SALES_RE.search(t)
        if m:
            return t if len(t) <= 30 else m.group(0)
        if t in ('已售', '月销', '已卖', '销量') and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if re.fullmatch(r'[0-9.万千wW+]+\s*[件人]?', nxt):
                return f'{t} {nxt}'
    return ''


def extract_title_tags(title: str) -> dict:
    """标题命中的功能/面料/场景标签：独立派生字段，不推断用户人口画像。"""
    t = title or ''
    out = {}
    for key, rules in TAG_RULES.items():
        seen: list[str] = []
        for name, rx in rules:
            if re.search(rx, t, re.I) and name not in seen:
                seen.append(name)
        out[key] = seen
    return out


def classify_category(title: str) -> str:
    for rx, name in CATEGORY_RULES:
        if rx.search(title or ''):
            return name
    return '未分类'


def mask_text(s: str) -> str:
    s = re.sub(r'https?://\S+|www\.\S+', '[链接已脱敏]', s)
    s = re.sub(r'[\w.+-]+@[\w-]+\.[\w.-]+', '[邮箱已脱敏]', s)
    s = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '1**********', s)
    s = re.sub(r'@[\w\u4e00-\u9fff.-]{2,30}', '@***', s)
    s = re.sub(r'(?<!\d)\d{7,}(?!\d)', '[数字已脱敏]', s)
    s = re.sub(r'(?:收货人|收货地址|详细地址|手机号|联系电话)\s*[:：]?\s*\S+', '[个人信息已脱敏]', s)
    return s.strip()


def _inside(bounds: tuple[int, int, int, int] | None, point: tuple[int, int] | None) -> bool:
    if not bounds or not point:
        return False
    x1, y1, x2, y2 = bounds
    return x1 <= point[0] < x2 and y1 <= point[1] < y2


def _find_text_center(container: UINode, text: str) -> tuple[int, int] | None:
    for node in container.iter_subtree():
        if node.bounds and text in node.own_lines():
            return node.center()
    return None


@dataclass
class Card:
    key: str
    item_id: str
    title: str
    tap: tuple[int, int]
    price_label: str
    price_cents: int | None
    price_text: str
    sales: str
    brand_state: str
    brand_evidence: str
    lines: list[str] = field(default_factory=list)
    raw_evidence: dict = field(default_factory=dict)


def extract_cards(ui: UI, shop: dict) -> tuple[dict[str, Card], int]:
    """从当前列表页提取商品卡。真实淘宝列表卡通常不暴露商品 ID，使用标题指纹作为临时键。"""
    max_x, max_y = ui.max_extent()
    screen_area = max(1, max_x * max_y)
    raw: list[tuple[tuple[int, int, int, int], list[str], str, tuple[int, int], dict, list[str]]] = []
    unrecognized = 0

    # 策略 1：可点击容器内同时含标题与价格
    for node in ui.taobao:
        if not node.clickable or not node.bounds:
            continue
        if node.area() > screen_area * 0.65:
            continue
        lines = node.subtree_lines()
        if len(lines) < 2:
            continue
        price, _ = _card_prices(lines)
        if not price:
            continue
        titles = _title_candidates(lines)
        if not titles:
            continue
        title = max(titles, key=len)
        tap = _find_text_center(node, title) or node.center()
        if not tap:
            continue
        ids = _extract_ids(' '.join(lines))
        raw.append((node.bounds, lines, title, tap, price, ids))

    covered: list[tuple[int, int, int, int]] = [r[0] for r in raw]

    # 策略 2：价格节点 + 最近可点击容器/几何聚类（兼容 clickable 标记缺失或覆盖层）
    for pn in ui.taobao:
        if not pn.bounds:
            continue
        own = pn.own_lines()
        if not own or not PRICE_NODE_RE.search(' '.join(own)):
            continue
        point = pn.center()
        if not point or any(_inside(b, point) for b in covered):
            continue
        if SALES_RE.search(' '.join(own)):
            continue
        anc = safe_clickable(pn)
        if anc is not None and anc.area() > screen_area * 0.65:
            anc = None
        if anc is None:
            containers = [n for n in ui.taobao if n.clickable and n.bounds and n.contains(*point)
                          and n.area() <= screen_area * 0.65]
            anc = min(containers, key=lambda n: n.area()) if containers else None
        if anc is not None:
            lines = anc.subtree_lines()
            if not _card_prices(lines)[0]:
                lines = lines + own
            titles = _title_candidates(lines)
            if not titles:
                unrecognized += 1
                continue
            title = max(titles, key=len)
            tap = _find_text_center(anc, title) or anc.center()
            bounds = anc.bounds
        else:
            candidates: list[tuple[int, UINode, str]] = []
            for tn in ui.taobao:
                if not tn.bounds or tn is pn:
                    continue
                tlines = _title_candidates(tn.own_lines())
                if not tlines:
                    continue
                tc = tn.center()
                if not tc:
                    continue
                if abs(tc[0] - point[0]) > max(400, (max_x or 1080) * 0.45):
                    continue
                dy = point[1] - tc[1]
                if -80 <= dy <= 420:
                    candidates.append((abs(dy), tn, tlines[0]))
            if not candidates:
                unrecognized += 1
                continue
            candidates.sort(key=lambda x: x[0])
            _, tn, title = candidates[0]
            lines = [title] + own
            tap = tn.center()
            bounds = (point[0] - 10, point[1] - 10, point[0] + 10, point[1] + 10)
        if not tap:
            continue
        price, _ = _card_prices(lines)
        if not price:
            unrecognized += 1
            continue
        ids = _extract_ids(' '.join(lines))
        raw.append((bounds, lines, title, tap, price, ids))
        covered.append(bounds)

    cards: dict[str, Card] = {}
    seen_fp: set[str] = set()
    for bounds, lines, title, tap, price, ids in raw:
        item_id = ids[0] if len(ids) == 1 else (ids[0] if ids else '')
        fp = hashlib.sha1(norm_text(title).encode('utf-8')).hexdigest()[:12]
        key = item_id or ('fp:' + fp)
        if key in cards or ('fp:' + fp) in seen_fp:
            continue
        fp_key = 'fp:' + fp
        if key in cards or fp_key in seen_fp:
            continue
        brand_state, brand_ev = classify_brand(title, shop)
        cards[key] = Card(
            key=key, item_id=item_id, title=title, tap=tap,
            price_label=price['label'], price_cents=price['cents'], price_text=price['text'],
            sales=extract_sales(lines), brand_state=brand_state, brand_evidence=brand_ev, lines=lines,
        )
        seen_fp.add(fp_key)
    return cards, unrecognized


def parse_list_total(words: list[str]) -> tuple[str, int | None]:
    joined = ' '.join(words)
    for rx in TOTAL_RES:
        m = rx.search(joined)
        if m:
            return m.group(0), int(m.group(1))
    return '', None


# ---------------------------------------------------------------------------
# 店铺导航
# ---------------------------------------------------------------------------

def name_in_ui(ui: UI, name) -> bool:
    if isinstance(name, dict):
        name = name.get('name', '')
    target = norm_text(name)
    if not target:
        return False
    for w in ui.words():
        nw = norm_text(w)
        if target and target in nw:
            return True
        if len(target) >= 4 and target[:4] in nw and re.search(r'店铺|旗舰店|专营店|授权店|官方', w):
            return True
    return False


SORT_TABS = ('综合', '销量', '新品', '价格', '筛选')


def has_sort_bar(ui: UI) -> bool:
    joined = ' '.join(ui.words())
    return sum(1 for m in SORT_TABS if m in joined) >= 2


def is_list_screen(ui: UI, shop: dict) -> bool:
    if has_detail_markers(ui):
        return False
    words = ui.words()
    joined = ' '.join(words)
    if any(LIST_END_RE.search(w) for w in words):
        return True
    price_count = sum(1 for w in words if PRICE_NODE_RE.search(w))
    if has_sort_bar(ui) and price_count >= 1:
        return True
    if name_in_ui(ui, shop) and price_count >= 1:
        # 店铺首页也可能有推荐位价格；首页通常有“首页/关注/进店/店铺推荐”等标记
        if not all_items_entries(ui):
            return True
        if not re.search(r'首页|关注|进店|店铺推荐|店铺上新', joined):
            return True
    return False


def has_detail_markers(ui: UI) -> bool:
    joined = ' '.join(ui.words())
    return any(m in joined for m in DETAIL_MARKERS)


def all_items_entries(ui: UI) -> list[tuple[UINode, UINode, tuple[int, int]]]:
    scored: list[tuple[int, int, int, UINode, UINode, tuple[int, int]]] = []
    order = 0
    for node in ui.taobao:
        for line in node.own_lines():
            if not ALL_ITEMS_RE.search(line) or len(line) > 30:
                continue
            order += 1
            target = safe_clickable(node) or clickable_descendant(node) or node
            tap = node.center() or target.center()
            if not tap:
                continue
            text = line.strip()
            if re.match(r'^全部(?:宝贝|商品)', text):
                score = 3
            elif re.match(r'^查看全部', text):
                score = 2
            elif re.match(r'^全部\s*[\(（]\s*\d+\s*[\)）]', text):
                score = 2
            else:
                score = 1
            scored.append((score, tap[1], order, node, target, tap))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    unique: list[tuple[UINode, UINode, tuple[int, int]]] = []
    seen: set[tuple[int, int]] = set()
    for _, _, _, node, target, tap in scored:
        if tap in seen:
            continue
        seen.add(tap)
        unique.append((node, target, tap))
    return unique


def _wait_read(predicate, tries: int = 4, delay: float = 0.8) -> UI | None:
    for i in range(tries):
        try:
            ui = read()
            if predicate(ui):
                return ui
        except AccessBlocked:
            raise
        except ValueError:
            pass
        if i < tries - 1:
            time.sleep(delay)
    return None


def open_shop(shop: dict) -> UI:
    shell('shell', 'am', 'start', '-a', 'android.intent.action.VIEW', '-d', shop['url'],
          '-p', TAOBAO_PACKAGE)
    time.sleep(1.2)
    last_error: Exception | None = None
    for i in range(4):
        try:
            ui = read()
            if name_in_ui(ui, shop['name']):
                return ui
        except AccessBlocked:
            raise
        except ValueError as exc:
            last_error = exc
        time.sleep(0.8)
    if last_error and str(last_error).startswith('未识别淘宝页面'):
        raise ValueError('打开店铺后未进入淘宝页面，请确认手机已解锁、淘宝已登录且网络正常。')
    raise ValueError('店铺全名未匹配，请核对链接与淘宝页面（未找到：' + shop['name'] + '）')


def enter_all_items(shop: dict) -> UI:
    ui: UI | None = None
    for _ in range(4):
        if ui is None:
            try:
                ui = read()
            except AccessBlocked:
                raise
            except ValueError:
                time.sleep(0.7)
                continue
        if is_list_screen(ui, shop) and extract_cards(ui, shop)[0]:
            return ui
        entries = all_items_entries(ui)
        if entries:
            _, _, tap = entries[0]
            tap_xy(*tap)
            time.sleep(0.8)
            for _ in range(4):
                try:
                    new = read()
                except AccessBlocked:
                    raise
                except ValueError:
                    time.sleep(0.6)
                    continue
                if is_list_screen(new, shop):
                    return new
                if name_in_ui(new, shop):
                    break
                time.sleep(0.6)
            ui = None
            continue
        swipe_up(ui)
        time.sleep(1.0)
        ui = None
    raise ValueError('未定位唯一的全部宝贝入口，需校准真机节点。')


def recover_to_list(shop: dict) -> UI:
    for _ in range(2):
        try:
            ui = read()
            if is_list_screen(ui, shop):
                return ui
            if name_in_ui(ui, shop) and all_items_entries(ui):
                return enter_all_items(shop)
            if has_detail_markers(ui):
                press_back()
                time.sleep(0.8)
                continue
        except AccessBlocked:
            raise
        except ValueError:
            pass
        time.sleep(0.5)
    ui = open_shop(shop)
    return enter_all_items(shop)


def go_back_to_list(shop: dict) -> UI:
    try:
        ui = read()
        if is_list_screen(ui, shop):
            return ui
    except AccessBlocked:
        raise
    except ValueError:
        pass
    press_back()
    time.sleep(0.8)
    for _ in range(4):
        try:
            ui = read()
        except AccessBlocked:
            raise
        except ValueError:
            time.sleep(0.5)
            continue
        if is_list_screen(ui, shop):
            return ui
        if name_in_ui(ui, shop) and all_items_entries(ui):
            return enter_all_items(shop)
        if has_detail_markers(ui):
            time.sleep(0.5)
            continue
        break
    try:
        press_back()
        time.sleep(0.8)
        ui = read()
        if is_list_screen(ui, shop):
            return ui
    except AccessBlocked:
        raise
    except ValueError:
        pass
    return recover_to_list(shop)


# ---------------------------------------------------------------------------
# 详情页解析
# ---------------------------------------------------------------------------

_OCR_FOLD = str.maketrans({'i': '1', 'l': '1', '|': '1', '!': '1', 'o': '0', 's': '5', 'b': '8', 'g': '6', 'z': '2'})


def ocr_fold(s: str) -> str:
    """比较 OCR 文本时再折叠常见形近字符（1/I/l、0/O、B/8 等），仅用于标题相似判断。"""
    return norm_text(s).translate(_OCR_FOLD)


def _titles_match(a: str, b: str) -> bool:
    na = norm_text(a).replace('…', '').replace('...', '')
    nb = norm_text(b).replace('…', '').replace('...', '')
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    n = min(6, len(na), len(nb))
    if n >= 4 and na[:n] == nb[:n]:
        return True
    # 列表卡 OCR 截断且末尾字符常误读：短标题去掉末字后仍是详情标题的前缀
    if len(na) >= 5 and na[:-1] in nb:
        return True
    if len(nb) >= 5 and nb[:-1] in na:
        return True
    # 末尾是 OCR 噪声的 ASCII 字符（如“〖冰爽裤〗0”）：去掉噪声后是详情标题的一部分
    for s, other in ((na, nb), (nb, na)):
        if len(s) >= 4 and s[-1].isascii() and len(s[:-1]) >= 3 and s[:-1] in other:
            return True
    if SequenceMatcher(None, na, nb).ratio() >= 0.55:
        return True
    fa, fb = ocr_fold(a), ocr_fold(b)
    if fa and fb and (fa in fb or fb in fa):
        return True
    if len(fa) >= 5 and fa[:-1] in fb:
        return True
    return SequenceMatcher(None, fa, fb).ratio() >= 0.6


def parse_detail(ui: UI, card: Card, shop: dict) -> dict:
    lines = ui.words()
    joined = ' '.join(lines)
    shop_ok = name_in_ui(ui, shop['name'])
    titles = _title_candidates(lines)
    title = ''
    best_ratio = -1.0
    for t in titles:
        if norm_text(t) == norm_text(shop['name']):
            continue
        ratio = SequenceMatcher(None, norm_text(card.title), norm_text(t)).ratio()
        if _titles_match(card.title, t):
            ratio = max(ratio, 0.9)
        if ratio > best_ratio:
            best_ratio = ratio
            title = t
    if not title:
        if norm_text(card.title) and norm_text(card.title) in norm_text(joined):
            title = card.title
            title_ok = True
        else:
            title = card.title
            title_ok = False
    else:
        title_ok = _titles_match(card.title, title)

    detail_ids = _extract_ids(joined)
    id_mismatch = False
    if detail_ids:
        if card.item_id and card.item_id != detail_ids[0]:
            item_id = card.item_id  # 保留列表来源 ID，详情 ID 不一致只标记待核实，不悄悄改写
            id_mismatch = True
        else:
            item_id = detail_ids[0]
        if len(detail_ids) > 1:
            id_mismatch = True
    elif card.item_id:
        item_id = card.item_id
    else:
        item_id = ''
    id_status = '已识别' if item_id else '未识别'

    prices = [[label, cents] for label, cents in price_hits(lines)]
    sales = extract_sales(lines)
    m = ARTICLE_RE.search(joined)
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
        if t == title or len(t) > 60 or len(t) < 2:
            continue
        if re.search(r'券|满\s*\d+\s*减|优惠|补贴|折扣|淘金币|红包|立减|直降|赠', t) and t not in discounts:
            discounts.append(t)
        if len(discounts) >= 8:
            break
    review_entry = ''
    for s in lines:
        t = s.strip()
        if len(t) <= 40 and (re.match(r'^(?:评价|评论|买家秀|口碑)\s*[\(（]?\s*\d*\s*[\)）]?', t)
                             or re.search(r'(?:评价|评论|买家秀|口碑)\s*[\(（]\s*\d+\s*[\)）]', t)):
            review_entry = t
            break
    category = classify_category(title)
    brand_state, brand_ev = classify_brand(title, shop)
    if brand_state == 'unknown':
        # 详情标题缺失时再看列表标题
        alt_state, alt_ev = classify_brand(card.title, shop)
        if alt_state != 'unknown':
            brand_state, brand_ev = alt_state, alt_ev

    issues: list[str] = []
    if not shop_ok:
        issues.append('详情页未见店铺全名')
    if not title_ok:
        issues.append('详情标题与列表不一致')
    if id_mismatch:
        issues.append('商品ID存在多个或与列表不一致')
    if id_status == '未识别':
        issues.append('商品ID未识别')
    if brand_state == 'other':
        state = STATE_OTHER
        issues.append('详情命中其他品牌：' + brand_ev)
    else:
        if brand_state == 'unknown':
            if shop['slot'] == 0:
                brand_ev = '用户指定的官方旗舰店；标题未含品牌词'
            else:
                issues.append('疑似项：未识别目标品牌词')
        if issues and (not shop_ok or not title_ok or id_mismatch or (brand_state == 'unknown' and shop['slot'] != 0)):
            state = STATE_VERIFY
        elif not prices:
            state = STATE_NO_PRICE
        else:
            state = STATE_PRICE
    note = '；'.join(issues)
    return {
        'title': title, 'shop_verified': int(shop_ok), 'title_verified': int(title_ok),
        'item_id': item_id, 'id_status': id_status, 'prices': prices, 'sales': sales,
        'article_no': article_no, 'category': category, 'sku_options': sku_options,
        'discounts': discounts, 'review_entry': review_entry, 'brand_state': brand_state,
        'brand_evidence': brand_ev, 'state': state, 'note': note,
    }


def ocr_item_id() -> str:
    """可选本地 OCR：仅当页面节点与分享链接都读不到商品 ID 时使用。
    截图只写入临时文件、本地 OCR 后立即删除；不保存、不上传。无 tesseract 时返回空串。"""
    adb = find_adb()
    tess = shutil.which('tesseract')
    if not adb or not tess:
        return ''
    fd, path = tempfile.mkstemp(suffix='.png')
    os.close(fd)
    try:
        raw = shell('exec-out', 'screencap', '-p')
        with open(path, 'wb') as fh:
            fh.write(raw)
        res = subprocess.run([tess, path, 'stdout', '-l', 'chi_sim+eng'],
                             capture_output=True, timeout=40)
        text = (res.stdout or b'').decode('utf-8', 'replace')
    except Exception:
        return ''
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    ids = _extract_ids(re.sub(r'\s+', '', text))
    return ids[0] if len(ids) == 1 else ''


def _open_detail(card: Card, shop: dict) -> UI | None:
    for _ in range(2):
        tap_xy(*card.tap)
        time.sleep(0.8)
        last_ui: UI | None = None
        for _ in range(4):
            try:
                ui = read()
            except AccessBlocked:
                raise
            except ValueError:
                time.sleep(0.6)
                continue
            last_ui = ui
            if has_detail_markers(ui):
                return ui
            time.sleep(0.6)
        if last_ui is not None and not is_list_screen(last_ui, shop):
            # 未知弹窗/页面：不盲目重复点击，按临时失败处理
            return None
    return None


def capture_review_page(detail_ui: UI, entry_text: str, shop: dict) -> tuple[list[dict], UI | None]:
    node = None
    for n in detail_ui.taobao:
        if entry_text in n.own_lines():
            node = n
            break
    if node is None:
        return [], detail_ui
    target = safe_clickable(node) or node
    tap = node.center() or (target.center() if target else None)
    if not tap:
        return [], detail_ui
    tap_xy(*tap)
    time.sleep(1.0)
    page: UI | None = None
    for _ in range(3):
        try:
            page = read()
        except AccessBlocked:
            raise
        except ValueError:
            time.sleep(0.5)
            continue
        if page.signature() != detail_ui.signature():
            break
        page = None
        time.sleep(0.5)
    if page is None or page.signature() == detail_ui.signature():
        return [], detail_ui
    reviews: list[dict] = []
    for line in page.words():
        t = line.strip()
        if len(t) < 12 or len(t) > 500:
            continue
        if re.match(r'^(?:全部|好评|中评|差评|追评|有图|视频|评价|评论|买家秀|综合|最新|最热|返回|分享|收藏|\d+人)', t):
            continue
        if PRICE_NODE_RE.search(t):
            continue
        masked = mask_text(t)
        if len(masked) >= 8:
            reviews.append({'text_masked': masked})
        if len(reviews) >= 10:
            break
    back_ui: UI | None = None
    press_back()
    time.sleep(0.8)
    for _ in range(3):
        try:
            cand = read()
        except AccessBlocked:
            raise
        except ValueError:
            time.sleep(0.5)
            continue
        if has_detail_markers(cand):
            back_ui = cand
            break
        time.sleep(0.4)
    return reviews, back_ui or detail_ui


# ---------------------------------------------------------------------------
# 存储与巡查主流程
# ---------------------------------------------------------------------------

def _table_cols(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f'PRAGMA table_info({table})')]


def _archive_history(db: sqlite3.Connection, kind: str, shop: str, item_key: str,
                     data: dict, reason: str, alias: str = '') -> None:
    db.execute('''CREATE TABLE IF NOT EXISTS history_archive(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, shop TEXT, item_key TEXT DEFAULT '',
        alias TEXT DEFAULT '', data_json TEXT DEFAULT '{}', reason TEXT DEFAULT '',
        archived_at TEXT DEFAULT '')''')
    db.execute('''INSERT INTO history_archive(kind,shop,item_key,alias,data_json,reason,archived_at)
                  VALUES(?,?,?,?,?,?,?)''',
               (kind, shop, item_key, alias, json.dumps(data, ensure_ascii=False, default=str),
                reason, now_iso()))


def _rename_item_key(db: sqlite3.Connection, shop_url: str, old: str, new: str) -> None:
    """别名迁移但不丢历史：原键写 aliases；冲突的旧 visits/reviews 先进 history_archive；
    observations 保留 raw_item_key 原始键。"""
    if old == new:
        return
    db.execute('INSERT OR REPLACE INTO aliases(shop,alias,item_key) VALUES(?,?,?)', (shop_url, old, new))
    obs_cols = _table_cols(db, 'observations')
    if 'raw_item_key' in obs_cols:
        db.execute('''UPDATE observations SET raw_item_key=CASE WHEN COALESCE(raw_item_key,'')='' THEN ? ELSE raw_item_key END,
                      item_key=? WHERE shop=? AND item_key=?''', (old, new, shop_url, old))
    else:
        db.execute('UPDATE observations SET item_key=? WHERE shop=? AND item_key=?', (new, shop_url, old))
    rev_cols = _table_cols(db, 'reviews')
    rev_rows = db.execute('SELECT * FROM reviews WHERE shop=? AND item_key=?', (shop_url, old)).fetchall()
    db.execute('UPDATE OR IGNORE reviews SET item_key=? WHERE shop=? AND item_key=?', (new, shop_url, old))
    # 仅保留未能迁移的重复冲突评论到归档，然后才删除旧键行
    remaining = db.execute('SELECT * FROM reviews WHERE shop=? AND item_key=?', (shop_url, old)).fetchall()
    rem_cols = _table_cols(db, 'reviews')
    for r in remaining:
        _archive_history(db, 'review', shop_url, old, dict(zip(rem_cols, r)),
                         '别名迁移时同键评论冲突（UNIQUE shop,item_key,text_masked）', alias=new)
    db.execute('DELETE FROM reviews WHERE shop=? AND item_key=?', (shop_url, old))
    exists = db.execute('SELECT 1 FROM visits WHERE shop=? AND item_key=?', (shop_url, new)).fetchone()
    if exists:
        old_rows = db.execute('SELECT * FROM visits WHERE shop=? AND item_key=?', (shop_url, old)).fetchall()
        vcols = _table_cols(db, 'visits')
        for r in old_rows:
            _archive_history(db, 'visit', shop_url, old, dict(zip(vcols, r)),
                             '别名迁移时新键已存在，旧占位访问记录归档保留', alias=new)
        db.execute('DELETE FROM visits WHERE shop=? AND item_key=?', (shop_url, old))
    else:
        db.execute('UPDATE visits SET item_key=? WHERE shop=? AND item_key=?', (new, shop_url, old))


def _canonicalize_cards(db: sqlite3.Connection, shop_url: str, cards: dict[str, Card]) -> dict[str, Card]:
    out: dict[str, Card] = {}
    for key, card in cards.items():
        row = db.execute('SELECT item_key FROM aliases WHERE shop=? AND alias=?', (shop_url, key)).fetchone()
        canonical = row[0] if row else key
        card.key = canonical
        if canonical not in out:
            out[canonical] = card
    return out


def _title_display_for(detail: dict, card: Card) -> str:
    # 展示候选：优先核对一致的详情标题；不一致时保留列表标题并注明（原始候选另存证据）
    if detail.get('title_verified'):
        return detail.get('title') or card.title
    return detail.get('title') or card.title


def _persist_result(db: sqlite3.Connection, shop: dict, old_key: str, card: Card, detail: dict,
                    reviews: list[dict], batch_id: int, *, survey_id: int | None = None) -> str:
    final_key = detail['item_id'] or old_key
    requested = detail.get('requested_fields')
    if requested is None:
        requested = {'title', 'prices', 'sales', 'article_no', 'category', 'sku_options',
                     'discounts', 'review_entry'}
    else:
        requested = set(requested)
    raw_evidence = detail.get('raw_evidence') if isinstance(detail.get('raw_evidence'), dict) else {}
    card_evidence = getattr(card, 'raw_evidence', None)
    stamp = now_iso()
    # 0) 原始证据：在任何迁移/更新前追加保存（v2 表存在且指定了调查批次）
    task_id = None
    evidence_id = None
    if survey_id is not None:
        import skuv2
        if skuv2.has_v2(db):
            task_id = skuv2.create_task(
                db, survey_id, shop['url'], shop['name'], detail.get('item_id') or '',
                final_key if not detail.get('item_id') else (detail.get('item_id') or final_key),
                source='list_new', title=detail.get('title') or card.title,
                title_source='raw_evidence_derived')
            if card_evidence:
                skuv2.insert_raw_evidence(
                    db, survey_id, task_id, shop['url'], detail.get('item_id') or '', final_key,
                    batch_id, 'list_card_raw', card_evidence, collected_at=stamp,
                    note='列表卡 OCR 原始行与候选（截断前）；未用于单独判定商品身份')
            if raw_evidence:
                evidence_id = skuv2.insert_raw_evidence(
                    db, survey_id, task_id, shop['url'], detail.get('item_id') or '', final_key,
                    batch_id, 'detail_raw', raw_evidence, collected_at=stamp,
                    note='详情原始证据（白名单商品字段，单次解码 Intent + 节点原文，先保存后解析）')
    _rename_item_key(db, shop['url'], old_key, final_key)
    old_row = db.execute('SELECT * FROM visits WHERE shop=? AND item_key=?', (shop['url'], final_key)).fetchone()
    old = dict(zip(_table_cols(db, 'visits'), old_row)) if old_row else {}
    display_title = _title_display_for(detail, card)
    title = display_title if 'title' in requested else (old.get('title') or display_title)
    prices_json = json.dumps(detail['prices'], ensure_ascii=False) if 'prices' in requested else (old.get('prices') or '[]')
    sales = detail.get('sales') if 'sales' in requested else (old.get('sales') or '')
    sku_json = (json.dumps(detail.get('sku_options') or [], ensure_ascii=False)
                if 'sku_options' in requested else (old.get('sku_options') or '[]'))
    disc_json = (json.dumps(detail.get('discounts') or [], ensure_ascii=False)
                 if 'discounts' in requested else (old.get('discounts') or '[]'))
    review_entry = (detail.get('review_entry') or '') if 'review_entry' in requested else (old.get('review_entry') or '')
    article_no = detail.get('article_no') if 'article_no' in requested else (old.get('article_no') or '')
    category = detail.get('category') if 'category' in requested else (old.get('category') or '')
    cur = db.execute('''UPDATE visits SET item_id=?, title=?, prices=?, sales=?, state=?, note=?,
        article_no=?, category=?, sku_options=?, discounts=?, review_entry=?, id_status=?,
        shop_verified=?, title_verified=?, brand_evidence=?, last_batch=?, stamp=CURRENT_TIMESTAMP
        WHERE shop=? AND item_key=?''',
                     (detail['item_id'], title, prices_json, sales, detail['state'],
                      detail['note'], article_no, category, sku_json, disc_json,
                      review_entry, detail['id_status'], detail['shop_verified'],
                      detail['title_verified'], detail['brand_evidence'], batch_id, shop['url'], final_key))
    if cur.rowcount == 0:
        db.execute('''INSERT INTO visits(shop,item_key,item_id,title,list_title,list_price,prices,sales,state,note,
            article_no,category,sku_options,discounts,review_entry,id_status,shop_verified,title_verified,
            brand_evidence,first_batch,last_batch,stamp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)''',
                   (shop['url'], final_key, detail['item_id'], title, card.title, card.price_text,
                    prices_json, sales, detail['state'], detail['note'], article_no,
                    category, sku_json, disc_json, review_entry, detail['id_status'],
                    detail['shop_verified'], detail['title_verified'], detail['brand_evidence'], batch_id, batch_id))
    db.execute('''INSERT INTO observations(batch,shop,item_key,stamp,prices,sales,state,note)
                  VALUES(?,?,?,?,?,?,?,?)''',
               (batch_id, shop['url'], final_key, stamp, prices_json, sales, detail['state'], detail['note']))
    db.commit()
    # 1) v2 基础观察独立提交（sku/review 未请求时保留旧值；不覆盖为空）
    if survey_id is not None and task_id is not None:
        try:
            import skuv2
            if skuv2.has_v2(db):
                skuv2.record_basic_observation(
                    db, survey_id, task_id, batch_id, shop['url'], detail.get('item_id') or '',
                    final_key, {**detail, 'sku_options': detail.get('sku_options') or [],
                               'requested_fields': requested},
                    card=card, evidence_id=evidence_id, raw_item_key=old_key,
                    sku_requested=('sku_options' in requested),
                    review_requested=('review_entry' in requested))
                ctx_status = detail.get('sku_capture_status')
                if ctx_status == '枚举不明' and task_id:
                    db.execute("UPDATE survey_tasks SET enumeration_status=?, enumeration_reason=? WHERE id=?",
                               ('面板加载失败', detail.get('sku_capture_reason') or '未确认无写入规格入口', task_id))
                    db.commit()
        except Exception:
            pass
    # 2) 评论独立提交
    for rv in reviews:
        db.execute('''INSERT OR IGNORE INTO reviews(shop,item_key,item_id,text_masked,spec,date,batch,stamp)
                      VALUES(?,?,?,?,?,?,?,?)''',
                   (shop['url'], final_key, detail['item_id'], rv['text_masked'], rv.get('spec', ''),
                    rv.get('date', ''), batch_id, stamp))
    db.commit()
    return final_key


def _mark_failed(db: sqlite3.Connection, shop: dict, card: Card, batch_id: int, reason: str, refresh: bool) -> None:
    row = db.execute('SELECT state, note FROM visits WHERE shop=? AND item_key=?', (shop['url'], card.key)).fetchone()
    prev_state = row[0] if row else PENDING
    if refresh and prev_state not in (PENDING, STATE_FAILED):
        note = ((row[1] + '；') if row and row[1] else '') + f'第{batch_id}批刷新失败：' + reason
        db.execute('UPDATE visits SET note=? WHERE shop=? AND item_key=?', (note[:500], shop['url'], card.key))
    else:
        db.execute('UPDATE visits SET state=?, note=?, last_batch=?, stamp=CURRENT_TIMESTAMP WHERE shop=? AND item_key=?',
                   (STATE_FAILED, reason, batch_id, shop['url'], card.key))
    db.commit()


def _walk_shop(db: sqlite3.Connection, shop: dict, batch_id: int, ctx: dict,
               limit: int, refresh: bool, capture_reviews: bool) -> str:
    ui = open_shop(shop)
    ui = enter_all_items(shop)
    consecutive_failures = 0
    while True:
        if ctx['steps'] >= limit:
            ctx['final_status'] = '达到批次上限'
            ctx['stop_reason'] = f'本批达到 {limit} 步上限，已保留断点，可继续。'
            return f"{shop['name']}：本批达到 {limit} 步上限，已保留进度，可继续。"
        if not is_list_screen(ui, shop):
            ui = recover_to_list(shop)
        sig = ui.signature()
        cards, unrecognized = extract_cards(ui, shop)
        cards = _canonicalize_cards(db, shop['url'], cards)
        if sig not in ctx['screen_sigs']:
            ctx['screen_sigs'].add(sig)
            ctx['unrecognized'] += unrecognized
        total_text, total = parse_list_total(ui.words())
        if total is not None:
            ctx['list_total'] = total
            ctx['list_total_text'] = total_text
        elif total_text:
            ctx['list_total_text'] = total_text
        end_here = any(LIST_END_RE.search(w) for w in ui.words())
        if end_here:
            ctx['end_marker'] = True

        for key, card in cards.items():
            ctx['cards_seen'].add(key)
            exists = db.execute('SELECT state, item_id FROM visits WHERE shop=? AND item_key=?',
                                (shop['url'], key)).fetchone()
            if not exists:
                state = STATE_OTHER if card.brand_state == 'other' else PENDING
                note = card.brand_evidence if state == STATE_OTHER else ''
                db.execute('''INSERT OR IGNORE INTO visits(shop,item_key,item_id,title,list_title,list_price,
                    state,note,id_status,brand_evidence,first_batch,stamp)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)''',
                           (shop['url'], key, card.item_id, card.title, card.title, card.price_text,
                            state, note, '已识别' if card.item_id else '未识别', card.brand_evidence, batch_id))
                ctx['discovered'] += 1
            else:
                db.execute('''UPDATE visits SET list_title=?, list_price=?,
                    title=CASE WHEN state=? THEN ? ELSE title END,
                    item_id=CASE WHEN item_id='' AND ?<>'' THEN ? ELSE item_id END,
                    id_status=CASE WHEN item_id='' AND ?<>'' THEN '已识别' ELSE id_status END
                    WHERE shop=? AND item_key=?''',
                           (card.title, card.price_text, PENDING, card.title,
                            card.item_id, card.item_id, card.item_id, shop['url'], key))
        db.commit()

        done_batch = {r[0] for r in db.execute(
            'SELECT DISTINCT item_key FROM observations WHERE batch=? AND shop=?', (batch_id, shop['url']))}
        todo: list[Card] = []
        for key, card in cards.items():
            row = db.execute('SELECT state FROM visits WHERE shop=? AND item_key=?', (shop['url'], key)).fetchone()
            state = row[0] if row else PENDING
            if state == STATE_OTHER or key in done_batch or key in ctx['attempted']:
                continue
            if refresh or state == PENDING:
                todo.append(card)
        if todo:
            card = todo[0]
            ctx['steps'] += 1
            detail_ui = _open_detail(card, shop)
            if detail_ui is None:
                consecutive_failures += 1
                ctx['attempted'].add(card.key)
                _mark_failed(db, shop, card, batch_id, '详情页未打开（临时加载失败或页面改版）', refresh)
                ctx['note'].append('详情页未打开：' + card.title[:24])
                if consecutive_failures >= 2:
                    raise ValueError('连续详情页打开失败，页面可能改版或加载异常，已暂停并保留断点。')
                time.sleep(0.8)
                ui = recover_to_list(shop)
                continue
            consecutive_failures = 0
            detail = parse_detail(detail_ui, card, shop)
            if detail['id_status'] == '未识别':
                ocr_id = ocr_item_id()
                if ocr_id:
                    detail['item_id'] = ocr_id
                    detail['id_status'] = '已识别'
                    parts = [x for x in detail['note'].split('；') if x and x != '商品ID未识别']
                    parts.append('本地OCR核对商品ID')
                    detail['note'] = '；'.join(parts)
            reviews: list[dict] = []
            if capture_reviews and detail['review_entry'] and ctx['steps'] + 2 <= limit:
                reviews, detail_ui2 = capture_review_page(detail_ui, detail['review_entry'], shop)
                ctx['steps'] += 2
                if detail_ui2 is not None:
                    detail_ui = detail_ui2
            final_key = _persist_result(db, shop, card.key, card, detail, reviews, batch_id)
            ctx['attempted'].add(card.key)
            ctx['attempted'].add(final_key)
            ctx['visited'] += 1
            ctx['cards_done'] += 1
            ctx['steps'] += 1
            ui = go_back_to_list(shop)
            continue

        if end_here:
            ctx['final_status'] = '完成'
            ctx['stop_reason'] = ''
            return (f"{shop['name']}：已见列表末尾，本批访问 {ctx['visited']} 件，"
                    f"本批新发现 {ctx['discovered']} 件，列表未识别卡片 {ctx['unrecognized']} 个。")
        ctx['steps'] += 1
        before = ui.signature()
        new_ui: UI | None = None
        for attempt in range(3):
            swipe_up(ui)
            time.sleep(1.2 + attempt * 0.4)
            try:
                cand = read()
            except AccessBlocked:
                raise
            except ValueError:
                time.sleep(0.5)
                continue
            if cand.signature() != before:
                new_ui = cand
                break
        if new_ui is None:
            raise ValueError('列表没有新卡片且未见末尾标记，无法认定全店完成，已暂停并保留断点。')
        ui = new_ui


def describe_screen(ui: UI, shop: dict | None = None) -> dict:
    """输出脱敏后的当前页面结构摘要，用于真机节点校准；不写库、不保存截图。"""
    out: dict = {
        'node_count': len(ui.taobao),
        'words': [mask_text(w) for w in ui.words()][:200],
        'nodes': [],
    }
    for n in ui.taobao[:250]:
        out['nodes'].append({
            'cls': n.cls, 'rid': n.rid, 'text': mask_text(n.text)[:160],
            'desc': mask_text(n.desc)[:160], 'clickable': n.clickable, 'scrollable': n.scrollable,
            'bounds': list(n.bounds) if n.bounds else None,
        })
    if shop:
        cards, unrecognized = extract_cards(ui, shop)
        out.update({
            'shop_name_matched': name_in_ui(ui, shop),
            'is_list_screen': is_list_screen(ui, shop),
            'has_detail_markers': has_detail_markers(ui),
            'all_items_entries': len(all_items_entries(ui)),
            'list_total': list(parse_list_total(ui.words())),
            'price_hits': [list(x) for x in price_hits(ui.words())],
            'sales': extract_sales(ui.words()),
            'cards': [{
                'key': c.key, 'title': mask_text(c.title), 'tap': list(c.tap),
                'price_label': c.price_label, 'price_cents': c.price_cents,
                'sales': c.sales, 'brand_state': c.brand_state,
            } for c in cards.values()],
            'unrecognized_cards': unrecognized,
        })
    return out


def _write_meta(db: sqlite3.Connection, shop: dict, batch_id: int, ctx: dict) -> None:
    db.execute('''UPDATE list_meta SET list_total_text=?, list_total=?, end_marker=?, screens=?,
        unrecognized=?, cards_seen=?, cards_done=?, note=? WHERE shop=? AND batch=?''',
               (ctx.get('list_total_text', ''), ctx.get('list_total'), int(bool(ctx.get('end_marker'))),
                len(ctx.get('screen_sigs', [])), ctx.get('unrecognized', 0), len(ctx.get('cards_seen', [])),
                ctx.get('cards_done', 0), '；'.join(ctx.get('note', []))[:500], shop['url'], batch_id))


def walk(db: sqlite3.Connection, slot: int, limit: int = 100, refresh: bool = False,
         capture_reviews: bool = True, mode: str = '真机', with_sku: bool = True,
         resume: bool = True, survey_id: int | None = None,
         diagnostic_only: bool = False) -> str:
    if mode == '真机' and not diagnostic_only:
        if not with_sku:
            raise ValueError('正式任务必须全量 SKU；--no-sku 仅供 --diagnostic-only 诊断，禁止静默降级')
        try:
            import skuv2
            has_v2 = skuv2.has_v2(db)
            active = skuv2.active_survey_id(db) if has_v2 else None
        except Exception:
            has_v2, active = False, None
        if not has_v2 or (survey_id is None and active is None):
            raise ValueError('尚未初始化 SKU v2 调查批次：正式任务禁止在未迁移库上静默降级；'
                             '请先制作隔离副本并迁移，诊断请显式 --diagnostic-only')
        if survey_id is None:
            survey_id = active
    init(db)
    shop = get_shop(db, slot)
    kind = '刷新' if refresh else '调查'
    started = now_iso()
    cur = db.execute('''INSERT INTO batches(shop,shop_name,kind,mode,started,status,stop_reason)
                        VALUES(?,?,?,?,?,?,?)''',
                     (shop['url'], shop['name'], kind, mode, started, '运行中', ''))
    batch_id = int(cur.lastrowid)
    db.execute('INSERT OR REPLACE INTO list_meta(shop,batch) VALUES(?,?)', (shop['url'], batch_id))
    db.commit()
    ctx: dict = {
        'steps': 0, 'discovered': 0, 'visited': 0, 'screen_sigs': set(), 'unrecognized': 0,
        'cards_seen': set(), 'cards_done': 0, 'list_total_text': '', 'list_total': None,
        'end_marker': False, 'note': [], 'attempted': set(), 'final_status': '完成', 'stop_reason': '',
        'resumed_screen': False, 'batch_id': batch_id, 'survey_id': survey_id,
        'with_sku': with_sku, 'diagnostic_only': diagnostic_only,
    }
    result = ''
    try:
        ensure_device()
        if mode == '真机':
            # 真机：uiautomator + 本机 OCR + Activity Intent（回放/测试仍走下方 XML 夹具路径）
            import realwalk
            result = realwalk.walk_shop(db, shop, batch_id, ctx, limit, refresh, capture_reviews,
                                        with_sku=with_sku, resume=resume, survey_id=survey_id,
                                        diagnostic_only=diagnostic_only)
        else:
            if not with_sku:
                raise ValueError('正式任务必须全量 SKU；--no-sku 仅供诊断且回放模式不支持')
            result = _walk_shop(db, shop, batch_id, ctx, limit, refresh, capture_reviews)
    except Exception as exc:
        ctx['final_status'] = '中断'
        ctx['stop_reason'] = str(exc) if isinstance(exc, ValueError) else f'{type(exc).__name__}: {exc}'
        raise
    finally:
        finished = now_iso()
        try:
            db.execute('''UPDATE batches SET finished=?, status=?, stop_reason=?, steps=?, discovered=?,
                          visited=?, note=? WHERE id=?''',
                       (finished, ctx['final_status'], ctx['stop_reason'], ctx['steps'], ctx['discovered'],
                        ctx['visited'], '；'.join(ctx['note'])[:500], batch_id))
            _write_meta(db, shop, batch_id, ctx)
            db.commit()
        except sqlite3.Error:
            pass
    return result


# ---------------------------------------------------------------------------
# 覆盖度汇总（供 app / report 使用）
# ---------------------------------------------------------------------------

def shop_coverage(db: sqlite3.Connection, shop: dict) -> dict:
    url = shop['url']
    states = dict(db.execute('SELECT state, COUNT(*) FROM visits WHERE shop=? GROUP BY state', (url,)).fetchall())
    total = sum(states.values())
    pending = states.get(PENDING, 0)
    other = states.get(STATE_OTHER, 0)
    failed = states.get(STATE_FAILED, 0)
    pending_price = states.get(STATE_PRICE, 0)
    no_price = states.get(STATE_NO_PRICE, 0)
    verify = states.get(STATE_VERIFY, 0)
    visited = pending_price + no_price + verify
    id_unrecognized = db.execute(
        "SELECT COUNT(*) FROM visits WHERE shop=? AND id_status='未识别'", (url,)).fetchone()[0]
    batch = db.execute('''SELECT id,kind,mode,status,stop_reason,started,finished,steps,discovered,visited
                          FROM batches WHERE shop=? ORDER BY id DESC LIMIT 1''', (url,)).fetchone()
    meta = db.execute('''SELECT list_total_text,list_total,end_marker,screens,unrecognized,cards_seen,cards_done,note
                         FROM list_meta WHERE shop=? ORDER BY batch DESC LIMIT 1''', (url,)).fetchone()
    list_total_text, list_total, end_marker = (meta[0], meta[1], bool(meta[2])) if meta else ('', None, False)
    return {
        'shop': shop['name'], 'slot': shop['slot'], 'brand': shop['brand'], 'url': url,
        'list_total_text': list_total_text, 'list_total': list_total,
        'discovered': total, 'visited': visited, 'pending_visit': pending, 'failed': failed,
        'other_brand': other, 'pending_price': pending_price, 'no_price': no_price,
        'pending_verify': verify, 'unrecognized_id': id_unrecognized,
        'unrecognized_cards': meta[4] if meta else 0, 'end_marker': end_marker,
        'screens': meta[3] if meta else 0, 'cards_seen': meta[5] if meta else 0,
        'latest_batch': None if not batch else {
            'id': batch[0], 'kind': batch[1], 'mode': batch[2], 'status': batch[3],
            'stop_reason': batch[4], 'started': batch[5], 'finished': batch[6], 'steps': batch[7],
            'discovered': batch[8], 'visited': batch[9]},
        'complete': bool(end_marker and pending == 0 and failed == 0
                         and (list_total is None or total >= list_total)),
    }
