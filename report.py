"""固定 Python 报告流程：HTML 报告、Excel 明细、来源与缺口 JSON。"""
from __future__ import annotations

import json
import statistics
from html import escape
from pathlib import Path

import core
import walk
from xlsx import xlsx_bytes, write_xlsx

SAMPLE_SELECT = '''SELECT id,stamp,brand,store,item,title,category,sku,terms,label,cents,sales,
    batch_label,region,source,list_cents,after_coupon_cents,estimate_cents,payable_cents,
    shipping_cents,item_key,shop_url FROM samples ORDER BY stamp,id'''
SAMPLE_HEADERS = ['编号', '采集时间', '品牌', '店铺', '商品ID', '标题', '品类', 'SKU', '优惠条件及运费',
                  '价格标签', '金额(分)', '销量原文', '匿名批次', '地区', '来源', '标价(分)', '券后(分)',
                  '预估(分)', '应付(分)', '运费(分)', '商品键', '店铺URL']
SAMPLE_KEYS = ['id', 'stamp', 'brand', 'store', 'item', 'title', 'category', 'sku', 'terms', 'label', 'cents',
               'sales', 'batch_label', 'region', 'source', 'list_cents', 'after_coupon_cents', 'estimate_cents',
               'payable_cents', 'shipping_cents', 'item_key', 'shop_url']
VISIT_SELECT = '''SELECT s.slot, s.brand, s.name, s.url, s.relation, s.shop_id,
    v.item_key, v.item_id, v.id_status, v.title, v.list_title, v.list_price, v.list_sales, v.prices, v.sales,
    v.state, v.note, v.article_no, v.category, v.sku_options, v.discounts, v.review_entry,
    v.shop_verified, v.title_verified, v.brand_evidence, v.first_batch, v.last_batch, v.stamp
    FROM visits v JOIN shops s ON s.url=v.shop ORDER BY s.slot, v.rowid'''


def _fmt_prices(prices_json: str) -> str:
    """把 visits.prices（JSON [[标签, 分], ...]）格式化为“优惠后 ¥299.00；优惠前 ¥379.00”。"""
    try:
        prices = json.loads(prices_json or '[]')
    except (ValueError, TypeError):
        return ''
    out = []
    for p in prices:
        if isinstance(p, (list, tuple)) and len(p) == 2:
            out.append(f'{p[0]} ¥{_fmt_money(p[1])}')
    return '；'.join(out)


def detail_price_stats(db) -> list[dict]:
    """按 店铺×价格标签 汇总详情页候选价（分）：件数、最低/中位/最高（元）。不同标签不混算。"""
    import statistics
    buckets: dict[tuple[str, str], list[int]] = {}
    for v in visits(db):
        if v['state'] != walk.STATE_PRICE:
            continue
        try:
            prices = json.loads(v['prices'] or '[]')
        except (ValueError, TypeError):
            continue
        for p in prices:
            if not (isinstance(p, (list, tuple)) and len(p) == 2):
                continue
            label, cents = str(p[0]), p[1]
            if label in ('优惠前', '优惠前起'):
                continue  # 仅统计优惠后/到手/补贴后等成交侧口径，优惠前单列不混入
            if not isinstance(cents, (int, float)) or cents <= 0:
                continue
            buckets.setdefault((str(v['shop_name']), label), []).append(int(cents))
    rows = []
    for (shop, label), vals in sorted(buckets.items()):
        rows.append({'shop': shop, 'label': label, 'n': len(vals),
                     'min': min(vals) / 100, 'median': statistics.median(vals) / 100, 'max': max(vals) / 100})
    return rows


def _sku_summary(sku_json: str) -> str:
    try:
        opts = json.loads(sku_json or '[]')
    except (ValueError, TypeError):
        return ''
    if not isinstance(opts, list):
        return ''
    colors = [x[3:] for x in opts if isinstance(x, str) and x.startswith('颜色：')]
    sizes = [x[3:] for x in opts if isinstance(x, str) and x.startswith('尺码：')]
    styles = [x[3:] for x in opts if isinstance(x, str) and x.startswith('款式：')]
    parts = []
    if colors:
        parts.append('色' + str(len(colors)) + '：' + '/'.join(colors[:6]) + ('…' if len(colors) > 6 else ''))
    if sizes:
        parts.append('码' + str(len(sizes)) + '：' + '/'.join(sizes[:8]) + ('…' if len(sizes) > 8 else ''))
    if styles:
        parts.append('款' + str(len(styles)) + '：' + '；'.join(styles[:4]) + ('…' if len(styles) > 4 else ''))
    head = f'已读规格选项条目共{len(opts)}条（非在售SKU数）'
    return head + (' ｜ ' + ' ｜ '.join(parts) if parts else (' ｜ ' + '；'.join(str(x) for x in opts[:4]) if opts else ''))


