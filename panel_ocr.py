"""新版淘宝 SKU 底部弹层解析（OCR + 本地像素，不保存截图）。

固定结构（1080x2400，2026-12 实测）：
- y<860 为价格/库存固定头部；
- 860..2190 为可滚动规格区（颜色/尺码等）；列表模式下每行约 121px，
  颜色短标签可左右两列，长标签与尺码各占一整行；
- y>=2190 为底部确认区，本模块绝不产生该区域的点击坐标；
- 选中态为橙色文字/边框，缺货禁选为灰色文字 + “缺货”角标；
- 截图只在内存中放大/增强 OCR，绝不落盘或写数据库。
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from io import BytesIO
from typing import Any

import ocr
from ocr import OcrLine, OcrResult, compact

PANEL_Y0 = 860
PANEL_Y1 = 2190
ROW_STEP = 121

HEADER_RE = re.compile(
    r'^(?P<name>商品款式|颜色(?:分类)?|尺码|款式(?:分类)?|版型|裤长|规格|型号|套装|包规)'
    r'(?:\s*[（(]\s*(?P<count>\d+)\s*[）)])?$')
# 卡片式规格列表的分组标题（如“寒锋修身版系列（7）”）；仅用于分组归属与计数核对，不视为可选项
GROUP_HEADER_RE = re.compile(
    r'^(?P<group>[\u4e00-\u9fffA-Za-z]{2,12}版系列)'
    r'(?:\s*[（(]\s*(?P<count>\d+)\s*[）)])?$')
CARD_PRICE_RE = re.compile(r'[¥￥]\s*(?P<price>\d+(?:\.\d+)?)')
CARD_TAG_MARKERS = ('冬季', '薄绒', '厚款', '春秋', '夏季', '秋季', '四季', '加绒', '加厚',
                    '常规', '〖', '〗', '【', '】')
SIZE_CODE_RE = re.compile(r'^(?P<code>\d{2,3}/\d{2,3}[A-Za-z]?)')
NOISE_TOKENS = ('万人加购', '千人加', '缺货', '到货提醒', '列表', '大图', '全选', '找相似',
                '加入购物车', '确定', '关闭', '创建档案', '买家认为', '尺码推荐',
                '好评榜', '榜单', '已选', '近期热销', '回头客', '区别概览', '区别速览')
NOISE_LINE_RE = re.compile(
    r'^(?:万人加购|千人加|缺货|到货提醒|列表|大图|全选|找相似|加入购物车|确定|关闭|创建档案>?|'
    r'买家认为.*|尺码推荐.*|.*榜单.*|90[%％].*|.*人加购.*|.*人已买.*|'
    r'.*区别概览.*|.*区别速览.*|.*近期热.*|.*回头客.*)$')
REJECT_LABEL_RE = re.compile(
    r'(?:买家认为|创建档案|尺码推荐|推荐\s*\d|万人加购|千人加|人加购|榜单|好评榜|'
    r'区别概览|区别速览|速览|近期热|回头客|未命名规格|营销|好评如潮)')
# 旧适配器兼容：已知维度名白名单（未命名规格等不得作为合法维度）
KNOWN_DIM_NAMES = ('颜色', '尺码', '款式', '版型', '裤长', '规格', '型号', '套装', '包规', '材质')
FULL_SIZE_RE = re.compile(r'^(?P<code>\d{2,3}/\d{2,3}[A-Za-z]?)(?:[（(].*[）)])?$')


def _open_image(png: bytes | None):
    if not png:
        return None
    try:
        from PIL import Image
        return Image.open(BytesIO(png)).convert('RGB')
    except Exception:
        return None


def _lut(lo: int, span: int) -> list[int]:
    return [max(0, min(255, int((i - lo) * 255 / span))) for i in range(256)]


def panel_ocr_lines(res: OcrResult, variant: str = 'normal') -> list[OcrLine]:
    """对规格区裁剪/增强后 OCR，坐标映射回整屏坐标系（仅在内存处理）。"""
    image = _open_image(getattr(res, 'image_png', b''))
    if image is None:
        return [ln for ln in (res.lines or []) if PANEL_Y0 <= ln.cy <= PANEL_Y1]
    from PIL import Image
    w, h = image.size
    y0, y1 = PANEL_Y0, min(PANEL_Y1, h)
    crop = image.crop((0, y0, w, y1))
    if variant == 'normal':
        scale = 3
        up = crop.resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    elif variant == 'contrast':
        scale = 2
        g = crop.convert('L').resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
        up = g.point(_lut(180, 70))
    else:
        raise ValueError('未知弹层 OCR 预处理：' + str(variant))
    bio = BytesIO()
    up.save(bio, format='PNG')
    rr = ocr.recognize_png(bio.getvalue())
    out: list[OcrLine] = []
    for ln in rr.lines:
        x = int(round(ln.x / scale))
        y = int(round(ln.y / scale)) + y0
        ww = max(1, int(round(ln.w / scale)))
        hh = max(1, int(round(ln.h / scale)))
        out.append(OcrLine(ln.text, x, y, ww, hh))
    return out


def row_ocr_lines(image, row_y: float, *, half: int = 55, scale: int = 5,
                  lo: int = 190, span: int = 55) -> list[OcrLine]:
    """对单个选项行做高分辨率对比度 OCR（仅在内存）。"""
    if image is None:
        return []
    from PIL import Image
    y0 = max(0, int(round(row_y - half)))
    y1 = min(image.height, int(round(row_y + half)))
    if y1 - y0 < 20:
        return []
    crop = image.crop((0, y0, image.width, y1))
    g = crop.convert('L').resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    up = g.point(_lut(lo, span))
    bio = BytesIO()
    up.save(bio, format='PNG')
    rr = ocr.recognize_png(bio.getvalue())
    out: list[OcrLine] = []
    for ln in rr.lines:
        x = int(round(ln.x / scale))
        y = int(round(ln.y / scale)) + y0
        ww = max(1, int(round(ln.w / scale)))
        hh = max(1, int(round(ln.h / scale)))
        out.append(OcrLine(ln.text, x, y, ww, hh))
    return out


def _noise_line(text: str) -> bool:
    c = compact(text)
    if not c:
        return True
    if NOISE_LINE_RE.match(c):
        return True
    # 角标/按钮等单独噪声词
    if c in NOISE_TOKENS:
        return True
    return False


@dataclass
class Cell:
    raw: str
    bbox: tuple[int, int, int, int]
    lines: list[OcrLine] = field(default_factory=list)
    src: str = 'normal'


def parse_cells(lines: list[OcrLine], *, y_min: int = PANEL_Y0, y_max: int = PANEL_Y1,
                source: str = 'normal') -> list[dict]:
    """把 OCR 行按视觉行聚类，再按左右列合并成单元格。"""
    use: list[tuple[OcrLine, str]] = []
    for ln in lines or []:
        if not (y_min <= ln.cy <= y_max):
            continue
        c = compact(ln.text)
        if not c or ln.h < 20 or ln.w < 12:
            continue
        if _noise_line(c):
            continue
        use.append((ln, c))
    rows: list[dict] = []
    for ln, c in sorted(use, key=lambda z: (z[0].cy, z[0].x)):
        placed = None
        for row in rows:
            if abs(row['y'] - ln.cy) <= 28:
                placed = row
                break
        if placed is None:
            placed = {'y': float(ln.cy), 'lines': []}
            rows.append(placed)
        placed['lines'].append((ln, c))
    out: list[dict] = []
    for row in sorted(rows, key=lambda r: r['y']):
        row_lines = sorted(row['lines'], key=lambda z: z[0].x)
        # 缩略图区域的孤立单字符 OCR 噪声（如商品缩略图被误读为“公”“0”）位于同卡片主标签左侧，
        # 若右侧 150px 内有更长文本则丢弃，避免与标签粘连成“公极夜黑”。
        kept: list[tuple[OcrLine, str]] = []
        for n, c in row_lines:
            if len(c) == 1 and any(
                    m is not n and m.x > n.x and len(d) >= 2 and m.x - n.x2 <= 150
                    and abs(m.cy - n.cy) <= 30
                    for m, d in row_lines):
                continue
            kept.append((n, c))
        row_lines = kept
        if not row_lines:
            continue
        y = int(round(sum(n.cy for n, _ in row_lines) / len(row_lines)))
        cells: dict[int, Cell] = {}
        # 规格区列表模式可能为 2 列或 3 列卡片：按同一视觉行内相邻 OCR 框的水平间隔切分单元格，
        # 避免把 3 列布局的中列与左列拼接成一个标签（如“公极夜黑谍影灰”）。
        groups: list[list[tuple[OcrLine, str]]] = []
        cur: list[tuple[OcrLine, str]] = []
        for item in row_lines:
            if cur:
                cur_x2 = max(n.x2 for n, _ in cur)
                if item[0].x - cur_x2 > 42:
                    groups.append(cur)
                    cur = []
            cur.append(item)
        if cur:
            groups.append(cur)
        for col, seg in enumerate(groups[:6]):
            seg.sort(key=lambda z: z[0].x)
            text = ''.join(c for _, c in seg)
            x1 = min(n.x for n, _ in seg)
            y1 = min(n.y for n, _ in seg)
            x2 = max(n.x2 for n, _ in seg)
            y2 = max(n.y2 for n, _ in seg)
            cells[col] = Cell(raw=text, bbox=(x1, y1, x2, y2), lines=[n for n, _ in seg], src=source)
        if cells:
            out.append({'y': y, 'cells': cells})
    return out


def _merge_row_clusters(rows_list: list[list[dict]], tolerance: int = 36) -> list[dict]:
    clusters: list[dict] = []
    for rows in rows_list:
        for row in rows:
            target = None
            for cl in clusters:
                if abs(cl['y'] - row['y']) <= tolerance:
                    target = cl
                    break
            if target is None:
                target = {'ys': [], 'cells': {}}
                clusters.append(target)
            target['ys'].append(row['y'])
            target['y'] = min(target['ys'])
            for col, cell in row['cells'].items():
                target['cells'].setdefault(col, []).append(cell)
    out = []
    for cl in sorted(clusters, key=lambda c: min(c['ys'])):
        out.append({'y': int(round(min(cl['ys']))), 'cells': cl['cells']})
    return out


def is_plausible_option_label(dim: str, label: str) -> bool:
    """严格合法性检查（供旧适配器与测试复用）：拒绝营销噪声/OCR 变形/相邻尺码拼接。"""
    s = compact(label or '')
    if not s or len(s) > 40 or dim not in KNOWN_DIM_NAMES:
        return False
    if GROUP_HEADER_RE.match(s) or s.endswith('版系列') or s.endswith('系列'):
        return False
    if REJECT_LABEL_RE.search(s) or NOISE_LINE_RE.match(s):
        return False
    if dim == '尺码':
        if re.search(r'\d{2,3}/\d{2,3}[A-Za-z]?.*\d{2,3}/\d{2,3}', s):
            return False
        if re.search(r'\d{2,3}/\d{2,3}', s):
            return bool(FULL_SIZE_RE.match(s))
        base = re.split(r'[（(]', s, maxsplit=1)[0].strip()
        return bool(re.fullmatch(r'[A-Za-z0-9+]{1,5}|均码|加大码|小码|中码|大码', base))
    if s.count('（') != s.count('）') or s.count('(') != s.count(')'):
        return False
    if s.startswith(('（', '(', '/', '\\', '|', '丿', '忄')):
        return False
    if re.search(r'[丿忄|\\\[\]{}<>]|[�]', s):
        return False
    if re.match(r'^[a-z][\u4e00-\u9fff]', s) or re.match(r'^[0-9]+[\u4e00-\u9fff]', s):
        return False
    if not re.search(r'[\u4e00-\u9fffA-Za-z]', s):
        return False
    return True


def clean_option_label(raw: str, dim: str) -> tuple[str, str] | None:
    """清洗单个单元格 OCR 文本为 (label, raw_label)；不合法返回 None。"""
    s = compact(raw or '')
    if not s or len(s) > 48:
        return None
    s = s.lstrip('「」『』')
    s = (s.replace('〈', '（').replace('〉', '）')
          .replace('〔', '（').replace('〕', '）'))
    if GROUP_HEADER_RE.match(s) or s.endswith('版系列') or s.endswith('系列'):
        return None
    if REJECT_LABEL_RE.search(s):
        return None
    if dim != '尺码' and re.search(r'[\[\]{}<>]', s):
        return None
    if dim != '尺码' and (s.startswith(('/','\\','|')) or re.search(r'[丿忄]', s)):
        return None
    s = re.sub(r'^(?:缺货|万人加购|千人加|到货提醒|列表|大图|全选|找相似|加入购物车)+', '', s)
    s = re.sub(r'(?:缺货|万人加购|千人加|到货提醒|列表|大图|全选|找相似|加入购物车)+$', '', s)
    s = s.strip('：:;；,，.。|｜\'"·_-')
    if dim != '尺码':
        s = re.sub(r'^[0-9OoIl|]+(?=[\u4e00-\u9fff])', '', s)
        s = s.strip('：:;；,，.。|｜\'"·_-')
    if not s or REJECT_LABEL_RE.search(s):
        return None
    if HEADER_RE.match(s):
        return None
    if s.count('（') != s.count('）') or s.count('(') != s.count(')'):
        return None
    if dim == '尺码':
        # 相邻尺码拼接（如 160/78B160/84C）必须拒绝；带括号说明的单个码可接受
        if re.search(r'\d{2,3}/\d{2,3}[A-Za-z]?.*\d{2,3}/\d{2,3}', s):
            return None
        m = FULL_SIZE_RE.match(s)
        if m:
            return m.group('code'), s
        base = re.split(r'[（(]', s, maxsplit=1)[0].strip()
        if re.fullmatch(r'[A-Za-z0-9+]{1,5}|均码|加大码|小码|中码|大码', base):
            return base, s
        return None
    # 非尺码维度：若带括号说明，截断到最后一个右括号（去掉 OCR 尾随噪声）
    s = re.sub(r'(?i)(pr)[。0o](?=[\u4e00-\u9fff]|$)', r'\1o', s)
    if '）' in s:
        m = re.match(r'^(.*）)', s)
        if m:
            s = m.group(1)
    elif ')' in s:
        m = re.match(r'^(.*\))', s)
        if m:
            s = m.group(1)
    if s.count('（') != s.count('）') or s.count('(') != s.count(')'):
        return None
    if len(s) < 2 or not re.search(r'[\u4e00-\u9fffA-Za-z]', s):
        return None
    if s.startswith(('（', '(')):
        return None
    if re.match(r'^[a-z][\u4e00-\u9fff]', s):
        return None
    if not is_plausible_option_label(dim, s):
        return None
    return s, s


def header_from_text(raw: str) -> dict | None:
    c = compact(raw or '')
    if not c or len(c) > 18:
        return None
    m = HEADER_RE.match(c)
    if not m:
        return None
    name = m.group('name')
    if name in ('颜色分类', '商品款式'):
        name = '颜色' if name == '颜色分类' else '款式'
    if name.startswith('款式'):
        name = '款式'
    return {'dim': name, 'count': int(m.group('count')) if m.group('count') else None}


def group_header_from_text(raw: str) -> dict | None:
    """卡片式列表的分组标题（如 寒锋修身版系列（7））→ {'group': '寒锋修身版', 'count': 7}。"""
    c = compact(raw or '')
    if not c or len(c) > 22:
        return None
    m = GROUP_HEADER_RE.match(c)
    if not m:
        return None
    series = m.group('group')
    group = series[:-2] if series.endswith('系列') else series
    return {'group': group, 'count': int(m.group('count')) if m.group('count') else None}


def resolve_top_group(first_group: str, cur_group: str, group_order: list[str]) -> str:
    """确定本屏第一个分组标题上方残余行所属的分组。

    滚动截图顶部可能残留上一分组末尾的选项行：若本屏第一个分组标题已出现过，
    其上方的残余行属于文档顺序中的前一个分组，而不是该标题对应的分组。
    """
    if not first_group:
        return cur_group
    if first_group in group_order:
        idx = group_order.index(first_group)
        if idx > 0:
            return group_order[idx - 1]
    return cur_group


def normalize_group_label(label: str, group: str) -> str:
    """把卡片选项的颜色/版本标签按所属分组标题规范化（仅替换首个版本括号，保留如“（烈锋）”等附加后缀）。"""
    if not group:
        return compact(label)
    c = compact(label)
    m = re.match(r'^([^（(]+)(.*)$', c)
    if not m:
        return c
    base, rest = m.group(1).strip(), m.group(2).strip()
    rest2 = re.sub(r'^[（(][^（）()]{1,16}[）)]', '', rest).strip()
    if rest2 and not re.fullmatch(r'(?:[（(][^（）()]{1,6}[）)])+', rest2):
        rest2 = ''
    return f'{base}（{compact(group)}）{rest2}'


def reconcile_base_tokens(labels: list[str]) -> dict[str, str]:
    """卡片式选项的名称主体（颜色）偶发单字 OCR 误读（如 深渊监→深渊蓝）：
    仅当误读主体只出现 1 次、且存在同长度且出现 ≥2 次的唯一高相似主体（≥0.66）时纠正。"""
    pat = re.compile(r'^([^（(]+)(.*)$')
    items: list[tuple[str, str, str]] = []
    for lab in labels:
        m = pat.match(lab or '')
        if m:
            items.append((lab, m.group(1), m.group(2)))
    counts = Counter(base for _, base, _ in items)
    replace: dict[str, str] = {}
    for lab, base, rest in items:
        if counts[base] != 1:
            continue
        cands: list[tuple[float, int, str]] = []
        for other, cnt in counts.items():
            if other == base or cnt < 2 or len(other) != len(base):
                continue
            ratio = SequenceMatcher(None, base, other).ratio()
            if ratio >= 0.66:
                cands.append((ratio, cnt, other))
        cands.sort(reverse=True)
        if cands and (len(cands) == 1 or cands[0][0] - cands[1][0] >= 0.15):
            replace[lab] = cands[0][2] + rest
    return replace


def reconcile_trailing_tokens(labels: list[str]) -> dict[str, str]:
    """卡片选项末尾附加括号（如“（烈锋）”）的 OCR 变体/漏识别按同主版本多数票归一
    （仅严格多数且出现 ≥2 次时替换或补全）。"""
    pat = re.compile(r'^(?P<main>.*[（(][^（）()]+版[）)])(?P<tok>[（(][^（）()]{1,4}[）)])?$')
    items: list[tuple[str, str, str, str]] = []
    for lab in labels:
        m = pat.match(lab or '')
        if not m:
            continue
        main = m.group('main')
        cut = max(main.rfind('（'), main.rfind('('))
        suffix = main[cut:]
        tok = (m.group('tok') or '')[1:-1]
        items.append((lab, main, suffix, tok))
    counts: dict[str, Counter] = {}
    for _, _, suffix, tok in items:
        if tok:
            counts.setdefault(suffix, Counter())[tok] += 1
    top_by_suffix: dict[str, str] = {}
    for suffix, cnt in counts.items():
        ordered = cnt.most_common()
        if ordered[0][1] >= 2 and (len(ordered) == 1 or ordered[0][1] > ordered[1][1]):
            top_by_suffix[suffix] = ordered[0][0]
    replace: dict[str, str] = {}
    for lab, main, suffix, tok in items:
        top = top_by_suffix.get(suffix)
        if top and tok != top:
            cut = max(main.rfind('（'), main.rfind('('))
            if main[cut] == '（':
                replace[lab] = f'{main}（{top}）'
            else:
                replace[lab] = f'{main}({top})'
    return replace


def card_row_from_cells(cells: dict[int, 'Cell'], dim: str) -> dict | None:
    """解析卡片式单列选项行（名称 + 标签 + 单价）。仅取名称单元格（及“（烈锋）”类描述后缀），
    价格/标签/角标只作为元数据，绝不作为选项名称或最终 SKU 价格。"""
    price = None
    parts: list[str] = []
    boxes: list[tuple[int, int, int, int]] = []
    tags: list[str] = []
    badge = False
    for col in sorted(cells or {}):
        cell = cells[col]
        raw = compact(cell.raw)
        if not raw:
            continue
        if '缺货' in raw or '到货提醒' in raw:
            badge = True
        m = CARD_PRICE_RE.search(raw)
        if m:
            price = m.group('price')
        is_tag = any(k in raw for k in CARD_TAG_MARKERS) or '近期热' in raw or '人加购' in raw
        if m or is_tag or '缺货' in raw or '到货提醒' in raw:
            if is_tag and not m and len(tags) < 2:
                tags.append(raw[:20])
            continue
        if col == 0:
            parts.append(raw)
            boxes.append(cell.bbox)
        elif re.fullmatch(r'[（(][^（）()]{1,8}[）)]', raw):
            parts.append(raw)
            boxes.append(cell.bbox)
    if price is None or not parts or not boxes:
        return None
    # 名称单元格必须位于左半区：滚动裁切产生的右侧残片（如 x≈613 的孤立片段）不是有效选项行
    if min(b[0] for b in boxes) > 540:
        return None
    parsed = clean_option_label(''.join(parts), dim or '')
    if not parsed:
        return None
    label, raw_clean = parsed
    x1 = min(b[0] for b in boxes); y1 = min(b[1] for b in boxes)
    x2 = max(b[2] for b in boxes); y2 = max(b[3] for b in boxes)
    return {'label': label, 'raw_label': raw_clean, 'bbox': (x1, y1, x2, y2),
            'price_hint': price, 'tag': '|'.join(tags)[:40], 'cell_badge': badge}


def _bbox_pixel_class(image, bbox: tuple[int, int, int, int] | None) -> dict:
    """本地截图像素判定橙色高亮/灰显（不保存截图，不写库）。"""
    out = {'selected': False, 'enabled': True, 'orange': 0.0, 'dark': 0.0, 'gray': 0.0}
    if image is None or not bbox:
        return out
    x1, y1, x2, y2 = [int(v) for v in bbox]
    x1 = max(0, x1); y1 = max(0, y1)
    x2 = min(image.width, x2); y2 = min(image.height, y2)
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


def _pick_candidate(cands: list[tuple[str, str]]) -> str | None:
    """高分辨率行裁剪候选优先（实测最稳），缺失时普通/对比度多数投票。"""
    if not cands:
        return None
    row5 = [label for src, label in cands if src == 'row5']
    if row5:
        c = Counter(row5)
        best = max(c.values())
        return next(label for label in row5 if c[label] == best)
    counts = Counter(label for _, label in cands)
    top_n = max(counts.values())
    top = [label for label, n in counts.items() if n == top_n]
    if len(top) == 1:
        return top[0]
    longest = max(len(x) for x in top)
    top = [x for x in top if len(x) == longest]
    if len(top) == 1:
        return top[0]
    for pref in ('normal', 'contrast'):
        for src, label in cands:
            if src == pref and label in top:
                return label
    return top[0]


def parse_screen(res: OcrResult, current_dim: str = '', *, refine: bool = False,
                 current_group: str = '') -> dict:
    """解析当前屏：合并普通/对比度/（可选）高分辨率行 OCR 与像素状态。

    支持两种非尺码规格布局：
    1) 多列/单列紧凑卡片（颜色/款式一行一个或多个标签，无单价）；
    2) 卡片式规格列表（如“商品款式（26）”，每行 = 名称 + 标签 + 单价，带“XX版系列”分组标题）；
       此时整行作为一个选项解析，价格/标签仅记入元数据，不作为最终 SKU 价格。
    """
    image = _open_image(getattr(res, 'image_png', b''))
    normal_lines = panel_ocr_lines(res, 'normal')
    contrast_lines = panel_ocr_lines(res, 'contrast')
    # 缺货角标：选项右上角“缺货”单独 OCR 行会被 _noise_line 过滤，这里先收集用于归属判断
    badge_lines = [ln for ln in (normal_lines + contrast_lines)
                   if ('缺货' in compact(ln.text) or '到货提醒' in compact(ln.text))]
    normal_rows = parse_cells(normal_lines, source='normal')
    contrast_rows = parse_cells(contrast_lines, source='contrast')
    clusters = _merge_row_clusters([normal_rows, contrast_rows])
    if refine:
        # 先对已有行做高分辨率行 OCR
        base_ys = [cl['y'] for cl in clusters if PANEL_Y0 + 20 <= cl['y'] <= PANEL_Y1 - 20]
        row_candidates: dict[int, list[tuple[str, dict]]] = {}

        def _row_pass(y: int, force_card: bool = False) -> list[tuple[str, dict]]:
            out_passes: list[tuple[str, dict]] = []
            lines = row_ocr_lines(image, y)
            prs = parse_cells(lines, y_min=max(0, y - 70), y_max=min(image.height if image else 2400, y + 70),
                              source='row5')
            pr = min(prs, key=lambda r: abs(r['y'] - y)) if prs else None
            if pr:
                out_passes.append(('row5', pr))
            # 卡片式选项行（名称 + 标签 + 单价）：额外做一次柔和对比度高分辨率行 OCR；
            # 该预处理在真机 1102783479670 上对“深渊蓝/荒原色/苍灰绿”等低对比度/灰显字样更稳定。
            # 对被全屏 OCR 整行漏检而补扫的间隔行（force_card）即使 row5 无价格单元格也执行柔和对比度扫描，
            # 避免灰显缺货行（如 荒原色）被漏掉后只能依赖复扫。
            has_price = bool(pr and any(CARD_PRICE_RE.search(compact(c.raw))
                                        for c in (pr.get('cells') or {}).values()))
            if force_card or has_price:
                lines2 = row_ocr_lines(image, y, lo=160, span=85)
                prs2 = parse_cells(lines2, y_min=max(0, y - 70),
                                   y_max=min(image.height if image else 2400, y + 70),
                                   source='rowcard')
                pr2 = min(prs2, key=lambda r: abs(r['y'] - y)) if prs2 else None
                if pr2:
                    out_passes.append(('rowcard', pr2))
            return out_passes

        for y in base_ys:
            row_candidates[y] = _row_pass(y)
        # 检测被整行漏检的间隔并补扫
        ys = sorted(base_ys)
        extra_ys: list[int] = []
        for a, b in zip(ys, ys[1:]):
            gap = b - a
            if gap > ROW_STEP * 1.55:
                n = max(1, int(round(gap / ROW_STEP)) - 1)
                for k in range(1, n + 1):
                    extra_ys.append(int(round(a + gap * k / (n + 1))))
        for y in extra_ys:
            passes = _row_pass(y, force_card=True)
            if passes:
                clusters.append({'y': y, 'cells': {}})
                clusters[-1]['_row5_only'] = passes
                row_candidates[y] = passes
        clusters.sort(key=lambda c: c['y'])
        # 合并 row5 / rowcard 单元格候选
        for cl in clusters:
            passes = row_candidates.get(cl['y'])
            if not passes and cl.get('_row5_only'):
                passes = cl.get('_row5_only')
            for src_name, pr in passes or []:
                for col in sorted((pr.get('cells') or {}).keys()):
                    cell = pr['cells'].get(col)
                    if cell:
                        cl['cells'].setdefault(col, []).append(
                            Cell(raw=cell.raw, bbox=cell.bbox, lines=cell.lines, src=src_name))
                        cl.setdefault('cell_src', {}).setdefault(col, []).append(src_name)

    options_order: list[tuple[str, str]] = []
    events: list[dict] = []
    cur = current_dim or ''
    cur_group = current_group or ''
    card_seen_dims: set[str] = set()
    has_any_card_row = any(CARD_PRICE_RE.search(compact(c.raw))
                           for cl0 in clusters
                           for cs in (cl0.get('cells') or {}).values() for c in cs)

    def _chosen_cells(cl: dict) -> dict[int, Cell]:
        by_col = cl.get('cells') or {}
        for src in ('rowcard', 'row5', 'normal', 'contrast'):
            picked = {}
            for col, cells in by_col.items():
                hit = next((c for c in cells if getattr(c, 'src', '') == src), None)
                if hit is not None:
                    picked[col] = hit
            if picked:
                return picked
        return {}

    for cl in clusters:
        row_y = cl['y']
        # 先看本行是否标题（只在 render 区域且正常识别到）
        header = None
        for col in sorted((cl.get('cells') or {}).keys()):
            for cell in cl['cells'].get(col, []):
                h = header_from_text(cell.raw)
                if h:
                    header = h
                    break
            if header:
                break
        if header:
            cur = header['dim']
            cur_group = ''
            events.append({'kind': 'header', 'dim': cur, 'count': header['count'], 'y': row_y})
            continue
        gheader = None
        for col in sorted((cl.get('cells') or {}).keys()):
            for cell in cl['cells'].get(col, []):
                g = group_header_from_text(cell.raw)
                if g:
                    gheader = g
                    break
            if gheader:
                break
        if gheader:
            cur_group = gheader['group']
            events.append({'kind': 'group_header', 'group': cur_group,
                           'count': gheader.get('count'), 'y': row_y})
            continue
        # 卡片式行：任一候选单元格含 ¥价格 → 按整行一个选项解析（名称 + 可选括号后缀）
        is_card_row = any(CARD_PRICE_RE.search(compact(c.raw))
                          for cs in (cl.get('cells') or {}).values() for c in cs)
        if is_card_row:
            card_seen_dims.add(cur or '')
            chosen = _chosen_cells(cl)
            card = card_row_from_cells(chosen, cur or '')
            if card is None:
                alt = {}
                for col, cs in (cl.get('cells') or {}).items():
                    hit = next((c for c in cs if getattr(c, 'src', '') == 'normal'), None)
                    if hit is not None:
                        alt[col] = hit
                card = card_row_from_cells(alt, cur or '')
            if card is None and refine and image is not None and cur and cur != '尺码' and \
                    (cur in card_seen_dims or has_any_card_row):
                # 全屏 OCR 只读到残缺片段（如灰显行名称/价格之一漏检）时，对该行按需做一次柔和对比度补扫
                try:
                    lines2 = row_ocr_lines(image, row_y, lo=160, span=85)
                    prs2 = parse_cells(lines2, y_min=max(0, row_y - 70),
                                       y_max=min(image.height, row_y + 70), source='rowcard')
                    if prs2:
                        pr2 = min(prs2, key=lambda r: abs(r['y'] - row_y))
                        card = card_row_from_cells(pr2.get('cells') or {}, cur or '')
                except Exception:
                    card = None
            if card is None:
                continue
            label = card['label']
            raw_label = card['raw_label']
            # 分组卡片列表中每行应带“（版型）”类括号后缀；无括号的残片/裁切噪声（如顶部滚动裁切行 OCR 成
            # “子子示人”）拒绝作为选项，避免被分组规范化强行补上版型后冒充合法选项。
            if cur_group and not re.search(r'[（(][^（）()]{1,16}[）)]', raw_label):
                continue
            if cur_group:
                label = normalize_group_label(label, cur_group)
            dim = cur or ('尺码' if SIZE_CODE_RE.match(label) else '')
            if not dim:
                continue
            bbox = card['bbox']
            cls = _bbox_pixel_class(image, bbox)
            enabled = bool(cls['enabled'])
            badge = bool(card.get('cell_badge'))
            if not badge and badge_lines:
                badge = any(abs(bl.cy - row_y) <= 62 for bl in badge_lines)
            state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
            x1, y1, x2, y2 = bbox
            events.append({
                'kind': 'option', 'dim': dim, 'label': label, 'raw_label': raw_label,
                'enabled': enabled, 'state': state, 'stockout_badge': badge,
                'selected': bool(cls['selected']), 'bbox': bbox,
                'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
                'row': row_y, 'col': 0, 'y': row_y,
                'group': cur_group, 'price_hint': card.get('price_hint') or '',
                'tag': card.get('tag') or '', 'card_layout': True,
            })
            if (dim, label) not in options_order:
                options_order.append((dim, label))
            continue
        # 已进入卡片式规格列表的维度（或本帧含卡片式行且当前为非尺码维度）：
        # 非卡片行（如缩略图/角标/噪声碎片）不再当作选项
        if cur and cur != '尺码' and (cur in card_seen_dims or has_any_card_row):
            continue
        for col in sorted((cl.get('cells') or {}).keys()):
            cells = cl['cells'].get(col) or []
            if not cells:
                continue
            cands: list[tuple[str, str]] = []
            raws: list[tuple[str, str]] = []
            bboxes: list[tuple[int, int, int, int]] = []
            cell_badge = False
            for i, cell in enumerate(cells):
                src = getattr(cell, 'src', 'normal')
                raw_c = compact(cell.raw)
                if _noise_line(cell.raw) or header_from_text(cell.raw):
                    continue
                if '缺货' in raw_c or '到货提醒' in raw_c:
                    cell_badge = True
                # 尺码码型始终按“尺码”解析，避免尺寸标题滚出视口后按上一维度清洗失败/误归类
                parsed = clean_option_label(cell.raw, '尺码' if SIZE_CODE_RE.match(raw_c) else (cur or ''))
                if parsed:
                    label, raw_label = parsed
                    cands.append((src, label))
                    raws.append((src, raw_label))
                    bboxes.append(cell.bbox)
            if not cands:
                continue
            label = _pick_candidate(cands)
            if not label:
                continue
            raw_label = next((r for r, (s, lab) in zip([x[1] for x in raws], cands)
                              if lab == label), raws[0][1])
            # 未确认维度标题下的非尺码文本：不再默认归入“未命名规格”，直接忽略
            if not cur and not SIZE_CODE_RE.match(label):
                continue
            # 选取该 label 的候选 bbox 并集；若同 label 无，退回全部候选 bbox
            use_boxes = [b for (s, c), b in zip(cands, bboxes) if c == label] or bboxes
            x1 = min(b[0] for b in use_boxes); y1 = min(b[1] for b in use_boxes)
            x2 = max(b[2] for b in use_boxes); y2 = max(b[3] for b in use_boxes)
            bbox = (x1, y1, x2, y2)
            cls = _bbox_pixel_class(image, bbox)
            enabled = bool(cls['enabled'])
            dim = cur or '未命名规格'
            # 尺码兜底：即使标题被漏检，尺寸码正则仍有助识别
            if SIZE_CODE_RE.match(label):
                dim = '尺码'
            badge = bool(cell_badge)
            if not badge and badge_lines:
                row_cols = [c for c, cs in (cl.get('cells') or {}).items() if cs]
                for bl in badge_lines:
                    if abs(bl.cy - row_y) > 62:
                        continue
                    if len(row_cols) <= 1:
                        badge = True
                    else:
                        # 缺货角标归属到水平位置最近的选项卡（支持 2/3 列布局）
                        this_cells = (cl.get('cells') or {}).get(col) or []
                        if this_cells:
                            cx1 = min(c.bbox[0] for c in this_cells)
                            cx2 = max(c.bbox[2] for c in this_cells)
                            if cx1 - 40 <= bl.cx <= cx2 + 40:
                                badge = True
                    if badge:
                        break
            state = '可选' if enabled else ('缺货' if badge else '灰显禁选')
            events.append({
                'kind': 'option', 'dim': dim, 'label': label, 'raw_label': raw_label,
                'enabled': enabled, 'state': state, 'stockout_badge': badge,
                'selected': bool(cls['selected']), 'bbox': bbox,
                'center': ((x1 + x2) // 2, (y1 + y2) // 2),
                'pixels': {k: round(float(cls[k]), 3) for k in ('orange', 'dark', 'gray')},
                'row': row_y, 'col': col, 'y': row_y,
            })
            if (dim, label) not in options_order:
                options_order.append((dim, label))
    return {'events': events, 'current_dim': cur, 'current_group': cur_group,
            'ordered': options_order}
