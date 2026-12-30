"""多店列表确定性汇总导出（纯离线、只读、零真机）。

设计边界：
- 仅以 `file:<path>?mode=ro` URI 只读打开 SQLite，禁止任何写入；
- 所有输入原始字段保持不变（不改 schema、不写库），OCR 规范化仅作用于派生展示字段；
- 输出为确定性 JSON + Markdown（无运行时间戳、无随机顺序），同输入同参数字节一致；
- 显式口径隔离：`已售` 与 `全网热销` 严格分列；列表层为 `listed_only` 切片弱观测，非全店分母；
- 所有价格均为列表页展示价（非成交价/结算价），不推算成交额/GMV。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import statistics
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import parsing

SUMMARY_SCHEMA = 'ecom-list-summary/1'
DEFAULT_TOP_N = 15
# 列表页标题为页面可见片段；长度达到该阈值视为“可能被页面截断”（不补全、不猜词）。
LIST_TITLE_TRUNCATION_MIN_CHARS = 10

PRICE_BANDS: tuple[tuple[str, int, int | None], ...] = (
    ('<200', 0, 20000),
    ('200-399', 20000, 40000),
    ('400-599', 40000, 60000),
    ('600-999', 60000, 100000),
    ('≥1000', 100000, None),
)

BRAND_LEXICON: dict[str, tuple[str, ...]] = {
    'helikon-tex': ('helikon', 'helikon-tex', 'helikon tex', '赫利肯', '赫利肯-tex'),
    '龙牙': ('龙牙', 'dragon tooth', 'dragontooth'),
    '鹰爪': ('鹰爪',),
    '爱默生': ('爱默生', 'emerson'),
    'kidon': ('kidon',),
    '马格南': ('马格南', 'magnum'),
    '突鹰': ('突鹰',),
    'mechanix': ('mechanix',),
    '5.11': ('5.11',),
    '卡伦西亚': ('卡伦西亚', 'carinthia'),
    '探路者': ('探路者', 'toread'),
    '凯乐石': ('凯乐石', 'kailas'),
    '始祖鸟': ('始祖鸟', 'arcteryx'),
    '北面': ('北面', 'thenorthface'),
    '哥伦比亚': ('哥伦比亚', 'columbia'),
    '骆驼': ('骆驼', 'camel'),
    '迪卡侬': ('迪卡侬', 'decathlon'),
    '狼爪': ('狼爪', 'jackwolfskin'),
    '三夫': ('三夫', 'salewa'),
    '塔虎': ('塔虎',),
    '君洛克': ('君洛克',),
    '猫虎兽': ('猫虎兽',),
    '见山': ('见山',),
}
BRAND_KEY_ALIASES: dict[str, str] = {}
for _canonical, _aliases in BRAND_LEXICON.items():
    BRAND_KEY_ALIASES[_canonical.lower()] = _canonical
    for _alias in _aliases:
        BRAND_KEY_ALIASES[_alias.lower()] = _canonical

# 品类初盘（按标题关键词，顺序即优先判定顺序；软壳裤归裤装，截断标题不臆断）
CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('配件', (
        '腰带', '帽', '手套', '袜', '鞋垫', '护膝', '背包', '单肩包', '腰包', '挎包', '杂物袋',
        '拎包', '包', '袋', '章', '臂章', '眼镜', '围巾', '围脖', '面罩', '护具', '头灯',
        '水壶', '水杯', '手电', '帐篷', '睡袋', '伞', '徽章', '贴纸', '鞋', '靴', '鞋带',
    )),
    ('裤装', ('裤',)),
    ('软壳', ('软壳',)),
    ('P棉·羽绒外套', ('P棉', '棉服', '棉衣', '羽绒', '防寒', 'N3B', 'PARKA', '派克')),
    ('抓绒·夹克', ('抓绒', '夹克', '冲锋衣', '风衣', '西服', '卫衣', '外套', '大衣', '开衫', '防晒', '皮肤衣')),
    ('衬衫·T恤·内衣', ('衬衫', '衬衣', 'T恤', 'polo', '短袖', '长袖', '圆领', '背心', '内衣', '内裤', '打底')),
)
UNCATEGORIZED = '其他/未定'

SEMANTICS: dict[str, Any] = {
    'observation_scope': 'listed_only',
    'weak_observation': True,
    'not_full_store_denominator': True,
    'observation_note': '列表层切片弱观测，非全店分母；标题为列表页可见 OCR 文本，可能被页面截断，不补全不猜词。',
    'prices_are_display_prices': True,
    'price_note': '所有价格均为列表页展示价（列表价/优惠后价/入会价等），非成交价/结算价。',
    'sales_scope_isolated': True,
    'sales_note': '已售 与 全网热销 严格分列，绝不混算；unknown 表示未知/无法解析，不推算 GMV 或成交额。',
    'normalization_note': 'OCR 规范化仅作用于派生展示字段，不修改数据库原始字段 title_raw/rank_raw/sales_raw/price_text。',
    'title_truncation_note': f'列表标题为页面可见片段；规范化标题长度 ≥{LIST_TITLE_TRUNCATION_MIN_CHARS} 字标记 title_truncated=true（可能被页面截断），短标题同样不补全。',
}


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def redact_path(path: str | Path, base_dir: str | Path | None = None) -> str:
    """返回脱敏相对路径（POSIX 分隔）；不在基准目录下时仅保留文件名，避免泄露绝对路径。"""
    p = Path(path)
    base = Path(base_dir).resolve() if base_dir is not None else Path.cwd().resolve()
    try:
        resolved = p.resolve()
        rel = resolved.relative_to(base)
        return rel.as_posix()
    except (ValueError, OSError):
        return p.name


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """强制只读打开 SQLite（mode=ro URI），不创建目录、不建表、不写入。"""
    p = Path(db_path)
    if not p.is_file():
        raise FileNotFoundError(f'数据库不存在：{db_path}')
    uri_path = quote(p.resolve().as_posix(), safe='/:')
    conn = sqlite3.connect(f'file:{uri_path}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def resolve_focus_brand(brand: str | None) -> tuple[str, tuple[str, ...]]:
    """解析关注品牌 canonical 名与匹配别名（helikon 兼容 Helikon/赫利肯）。"""
    raw = (brand or '').strip()
    if not raw:
        return '', ()
    canonical = BRAND_KEY_ALIASES.get(raw.lower())
    if canonical:
        aliases = BRAND_LEXICON[canonical]
        return canonical, tuple(sorted(set(a.lower() for a in aliases)))
    return raw, (raw.lower(),)


def classify_summary_brand(normalized_title: str, focus_brand: str,
                           focus_aliases: tuple[str, ...]) -> tuple[str, str]:
    """返回 (focus|other|unmatched, 命中的品牌 canonical 或别名)。"""
    title_l = (normalized_title or '').lower()
    if not title_l:
        return 'unmatched', ''
    for alias in focus_aliases:
        if alias and alias.lower() in title_l:
            return 'focus', focus_brand or alias
    for canonical, aliases in BRAND_LEXICON.items():
        if canonical == focus_brand:
            continue
        for alias in aliases:
            if alias.lower() in title_l:
                return 'other', canonical
    return 'unmatched', ''


def classify_summary_category(normalized_title: str) -> str:
    title_l = (normalized_title or '').lower()
    for category, keywords in CATEGORY_RULES:
        for kw in keywords:
            if kw.lower() in title_l:
                return category
    return UNCATEGORIZED


def _share(count: int, total: int) -> float:
    return round(count / total, 4) if total else 0.0


def _price_band_for(cents: int | None) -> str | None:
    if cents is None or cents <= 0:
        return None
    for label, lo, hi in PRICE_BANDS:
        if cents >= lo and (hi is None or cents < hi):
            return label
    return None


def _empty_tiers() -> dict[str, int]:
    return {tier: 0 for tier in parsing.SALES_TIER_ORDER}


def _load_db(db_path: str | Path, *, focus_brand_arg: str | None, top_n: int,
             base_dir: str | Path | None) -> dict[str, Any]:
    p = Path(db_path)
    file_sha = sha256_file(p)
    conn = open_readonly(p)
    try:
        integrity_rows = [str(r[0]) for r in conn.execute('PRAGMA integrity_check').fetchall()]
        integrity = '; '.join(integrity_rows) if integrity_rows else ''
        schema_version = ''
        meta_rows = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchall()
        if meta_rows:
            schema_version = str(meta_rows[0][0])
        shop_rows = conn.execute(
            'SELECT id, name, brand_target, verified FROM shops ORDER BY id').fetchall()
        shop = dict(shop_rows[0]) if shop_rows else {}
        scan_rows = conn.execute(
            'SELECT id, status, screens, cards_seen, cards_unique, unrecognized, end_marker '
            'FROM list_scans ORDER BY id').fetchall()
        scan = dict(scan_rows[-1]) if scan_rows else {}
        product_count = int(conn.execute('SELECT COUNT(*) FROM products').fetchone()[0])
        card_rows = conn.execute(
            'SELECT id, screen_no, col, title_raw, price_text, price_label, price_cents, '
            'sales_raw, rank_raw, extras_json, status FROM list_cards ORDER BY id').fetchall()
        cards = [dict(r) for r in card_rows]
    finally:
        conn.close()

    focus_brand, focus_aliases = resolve_focus_brand(focus_brand_arg or shop.get('brand_target', ''))
    if not focus_aliases and focus_brand:
        focus_aliases = (focus_brand.lower(),)

    total_cards = len(cards)
    noise_totals = {'helikon_variant': 0, 'split_xiao': 0, 'split_xu': 0}
    token_hits: dict[str, int] = {}
    fields_changed = {'title_raw': 0, 'rank_raw': 0, 'sales_raw': 0}
    cards_changed = 0
    examples: list[dict[str, str]] = []
    example_seen: set[tuple[str, str, str]] = set()

    price_band_counts = {label: 0 for label, _, _ in PRICE_BANDS}
    price_values: list[float] = []
    unknown_price = 0

    category_counts = {category: 0 for category, _ in CATEGORY_RULES}
    category_counts[UNCATEGORIZED] = 0

    brand_focus = 0
    brand_other = 0
    brand_unmatched = 0
    recognized_brand_counts: dict[str, int] = {}

    sold_tiers = _empty_tiers()
    hot_tiers = _empty_tiers()
    sold_cards = 0
    hot_cards = 0
    unknown_scope_cards = 0

    ranked_items: list[dict[str, Any]] = []
    scope_priority = {'sold': 0, 'platform_hot': 1, 'unknown': 2}

    for card in cards:
        title_raw = card.get('title_raw') or ''
        rank_raw = card.get('rank_raw') or ''
        sales_raw = card.get('sales_raw') or ''
        title_display = parsing.normalize_list_ocr_text(title_raw)
        rank_display = parsing.normalize_list_rank(rank_raw)
        sales_signal = parsing.parse_list_sales(sales_raw)
        if card.get('price_cents') is not None and int(card['price_cents']) > 0:
            cents = int(card['price_cents'])
            band = _price_band_for(cents)
            if band:
                price_band_counts[band] += 1
            price_values.append(cents / 100.0)
        else:
            unknown_price += 1

        field_norms = (
            ('title_raw', title_raw, title_display),
            ('rank_raw', rank_raw, rank_display),
            ('sales_raw', sales_raw, sales_signal['normalized']),
        )
        card_changed = False
        for field, raw_v, norm_v in field_norms:
            counts = parsing.count_list_ocr_noise(raw_v)
            for k, v in counts.items():
                noise_totals[k] += v
            for m in parsing.HELIKON_OCR_RE.finditer(raw_v or ''):
                tok = m.group(0)
                if tok != 'Helikon':
                    token_hits[tok] = token_hits.get(tok, 0) + 1
            raw_s = raw_v or ''
            for bad, _good in parsing.LIST_OCR_REPLACEMENTS:
                if bad == '钅肖':
                    full = raw_s.count('热钅肖')
                    if full:
                        token_hits['热钅肖'] = token_hits.get('热钅肖', 0) + full
                    bare = raw_s.count('钅肖') - full
                    if bare > 0:
                        token_hits['钅肖'] = token_hits.get('钅肖', 0) + bare
                elif bad == '忄血':
                    full = raw_s.count('T忄血') + raw_s.count('t忄血')
                    if full:
                        token_hits['T忄血'] = token_hits.get('T忄血', 0) + full
                    bare = raw_s.count('忄血') - full
                    if bare > 0:
                        token_hits['忄血'] = token_hits.get('忄血', 0) + bare
                else:
                    n = raw_s.count(bad)
                    if n:
                        token_hits[bad] = token_hits.get(bad, 0) + n
            if raw_v != norm_v:
                fields_changed[field] += 1
                card_changed = True
                key = (field, raw_v, norm_v)
                if key not in example_seen and len(examples) < 12:
                    example_seen.add(key)
                    examples.append({'field': field, 'raw': raw_v, 'normalized': norm_v})
        if card_changed:
            cards_changed += 1

        brand_state, brand_hit = classify_summary_brand(title_display, focus_brand, focus_aliases)
        if brand_state == 'focus':
            brand_focus += 1
        elif brand_state == 'other':
            brand_other += 1
            recognized_brand_counts[brand_hit] = recognized_brand_counts.get(brand_hit, 0) + 1
        else:
            brand_unmatched += 1

        category = classify_summary_category(title_display)
        category_counts[category] = category_counts.get(category, 0) + 1

        if sales_signal['scope'] == 'sold':
            sold_cards += 1
            sold_tiers[sales_signal['tier']] = sold_tiers.get(sales_signal['tier'], 0) + 1
        elif sales_signal['scope'] == 'platform_hot':
            hot_cards += 1
            hot_tiers[sales_signal['tier']] = hot_tiers.get(sales_signal['tier'], 0) + 1
        else:
            unknown_scope_cards += 1

        cents = int(card['price_cents']) if card.get('price_cents') is not None else None
        ranked_items.append({
            'card_id': int(card['id']),
            'screen_no': int(card['screen_no']) if card.get('screen_no') is not None else None,
            'col': card.get('col') or '',
            'title_display': title_display,
            'title_raw': title_raw,
            'title_ocr_changed': title_raw != title_display,
            'title_truncated': len(title_display) >= LIST_TITLE_TRUNCATION_MIN_CHARS,
            'price_cents': cents,
            'price_yuan': round(cents / 100.0, 2) if cents is not None else None,
            'price_label': card.get('price_label') or '',
            'sales_raw': sales_raw,
            'sales_normalized': sales_signal['normalized'],
            'sales_scope': sales_signal['scope'],
            'sales_scope_label': sales_signal['scope_label'],
            'sales_amount': sales_signal['amount'],
            'sales_amount_text': sales_signal['amount_text'],
            'sales_is_lower_bound': bool(sales_signal['is_lower_bound']),
            'sales_tier': sales_signal['tier'],
            'rank_raw': rank_raw,
            'rank_display': rank_display,
            '_scope_priority': scope_priority.get(sales_signal['scope'], 9),
        })

    ranked_items.sort(key=lambda it: (
        it['_scope_priority'],
        -(it['sales_amount'] if it['sales_amount'] is not None else -1),
        -(it['price_cents'] if it['price_cents'] is not None else -1),
        it['card_id'],
    ))
    top_products = []
    for item in ranked_items[:max(0, int(top_n))]:
        item = dict(item)
        item.pop('_scope_priority', None)
        top_products.append(item)

    if price_values:
        price_stats = {
            'count': len(price_values),
            'missing_count': unknown_price,
            'median_yuan': round(float(statistics.median(price_values)), 2),
            'mean_yuan': round(sum(price_values) / len(price_values), 2),
            'min_yuan': round(min(price_values), 2),
            'max_yuan': round(max(price_values), 2),
            'label': '展示价（列表页展示价，非成交价）',
        }
    else:
        price_stats = {
            'count': 0,
            'missing_count': unknown_price,
            'median_yuan': None,
            'mean_yuan': None,
            'min_yuan': None,
            'max_yuan': None,
            'label': '展示价（列表页展示价，非成交价）',
        }

    brand_order = sorted(recognized_brand_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        'meta': {
            'path': redact_path(p, base_dir),
            'sha256': file_sha,
            'size_bytes': p.stat().st_size,
            'integrity_check': integrity,
            'schema_version': schema_version,
            'shop_name': shop.get('name') or '',
            'shop_brand_target': shop.get('brand_target') or '',
            'shop_verified': bool(shop.get('verified')) if shop else False,
            'scan_id': scan.get('id'),
            'scan_status': scan.get('status') or '',
            'screens': int(scan.get('screens') or 0),
            'end_marker': bool(scan.get('end_marker')) if scan else False,
            'raw_cards': total_cards,
            'cards_seen': int(scan.get('cards_seen') or 0) if scan else total_cards,
            'cards_unique': int(scan.get('cards_unique') or 0) if scan else total_cards,
            'unrecognized_cards': int(scan.get('unrecognized') or 0) if scan else 0,
            'products_detail_count': product_count,
            'observation_scope': 'listed_only',
            'weak_observation': True,
            'not_full_store_denominator': True,
            'scope_note': 'listed_only 切片弱观测，非全店分母',
        },
        'brand_breakdown': {
            'focus_brand': focus_brand,
            'focus_aliases': list(focus_aliases),
            'focus_count': brand_focus,
            'focus_share': _share(brand_focus, total_cards),
            'other_recognized_count': brand_other,
            'other_recognized_share': _share(brand_other, total_cards),
            'unmatched_or_truncated_count': brand_unmatched,
            'unmatched_or_truncated_share': _share(brand_unmatched, total_cards),
            'recognized_brand_counts': dict(brand_order),
            'note': '标题未命中品牌词可能为其他品牌、无品牌词或列表标题被截断，不臆断归属。',
        },
        'price_bands': {
            'bands': [
                {
                    'label': label,
                    'count': price_band_counts[label],
                    'share': _share(price_band_counts[label], total_cards),
                }
                for label, _, _ in PRICE_BANDS
            ],
            'stats': price_stats,
        },
        'categories': {
            'counts': category_counts,
            'shares': {k: _share(v, total_cards) for k, v in category_counts.items()},
            'note': '按规范化标题关键词初盘；截断/未识别标题归入其他/未定，不臆断品类。',
        },
        'sales_tiers': {
            'sold': {
                'label': '已售',
                'scope': 'sold',
                'cards': sold_cards,
                'share_of_all': _share(sold_cards, total_cards),
                'tiers': sold_tiers,
            },
            'platform_hot': {
                'label': '全网热销',
                'scope': 'platform_hot',
                'cards': hot_cards,
                'share_of_all': _share(hot_cards, total_cards),
                'tiers': hot_tiers,
            },
            'unknown_scope_cards': unknown_scope_cards,
            'isolation_note': '已售 与 全网热销 严格分列，绝不混算；unknown 不推算 GMV/成交额。',
        },
        'normalization': {
            'rules': [
                {'id': 'helikon_variant', 'description': 'Helikon OCR 混淆（HeIikon/He1ikon/helikon/HE凵KON 等）归一为 Helikon'},
                {'id': 'split_xiao', 'description': '偏旁拆字 钅肖 -> 销（如 热钅肖 -> 热销）'},
                {'id': 'split_xu', 'description': '偏旁拆字 忄血 -> 恤（如 T忄血 -> T恤）'},
            ],
            'pattern_hits': noise_totals,
            'token_hits': {k: token_hits[k] for k in sorted(token_hits)},
            'cards_changed': cards_changed,
            'fields_changed': fields_changed,
            'examples': examples,
        },
        'top_products': top_products,
    }


def build_summary(db_paths: list[str | Path], *, focus_brand: str | None = None,
                  top_n: int = DEFAULT_TOP_N, base_dir: str | Path | None = None) -> dict[str, Any]:
    """构建多店确定性汇总（只读；输出不含时间戳，保证同输入字节一致）。"""
    if not db_paths:
        raise ValueError('至少需要一个 --db')
    if int(top_n) < 0:
        raise ValueError('--top 必须 >= 0')
    databases = [
        _load_db(p, focus_brand_arg=focus_brand, top_n=int(top_n), base_dir=base_dir)
        for p in db_paths
    ]
    resolved_focus, focus_aliases = resolve_focus_brand(focus_brand)
    return {
        'schema': SUMMARY_SCHEMA,
        'tool': {
            'name': 'python -X utf8 -m research list-summary',
            'mode': 'read_only',
        },
        'options': {
            'focus_brand': resolved_focus,
            'focus_aliases': list(focus_aliases),
            'top': int(top_n),
        },
        'semantics': dict(SEMANTICS),
        'databases': databases,
    }


def _md_cell(value: Any) -> str:
    if value is None:
        return ''
    text = str(value).replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')
    return text


def _pct(share: float) -> str:
    return f"{share * 100:.1f}%"


def render_markdown(summary: dict[str, Any]) -> str:
    """将汇总字典渲染为确定性 Markdown 技术回执。"""
    lines: list[str] = []
    lines.append('# 多店列表确定性汇总（ecom-list-summary/1）')
    lines.append('')
    sem = summary.get('semantics') or {}
    lines.append('> **口径声明**：' + ' '.join(
        str(sem.get(k) or '') for k in (
            'observation_note', 'price_note', 'sales_note', 'normalization_note')
        if sem.get(k)))
    lines.append('')
    for idx, db in enumerate(summary.get('databases') or [], 1):
        meta = db['meta']
        lines.append(f"## {idx}. {meta.get('shop_name') or '(未知店铺)'} — `{meta.get('path')}`")
        lines.append('')
        lines.append('### 1) 库元信息')
        lines.append('| 项 | 值 |')
        lines.append('|---|---|')
        meta_rows = [
            ('路径（脱敏相对路径）', meta.get('path')),
            ('SHA-256', meta.get('sha256')),
            ('integrity_check', meta.get('integrity_check')),
            ('schema_version', meta.get('schema_version')),
            ('店铺名', meta.get('shop_name')),
            ('店铺目标品牌', meta.get('shop_brand_target')),
            ('扫描屏数', meta.get('screens')),
            ('end_marker', meta.get('end_marker')),
            ('原始卡片数', meta.get('raw_cards')),
            ('products 详情数', meta.get('products_detail_count')),
            ('口径', 'listed_only 切片弱观测，非全店分母'),
        ]
        for k, v in meta_rows:
            lines.append(f'| {_md_cell(k)} | {_md_cell(v)} |')
        lines.append('')

        bb = db['brand_breakdown']
        lines.append(f"### 2) 品牌拆分（关注品牌：`{bb.get('focus_brand') or '(未指定)'}`）")
        lines.append('| 类别 | 卡片数 | 占比 |')
        lines.append('|---|---:|---:|')
        lines.append(f"| 关注品牌（目标品牌） | {bb['focus_count']} | {_pct(bb['focus_share'])} |")
        lines.append(f"| 其他已识别品牌 | {bb['other_recognized_count']} | {_pct(bb['other_recognized_share'])} |")
        lines.append(f"| 标题未命中/截断 | {bb['unmatched_or_truncated_count']} | {_pct(bb['unmatched_or_truncated_share'])} |")
        lines.append('')
        if bb.get('recognized_brand_counts'):
            lines.append('- 其他已识别品牌分布：' + '，'.join(
                f'`{k}` × {v}' for k, v in bb['recognized_brand_counts'].items()))
            lines.append('- ' + str(bb.get('note') or ''))
            lines.append('')

        pb = db['price_bands']
        lines.append('### 3) 价带分布（展示价，非成交价）')
        lines.append('| 价带（元） | 卡片数 | 占比 |')
        lines.append('|---|---:|---:|')
        for band in pb['bands']:
            lines.append(f"| `{band['label']}` | {band['count']} | {_pct(band['share'])} |")
        lines.append('')
        st = pb['stats']
        lines.append(
            f"- 展示价统计：中位数 ¥{st['median_yuan']}、均值 ¥{st['mean_yuan']}、"
            f"最小 ¥{st['min_yuan']}、最大 ¥{st['max_yuan']}（缺失/无效 {st['missing_count']} 条；{st['label']}）")
        lines.append('')

        cat = db['categories']
        lines.append('### 4) 品类初盘分布与分口径销量梯队')
        lines.append('| 品类 | 卡片数 | 占比 |')
        lines.append('|---|---:|---:|')
        for name, cnt in cat['counts'].items():
            lines.append(f"| {_md_cell(name)} | {cnt} | {_pct(cat['shares'].get(name, 0.0))} |")
        lines.append('')
        sales = db['sales_tiers']
        sold = sales['sold']
        hot = sales['platform_hot']
        lines.append('| 销量梯队 | 已售 | 全网热销 |')
        lines.append('|---|---:|---:|')
        for tier in parsing.SALES_TIER_ORDER:
            lines.append(f"| `{tier}` | {sold['tiers'].get(tier, 0)} | {hot['tiers'].get(tier, 0)} |")
        lines.append(f"| **合计** | **{sold['cards']}** | **{hot['cards']}** |")
        lines.append('')
        lines.append(
            f"- 已售口径 {sold['cards']} 张；全网热销口径 {hot['cards']} 张；"
            f"未知/未识别口径 {sales['unknown_scope_cards']} 张（严格分列，绝不混算）。")
        lines.append('')

        lines.append(f"### 5) Top-{len(db['top_products'])} 脱敏商品榜单")
        lines.append('| # | 规范化展示标题 | 原 OCR 标题 | 截断标识 | 展示价 | 可见销量 | 口径 | 梯队 | 规范化榜单标签 |')
        lines.append('|---:|---|---|---|---:|---|---|---|---|')
        for i, item in enumerate(db['top_products'], 1):
            price = f"¥{item['price_yuan']}" if item.get('price_yuan') is not None else ''
            if item.get('price_label'):
                price = f"{price}（{item['price_label']}）"
            sales_text = item.get('sales_normalized') or ''
            if not sales_text and item.get('sales_scope') == 'unknown':
                sales_text = 'unknown'
            lines.append(
                f"| {i} | {_md_cell(item['title_display'])} | {_md_cell(item['title_raw'])} | "
                f"{'是' if item['title_truncated'] else '否'} | {_md_cell(price)} | {_md_cell(sales_text)} | "
                f"{_md_cell(item['sales_scope_label'])} | {_md_cell(item['sales_tier'])} | "
                f"{_md_cell(item['rank_display'])} |")
        lines.append('')

        norm = db['normalization']
        hits = norm['pattern_hits']
        lines.append('### OCR 规范化命中统计（仅派生字段）')
        lines.append(
            f"- 命中规则：Helikon 混淆 `{hits.get('helikon_variant', 0)}` 次、"
            f"`钅肖->销` `{hits.get('split_xiao', 0)}` 次、`忄血->恤` `{hits.get('split_xu', 0)}` 次；"
            f"涉及卡片 {norm['cards_changed']} 张（title_raw {norm['fields_changed'].get('title_raw', 0)}、"
            f"rank_raw {norm['fields_changed'].get('rank_raw', 0)}、sales_raw {norm['fields_changed'].get('sales_raw', 0)}）。")
        if norm.get('token_hits'):
            lines.append('- 原始噪声串命中：' + '，'.join(
                f'`{k}` × {v}' for k, v in norm['token_hits'].items()))
        if norm.get('examples'):
            lines.append('- 清洗前后示例（原样保留原始字段，不改库）：')
            for ex in norm['examples']:
                lines.append(f"  - `{ex['field']}`: `{ex['raw']}` → `{ex['normalized']}`")
        lines.append('')
    return '\n'.join(lines).rstrip('\n') + '\n'


def write_outputs(summary: dict[str, Any], *, out_json: str | Path | None = None,
                  out_md: str | Path | None = None) -> dict[str, Any]:
    """写出 JSON/Markdown（UTF-8、LF），返回落盘路径与 SHA-256。"""
    written: dict[str, Any] = {}
    if out_json:
        path = Path(out_json)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(summary, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        path.write_bytes(data)
        written['out_json'] = str(path.resolve())
        written['out_json_sha256'] = hashlib.sha256(data).hexdigest()
    if out_md:
        path = Path(out_md)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = render_markdown(summary).encode('utf-8')
        path.write_bytes(data)
        written['out_md'] = str(path.resolve())
        written['out_md_sha256'] = hashlib.sha256(data).hexdigest()
    return written