def _prepare(db):
    core.ensure_analysis_table(db)
    core.ensure_columns(db, 'samples', core.SAMPLE_COLUMNS)
    walk.init(db)
    return db


def _shops(db):
    out = []
    for row in db.execute('SELECT slot,name,url,brand,relation,shop_id FROM shops ORDER BY slot'):
        slot, name, url, brand, relation, shop_id = row
        out.append({'slot': slot, 'name': name, 'url': url,
                    'brand': brand if brand in core.BRANDS else (core.BRANDS[0] if slot == 0 else core.BRANDS[1]),
                    'relation': relation, 'shop_id': shop_id or walk._shop_id_from_url(url)})
    return out


def coverage(db):
    _prepare(db)
    result = []
    for shop in _shops(db):
        cov = walk.shop_coverage(db, shop)
        verified = db.execute('SELECT COUNT(*) FROM visits WHERE shop=? AND shop_verified=1', (shop['url'],)).fetchone()[0]
        title_ok = db.execute('SELECT COUNT(*) FROM visits WHERE shop=? AND title_verified=1', (shop['url'],)).fetchone()[0]
        cov.update({'relation': shop['relation'], 'shop_id': shop['shop_id'],
                    'shop_verified': verified, 'title_verified': title_ok})
        result.append(cov)
    return result


def visits(db):
    _prepare(db)
    cols = ['slot', 'brand', 'shop_name', 'shop_url', 'relation', 'shop_id', 'item_key', 'item_id',
            'id_status', 'title', 'list_title', 'list_price', 'list_sales', 'prices', 'sales', 'state', 'note',
            'article_no', 'category', 'sku_options', 'discounts', 'review_entry', 'shop_verified',
            'title_verified', 'brand_evidence', 'first_batch', 'last_batch', 'stamp']
    return [dict(zip(cols, r)) for r in db.execute(VISIT_SELECT)]


def samples(db):
    _prepare(db)
    return [dict(zip(SAMPLE_KEYS, r)) for r in db.execute(SAMPLE_SELECT)]


def summary_rows(db):
    _prepare(db)
    rows = db.execute('SELECT * FROM samples ORDER BY stamp,id').fetchall()
    return core.summary(rows)


def article_groups(db):
    verified: dict[tuple[str, str], dict] = {}
    unknown: list[dict] = []
    for v in visits(db):
        article = (v['article_no'] or '').strip()
        if article:
            key = (v['brand'], article.upper())
            g = verified.setdefault(key, {'brand': v['brand'], 'article_no': article,
                                          'shops': set(), 'items': [], 'states': set()})
            g['shops'].add(v['shop_name'])
            g['items'].append(v['title'])
            g['states'].add(v['state'])
        else:
            unknown.append(v)
    groups = []
    for g in verified.values():
        groups.append({'brand': g['brand'], 'article_no': g['article_no'],
                       'shops': sorted(g['shops']), 'items': g['items'], 'states': sorted(g['states'])})
    groups.sort(key=lambda x: (x['brand'], x['article_no']))
    return groups, unknown


def reviews(db):
    _prepare(db)
    return [dict(zip(['id', 'shop', 'item_key', 'item_id', 'text_masked', 'spec', 'date', 'batch', 'stamp'], r))
            for r in db.execute('SELECT id,shop,item_key,item_id,text_masked,spec,date,batch,stamp FROM reviews ORDER BY id')]


def batches(db):
    _prepare(db)
    return [dict(zip(['id', 'shop', 'shop_name', 'kind', 'mode', 'started', 'finished', 'status',
                      'stop_reason', 'steps', 'discovered', 'visited', 'note'], r))
            for r in db.execute('SELECT id,shop,shop_name,kind,mode,started,finished,status,stop_reason,steps,discovered,visited,note FROM batches ORDER BY id DESC')]


def list_meta(db):
    _prepare(db)
    return [dict(zip(['shop', 'batch', 'list_total_text', 'list_total', 'end_marker', 'screens', 'unrecognized',
                      'cards_seen', 'cards_done', 'note'], r))
            for r in db.execute('SELECT shop,batch,list_total_text,list_total,end_marker,screens,unrecognized,cards_seen,cards_done,note FROM list_meta ORDER BY batch DESC')]


def analyses(db):
    _prepare(db)
    return [dict(zip(['id', 'stamp', 'model', 'status', 'kind', 'provider', 'result', 'detail'], r))
            for r in db.execute('SELECT id,stamp,model,status,kind,provider,result,detail FROM analyses ORDER BY id DESC')]


