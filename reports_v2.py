"""生成 reports/sku-v2/：HTML 商业报告、Excel 原明细与复核字段、CSV 逐件对照、JSON 摘要。

离线阶段只使用本地 SQLite 与确定性代码；不访问设备/网络/模型。
旧价格仅作历史基线与对账证据，不作为新 SKU 定价结论；未采集的 SKU 价格留空。
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from html import escape
from pathlib import Path

import core
import report
import skuv2
import walk
from xlsx import xlsx_bytes

TIMING_LABELS = {
    'page_wait': '页面等待', 'xml_read': 'XML读取', 'ocr': 'OCR', 'ocr_extract': 'OCR解析',
    'navigation': '导航', 'basic_detail': '基础详情', 'spec': '规格枚举',
    'review': '评论', 'duplicate': '重复处理', 'empty_scroll': '空滑',
}


def _table(headers: list[str], rows: list[list], empty: str = '暂无数据') -> str:
    if not rows:
        return f'<p class="muted">{escape(empty)}</p>'
    th = ''.join(f'<th>{escape(str(h))}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(c))}</td>' for c in row) + '</tr>' for row in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def _load_baseline_visits(db: sqlite3.Connection) -> list[dict]:
    cols = ['slot', 'brand', 'shop_name', 'shop_url', 'relation', 'shop_id', 'item_key', 'item_id',
            'id_status', 'title', 'list_title', 'list_price', 'list_sales', 'prices', 'sales', 'state',
            'note', 'article_no', 'category', 'sku_options', 'discounts', 'review_entry', 'shop_verified',
            'title_verified', 'brand_evidence', 'first_batch', 'last_batch', 'stamp']
    rows = []
    try:
        for r in db.execute(report.VISIT_SELECT):
            rows.append(dict(zip(cols, r)))
    except sqlite3.Error:
        pass
    return rows


def _recon_rows(db: sqlite3.Connection, survey_id: int) -> list[dict]:
    rows = [dict(r) for r in db.execute(
        'SELECT * FROM price_reconciliation WHERE survey_id=? ORDER BY item_id', (survey_id,))]
    if not rows:
        for v in db.execute('SELECT * FROM visits ORDER BY shop,item_id'):
            d = dict(v)
            if not d.get('item_id'):
                continue
            r = skuv2.reconcile_list_price(d.get('list_price') or '', d.get('prices') or '[]')
            rows.append({**r, 'shop': d.get('shop'), 'item_id': d.get('item_id'),
                         'title': d.get('title') or '', 'list_title': d.get('list_title') or '',
                         'detail_prices': d.get('prices') or '[]',
                         'in_baseline': 0 if d.get('state') == walk.STATE_VERIFY else 1})
    return rows


def _batch_accounting(db: sqlite3.Connection) -> list[dict]:
    obs = {r[0]: r[1] for r in db.execute('SELECT batch, COUNT(*) FROM observations GROUP BY batch')}
    rows = []
    for b in db.execute('SELECT * FROM batches ORDER BY id'):
        d = dict(b)
        o = int(obs.get(d['id'], 0) or 0)
        rows.append({**d, 'observations': o, 'delta_visited_obs': int(d.get('visited') or 0) - o})
    return rows


def _review_legacy(db: sqlite3.Connection) -> dict:
    reviews = [dict(r) for r in db.execute('SELECT * FROM reviews ORDER BY id')]
    by_item = {}
    for r in reviews:
        by_item.setdefault((r['shop'], r['item_id']), []).append(r)
    rows = []
    for (shop, item_id), rs in sorted(by_item.items()):
        rows.append({
            'shop': shop, 'item_id': item_id, 'rows': len(rs),
            'distinct_texts': len({r['text_masked'] for r in rs}),
            'specs': len({r['spec'] for r in rs if (r['spec'] or '').strip()}),
            'dates_present': sum(1 for r in rs if (r['date'] or '').strip()),
            'batch_min': min((r['batch'] for r in rs if r['batch'] is not None), default=None),
            'batch_max': max((r['batch'] for r in rs if r['batch'] is not None), default=None),
        })
    return {'total_rows': len(reviews), 'distinct_ids': len({r['item_id'] for r in reviews}),
            'distinct_texts': len({r['text_masked'] for r in reviews}), 'by_item': rows,
            'reviews': reviews}


def _in_baseline(r: dict) -> bool:
    v = r.get('in_baseline', 1)
    return True if v is None else bool(int(v))


def summary_payload(db: sqlite3.Connection, survey_id: int | None = None, *,
                    baseline_sha256: str = '') -> dict:
    summary = skuv2.build_summary(db, survey_id, baseline_sha256=baseline_sha256)
    sid = summary['survey_id']
    # 价格对账附 raw 详情 prices；基线口径只统计有效样本（待核实行单列，不并入 135/47）
    recon = _recon_rows(db, sid)
    base = [r for r in recon if _in_baseline(r)]
    pending = [r for r in recon if not _in_baseline(r)]
    diff = [r for r in base if r.get('classification') != '同值']
    summary['price_reconciliation']['rows'] = recon
    summary['price_reconciliation']['all_rows'] = len(recon)
    summary['price_reconciliation']['pending_rows'] = pending
    summary['price_reconciliation']['pending_count'] = len(pending)
    summary['price_reconciliation']['total'] = len(base)
    summary['price_reconciliation']['same_value'] = sum(1 for r in base if r.get('classification') == '同值')
    summary['price_reconciliation']['diff'] = len(diff)
    # 重点评论（旧库脱敏原文选摘，仅历史证据；用于 HTML 重点评论/评价证据展示）
    legacy = _review_legacy(db)
    titles = {it['item_id']: it['title'] for it in summary.get('items', []) if it.get('item_id')}
    by_item: dict[str, list[dict]] = {}
    for rv in legacy['reviews']:
        by_item.setdefault(rv['item_id'], []).append(rv)
    highlights = []
    for iid, rs in sorted(by_item.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:8]:
        texts = []
        for r in rs:
            t = (r.get('text_masked') or '').strip()
            if t and t not in texts:
                texts.append(t)
            if len(texts) >= 3:
                break
        highlights.append({'item_id': iid, 'title': titles.get(iid, ''),
                           'rows': len(rs), 'distinct_texts': len({r.get('text_masked') for r in rs}),
                           'samples': texts})
    summary['legacy_review_highlights'] = highlights
    return summary


def _sales_weight(s: str) -> float:
    m = re.search(r'(\d+(?:\.\d+)?)\s*(万|w|W)?', str(s or ''))
    if not m:
        return 0.0
    return float(m.group(1)) * (10000 if m.group(2) else 1)


def build_html(summary: dict, manifest: dict | None = None) -> str:
    b = summary['baseline']
    rec = summary['price_reconciliation']
    st = summary['task_status_counts']
    dist = summary['distributions']
    tags = summary['derived_tags']
    shop_count = len(db_shop_rows(summary))
    now = summary['generated_at']
    recon_counts = rec.get('classification_counts') or {}
    # 逐件迁移对账表（前 40 行示意 + 全量在 Excel/CSV）
    item_rows = [[it['task_id'], it['shop_name'], it['item_id'] or '（无ID/未识别）',
                  (it['title'] or '')[:38], it['status'], it['enumeration_status'],
                  it['legacy_first_label'] or '', f"{it['legacy_first_cents'] / 100:.2f}" if it['legacy_first_cents'] else '',
                  '是' if it['legacy_is_starting'] else '否',
                  it['category'], it.get('brand_guess', ''), '是' if it['qualified_sku_count'] else '否',
                  it['identity_status'][:28]]
                 for it in summary['items'][:40]]
    cat_rows = [[r['legacy_category'] or '（空）', r['category'], r['n']]
                for r in summary.get('category_reconciliation', [])]
    rec_rows = [[r.get('item_id'), r.get('list_raw'), r.get('list_cents'), r.get('detail_label'),
                 r.get('detail_cents'), r.get('delta_cents'),
                 r.get('classification') if _in_baseline(r) else '待核实（不并入基线）',
                 r.get('value_group')]
                for r in rec.get('rows', [])
                if r.get('classification') != '同值' or not _in_baseline(r)][:70]
    batch_rows = [[r['id'], r['status'], r['steps'], r['discovered'], r['visited'], r['observations'],
                   r['visited_minus_observations'], (r.get('stop_reason') or '')[:48]] for r in b['batch_rows']]
    labels = b.get('first_label_counts') or {}
    label_rows = [[k, v] for k, v in sorted(labels.items())]
    same_title = b.get('same_title_multi_id') or {}
    identity_rows = []
    for title, ids in same_title.items():
        identity_rows.append(['同标题多 ID（禁止按标题合并）', '、'.join(ids), title[:60]])
    for pv in b.get('pending_verify') or []:
        identity_rows.append(['标题冲突待核实', pv['item_id'], f"{pv['title']}（列表：{pv['list_title']}）"])
    for a in b.get('alias_dangling_targets') or []:
        identity_rows.append(['别名悬空目标（历史合并丢失，无法恢复原 visits 行）', a, '仅 aliases 留存映射'])
    q_rows = [[q['priority'], q['item_id'], q['review_entry_text'], q['review_count_known'],
               q['review_count_lower_bound'], '是' if q['selected'] else '否', q['skip_reason'],
               q['target_count'], q['collected_rows'], q['distinct_texts']]
              for q in summary.get('review_queue_selected', [])]
    tag_rows = [[k, '、'.join(f'{n}({c})' for n, c in v.items())] for k, v in tags.items()]
    timing_rows = [[TIMING_LABELS.get(t['phase'], t['phase']), t['n'], t['total_seconds']]
                   for t in summary.get('timing_breakdown', [])]
    # 商品布局（旧库标题派生品类，仅旧基线覆盖，不代表全店）
    layout_counts = {}
    for it in summary['items']:
        cat = it.get('category') or '未分类'
        layout_counts[cat] = layout_counts.get(cat, 0) + 1
    layout_rows = [[cat, n] for cat, n in sorted(layout_counts.items(), key=lambda kv: -kv[1])]
    layout_tag_rows = [[k, '、'.join(f'{n}({c})' for n, c in v.items())]
                       for k, v in summary.get('derived_tags', {}).items()]
    highlight_rows = [[h['item_id'], (h.get('title') or '')[:36], h['rows'], h['distinct_texts'],
                       ' ｜ '.join(h.get('samples', []))] for h in summary.get('legacy_review_highlights', [])]
    # 当前无合格 SKU 价格，分布表保持空并明确说明
    sku_dist_rows = [[r['shop'], r['price_label'], r['n_skus'], f"{r['min']:.2f}", f"{r['median']:.2f}",
                      f"{r['max']:.2f}"] for r in dist.get('sku_level_by_label', [])]
    item_dist_rows = [[r['group'], r['n_items'], f"{r['min_of_item_medians']:.2f}",
                       f"{r['median_of_item_medians']:.2f}", f"{r['max_of_item_medians']:.2f}"]
                      for r in dist.get('item_equal_weight', [])]
    per_item_rows = [[r['item_id'] or '未识别', r['title'][:36], r['task_status'], r['sku_count'],
                      '同价' if r['same_price'] else '异价', f"{r['min']:.2f}", f"{r['item_median']:.2f}",
                      f"{r['max']:.2f}", f"{r['spread']:.2f}",
                      '仅已观察区间（未完整）' if r.get('observed_range_only') else '完整枚举',
                      '；'.join(f"{x['label']}¥{x['cents']/100:.2f}({x['attrs']})" for x in r['prices'][:3])]
                     for r in dist.get('per_item', [])]
    gaps_html = ''.join(f'<li>{escape(g)}</li>' for g in summary.get('gaps', []))
    has_new = summary['qualified_sku_count'] > 0
    dist_intro = ('当前已有合格新 SKU 观测（仅限测试/已采数据）；仍只按同标签分列，旧价不混入。'
                  if has_new else
                  '当前合格新 SKU = 0，因此以下分布为空（不是 0 元价格）；旧库价格分布不填入此表，也不作为定价结论。')
    baseline_sha = escape(summary.get('baseline_sha256') or '')
    html = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>SKU v2 离线阶段报告 · 龙牙 × Helikon-Tex</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{background:#0f151c;color:#e3ebf2;font:15px/1.65 system-ui,"Microsoft YaHei",sans-serif;max-width:1260px;margin:0 auto;padding:26px 18px 60px}}
h1{{font-size:26px;margin:0 0 6px}} h2{{font-size:19px;margin:0 0 12px;color:#6fe3cc}} h3{{font-size:16px;color:#9fd8cf;margin:18px 0 8px}}
section{{background:#18222e;border-radius:12px;padding:20px;margin:18px 0}}
table{{border-collapse:collapse;width:100%;font-size:13px}} th,td{{border-bottom:1px solid #334657;padding:7px 8px;text-align:left;vertical-align:top;white-space:nowrap}}
th{{color:#9fd8cf;font-weight:600}} .scroll{{overflow:auto}} .muted{{color:#93a6b5}}
.banner{{padding:12px 16px;border-radius:9px;margin:14px 0;font-weight:600}}
.warn{{background:#4a2a14;color:#ffd39b;border:1px solid #9c612b}} .ok{{background:#123b32;color:#8ff0d8;border:1px solid #2c7765}}
.kpi{{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}} .kpi div{{background:#101820;border:1px solid #334657;border-radius:9px;padding:10px 14px;min-width:150px}}
.kpi b{{display:block;font-size:20px;color:#6fe3cc}} small{{color:#9fb2c1}} code{{background:#101820;padding:1px 5px;border-radius:4px}} li{{margin:4px 0}}
</style></head><body>
<h1>SKU v2 离线阶段报告 · 龙牙 × Helikon-Tex</h1>
<small>生成时间：{escape(now)}　/　基线副本 SHA-256：<code>{baseline_sha or '未提供'}</code>　/　离线阶段，真机保持暂停</small>
<div class="banner warn">⚠ 本报告是<b>离线开发/迁移演练阶段</b>结果：新 SKU 逐组合采价尚未在真机执行，<b>合格实测 SKU = {summary['qualified_sku_count']}</b>；
可售 SKU 总数 = {'未知' if summary['sellable_sku_total'] is None else summary['sellable_sku_total']}；完成率显示 = {escape(summary['completion_rate_display'])}。
旧库 183 条价格仅作历史参考，不进入新 SKU 统计，不得作为当前定价结论或趋势预测。</div>

<section><h2>00 核心指标（确定性本地计算）</h2>
<div class="kpi">
<div><small>旧库唯一商品 ID</small><b>{b['unique_item_ids']}</b>（有效 182 + 待核实 1）</div>
<div><small>v2 重查任务</small><b>{summary.get('tasks_total', len(summary['items']))}</b></div>
<div><small>合格新 SKU</small><b>{summary['qualified_sku_count']}</b></div>
<div><small>任务状态</small><b>待补 {st.get('待补', 0)}</b>（成功 {st.get('成功', 0)} / 缺货 {st.get('缺货', 0)} / 禁选 {st.get('禁选', 0)} / 枚举不明 {st.get('枚举不明', 0)}）</div>
<div><small>可售 SKU 总数</small><b>{'未知' if summary['sellable_sku_total'] is None else summary['sellable_sku_total']}</b></div>
<div><small>完成率</small><b>{escape(summary['completion_rate_display'])}</b></div>
</div>
<p class="muted">分母未确认时绝不显示 100%。每条新 SKU 价格必须来自“完整选中回显 + 数量 1 + 稳定主价区”的实测证据；旧价不可回填。</p>
</section>

<section><h2>01 样本边界与基线复现（旧库/导出核对）</h2>
<p class="muted">按店铺 + 商品 ID 关联（不按行号）。旧库 183 个唯一 ID；182 条店铺/标题通过，<code>1012331584546</code> 标题冲突单列；182 条含 179 个不同标题。</p>
{_table(['旧库项目', '实测值'], [
    ['visits 行数 / 唯一商品 ID', f"{b['visits_rows']} / {b['unique_item_ids']}"],
    ['状态分布', json.dumps(b['states'], ensure_ascii=False)],
    ['有效样本（旧状态）', b['valid_price_state']],
    ['有效样本不同标题数', b['valid_distinct_titles']],
    ['主样本首价格标签', json.dumps(b['first_label_counts'], ensure_ascii=False)],
    ['单值 / 起价（首标签）', f"{b['single_first_price']} 单值 / {b['starting_first_price']} 起价"],
    ['销量口径（有效 182）', json.dumps(b['sales_kind_valid'], ensure_ascii=False)],
    ['旧评论总行/ID/不同文本', f"{b['reviews_total_rows']} / {b['reviews_total_ids']} / {b['reviews_total_distinct_texts']}"],
    ['主样本评论行/ID/不同文本', f"{b['reviews_main_rows']} / {b['reviews_main_ids']} / {b['reviews_main_distinct_texts']}"],
    ['待核实评论行', b['reviews_pending_rows']],
    ['评论日期非空数', b['reviews_dates_present']],
    ['有规格选项 / 有优惠条件 / 有货号（有效）', f"{b['sku_items_valid']} / {b['discount_items_valid']} / {b['article_no_valid']}"],
    ['批次：启动 / 有动作 / 有观测数据', f"{b['real_started_batches']} / {b['real_action_batches']} / {b['real_data_batches']}"],
    ['批次计数：steps / discovered / visited', f"{b['sum_steps']} / {b['sum_discovered_counter']} / {b['sum_visited_counter']}"],
    ['持久化 observations', b['observations_rows']],
    ['可确认重复观测（同店同键多出）', f"{b['observations_extra_same_key']}（批内 {b['observations_within_batch_repeat']} + 跨批 {b['observations_cross_batch_repeat']}）"],
    ['visited 计数与 observations 差额（无法追溯部分）', b['counter_reconcile_gap_visited_minus_obs']],
    ['samples（人工结算校准）', b['samples_rows']],
])}
<h3>首价格标签分布（仅旧库历史，不是新 SKU 分布）</h3>
{_table(['首价格标签', '件数'], label_rows)}
<h3>身份冲突 / 别名审计</h3>
{_table(['类型', 'ID', '说明'], identity_rows, '无冲突')}
<p class="muted">旧 <code>aliases</code> 共 {b['aliases_rows']} 条；悬空目标 {escape('、'.join(b['alias_dangling_targets']) or '无')}：仅存别名映射，原 visits 行已在旧版本迁移中被删除，无法恢复，已在迁移对账中标注。旧 visits.stamp 为无时区 UTC（CURRENT_TIMESTAMP），本报告同时给出 UTC+8 换算。</p>
</section>

<section><h2>02 旧列表卡 vs 详情页价格对账（47 条差异分组，不修正任何一方）</h2>
<p class="muted">派生复算规则：NFKC → 去空格 → 取首个 ¥ 后金额；对比同一店铺+商品 ID 的详情首个非参考价。有效基线 {rec.get('total', 0)} 条：同值 {rec.get('same_value', 0)}、异值 {rec.get('diff', 0)}；另有待核实行 {rec.get('pending_count', 0)} 条单列保留、不并入基线（表格/CSV/Excel 标注“纳入基线=否”）。列表高 200：{rec.get('high_by_200', 0)} 条，其中 5xx 对 3xx：{rec.get('high_by_200_5xx_vs_3xx', 0)} 条；其余高 200：{escape(json.dumps(rec.get('high_by_200_other', []), ensure_ascii=False))}。</p>
{_table(['分类', '条数'], [[k, v] for k, v in sorted(recon_counts.items(), key=lambda x: -x[1])])}
{_table(['差值分组', '条数'], [[k, v] for k, v in sorted(rec.get('value_group_counts', {}).items(), key=lambda x: -x[1])])}
<p class="muted"><b>没有原图不能确认 OCR 错；严禁批量减 200 或强制同值。</b>“疑似OCR”仅为差异分组标签，不代表已认定为 OCR 误读。待核实行：{escape('、'.join(str(r.get('item_id')) for r in rec.get('pending_rows', [])) or '无')}（标题冲突/状态待核实，列表与详情值均保留但不计入 135/47）。</p>
{_table(['商品ID', '列表价格原文', '列表分', '详情首个非参考标签', '详情分', '差值分', '分类', '分组'], rec_rows, '无差异')}
<p class="muted">逐件 183 行完整对照（含待核实 1 行）见 <code>items-compare.csv</code> / Excel <code>列表详情价对账</code>。典型：743675876682 列表 ¥529 / 详情优惠后 ¥329 / 优惠前 ¥429；630922450731 列表 ¥599 / 详情 ¥399；1006009055076 列表补贴后 ¥949 / 详情优惠后 ¥999。</p>
</section>

<section><h2>03 183 行迁移对账与当前 SKU v2 状态</h2>
<p class="muted">旧 183 个商品 ID（含待核实 <code>1012331584546</code>）全部进入新建独立调查批次 <code>survey_id={summary['survey_id']}</code>；同店同 ID 只建一次任务；旧 171 单值 + 11 起价均<b>不可回填</b>为 SKU 价格。
新任务状态：待补 {st.get('待补', 0)} / 成功 {st.get('成功', 0)} / 缺货 {st.get('缺货', 0)} / 禁选 {st.get('禁选', 0)} / 枚举不明 {st.get('枚举不明', 0)}；合格 SKU {summary['qualified_sku_count']}，
无任何旧价进入新统计。原始证据仅列 <code>legacy_export</code>（旧库导出字段，无原始节点/OCR 图），标题来源标 legacy_export，不据语义补全；<code>1012331584546</code> 保留“战术软壳户外防护”并标注原因，未重置重扫。</p>
{_table(['任务ID', '店铺', '商品ID', '标题', '状态', '枚举状态', '旧首标签', '旧首价¥', '起价?', '新品类', '品牌猜测', '有合格SKU?', '身份说明'], item_rows, '无任务')}
<p class="muted">仅展示前 40 行；完整 183 行见 Excel <code>183迁移对账</code>、JSON <code>items</code> 与 CSV。</p>
<h3>品类复核（旧派生 → 新规则，仅标题派生，不硬编码商品 ID）</h3>
{_table(['旧品类', '新品类', '件数'], cat_rows, '无品类数据')}
<h3>商品布局（按旧库标题派生品类，仅旧基线覆盖，不代表全店或当前可售）</h3>
{_table(['品类', '旧库商品数'], layout_rows, '无布局数据')}
<h3>目标使用场景与功能/面料标签（标题派生，只作标签，不冒充用户画像）</h3>
{_table(['标签类别', '分布'], tag_rows, '无标签')}
</section>

<section><h2>03b 同条件同规格比价（口径与当前缺口）</h2>
<p class="muted">比价必须同时满足：同一品类/可比款式、同一可核实货号或等价证据（无货号不自动合款）、同一完整选中规格组合（颜色/尺码/版型/裤长/款式/包规）、数量 1、同一优惠标签/优惠条件、同一时间窗、主价区稳定读数。跨授权店只分列报价，不自动合并；同标题多 ID 不合并。</p>
{_table(['条件', '当前状态', '说明'], [
    ['同条件同规格新 SKU 价格', '无可比项', f"新合格 SKU = {summary['qualified_sku_count']}，尚未真机逐组合采价"],
    ['Helikon-Tex 授权店报价', '未采集', '67君品行67的坚强、战术老王两店正式库为 0；仅可先建立商品/货号候选，报价待逐店采价'],
    ['旧库价格对账', '仅历史质量附录', '旧列表价 vs 详情页候选价仅用于核对 OCR/标签差异，不进入新比价'],
    ['同标题多 ID', '分列不合并', '1109920841940 / 1108776562952 / 1109922861936 同标题三 ID；1103315719272 / 986993512355 同标题，禁止按标题归一'],
], '无数据')}
</section>

<section><h2>04 SKU 价格分布（新采集口径）</h2>
<p class="muted">正式口径分列：① SKU 级分布（按可比价格标签分列）；② 商品等权分布（完整商品各自 SKU 中位数再汇总）。当前合格新 SKU = {summary['qualified_sku_count']}。{dist_intro}</p>
<p class="muted">旧库价格分布不填入此表，也不作为定价结论。部分采集只报已观察区间，不报完整最低最高；链接销量不分摊到 SKU。旧库历史基线只进入质量附录。</p>
<h3>SKU 级（按标签分列）</h3>
{_table(['店铺', '价格标签', '合格SKU数', '最低¥', '中位¥', '最高¥'], sku_dist_rows, '无合格新 SKU 价格（待真机逐组合采集）')}
<h3>商品等权（每完整商品 SKU 中位数再汇总）</h3>
{_table(['分组', '完整商品数', '最低¥', '中位¥', '最高¥'], item_dist_rows, '无完整商品')}
<h3>逐件 SKU 摘要（最低/最高/差价/同价异价/证据）</h3>
{_table(['商品ID', '标题', '任务状态', '合格SKU数', '同价/异价', '最低¥', '中位¥', '最高¥', '差价¥', '完整性', '价格证据（前3条）'], per_item_rows, '当前无合格新 SKU 观测；逐件观测将写入 Excel <code>SKU采价明细</code>（空表头）与数据库 <code>sku_observations</code>')}
</section>

<section><h2>05 公开销售标识 · 高已售优先商品（旧库原文线索，非当前价格证据）</h2>
<p class="muted">销量仅保留页面原文：“已售”与“全网热销”口径不同，不换算、不求和，也不分摊到 SKU；有效样本口径分布：{escape(json.dumps(b['sales_kind_valid'], ensure_ascii=False))}。以下按旧销量原文数值线索列出优先恢复核对的代表商品，<b>不代表当前 SKU 销量或价格</b>。</p>
{_table(['商品ID', '标题', '旧销量原文', '旧评论入口', '旧首价标签', '旧首价¥'], [
    [it['item_id'], it['title'][:46], it.get('legacy_sales') or it.get('legacy_list_sales') or '',
     it.get('legacy_review_entry') or '', it['legacy_first_label'],
     f"{it['legacy_first_cents'] / 100:.2f}" if it['legacy_first_cents'] else '']
    for it in sorted([x for x in summary['items'] if x['item_id']],
                     key=lambda x: -_sales_weight(x.get('legacy_sales') or x.get('legacy_list_sales') or ''))[:20]],
    '无商品')}
<p class="muted">逐件旧销量/列表销量原文与复核字段见 Excel <code>商品明细_原与复核</code> / CSV；旧价不代表新 SKU 价格。</p>
</section>

<section><h2>06 评价研究队列与旧评论复算</h2>
<p class="muted">评价单独排队：按店铺/可比评价量与品类/价带优先；建议每店优先前 10 款、每款目标 30 条不同有效评价（可配、非硬性配额）。
评价量“未知”与“0”区分；“万+”仅作下限；先记录入口与公开评价量，默认不进入评价页。旧评论日期全部空白，不从采集时间推断；短评保留并按脱敏文本去重。</p>
<p class="muted">旧评论总 {b['reviews_total_rows']} 行 / {b['reviews_total_ids']} ID / {b['reviews_total_distinct_texts']} 不同文本；主样本 {b['reviews_main_rows']} 行 / {b['reviews_main_ids']} ID / {b['reviews_main_distinct_texts']} 不同文本；待核实 {b['reviews_pending_rows']} 行。
新评价样本行 {summary.get('review_samples_rows', 0)} / 不同文本 {summary.get('review_samples_distinct', 0)}（离线阶段未采）。</p>
<h3>已入队优先商品（每店前 10，目标 30 条/款）</h3>
{_table(['优先级', '商品ID', '评价入口原文', '已知计数', '下限', '入选', '跳过原因', '目标', '已采行', '不同文本'], q_rows, '无入队商品')}
<p class="muted">队列共 {summary.get('review_queue_total', 0)} 个任务；其余因名额/未采入口/0评价跳过，不伪造评价量。详细见 Excel <code>评价队列</code>。</p>
<h3>重点评论（旧库历史脱敏原文按商品选摘；日期空白，不代表新评价样本）</h3>
{_table(['商品ID', '标题', '旧评论行数', '不同文本数', '脱敏样本（前 3 条不同文本）'], highlight_rows, '旧库无评论样本')}
</section>

<section><h2>07 批次与效率/计时对账</h2>
<p class="muted">批次记账区分：启动 {b['real_started_batches']}、有动作 {b['real_action_batches']}、有观测数据 {b['real_data_batches']}。
旧接口 <code>sources.real_batches</code> 过滤条件为 <code>visited or discovered</code> 得 {b['sources_real_batches_filter_visited_or_discovered']}（不含零步中断的第 26 批）；现四类分列，不再混称。
300 是旧 visited 计数，不是 300 件；唯一 ID 183，300-183=117 中可确认同店同键重复观测 97（批内 22 + 跨批 75），持久观测 280，剩余 visited 计数与 observations 差 {b['counter_reconcile_gap_visited_minus_obs']} 无法逐事件追溯，如实列出不反推原因；aliases {b['aliases_rows']} 条中悬空目标 {len(b['alias_dangling_targets'])} 个。</p>
{_table(['批次', '状态', '步数', '新发现计数', '访问计数', '观测行', '访问-观测差', '停止原因'], batch_rows)}
<h3>新计时拆分（仅实测；离线阶段未运行真机）</h3>
{_table(['阶段', '次数', '秒'], timing_rows, '无新真机计时（离线阶段不推算提速百分比）')}
<p class="muted">旧两次验证事件分别发生于 00:41:13–00:41:20 与 08:57:54（UTC+8）；只证明发生过两次，不据此断言风控阈值改变。程序遇验证一律停止并保留断点。</p>
</section>

<section><h2>08 例外、缺口与 Helikon-Tex 下一轮对比清单</h2>
<ul>{gaps_html}</ul>
<h3>恢复真机后的最小验证计划（当前不启动设备）</h3>
<ol>
<li>先由 Owner 本人在手机完成验证并确认恢复正常淘宝页面；程序不自动过验证；先以只读 inspect/OCR 确认当前页。</li>
<li>用龙牙多颜色多尺码裤装核对：切色后尺码重置、灰显、同价与异价各几组；并检查默认预选、价格延迟/残留、仅起价、无规格/面板失败、不同包规。任一错误绑定/旧价残留/验证立即暂停。</li>
<li>通过后从头完成龙牙全部可售 SKU（逐组合回显+价格证据），再处理 67君品行67的坚强、战术老王两店的 Helikon-Tex 商品；跨店仅以可核实货号或等价证据对款，逐店保留报价。</li>
<li>评价队列先跑每店优先前 10 款、每款目标 30 条不同有效评价；记录入选/跳过/去重/位置/不足原因。仅使用 OpenCode Go 订阅，禁止按量回退。</li>
</ol>
</section>

<section><h2>09 经营建议（仅基于已证实事实；不构成定价结论）</h2>
<ol>
<li><b>先恢复真机校准，再谈定价：</b>当前合格新 SKU 为 {summary['qualified_sku_count']}、可售分母为 {'未知' if summary['sellable_sku_total'] is None else summary['sellable_sku_total']}，禁止用旧价或列表展示价给出新价格/趋势结论。</li>
<li><b>按公开销售线索排序投入：</b>优先核对旧销量原文较高的商品与高评价入口商品，但销量原文不作 SKU 分摊或全店销量推断。</li>
<li><b>同规格比价而非跨款比价：</b>只在同一可核实款式/货号 + 同一完整选中规格 + 同一优惠条件 + 同一时间窗内比价；Helikon-Tex 两授权店逐店保留报价，不自动合并。</li>
<li><b>经营动作前置校验：</b>用完整枚举与主价区证据判断成功/缺货/禁选/枚举不明，不能用“已访问商品数”或旧状态宣布全店完成；评价研究优先高评价量代表商品，短评保留、按脱敏文本去重。</li>
<li><b>补齐证据后再扩展：</b>公开舆情/行业资料未采集，无跨期数据不预测趋势；先完成龙牙与两授权店的核心款实测，再评估扩品类。</li>
</ol>
</section>

<section><h2>10 口径与安全边界</h2>
<ul>
<li>严格区分：离线/模拟（仅测试库）与真实真机；旧价格仅历史参考；新 SKU 未采价格留空，不称成交价。</li>
<li>旧 183 个 ID 来源：龙牙官方旗舰店真机旧批次；Helikon-Tex 两家授权店正式库仍为 0 条，未执行 L1/SKU 采集。</li>
<li>无跨期证据不预测趋势；未发生采集不算完成；单店不代表全品牌；公开舆情/行业资料未包含。</li>
<li>原报告 <code>reports/report.html</code>、<code>details.xlsx</code>、<code>sources.json</code> 与生产库 <code>samples.sqlite</code> 未改动；本报告全部来自隔离副本。</li>
</ul>
</section>
</body></html>'''
    return html


def db_shop_rows(summary: dict) -> list[dict]:
    return summary.get('items', [])


def _migration_sheet(summary: dict) -> list[list]:
    headers = ['任务ID', '调查ID', '店铺', '店铺名', '商品ID', '临时键', '标题', '标题来源', '标题质量', '品牌猜测',
               '身份说明', '来源', '列表状态', '任务状态', '枚举状态', '枚举原因', '旧库导出状态', '旧首标签',
               '旧首价分', '旧起价', '旧价格候选', '旧价说明', '合格新SKU数', '观察SKU数', '新最低¥', '新最高¥',
               '旧更新时间UTC8', '备注']
    rows = [headers]
    for it in summary['items']:
        rows.append([it['task_id'], it['survey_id'], it['shop'], it['shop_name'], it['item_id'], it['temp_key'],
                     it['title'], it['title_source'], it['title_quality'], it.get('brand_guess', ''),
                     it['identity_status'], it['source'], it['list_state'], it['status'], it['enumeration_status'],
                     it['enumeration_reason'], it['legacy_state'], it['legacy_first_label'],
                     it['legacy_first_cents'], '是' if it['legacy_is_starting'] else '否',
                     json.dumps(it['legacy_prices'], ensure_ascii=False), it['legacy_price_note'],
                     it['qualified_sku_count'], it['observed_sku_count'], it['new_min'], it['new_max'],
                     it['legacy_stamp_utc8'], it['note']])
    return rows


def _original_items_sheet(db: sqlite3.Connection, summary: dict) -> list[list]:
    vs = _load_baseline_visits(db)
    analysis = {it['item_id']: it for it in summary['items'] if it['item_id']}
    headers = ['槽位', '品牌', '店铺名', '店铺URL', '关系', '商品键', '商品ID', 'ID状态', '标题', '列表标题',
               '列表价格原文', '列表销量原文', '详情候选价格', '销量原文', '状态', '备注', '货号', '品类',
               '已读规格选项条目数', '优惠条件', '评论入口', '详情店铺匹配', '详情标题匹配', '品牌证据',
               '首次批次', '最近批次', '更新时间',
               '复核_新品类', '复核_功能标签', '复核_面料标签', '复核_场景标签', '复核_任务状态',
               '复核_合格SKU数', '复核_标题来源', '复核_品牌猜测', '复核_旧价说明']
    rows = [headers]
    for v in vs:
        try:
            sku_n = len(json.loads(v.get('sku_options') or '[]'))
        except Exception:
            sku_n = 0
        it = analysis.get(v['item_id'])
        rows.append([
            v['slot'], v['brand'], v['shop_name'], v['shop_url'], v['relation'], v['item_key'], v['item_id'],
            v['id_status'], v['title'], v['list_title'], v['list_price'], v['list_sales'], v['prices'], v['sales'],
            v['state'], v['note'], v['article_no'], v['category'], sku_n, v['discounts'], v['review_entry'],
            '是' if v['shop_verified'] else '否', '是' if v['title_verified'] else '否', v['brand_evidence'],
            v['first_batch'], v['last_batch'], v['stamp'],
            it['category'] if it else '', '、'.join(it['function_tags']) if it else '',
            '、'.join(it['fabric_tags']) if it else '', '、'.join(it['scene_tags']) if it else '',
            it['status'] if it else '', it['qualified_sku_count'] if it else '',
            it['title_source'] if it else '', it.get('brand_guess', '') if it else '',
            it['legacy_price_note'] if it else '',
        ])
    return rows


def build_xlsx(summary: dict, db: sqlite3.Connection) -> bytes:
    b = summary['baseline']
    rec = summary['price_reconciliation']
    recon_rows_db = rec.get('rows', [])
    sheets: list[tuple[str, list[list]]] = []
    sheets.append(('说明', [
        ['SKU v2 离线阶段报告（隔离副本）'], ['生成时间（UTC+8）', summary['generated_at']],
        ['基线副本 SHA-256', summary.get('baseline_sha256') or ''],
        ['调查批次', summary['survey']['name']], ['调查ID', summary['survey_id']],
        ['合格新 SKU 数', summary['qualified_sku_count']],
        ['可售 SKU 总数', '未知' if summary['sellable_sku_total'] is None else summary['sellable_sku_total']],
        ['完成率', summary['completion_rate_display']],
        ['任务状态', json.dumps(summary['task_status_counts'], ensure_ascii=False)],
        ['价格口径', '新 SKU 价格必须来自完整选中回显+数量1+稳定主价区；旧价仅历史参考，不进入新统计；未采价格留空，不称成交价。'],
        ['边界', '本轮保持真机暂停；仅离线副本迁移/报告/测试；不调用模型/不联网/不改生产库。'],
        ['旧列表/详情对账', f"有效基线 {rec.get('total')}：同值 {rec.get('same_value')}、异值 {rec.get('diff')}；待核实 {rec.get('pending_count')} 行单列（不并入）"],
        ['旧评论复算', f"总 {b['reviews_total_rows']} 行/{b['reviews_total_ids']} ID；主样本 {b['reviews_main_rows']} 行/{b['reviews_main_ids']} ID/{b['reviews_main_distinct_texts']} 不同文本；待核实 {b['reviews_pending_rows']} 行"],
    ]))
    sheets.append(('183迁移对账', _migration_sheet(summary)))
    sku_headers = ['观察ID', '调查ID', '任务ID', '店铺', '商品ID', 'SKU ID/真实', '键类型', '本地键', '完整属性原文',
                   '选中回显', '数量', '包规', '价格原文', '价格标签', '金额分', '起价', '价格状态', '有效', '优惠条件',
                   '证据引用', '账号批次', '登录状态', '采集时间', '时区', '备注']
    sku_rows = [sku_headers]
    # 新 SKU 观测（仅新测量记录；旧价不在本表，未采时保留空表头）
    for r in db.execute('''SELECT o.*, t.title AS task_title FROM sku_observations o
                           JOIN survey_tasks t ON t.id=o.task_id WHERE o.survey_id=? ORDER BY o.id''',
                        (summary['survey_id'],)):
        sku_rows.append([
            r['id'], r['survey_id'], r['task_id'], r['shop'], r['item_id'], r['sku_id'], r['key_kind'],
            r['local_key'], r['attrs_text'], r['selected_echo'], r['quantity'], r['package_spec'],
            r['price_text'], r['price_label'], r['price_cents'], '是' if r['is_starting'] else '否',
            r['price_status'], '是' if r['price_valid'] else '否', r['discount_condition'],
            r['evidence_ref'], r['account_batch'], r['login_state'], r['collected_at'], r['timezone'],
            r['notes'],
        ])
    sheets.append(('SKU采价明细', sku_rows))
    perf_headers = ['任务ID', '店铺', '商品ID', '标题', '任务状态', '枚举状态', '合格SKU数', '已观察SKU数',
                    '可售数(未知为空)', '新最低¥(仅完整)', '新最高¥(仅完整)', '已观察最低¥(部分/完整)',
                    '已观察最高¥(部分/完整)', '旧首标签', '旧首价¥', '旧起价', '旧价说明', '品类',
                    '功能标签', '面料标签', '场景标签']
    perf_rows = [perf_headers]
    for it in summary['items']:
        perf_rows.append([it['task_id'], it['shop_name'], it['item_id'], it['title'], it['status'],
                          it['enumeration_status'], it['qualified_sku_count'], it['observed_sku_count'],
                          '', it['new_min'], it['new_max'], it.get('observed_min'), it.get('observed_max'),
                          it['legacy_first_label'],
                          (it['legacy_first_cents'] / 100) if it['legacy_first_cents'] else None,
                          '是' if it['legacy_is_starting'] else '否', it['legacy_price_note'],
                          it['category'], '、'.join(it['function_tags']), '、'.join(it['fabric_tags']),
                          '、'.join(it['scene_tags'])])
    sheets.append(('商品SKU汇总', perf_rows))
    recon_headers = ['店铺', '商品ID', '标题', '列表标题', '列表价格原文', '列表NFKC去空格', '列表金额分', '列表标签',
                     '详情首非参考标签', '详情金额分', '详情价格候选', '差值分', '同值', '分类', '差值分组', '纳入基线',
                     '说明', '证据时间']
    recon_rows = [recon_headers]
    for r in recon_rows_db:
        recon_rows.append([r.get('shop'), r.get('item_id'), r.get('title'), r.get('list_title'),
                           r.get('list_raw'), r.get('list_norm'), r.get('list_cents'), r.get('list_label'),
                           r.get('detail_label'), r.get('detail_cents'), r.get('detail_prices'),
                           r.get('delta_cents'), '是' if r.get('same_value') else '否',
                           r.get('classification'), r.get('value_group'),
                           '是' if _in_baseline(r) else '否（待核实单列）', r.get('note'), r.get('evidence_time')])
    sheets.append(('列表详情价对账', recon_rows))
    sheets.append(('商品明细_原与复核', _original_items_sheet(db, summary)))
    cat_rows = [['旧品类', '新品类', '件数'], *[[r['legacy_category'], r['category'], r['n']]
                                          for r in summary.get('category_reconciliation', [])]]
    for k, v in summary.get('derived_tags', {}).items():
        cat_rows.append([])
        cat_rows.append([f'标签_{k}', '计数'])
        cat_rows.extend([[tag, n] for tag, n in v.items()])
    sheets.append(('分类标签复核', cat_rows))
    old_rev = _review_legacy(db)
    sheets.append(('评论旧账', [
        ['旧评论脱敏（历史导出；日期空白不作推断）'],
        ['总行', old_rev['total_rows']], ['不同ID', old_rev['distinct_ids']], ['不同文本', old_rev['distinct_texts']],
        [],
        ['店铺', '商品ID', '行数', '不同文本', '不同规格', '有日期行', '最小批次', '最大批次'],
        *[[r['shop'], r['item_id'], r['rows'], r['distinct_texts'], r['specs'], r['dates_present'],
           r['batch_min'], r['batch_max']] for r in old_rev['by_item']],
        [],
        ['编号', '店铺URL', '商品键', '商品ID', '脱敏文本', '规格', '日期', '批次', '采集时间'],
        *[[r['id'], r['shop'], r['item_key'], r['item_id'], r['text_masked'], r['spec'], r['date'],
           r['batch'], r['stamp']] for r in old_rev['reviews']],
    ]))
    q_headers = ['队列ID', '调查ID', '任务ID', '店铺', '商品ID', '评价入口原文', '已知计数', '下限', '未知',
                 '优先级', '入选', '跳过原因', '目标条数', '已采行', '不同文本', '样本范围', '备注', '更新时间']
    q_rows = [q_headers]
    for r in db.execute('SELECT id,survey_id,task_id,shop,item_id,review_entry_text,review_count_known,'
                        'review_count_lower_bound,review_count_unknown,priority,selected,skip_reason,target_count,'
                        'collected_rows,distinct_texts,sample_scope,notes,updated_at FROM review_queue WHERE survey_id=? ORDER BY shop,priority',
                        (summary['survey_id'],)):
        q_rows.append(list(r))
    sheets.append(('评价队列', q_rows))
    rv2_headers = ['ID', '任务ID', '店铺', '商品ID', '脱敏文本', '规格', '位置', '原字数', '来源规则',
                   '日期原文', '批次', '采集时间', '时区']
    rv2_rows = [rv2_headers]
    for r in db.execute('SELECT id,task_id,shop,item_id,text_masked,spec,position,raw_chars,source_rule,'
                        'date_text,batch_id,collected_at,timezone FROM sku_review_samples WHERE survey_id=? ORDER BY id',
                        (summary['survey_id'],)):
        rv2_rows.append(list(r))
    sheets.append(('评论样本v2', rv2_rows))
    ev_headers = ['来源', '任务数', '证据条数', '最新采集时间']
    ev_rows = [ev_headers]
    for r in db.execute('SELECT source, COUNT(DISTINCT task_id), COUNT(*), MAX(collected_at) FROM raw_evidence '
                        'WHERE survey_id=? GROUP BY source ORDER BY COUNT(*) DESC', (summary['survey_id'],)):
        ev_rows.append(list(r))
    sheets.append(('原始证据索引', ev_rows))
    batch_headers = ['批次', '店铺', '模式', '状态', '开始', '结束', '步数', '新发现计数', '访问计数', '观测行数',
                     '访问-观测差', '停止/中断原因', '备注']
    batch_rows = [batch_headers]
    for r in _batch_accounting(db):
        batch_rows.append([r['id'], r['shop_name'], r['mode'], r['status'], r['started'], r['finished'],
                           r['steps'], r['discovered'], r['visited'], r['observations'],
                           r['delta_visited_obs'], r['stop_reason'], r['note']])
    batch_rows.append([])
    batch_rows.append(['汇总', '启动批次', b['real_started_batches'], '有动作', b['real_action_batches'],
                       '有数据', b['real_data_batches'], '旧过滤口径(visited/discovered)',
                       b['sources_real_batches_filter_visited_or_discovered'], 'steps', b['sum_steps'],
                       'visited计数', b['sum_visited_counter'], 'observations', b['observations_rows']])
    batch_rows.append(['重复观测', '同店同键多出', b['observations_extra_same_key'], '批内', b['observations_within_batch_repeat'],
                       '跨批', b['observations_cross_batch_repeat'], '无法追溯差额', b['counter_reconcile_gap_visited_minus_obs']])
    sheets.append(('批次对账', batch_rows))
    sheets.append(('价格差异分组', [
        ['分类', '条数'], *[[k, v] for k, v in rec.get('classification_counts', {}).items()],
        [], ['差值分组', '条数'], *[[k, v] for k, v in rec.get('value_group_counts', {}).items()],
        [], ['项目', '值'],
        ['基线有效样本', rec.get('total')], ['同值', rec.get('same_value')], ['异值', rec.get('diff')],
        ['待核实单列（不并入）', rec.get('pending_count')],
        ['待核实ID', '、'.join(str(x.get('item_id')) for x in rec.get('pending_rows', []))],
        ['列表高200', rec.get('high_by_200')], ['其中5xx对3xx', rec.get('high_by_200_5xx_vs_3xx')],
        ['其他高200', json.dumps(rec.get('high_by_200_other', []), ensure_ascii=False)],
    ]))
    timing_headers = ['阶段', '阶段代码', '次数', '总秒数']
    sheets.append(('运行计时', [timing_headers,
                               *[[TIMING_LABELS.get(t['phase'], t['phase']), t['phase'], t['n'], t['total_seconds']]
                                 for t in summary.get('timing_breakdown', [])],
                               [], ['说明', '离线阶段未运行真机；无新真机计时数据，不用离线耗时推算真机提速。'],
                               ['旧实测（参考）', f"旧批次 1–25: 约 88.8 分钟/100 件（含重扫与重复）；旧批次 w/ 验证停止时间线见文档"] ]))
    return xlsx_bytes(sheets)


def build_csv(summary: dict) -> str:
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\n')
    w.writerow(['店铺', '商品ID', '标题', '列表标题', '列表价格原文', '列表金额分', '列表标签',
                '详情首非参考标签', '详情金额分', '差值分', '对账分组', '对账分类', '纳入基线',
                '旧状态', '旧首标签', '旧首价分', '旧起价', '旧价说明', '旧销量原文', '旧评论入口', '旧时间UTC8',
                '任务ID', '任务状态', '枚举状态', '身份说明', '品牌猜测', '旧品类', '新品类', '功能标签', '面料标签',
                '场景标签', '合格新SKU数', '已观察最低¥(部分)', '已观察最高¥(部分)', '完整最低¥', '完整最高¥', '备注'])
    for it in summary['items']:
        iid = it['item_id']
        if not iid:
            continue
        # 通过 items 的 legacy 字段 + summary price_reconciliation rows 找对账值
        rec = next((r for r in summary['price_reconciliation'].get('rows', [])
                    if r.get('item_id') == iid and r.get('shop') == it['shop']), None)
        w.writerow([
            it['shop_name'], iid, it['title'], '', rec.get('list_raw') if rec else '',
            rec.get('list_cents') if rec else '', rec.get('list_label') if rec else '',
            rec.get('detail_label') if rec else '', rec.get('detail_cents') if rec else '',
            rec.get('delta_cents') if rec else '', rec.get('value_group') if rec else '',
            rec.get('classification') if rec else '',
            ('是' if _in_baseline(rec) else '否（待核实单列）') if rec else '',
            it['legacy_state'], it['legacy_first_label'],
            it['legacy_first_cents'], '是' if it['legacy_is_starting'] else '否', it['legacy_price_note'],
            it.get('legacy_sales') or it.get('legacy_list_sales') or '', it.get('legacy_review_entry') or '',
            it['legacy_stamp_utc8'], it['task_id'], it['status'], it['enumeration_status'],
            it['identity_status'], it.get('brand_guess', ''), it['legacy_category'], it['category'],
            '、'.join(it['function_tags']),
            '、'.join(it['fabric_tags']), '、'.join(it['scene_tags']), it['qualified_sku_count'],
            it.get('observed_min'), it.get('observed_max'), it['new_min'], it['new_max'], it['note'],
        ])
    return '\ufeff' + buf.getvalue()


def build(db: sqlite3.Connection, outdir: str | Path = 'reports/sku-v2', *,
          baseline_sha256: str = '', manifest_path: str = '') -> dict:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    if not baseline_sha256 and manifest_path and Path(manifest_path).is_file():
        try:
            baseline_sha256 = json.loads(Path(manifest_path).read_text(encoding='utf-8')).get('source_sha256', '')
        except Exception:
            pass
    summary = summary_payload(db, baseline_sha256=baseline_sha256)
    html = build_html(summary)
    xlsx = build_xlsx(summary, db)
    csv_text = build_csv(summary)
    paths = {
        'html': out / 'report.html',
        'xlsx': out / 'details-v2.xlsx',
        'csv': out / 'items-compare.csv',
        'json': out / 'summary.json',
        'manifest': out / 'manifest.json',
    }
    paths['html'].write_text(html, encoding='utf-8')
    paths['xlsx'].write_bytes(xlsx)
    paths['csv'].write_text(csv_text, encoding='utf-8')
    # 摘要 JSON 不包含完整旧评论原文（仅统计）；items 为商品级汇总
    json_payload = {k: v for k, v in summary.items() if k != 'price_reconciliation'}
    rec = dict(summary['price_reconciliation'])
    rec.pop('rows', None)
    json_payload['price_reconciliation'] = rec
    paths['json'].write_text(json.dumps(json_payload, ensure_ascii=False, indent=2), encoding='utf-8')
    files = {}
    for key in ('html', 'xlsx', 'csv', 'json'):
        p = paths[key]
        files[p.name] = {'size': p.stat().st_size,
                         'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
    manifest = {'generated_at': core.now_iso(), 'mode': 'offline_sku_v2', 'survey_id': summary['survey_id'],
                'baseline_sha256': baseline_sha256, 'files': files,
                'counts': {'tasks': len(summary['items']), 'qualified_sku': summary['qualified_sku_count'],
                           'task_status': summary['task_status_counts'],
                           'price_diff': summary['price_reconciliation'].get('diff'),
                           'reviews_old': summary['baseline']['reviews_total_rows']}}
    paths['manifest'].write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return {k: str(v) for k, v in paths.items()}
