import csv
import io
import json
import secrets
import webbrowser
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import core
import report
import walk
from core import BRANDS, AccessBlocked, analyze, capture, connect, save, summary

token = secrets.token_hex(24)
db = None
pending = None
answer = ''
go_note = ''
DEFAULT_MODEL = 'opencode-go/deepseek-v4.1-flash'


def table(headers, rows):
    if not rows:
        return '<p><small>暂无数据</small></p>'
    return ('<table><tr>' + ''.join('<th>' + escape(h) + '</th>' for h in headers.split()) + '</tr>'
            + ''.join('<tr>' + ''.join('<td>' + escape('' if v is None else str(v)) + '</td>' for v in row) + '</tr>'
                      for row in rows) + '</table>')


def form(action, body, label):
    return (f'<form method="post" action="/{action}"><input type=hidden name=token value="{token}">'
            f'{body}<button>{label}</button></form>')


def _shops():
    rows = db.execute('SELECT slot,name,url,brand,relation,shop_id FROM shops ORDER BY slot').fetchall()
    shops = []
    for slot, name, url, brand, relation, shop_id in rows:
        if brand not in BRANDS:
            brand = BRANDS[0] if slot == 0 else BRANDS[1]
        shops.append({'slot': slot, 'name': name, 'url': url, 'brand': brand,
                      'relation': relation or ('官方直营（用户指定，待核实）' if slot == 0 else '授权店（用户指定，待核实）'),
                      'shop_id': shop_id or walk._shop_id_from_url(url)})
    return shops


def page(rows, msg):
    walk.init(db)
    core.ensure_analysis_table(db)
    stats = summary(rows)
    shop_list = _shops()
    cov = report.coverage(db) if shop_list else []
    visits = db.execute('''SELECT s.name, v.item_key, v.item_id, v.title, v.list_price, v.prices,
        v.sales, v.state, v.category, v.article_no, v.id_status, v.note, v.stamp
        FROM visits v JOIN shops s ON s.url=v.shop ORDER BY s.slot, v.rowid LIMIT 300''').fetchall()
    batches = db.execute('''SELECT id, shop_name, kind, mode, started, finished, status, steps,
        discovered, visited, stop_reason FROM batches ORDER BY id DESC LIMIT 12''').fetchall()
    sample_rows = report.samples(db) if shop_list or rows else rows
    analyses = db.execute('SELECT stamp, model, status, kind, result, detail FROM analyses ORDER BY id DESC LIMIT 5').fetchall()
    msg_html = '<br>'.join(escape(line) for line in str(msg).split('\n') if line)
    v2_html = ''
    try:
        import skuv2
        if skuv2.has_v2(db) and skuv2.latest_survey_id(db) is not None:
            vm = skuv2.survey_metrics(db)
            stc = vm['task_status_counts']
            v2_html = (
                '<h2>SKU v2 独立调查（当前主口径）</h2>'
                f"<p><small>调查 #{vm['survey_id']}　任务 {vm['tasks_total']}　"
                f"状态：成功 {stc.get('成功', 0)} / 待补 {stc.get('待补', 0)} / 缺货 {stc.get('缺货', 0)} / "
                f"禁选 {stc.get('禁选', 0)} / 枚举不明 {stc.get('枚举不明', 0)}　"
                f"合格新 SKU：{vm['qualified_sku_count']}　"
                f"可售 SKU 总数：{'未知' if vm['sellable_sku_total'] is None else vm['sellable_sku_total']}　"
                f"完成率：{escape(vm['completion_rate_display'])}　"
                f"评价队列：入选 {sum(1 for q in vm['review_queue'] if q['selected'])}/{len(vm['review_queue'])}，"
                f"新样本 {vm['review_samples_rows']} 行 / {vm['review_samples_distinct']} 不同文本。</small></p>"
                '<p><small>旧 visits 价格只作历史参考，不进入新 SKU 统计；旧 171 单值/11 起价不回填；'
                '下方旧覆盖度为历史导入基线，新任务状态以本块为准。</small></p>'
            )
    except Exception:
        v2_html = ''

    html = f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>战术服装研究 · 真机采集台</title>