def _fmt_money(cents) -> str:
    if cents is None:
        return ''
    return f'{cents / 100:.2f}'


def _yuan(cents):
    return None if cents is None else round(cents / 100, 2)


def data_source_status(db) -> dict:
    bs = batches(db)
    real_all = [b for b in bs if b['mode'] == '真机']
    real_action = [b for b in real_all if (b['visited'] or b['discovered'] or b['steps'])]
    try:
        data_ids = {r[0] for r in db.execute('SELECT DISTINCT batch FROM observations')}
    except Exception:
        data_ids = set()
    real_data = [b for b in real_all if b['id'] in data_ids]
    sim = [b for b in bs if b['mode'] != '真机']
    return {'has_real_data': bool(real_action), 'real_batches': len(real_action),
            'real_started_batches': len(real_all), 'real_action_batches': len(real_action),
            'real_data_batches': len(real_data), 'simulated_batches': len(sim),
            'sample_count': len(samples(db))}


def gaps(db) -> list[str]:
    cov = coverage(db)
    out: list[str] = []
    status = data_source_status(db)
    if not status['has_real_data']:
        out.append('当前数据库没有真机采集批次（或真机批次未访问任何商品）；不得把模拟/回放或手工样例当作真实店铺调研结论。')
    if status['simulated_batches']:
        out.append(f"数据库含 {status['simulated_batches']} 个模拟/回放批次，已在批次表中与真机批次分开标记。")
    if not cov:
        out.append('尚未配置店铺。')
    for c in cov:
        if not c['latest_batch']:
            out.append(f"{c['shop']}：尚未执行调查批次。")
            continue
        if c['latest_batch']['status'] != '完成':
            out.append(f"{c['shop']}：最新批次状态为 {c['latest_batch']['status']}，中断/暂停原因：{c['latest_batch']['stop_reason'] or '未知'}")
        if not c['complete']:
            reasons = []
            if not c['end_marker']:
                reasons.append('未见可靠末页标记')
            if c['pending_visit']:
                reasons.append(f"仍有 {c['pending_visit']} 件待访问")
            if c['failed']:
                reasons.append(f"{c['failed']} 件访问失败")
            if c['list_total'] is not None and c['discovered'] < c['list_total']:
                reasons.append(f"列表总数 {c['list_total']} 与已发现 {c['discovered']} 有差（存在漏识别或未加载项）")
            out.append(f"{c['shop']}：列表覆盖尚未完整（{'；'.join(reasons) or '未达完整条件'}）。")
        if c['unrecognized_id']:
            out.append(f"{c['shop']}：{c['unrecognized_id']} 条商品记录未识别商品 ID（未猜测 ID，已单列）。")
        if c['pending_verify']:
            out.append(f"{c['shop']}：{c['pending_verify']} 条已访问商品为待核实（店铺/标题/混卖疑似）。")
        if c['no_price']:
            out.append(f"{c['shop']}：{c['no_price']} 条详情页未读到明确价格标签。")
        if c['pending_price']:
            out.append(f"{c['shop']}：{c['pending_price']} 条仅有详情页候选价格，待 SKU/结算页校准，不等同实付价。")
        if c['unrecognized_cards']:
            out.append(f"{c['shop']}：列表页存在 {c['unrecognized_cards']} 个未识别卡片，不能证明完整。")
    ss = samples(db)
    if not any(s['label'] in core.POSTAGE_LABELS or '结算' in (s['source'] or '') for s in ss):
        out.append('尚无本人核对的单件结算页样本；报告中的详情页价格不得称为成交价。')
    if any(s['label'] in core.POSTAGE_LABELS and s['shipping_cents'] is None and '包邮' not in (s['terms'] or '')
           for s in ss):
        out.append('存在未明确运费的结算口径样本，不用于商品单价比价。')
    if not any(a['status'] == '成功' for a in analyses(db)):
        out.append('尚未完成 OpenCode Go 分类与分析（需确认 Go 控制台 Use balance 已关闭）。')
    out.append('未包含公开舆情或行业资料；如需使用应另行留证并与店铺快照分开。')
    return out