<style>body{{background:#10161d;color:#e4ecf3;font:16px/1.7 system-ui;max-width:1180px;margin:3% auto;padding:0 20px}}
section{{background:#19232f;padding:22px;border-radius:14px;margin:20px 0;overflow:auto}}b,a{{color:#62dbc5}}h2{{font-size:19px}}
input,select,button{{padding:9px;margin:5px;border-radius:6px;border:1px solid #445564;background:#101820;color:white}}
button{{background:#65ddc5;color:#122630;cursor:pointer;font-weight:bold}}td,th{{padding:8px;border-bottom:1px solid #354655;text-align:left;white-space:nowrap}}
pre{{white-space:pre-wrap}}small{{color:#afc1ce}}.warn{{color:#ffc78a}}code{{background:#101820;padding:1px 5px;border-radius:4px}}</style>
<b>FIELD NOTES　 /　 真机采集台</b><h1>龙牙 × Helikon-Tex</h1>
<small>中国大陆　 /　 淘宝 Android 真机　 /　 战术服装　 /　 本地数据库</small>
<div class="warn"><b>{msg_html}</b></div>

<section><h2>01　店铺巡查 · 断点续采与刷新</h2>
<p><small>先填 1 家龙牙官方旗舰店与最多 3 家 Helikon-Tex 用户指定授权店（空行可留空）。店铺链接、店名和品牌归属需真机核对；Helikon-Tex 授权店均标为“用户指定，待核实”，不自动认作官方。一次一页，遇登录/验证立即停止并保留断点；执行期间请勿操作手机。</small></p>"""
    fields = ''
    for i in range(4):
        shop = next((s for s in shop_list if s['slot'] == i), None)
        name = shop['name'] if shop else ''
        url = shop['url'] if shop else ''
        if i == 0:
            label = '龙牙官方旗舰店（官方直营 · 用户指定）'
        else:
            label = f'Helikon-Tex 授权店 {i}（用户指定 · 授权待核实）'
        sid = f"　<small>店铺ID：{escape(shop['shop_id'])}</small>" if shop and shop['shop_id'] else ''
        fields += (f'<div>{label}<input name=name{i} placeholder="完整页面店名" value="{escape(name)}">'
                   f'<input name=url{i} type=url placeholder="https://…taobao.com/…" value="{escape(url)}" size=40>{sid}</div>')
    html += form('shops', fields, '保存店铺') + '<hr>'
    html += v2_html
    if shop_list:
        html += form('walk', '<label><input type=checkbox name=ok required> 手机已解锁并登录淘宝，执行期间请勿操作。</label>'
                             '<label><input type=checkbox name=refresh> 刷新模式（新批次重访已访问商品）</label>'
                             '<small>单店每批最多 100 步；遇登录/验证/列表停滞立即停止并保留断点。</small>',
                     '逐店逐件采集 / 继续')
        recover = ''
        for s in shop_list:
            recover += form('walk', f'<input type=hidden name=slot value="{s["slot"]}">'
                                    '<label><input type=checkbox name=ok required> 已解锁</label>'
                                    '<label><input type=checkbox name=refresh> 刷新</label>',
                            f'仅巡查/恢复：{s["name"]}')
        html += recover
        cov_rows = []
        for c in cov:
            lb = c['latest_batch']
            cov_rows.append([c['shop'], c['relation'], c['shop_id'] or '未识别',
                             c['list_total_text'] or ('—' if c['list_total'] is None else c['list_total']),
                             c['discovered'], c['visited'], c['pending_visit'], c['failed'], c['other_brand'],
                             c['pending_price'], c['no_price'], c['pending_verify'], c['unrecognized_id'],
                             '是' if c['end_marker'] else '否', '是' if c['complete'] else '否',
                             (lb['status'] + '（' + lb['mode'] + '/' + lb['kind'] + '）') if lb else '未运行',
                             lb['stop_reason'] if lb and lb['stop_reason'] else ''])
        html += '<h2>历史覆盖度（旧 visits 基线）</h2>' + table(
            '店铺 关系 店铺ID 列表总数原文 发现 已访问 待访问 失败 其他品牌 历史待核价 未读到价格 待核实 未识别ID 末页标记 完整 最新批次 中断原因', cov_rows)
        html += '<h2>商品记录（最近 300 条 · 旧基线/当前详情原文）</h2>' + table(
            '店铺 商品键 商品ID 标题 列表价格 详情候选价格 销量原文 状态 品类 货号 ID状态 备注 时间', visits)
        html += '<h2>最近批次</h2>' + table(
            '批次 店铺 类型 模式 开始 结束 状态 步数 新发现 访问 中断原因', batches)
    else:
        html += '<p><small>尚未配置店铺。</small></p>'
    html += ('<p><a href="/report">打开 HTML 报告</a>　·　<a href="/details.xlsx">下载 Excel 明细</a>'
             '　·　<a href="/sources">来源与缺口 JSON</a>　·　<a href="/csv">导出价格样本 CSV</a></p>')
    html += '</section>'

    html += ('<section><h2>02　单件 SKU 核价（详情页 vs 结算页校准）</h2>'
             '<p><small>在手机上选好单件 SKU，数量为 1，保持页面不动。可选填匿名批次、地区、标价/券后/预估/应付/运费（元）；'
             '缺失结算页样本时不称成交价，结算合计含运费时不当商品单价。</small></p>'
             + form('capture', '', '读取当前价格'))
    if pending:
        nonce, stamp, hits = pending
        body = (f'<p>{escape(stamp)}　仅保存已核对的一条价格</p><input type=hidden name=nonce value="{nonce}">'
                '<select name=hit>' + ''.join(
                    f'<option value="{i}">{escape(l)}　¥{p / 100:.2f}</option>' for i, (l, p) in enumerate(hits))
                + '</select><select name=brand>' + ''.join(f'<option>{x}</option>' for x in BRANDS) + '</select>')
        placeholders = {
            'store': '店铺全名', 'item': '商品数字ID', 'title': '商品名称', 'category': '品类（如 外套/裤装）',
            'sku': '颜色和尺码', 'terms': '优惠条件及运费（未知请注明）', 'sales': '销量原文（选填）',
            'batch_label': '账号匿名批次（如 账号A-批次1）', 'region': '地区（如 中国大陆/上海）',
            'list': '标价(元，选填)', 'after_coupon': '券后(元，选填)', 'estimate': '预估到手(元，选填)',
            'payable': '应付(元，选填)', 'shipping': '运费(元，选填；包邮填0)',
        }
        for name in ('store', 'item', 'title', 'category', 'sku', 'terms', 'sales', 'batch_label', 'region',
                     'list', 'after_coupon', 'estimate', 'payable', 'shipping'):
            req = '' if name in ('sales', 'batch_label', 'region', 'list', 'after_coupon', 'estimate', 'payable', 'shipping') else 'required'
            body += f'<input name={name} placeholder="{placeholders[name]}" maxlength=120 {req}>'
        body += ('<select name=source><option>详情页</option><option>结算页（本人核对）</option>'
                 '<option>手动核价</option></select>'
                 '<p><label><input type=checkbox required name=ok>已核对店铺、登录态、SKU、单件和页面金额。'
                 '结算合计含运费时不作商品单价；缺失结算不称成交价。</label></p>')
        html += form('save', body, '保存样本')
    html += '</section>'

    sample_table = []
    if shop_list:
        for s in sample_rows:
            sample_table.append([s['stamp'], s['brand'], s['store'], s['item'], s['title'], s['category'],
                                 s['sku'], s['label'], f"{s['cents'] / 100:.2f}", s['sales'], s['batch_label'],
                                 s['region'], s['source'], s['terms']])
    html += ('<section><h2>03　价格样本　·　' + str(len(rows)) + ' 条记录</h2>'
             '<p><small>按同一店铺、商品、SKU 和标签取最新观察。跨日期、优惠条件及账号可能不同，不能代表全店。金额单位为元；数据库存分。</small></p>'
             + table('品牌 店铺 品类 价格口径 去重规格条目数（非在售SKU数） 最低¥ 中位¥ 最高¥', stats)
             + '<h2>样本明细</h2>'
             + table('时间 品牌 店铺 商品ID 名称 品类 SKU 标签 元 销量原文 匿名批次 地区 来源 优惠条件及运费', sample_table)
             + '</section>')

    html += ('<section><h2>04　OpenCode Go 样本分析</h2>'
             '<p><small>仅发送店铺代号化汇总表与覆盖度计数，不发送原始页面、账号或手机信息。仅允许 <code>opencode-go/</code> 模型；'
             '须先在 Go 控制台确认 Use balance 已关闭；失败不自动切换其他供应商或按量付费接口。</small></p>'
             + form('go', f'<input name=model placeholder="opencode-go/模型ID" value="{DEFAULT_MODEL}" required size=34>'
                          '<label><input type=checkbox name=ok required>我已确认 Go 控制台 Use balance 已关闭</label>',
                    '调用本机 OpenCode Go 订阅')
             + '<pre>' + escape(answer or go_note or '') + '</pre>'
             + table('时间 模型 状态 错误分类 结果/说明', [list(r) for r in analyses])
             + '</section>')
    return html.encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def handle_request(self, post=False):
        global pending, answer, go_note
        walk.init(db)
        core.ensure_analysis_table(db)
        host = '127.0.0.1:' + str(self.server.server_port)
        if self.headers.get('Host') != host or (post and self.headers.get('Origin') != 'http://' + host):
            return self.send_error(403)
        msg = ''
        mime = 'text/html; charset=utf-8'
        disposition = None
        data = b''
        rows = db.execute('SELECT * FROM samples ORDER BY stamp,id').fetchall()
        if post:
            size = int(self.headers.get('Content-Length', 0))
            if not 0 < size < 16384:
                return self.send_error(400)
            f = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode('utf-8'), keep_blank_values=True).items()}
            if f.get('token') != token:
                return self.send_error(403)
            try:
                if self.path == '/shops':
                    pending = None
                    walk.configure(db, f)
                    msg = '店铺已保存（授权关系仅为用户指定，待核实）'
                elif self.path == '/walk':
                    if not f.get('ok'):
                        raise ValueError('请先勾选已解锁并登录')
                    pending = None
                    refresh = bool(f.get('refresh'))
                    if f.get('slot') not in (None, ''):
                        slots = [int(f['slot'])]
                    else:
                        slots = [r[0] for r in db.execute('SELECT slot FROM shops ORDER BY slot').fetchall()]
                    if not slots:
                        raise ValueError('尚未配置店铺')
                    lines = []
                    for slot in slots:
                        name = (db.execute('SELECT name FROM shops WHERE slot=?', (slot,)).fetchone() or ['槽位'])[0]
                        try:
                            lines.append(walk.walk(db, slot, limit=100, refresh=refresh))
                        except AccessBlocked as exc:
                            lines.append(f'{name}：{exc}')
                            lines.append('检测到访问限制/验证，已停止全部店铺调度；请在手机上人工核实后继续，程序不自动重启。')
                            break
                        except ValueError as exc:
                            lines.append(f'{name}：{exc}')
                            lines.append('遇异常/无进展/安全提示，已停止全部店铺调度并保留断点。')
                            break
                        except Exception as exc:  # 保留断点与批次记录
                            lines.append(f'{name}：执行停止（{type(exc).__name__}），已保存数据与断点')
                            lines.append('已停止全部店铺调度；不自动重启或换店。')
                            break
                    msg = '\n'.join(lines)
                elif self.path == '/capture':
                    pending = None
                    hits = capture()
                    if hits:
                        pending = (secrets.token_hex(12),
                                   datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds'), hits)
                        msg = '已读取当前页面标签价，请核对后保存'
                    else:
                        msg = '未读到明确价格标签。已停止，未写入。'
                elif self.path == '/save':
                    if not pending or f.get('nonce') != pending[0] or not f.get('ok'):
                        raise ValueError('请重新读取、核对当前页面')
                    save(db, f, pending[1], pending[2][int(f['hit'])])
                    pending = None
                    answer = ''
                    msg = '已保存，重复记录自动忽略'
                    rows = db.execute('SELECT * FROM samples ORDER BY stamp,id').fetchall()
                elif self.path == '/go':
                    answer, go_note = '', ''
                    model = (f.get('model') or '').strip()
                    try:
                        cov_brief = []
                        for c in report.coverage(db):
                            cov_brief.append({k: c[k] for k in ('slot', 'list_total', 'discovered', 'visited',
                                                                'pending_visit', 'failed', 'other_brand',
                                                                'unrecognized_id', 'end_marker', 'complete')})
                        legacy_stats = summary(rows)
                        if legacy_stats:
                            answer = analyze(legacy_stats, model, bool(f.get('ok')), coverage=cov_brief)
                            kind = ''
                        else:
                            survey = None
                            kind = 'survey'
                            try:
                                import skuv2
                                if skuv2.has_v2(db) and skuv2.latest_survey_id(db) is not None:
                                    survey = skuv2.go_summary(db)
                                    kind = 'survey_v2'
                            except Exception:
                                survey = None
                            if not survey:
                                survey = report.survey_summary(db)
                            answer = core.analyze_survey(survey, model, bool(f.get('ok')), coverage=cov_brief)
                        db.execute('INSERT INTO analyses(stamp,model,status,kind,result) VALUES(?,?,?,?,?)',
                                   (core.now_iso(), model, '成功', kind, answer))
                        db.commit()
                        msg = 'Go 分析完成'
                    except ValueError as exc:
                        kind = getattr(exc, 'kind', 'input')
                        detail = getattr(exc, 'detail', '') or str(exc)
                        go_note = str(exc)
                        db.execute('INSERT INTO analyses(stamp,model,status,kind,detail) VALUES(?,?,?,?,?)',
                                   (core.now_iso(), model, '失败', kind, detail[:600]))
                        db.commit()
                        msg = 'Go 分析未完成：' + str(exc)
                else:
                    return self.send_error(404)
            except ValueError as exc:
                msg = str(exc) if type(exc) is ValueError else '格式错误，已停止'
            except Exception as exc:
                msg = '执行停止，保留已保存数据。' + type(exc).__name__
        path = self.path.split('?', 1)[0]
        if path == '/csv':
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow('编号 时间 品牌 店铺 商品ID 标题 品类 SKU 条件 标签 金额分 销量原文 匿名批次 地区 来源 标价分 券后分 预估分 应付分 运费分'.split())
            for r in rows:
                writer.writerow(["'" + x if isinstance(x, str) and x.lstrip().startswith(('=', '+', '-', '@')) else x
                                 for x in list(r[:12]) + list(r[12:20])])
            data = out.getvalue().encode('utf-8-sig')
            mime = 'text/csv; charset=utf-8'
            disposition = 'attachment; filename=samples.csv'
        elif path == '/report':
            data = report.report_html(db).encode('utf-8')
        elif path == '/details.xlsx':
            data = report.build_xlsx_bytes(db)
            mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            disposition = 'attachment; filename=details.xlsx'
        elif path == '/sources':
            import json
            data = json.dumps(report.sources_payload(db), ensure_ascii=False, indent=2).encode('utf-8')
            mime = 'application/json; charset=utf-8'
        else:
            data = page(rows, msg)
        self.send_response(200)
        if disposition:
            self.send_header('Content-Disposition', disposition)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request(True)


if __name__ == '__main__':
    db = connect(Path(__file__).with_name('samples.sqlite'))
    walk.init(db)
    server = HTTPServer(('127.0.0.1', 18880), Handler)
    print('http://127.0.0.1:18880')
    webbrowser.open('http://127.0.0.1:18880')
    server.serve_forever()