def survey_summary(db) -> dict:
    """供 OpenCode Go 分析使用的代号化聚合统计（不含标题/商品ID/店铺URL/账号/页面原文）。"""
    import collections
    _prepare(db)
    vs = visits(db)
    cov = coverage(db)
    buckets: dict[tuple[str, str], list[int]] = {}
    shop_alias: dict[str, str] = {}
    shop_rows: list[dict] = []
    for c in cov:
        alias = f"店铺{c['slot']}"
        shop_alias[c['shop']] = alias
        sv = [v for v in vs if v['shop_name'] == c['shop'] and v['state'] != walk.PENDING]
        visited_valid = [v for v in sv if v['state'] == walk.STATE_PRICE]
        n = len(sv)
        comp = {}
        for fld in ('title', 'prices', 'sales', 'review_entry', 'sku_options', 'discounts', 'article_no'):
            if fld == 'title':
                cnt = sum(1 for v in sv if (v.get('title') or '').strip())
            elif fld == 'sales':
                cnt = sum(1 for v in sv if (v.get('sales') or '').strip())
            elif fld == 'discounts':
                cnt = sum(1 for v in sv if v.get('discounts') not in ('', '[]', None))
            else:
                cnt = sum(1 for v in sv if (v.get(fld) or '') not in ('', '[]') and v.get(fld) is not None)
            comp[fld] = round(cnt / n * 100, 1) if n else 0.0
        cats = collections.Counter(v['category'] for v in sv)
        bycat: dict[str, list[float]] = collections.defaultdict(list)
        for v in visited_valid:
            try:
                ps = json.loads(v['prices'] or '[]')
            except Exception:
                ps = []
            sale = [p for p in ps if isinstance(p, (list, tuple)) and len(p) == 2
                    and p[0] not in ('优惠前', '优惠前起') and p[1]]
            if sale:
                bycat[v['category']].append(sale[0][1] / 100)
                for p in ps:
                    if isinstance(p, (list, tuple)) and len(p) == 2 and p[0] not in ('优惠前', '优惠前起'):
                        buckets.setdefault((c['shop'], str(p[0])), []).append(int(p[1]))
        cat_med = {k: {'n': len(v), 'median': round(sorted(v)[len(v) // 2], 2)} for k, v in bycat.items() if v}
        sales_top = collections.Counter((v.get('sales') or '') for v in sv if v.get('sales')).most_common(6)
        disc_top = collections.Counter(d for v in sv for d in (json.loads(v['discounts'] or '[]') if v.get('discounts') else [])
                                       if len(d) <= 24).most_common(6)
        shop_rows.append({
            'store_alias': alias, 'brand': c['brand'], 'relation': c['relation'],
            'list_total': c['list_total'], 'discovered': c['discovered'], 'visited': c['visited'],
            'states': {'待核价': c['pending_price'], '未读到价格': c['no_price'],
                       '待核实': c['pending_verify'], '其他品牌': c['other_brand'],
                       '待访问': c['pending_visit'], '失败': c['failed']},
            'end_marker': c['end_marker'], 'complete': c['complete'],
            'field_completeness_pct': comp, 'category_counts': dict(cats),
            'category_median_price_yuan': cat_med,
            'sales_text_top': [{'text': t, 'n': n} for t, n in sales_top],
            'discount_text_top': [{'text': t, 'n': n} for t, n in disc_top],
        })
    label_stats = []
    for (url, label), vals in sorted(buckets.items()):
        vals = sorted(vals)
        label_stats.append({
            'store_alias': shop_alias.get(url, '店铺?'), 'price_label': label, 'n': len(vals),
            'min_yuan': vals[0] / 100, 'median_yuan': statistics.median(vals) / 100, 'max_yuan': vals[-1] / 100,
        })
    rv = db.execute('SELECT COUNT(*), COUNT(DISTINCT item_id) FROM reviews').fetchone()
    bcount = db.execute("SELECT COUNT(*) FROM batches WHERE mode='真机'").fetchone()[0]
    return {
        'note': '仅聚合统计；价格标签分列不可混算；详情页候选价未校准结算/运费，不是成交价；单店不代表全品牌',
        'shops': shop_rows, 'detail_price_by_label': label_stats,
        'reviews': {'rows': rv[0], 'items': rv[1]}, 'real_batches': bcount,
    }


def sources_payload(db) -> dict:
    _prepare(db)
    sample_sources: dict[str, int] = {}
    for s in samples(db):
        sample_sources[s['source'] or '未知'] = sample_sources.get(s['source'] or '未知', 0) + 1
    return {
        'generated_at': core.now_iso(),
        'data_source_status': data_source_status(db),
        'coverage': coverage(db),
        'sample_sources': sample_sources,
        'batch_modes': [{'id': b['id'], 'shop': b['shop_name'], 'mode': b['mode'], 'kind': b['kind'],
                         'status': b['status']} for b in batches(db)],
        'analyses': [{'id': a['id'], 'stamp': a['stamp'], 'model': a['model'], 'status': a['status'],
                      'kind': a['kind'], 'provider': a['provider']} for a in analyses(db)],
        'gaps': gaps(db),
    }


def _table(headers: list[str], rows: list[list], empty: str = '暂无数据') -> str:
    if not rows:
        return f'<p class="muted">{escape(empty)}</p>'
    th = ''.join(f'<th>{escape(str(h))}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(c))}</td>' for c in row) + '</tr>' for row in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def report_html(db) -> str:
    _prepare(db)
    cov = coverage(db)
    status = data_source_status(db)
    groups, unknown = article_groups(db)
    sm = samples(db)
    stats = summary_rows(db)
    rvs = reviews(db)
    bs = batches(db)
    ans = analyses(db)
    vs = visits(db)
    gap_list = gaps(db)
    now = core.now_iso()

    if status['has_real_data']:
        banner = (f"<div class='banner ok'>数据来源：真机启动批次 {status['real_started_batches']} 个（有动作 {status['real_action_batches']}、"
                  f"有观测数据 {status['real_data_batches']} 个）；价格样本 {status['sample_count']} 条；"
                  f"模拟/回放批次 {status['simulated_batches']} 个（已分开标记）。</div>")
    else:
        banner = ("<div class='banner warn'>⚠ 当前数据库没有真机采集数据。"
                  "以下仅为本地原型/模拟测试或空状态，不能作为真实竞品调研结论。</div>")

    cov_rows = []
    for c in cov:
        lb = c['latest_batch']
        cov_rows.append([
            c['slot'], c['brand'], c['shop'], c['relation'], c['shop_id'] or '未识别',
            c['list_total_text'] or ('—' if c['list_total'] is None else str(c['list_total'])),
            c['discovered'], c['visited'], c['pending_visit'], c['failed'], c['other_brand'],
            c['pending_price'], c['no_price'], c['pending_verify'], c['unrecognized_id'],
            c['unrecognized_cards'], '是' if c['end_marker'] else '否', '是' if c['complete'] else '否',
            (lb['status'] + '（' + lb['mode'] + '/' + lb['kind'] + '）') if lb else '未运行',
            lb['stop_reason'] if lb and lb['stop_reason'] else '',
        ])

    shop_check_rows = [[
        c['slot'], c['brand'], c['shop'], c['url'], c['shop_id'] or '未识别', c['relation'],
        '待核实（用户指定）', c['shop_verified'], c['title_verified'], c['visited'],
    ] for c in cov]

    group_rows = [[
        g['brand'], g['article_no'], '、'.join(g['shops']), len(g['items']),
        '；'.join(x[:60] for x in g['items'][:4]) + ('…' if len(g['items']) > 4 else ''),
        '、'.join(g['states']),
    ] for g in groups]
    unknown_rows = [[
        v['shop_name'], v['item_id'] or '未识别', v['state'], v['category'], (v['title'] or '')[:70],
    ] for v in unknown]
    detail_rows = [[
        v['slot'], v['shop_name'], v['item_id'] or '未识别', (v['title'] or v['list_title'] or '')[:64],
        v['state'], _fmt_prices(v['prices']), v['sales'], v['review_entry'],
        _sku_summary(v['sku_options']), '；'.join(json.loads(v['discounts'] or '[]'))[:80]
        if v['discounts'] else '', (v['note'] or '')[:60],
    ] for v in vs if v['state'] != walk.PENDING]
    dstats = detail_price_stats(db)
    dstat_rows = [[d['shop'], d['label'], d['n'], f"{d['min']:.2f}", f"{d['median']:.2f}", f"{d['max']:.2f}"]
                  for d in dstats]

    sample_rows = [[
        s['stamp'], s['brand'], s['store'], s['item'], (s['title'] or '')[:50], s['category'], s['sku'],
        s['batch_label'], s['region'], s['source'], s['label'], _fmt_money(s['cents']),
        _fmt_money(s['list_cents']), _fmt_money(s['after_coupon_cents']), _fmt_money(s['estimate_cents']),
        _fmt_money(s['payable_cents']), _fmt_money(s['shipping_cents']), s['terms'], s['sales'],
    ] for s in sm]
    stat_rows = [[r[0], r[1], r[2], r[3], r[4], f'{r[5]:.2f}', f'{r[6]:.2f}', f'{r[7]:.2f}'] for r in stats]

    review_rows = [[r['id'], r['shop'], r['item_key'], r['text_masked'][:120], r['stamp']] for r in rvs]
    batch_rows = [[b['id'], b['shop_name'], b['kind'], b['mode'], b['started'], b['finished'], b['status'],
                   b['steps'], b['discovered'], b['visited'], b['stop_reason'], b['note']] for b in bs]
    analysis_rows = [[a['stamp'], a['model'], a['status'], a['kind'], a['provider'],
                      (a['result'] or a['detail'] or '')[:300]] for a in ans]

    html = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>战术服装竞品调研报告</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{background:#0f151c;color:#e3ebf2;font:15px/1.65 system-ui,"Microsoft YaHei",sans-serif;max-width:1220px;margin:0 auto;padding:28px 18px 60px}}
h1{{font-size:26px;margin:0 0 6px}} h2{{font-size:19px;margin:0 0 12px;color:#6fe3cc}}
section{{background:#18222e;border-radius:12px;padding:20px;margin:18px 0}}
table{{border-collapse:collapse;width:100%;font-size:13px}} th,td{{border-bottom:1px solid #334657;padding:7px 8px;text-align:left;vertical-align:top;white-space:nowrap}}
th{{color:#9fd8cf;font-weight:600}} .scroll{{overflow:auto}} .muted{{color:#93a6b5}}
.banner{{padding:12px 16px;border-radius:9px;margin:14px 0;font-weight:600}}
.ok{{background:#123b32;color:#8ff0d8;border:1px solid #2c7765}} .warn{{background:#4a2a14;color:#ffd39b;border:1px solid #9c612b}}
small{{color:#9fb2c1}} code{{background:#101820;padding:1px 5px;border-radius:4px}} li{{margin:4px 0}}
</style></head><body>
<h1>战术服装竞品调研 · 店铺快照报告</h1>
<small>生成时间（UTC+8）：{escape(now)}　/　仅代表已访问店铺与已采集样本，不代表全品牌或全市场。</small>
{banner}

<section><h2>01 覆盖度与逐店核对表</h2>
<p class="muted">列表总数取自页面可见原文；未识别卡片与未识别商品 ID 均单列，不猜测 ID。只有见可靠末页且无待访问/失败项时才标为完整。</p>
{_table(['槽位','品牌','店铺名','关系','店铺ID','列表总数原文','发现','已访问','待访问','失败','其他品牌','待核价','未读到价格','待核实','未识别ID','列表未识别卡','末页标记','完整','最新批次','中断原因'], cov_rows, '尚未配置店铺')}
</section>

<section><h2>02 店铺归属与核对清单</h2>
<p class="muted">官方直营与授权店分列；Helikon-Tex 授权店均为用户指定，授权状态与品牌归属仍标为待核实，不自动认作官方。详情页出现店铺全名与标题一致的计数仅作证据线索。</p>
{_table(['槽位','品牌','店铺名','店铺URL','店铺ID','关系（用户指定）','核验状态','详情页店铺全名匹配数','详情标题匹配数','已访问数'], shop_check_rows)}
</section>

<section><h2>04 逐件采集明细（旧基线价格、销量、已读规格选项、优惠）</h2>
<p class="muted">来源：历史 Android 淘宝 App 商品详情页（uiautomator + Activity Intent）与本机 Windows OCR 读取的 SKU 面板；价格为详情页历史候选价，<b>不等于结算实付价，也不是 SKU v2 新采价</b>。销量保留页面原文（“已售/全网热销”口径不同不混算）。OCR 可能有个别字符误读，规格选项以原样记录；<b>“已读规格选项条目数”只是读到条目，不得相加或相乘冒充在售 SKU 数</b>。</p>
{_table(['槽位','店铺','商品ID','标题','状态','详情页历史价格（原文标签）','销量原文','评论入口','已读规格选项条目数/原文','优惠条件','备注'], detail_rows, '尚无已访问商品')}
<h2 style="font-size:16px;margin-top:18px">详情页候选价按 店铺×价格标签 汇总（元，不含“优惠前”划价；未校准结算/运费，不可当成交价）</h2>
{_table(['店铺','价格标签','件数','最低¥','中位¥','最高¥'], dstat_rows, '尚无详情页价格')}
</section>

<section><h2>05 品牌层按核实货号归并</h2>
<p class="muted">仅归并详情页明确读到“货号/款号/型号”的商品；未识别货号的商品单列，不做合并、不做跨店价格简单相加。</p>
{_table(['品牌','核实货号','涉及店铺','商品数','商品标题（截断）','状态'], group_rows, '尚无识别出货号的商品')}
<h2 style="font-size:16px;margin-top:18px">未知货号（单列，不合并）</h2>
{_table(['店铺','商品ID','状态','品类','标题'], unknown_rows, '无未知货号商品')}
</section>

<section><h2>06 价格样本与统计（本人核对/结算校准口径）</h2>
<p class="muted">仅对同一店铺、商品、SKU、价格标签取最新观察；不同标签不可直接比较；结算“实付款/应付金额/合计”仅在确认订单页读取且需明确运费，缺失结算样本时不称成交价。当前样本数 {len(sm)}。</p>
{_table(['品牌','店铺','品类','价格标签','去重规格条目数（非在售SKU数）','最低¥','中位¥','最高¥'], stat_rows, '尚无价格样本')}
<h2 style="font-size:16px;margin-top:18px">样本明细（时间、口径、来源）</h2>
{_table(['时间','品牌','店铺','商品ID','标题','品类','SKU','匿名批次','地区','来源','标签','金额¥','标价¥','券后¥','预估¥','应付¥','运费¥','优惠条件及运费','销量原文'], sample_rows, '尚无价格样本')}
</section>

<section><h2>07 评论脱敏</h2>
<p class="muted">仅保存脱敏后的公开评论文本片段；不保存昵称、联系方式、订单号或截图。样本数 {len(rvs)}。</p>
{_table(['编号','店铺URL','商品键','脱敏文本','采集时间'], review_rows, '尚无评论样本')}
</section>

<section><h2>08 批次与断点记录</h2>
{_table(['批次','店铺','类型','模式','开始','结束','状态','步数','本批新发现','本批访问','停止/中断原因','备注'], batch_rows, '尚无调查批次')}
</section>

<section><h2>09 OpenCode Go 分析记录</h2>
<p class="muted">仅限 opencode-go 订阅模型；调用前必须确认 Go 控制台 Use balance 已关闭；失败不自动切换其他供应商或按量计费接口。</p>
{_table(['时间','模型','状态','错误分类','供应商','结果/说明'], analysis_rows, '尚无 Go 分析记录')}
</section>

<section><h2>10 来源与缺口</h2>
<ul>{''.join(f'<li>{escape(g)}</li>' for g in gap_list)}</ul>
<p class="muted">数据源：Android 淘宝 App 页面结构（uiautomator，仅内存解析）、本人核对的 SKU 价格样本、OpenCode Go 汇总分析。公开舆情/行业资料未包含，需另行留证。</p>
</section>
</body></html>'''
    return html


def build_xlsx_bytes(db) -> bytes:
    _prepare(db)
    cov = coverage(db)
    status = data_source_status(db)
    groups, unknown = article_groups(db)
    vs = visits(db)
    sm = samples(db)
    stats = summary_rows(db)
    rvs = reviews(db)
    bs = batches(db)
    ans = analyses(db)
    meta = list_meta(db)

    sheets: list[tuple[str, list[list]]] = []
    sheets.append(('说明', [
        ['战术服装竞品调研明细'], ['生成时间（UTC+8）', core.now_iso()],
        ['是否包含真机数据', '是' if status['has_real_data'] else '否'],
        ['真机批次数', status['real_batches']], ['模拟/回放批次数', status['simulated_batches']],
        ['价格样本数', status['sample_count']],
        ['口径说明', '仅同一店铺、商品、SKU、标签取最新观察；不同标签不可直接比较；缺失结算样本不称成交价；单店不代表全品牌；未知货号单列不合并。'],
        ['价格标签', '券后价/到手价/预估到手价/预计到手价/活动价/优惠后/券后 来自详情页或样本；实付款/应付金额/合计 仅确认订单页提取且需明确运费。'],
        ['Go 调用', '仅允许 opencode-go/ 模型；须确认 Use balance 关闭；失败不自动切换供应商或按量计费。'],
    ]))
    sheets.append(('店铺核对', [
        ['槽位', '品牌', '店铺名', '店铺URL', '店铺ID', '关系（用户指定）', '核验状态', '列表总数原文', '列表总数',
         '发现', '已访问', '待访问', '失败', '其他品牌', '待核价', '未读到价格', '待核实', '未识别ID',
         '列表未识别卡', '末页标记', '完整', '详情店铺匹配数', '详情标题匹配数', '最新批次', '最新批次状态', '中断原因'],
        *[[c['slot'], c['brand'], c['shop'], c['url'], c['shop_id'], c['relation'], '待核实（用户指定）',
           c['list_total_text'], c['list_total'], c['discovered'], c['visited'], c['pending_visit'], c['failed'],
           c['other_brand'], c['pending_price'], c['no_price'], c['pending_verify'], c['unrecognized_id'],
           c['unrecognized_cards'], '是' if c['end_marker'] else '否', '是' if c['complete'] else '否',
           c['shop_verified'], c['title_verified'],
           c['latest_batch']['id'] if c['latest_batch'] else None,
           c['latest_batch']['status'] if c['latest_batch'] else '未运行',
           c['latest_batch']['stop_reason'] if c['latest_batch'] else ''] for c in cov],
    ]))
    sheets.append(('商品明细', [
        ['槽位', '品牌', '店铺名', '店铺URL', '关系', '商品键', '商品ID', 'ID状态', '标题', '列表标题',
         '列表价格原文', '列表销量原文', '详情候选价格', '销量原文', '状态', '备注', '货号', '品类', '已读规格选项原文（非在售SKU数）', '优惠条件',
         '评论入口', '详情店铺匹配', '详情标题匹配', '品牌证据', '首次批次', '最近批次', '更新时间'],
        *[[v['slot'], v['brand'], v['shop_name'], v['shop_url'], v['relation'], v['item_key'], v['item_id'],
           v['id_status'], v['title'], v['list_title'], v['list_price'], v['list_sales'], v['prices'], v['sales'],
           v['state'], v['note'], v['article_no'], v['category'], v['sku_options'], v['discounts'], v['review_entry'],
           '是' if v['shop_verified'] else '否', '是' if v['title_verified'] else '否', v['brand_evidence'],
           v['first_batch'], v['last_batch'], v['stamp']] for v in vs],
    ]))
    sheets.append(('货号归并', [
        ['品牌', '核实货号', '涉及店铺', '商品数', '商品标题'],
        *[[g['brand'], g['article_no'], '、'.join(g['shops']), len(g['items']), '；'.join(g['items'])] for g in groups],
        [],
        ['未知货号（单列，不合并）'],
        ['店铺', '商品ID', '状态', '品类', '标题'],
        *[[v['shop_name'], v['item_id'] or '未识别', v['state'], v['category'], v['title']] for v in unknown],
    ]))
    ex_headers = ['编号', '采集时间', '品牌', '店铺', '商品ID', '标题', '品类', 'SKU', '优惠条件及运费', '价格标签',
                  '金额¥', '销量原文', '匿名批次', '地区', '来源', '标价¥', '券后¥', '预估¥', '应付¥', '运费¥',
                  '商品键', '店铺URL']
    ex_rows = []
    for s in sm:
        ex_rows.append([s['id'], s['stamp'], s['brand'], s['store'], s['item'], s['title'], s['category'],
                        s['sku'], s['terms'], s['label'], _yuan(s['cents']), s['sales'], s['batch_label'],
                        s['region'], s['source'], _yuan(s['list_cents']), _yuan(s['after_coupon_cents']),
                        _yuan(s['estimate_cents']), _yuan(s['payable_cents']), _yuan(s['shipping_cents']),
                        s['item_key'], s['shop_url']])
    sheets.append(('价格样本', [ex_headers, *ex_rows]))
    sheets.append(('价格统计', [
        ['品牌', '店铺', '品类', '价格标签', '去重规格条目数（非在售SKU数）', '最低¥', '中位¥', '最高¥'],
        *[[r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]] for r in stats],
    ]))
    sheets.append(('评论脱敏', [
        ['编号', '店铺URL', '商品键', '商品ID', '脱敏文本', '规格', '日期', '批次', '采集时间'],
        *[[r['id'], r['shop'], r['item_key'], r['item_id'], r['text_masked'], r['spec'], r['date'], r['batch'], r['stamp']] for r in rvs],
    ]))
    sheets.append(('批次', [
        ['批次', '店铺URL', '店铺名', '类型', '模式', '开始', '结束', '状态', '步数', '本批新发现', '本批访问', '停止/中断原因', '备注'],
        *[[b['id'], b['shop'], b['shop_name'], b['kind'], b['mode'], b['started'], b['finished'], b['status'],
           b['steps'], b['discovered'], b['visited'], b['stop_reason'], b['note']] for b in bs],
    ]))
    sheets.append(('列表覆盖', [
        ['店铺URL', '批次', '列表总数原文', '列表总数', '末页标记', '屏幕数', '未识别卡片', '已见卡片', '已处理卡片', '备注'],
        *[[m['shop'], m['batch'], m['list_total_text'], m['list_total'], m['end_marker'], m['screens'],
           m['unrecognized'], m['cards_seen'], m['cards_done'], m['note']] for m in meta],
    ]))
    sheets.append(('分析记录', [
        ['编号', '时间', '模型', '状态', '错误分类', '供应商', '结果', '说明'],
        *[[a['id'], a['stamp'], a['model'], a['status'], a['kind'], a['provider'], a['result'], a['detail']] for a in ans],
    ]))
    return xlsx_bytes(sheets)


def build(db, outdir: str | Path = 'reports') -> dict:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    html_path = out / 'report.html'
    xlsx_path = out / 'details.xlsx'
    sources_path = out / 'sources.json'
    html_path.write_text(report_html(db), encoding='utf-8')
    xlsx_path.write_bytes(build_xlsx_bytes(db))
    sources_path.write_text(json.dumps(sources_payload(db), ensure_ascii=False, indent=2), encoding='utf-8')
    return {'html': str(html_path), 'xlsx': str(xlsx_path), 'sources': str(sources_path)}
