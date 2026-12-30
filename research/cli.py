"""简单 CLI：新建独立研究库、配置店铺/调查、受控真机运行、只读状态与证据校验。

说明：本轮不启动真机采集；`run` 必须显式提供 --confirm-device，否则直接拒绝。
"""
from __future__ import annotations

import argparse
import csv
import json
import signal
import sys
from pathlib import Path

from . import SCHEMA_VERSION, util
from .device import load_local_account_config
from .evidence import EvidenceStore, png_size
from .store import IsolationError, Store, Store as _Store
from .timing import TimingRecorder
from . import runner as runner_mod

DEFAULT_DB = 'data/research_v1.sqlite'
DEFAULT_EVIDENCE = 'data/evidence'


def _db(args) -> Store:
    return Store.connect(args.db)


def cmd_init(args) -> int:
    store = Store.connect(args.db)
    try:
        print(json.dumps({'db': str(Path(args.db).resolve()), 'schema_version': store.schema_version(),
                          'profile': 'fresh-isolated（不读取/不修改旧库）'}, ensure_ascii=False))
    finally:
        store.close()
    return 0


def cmd_add_shop(args) -> int:
    store = _db(args)
    try:
        slot = int(args.slot)
        relation = args.relation or ('owner_specified_official' if slot == 0 else 'owner_specified_authorized')
        policy = args.brand_policy or ('official' if slot == 0 else 'strict')
        sid = store.upsert_shop(
            slot, args.name, args.url, args.brand, relation=relation, brand_policy=policy,
            shop_id=args.shop_id or '', seller_id=args.seller_id or '')
        row = store.get_shop(slot)
        print(json.dumps({'shop_db_id': sid, 'slot': slot, 'name': row['name'], 'url': row['url'],
                          'brand_target': row['brand_target'], 'relation': row['relation'],
                          'brand_policy': row['brand_policy'], 'status': row['status'],
                          'note': '仅保存 Owner 配置，尚未声明官方/授权已证实'},
                         ensure_ascii=False))
    finally:
        store.close()
    return 0


def cmd_shops(args) -> int:
    store = _db(args)
    try:
        rows = store.list_shops()
        print(json.dumps([{'slot': r['slot'], 'name': r['name'], 'brand': r['brand_target'],
                           'status': r['status'], 'verified': bool(r['verified']),
                           'verify_level': r['verify_level'], 'shop_id': r['shop_id'],
                           'seller_id': r['seller_id'], 'relation': r['relation'],
                           'brand_policy': r['brand_policy']} for r in rows],
                          ensure_ascii=False, indent=2))
    finally:
        store.close()
    return 0


def cmd_campaign(args) -> int:
    store = _db(args)
    try:
        cid = store.create_campaign(args.name, objective=args.objective or '', note=args.note or '')
        print(json.dumps({'campaign_id': cid, 'name': args.name}, ensure_ascii=False))
    finally:
        store.close()
    return 0


def cmd_run(args) -> int:
    if not args.confirm_device:
        print('拒绝运行：真机采集当前暂停。本阶段仅允许离线验证；如 Owner 明确授权真机，'
              '请追加 --confirm-device（仍只执行 L1/L2，遇验证立即全停）。', file=sys.stderr)
        return 2
    from .device import AdbDevice
    store = _db(args)
    stop_path = (Path(args.stop_file) if getattr(args, 'stop_file', '')
                 else Path(args.db).resolve().with_suffix('.stop'))
    target_account = load_local_account_config(getattr(args, 'account_config', '') or None)
    try:
        ev_dir = Path(args.evidence_dir) if args.evidence_dir else Path(args.db).resolve().parent / 'evidence'
        evidence = EvidenceStore(store, ev_dir)
        device = AdbDevice()
        r = runner_mod.Runner(store, evidence, device, stale_after_seconds=args.stale_seconds,
                              allow_cart_fallback=bool(args.allow_cart_fallback),
                              legacy_list_capture=bool(getattr(args, 'legacy_capture', False)),
                              stop_file=stop_path, target_account_label=target_account,
                              item_interval_seconds=float(getattr(args, 'item_interval_seconds', 0.0) or 0.0),
                              entry=str(getattr(args, 'entry', 'auto') or 'auto'),
                              sort=str(getattr(args, 'sort', 'default') or 'default'))
        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM) if hasattr(signal, 'SIGTERM') else None

        def _handle_stop(_signum, _frame):
            r.request_stop()

        try:
            signal.signal(signal.SIGINT, _handle_stop)
            if hasattr(signal, 'SIGTERM'):
                signal.signal(signal.SIGTERM, _handle_stop)
        except Exception:
            pass
        mode = ('l1_list' if getattr(args, 'list_only', False)
                else ('l1_only' if args.l1_only else 'l1_l2'))
        try:
            summary = r.run(
                args.campaign, args.shop, max_products=args.max_products,
                max_seconds=args.max_seconds, mode=mode,
                resume=not args.no_resume, direct_items=getattr(args, 'direct_item', None),
                max_screens=getattr(args, 'max_screens', 200))
        finally:
            try:
                signal.signal(signal.SIGINT, prev_int)
                if prev_term is not None and hasattr(signal, 'SIGTERM'):
                    signal.signal(signal.SIGTERM, prev_term)
            except Exception:
                pass
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0 if summary.get('status') in ('completed_slice',) else 3
    finally:
        store.close()


def cmd_stop(args) -> int:
    """发出协作式优雅停止信号（不强杀进程，采集程序在下一安全边界保存断点并退出）。"""
    stop_path = (Path(args.stop_file) if getattr(args, 'stop_file', '')
                 else Path(args.db).resolve().with_suffix('.stop'))
    stop_path.parent.mkdir(parents=True, exist_ok=True)
    stop_path.write_text(json.dumps({'requested_at': util.now_iso(), 'reason': 'cli_stop'},
                                    ensure_ascii=False), encoding='utf-8')
    print(json.dumps({'stop_file': str(stop_path), 'status': 'stop_requested',
                      'note': '运行中的采集进程将在当前卡片/屏幕边界保存断点并安全退出'},
                     ensure_ascii=False))
    return 0


def cmd_status(args) -> int:
    store = _db(args)
    try:
        now = util.now_iso()
        now_dt = util.parse_iso(now)
        runs = []
        for r in store.list_runs(limit=args.limit):
            hb = util.parse_iso(r.get('heartbeat_at') or '')
            stale = bool(r['status'] == 'running' and hb and
                         (now_dt - hb).total_seconds() >= args.stale_seconds)
            runs.append({
                'run_id': r['id'], 'campaign_id': r['campaign_id'], 'shop_id': r['shop_id'],
                'status': r['status'], 'stale_running': stale, 'started_at': r['started_at'],
                'heartbeat_at': r['heartbeat_at'], 'finished_at': r['finished_at'],
                'stop_code': r['stop_code'], 'stop_detail': r['stop_detail'],
                'wall_ms': r['wall_ms'], 'last_unit_key': r['last_unit_key'],
            })
        shops = [{'slot': s['slot'], 'name': s['name'], 'status': s['status'],
                  'verified': bool(s['verified']), 'verify_level': s['verify_level']}
                 for s in store.list_shops()]
        progress = store.progress_snapshot(campaign_id=getattr(args, 'campaign', None))
        notice = None
        if str(args.db) != ':memory:':
            notice_path = Path(args.db).resolve().parent / 'operator_notice.json'
            if notice_path.is_file():
                try:
                    notice = json.loads(notice_path.read_text(encoding='utf-8'))
                except Exception:
                    notice = None
        payload = {'schema_version': store.schema_version(), 'shops': shops, 'runs': runs,
                   'progress': progress, 'operator_notice': notice,
                   'note': 'status 只读；陈旧 running 需下次 run 启动时标 interrupted_unknown 并由 Owner 显式恢复'}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"schema={payload['schema_version']} shops={len(shops)} runs={len(runs)}")
            for s in shops:
                print(f"  shop[{s['slot']}] {s['name']} status={s['status']} verified={s['verified']}")
            for r in runs:
                print(f"  run#{r['run_id']} campaign={r['campaign_id']} status={r['status']}"
                      f"{' STALE' if r['stale_running'] else ''} stop={r['stop_code']}")
    finally:
        store.close()
    return 0


def cmd_summary(args) -> int:
    store = _db(args)
    try:
        payload = store.campaign_summary(args.campaign)
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    finally:
        store.close()
    return 0


def verify_store(store: Store, evidence: EvidenceStore) -> list[str]:
    """只读一致性校验，返回问题列表（空=通过）。"""
    issues: list[str] = []
    for row in store.db.execute(
            '''SELECT o.*, e.id AS ev_exists, e.kind AS ev_kind
               FROM sku_observations o LEFT JOIN raw_evidence e ON e.id = o.evidence_id
               WHERE o.price_valid=1'''):
        if row['ev_exists'] is None:
            issues.append(f"valid sku_observation id={row['id']} 缺少 evidence_id")
        elif row['ev_kind'] != 'sku_combination':
            issues.append(f"valid sku_observation id={row['id']} evidence 类型异常：{row['ev_kind']}")
        shots = json.loads(row['screenshots_json'] or '[]')
        if not shots:
            issues.append(f"valid sku_observation id={row['id']} 缺少选中规格/主价区域截图引用")
        for sid in shots:
            ev = store.get_evidence(int(sid))
            if not ev or not ev['file_path']:
                issues.append(f"valid sku_observation id={row['id']} 截图证据缺失：{sid}")
                continue
            if not evidence.verify_file(ev):
                issues.append(f"截图文件/哈希不一致：evidence_id={sid}")
    # 所有带截图的证据文件校验 + 结构化 JSON 证据哈希校验（兼容旧库空 sha256）
    for ev in store.list_evidence():
        if ev['file_path']:
            if not evidence.verify_file(ev):
                issues.append(f"证据文件缺失或哈希不符：evidence_id={ev['id']} {ev['file_path']}")
        elif ev.get('sha256') and ev.get('payload_json') is not None:
            if util.sha256_text(str(ev['payload_json'])) != str(ev['sha256']):
                issues.append(f"结构化证据哈希不符：evidence_id={ev['id']} {ev['kind']}")
    # 样本不得声明 sellable_total / full coverage
    for row in store.db.execute(
            "SELECT * FROM product_sku_coverage WHERE scope='representative_sample' AND sellable_total IS NOT NULL"):
        issues.append(f"样本覆盖错误写入 sellable_total：product_id={row['product_id']}")
    # 每个 verified 且已落 L1 的商品应有标题区域截图证据
    for p in store.list_products():
        if p['identity_status'] == 'verified' and store.get_product_observations(p['id']):
            n = store.db.execute(
                "SELECT COUNT(*) FROM raw_evidence WHERE product_id=? AND kind='screenshot_title'",
                (p['id'],)).fetchone()[0]
            if not n:
                issues.append(f"verified 商品 id={p['id']} 缺少标题区域截图证据")
    # 证据只追加触发器存在性（行为由 store 层保证）
    return issues


def cmd_verify(args) -> int:
    store = _db(args)
    try:
        ev_dir = Path(args.evidence_dir) if args.evidence_dir else Path(args.db).resolve().parent / 'evidence'
        issues = verify_store(store, EvidenceStore(store, ev_dir))
        print(json.dumps({'ok': not issues, 'issues': issues}, ensure_ascii=False, indent=2))
        return 0 if not issues else 1
    finally:
        store.close()


def cmd_reconcile(args) -> int:
    """离线结算陈旧 running + 用持久证据唯一恢复未关联卡片（无任何设备动作）。"""
    store = _db(args)
    try:
        now = args.now or util.now_iso()
        marked = store.mark_stale_runs(now, threshold_seconds=args.stale_seconds)
        shop_id = None
        if args.shop_slot is not None:
            shop = store.get_shop(int(args.shop_slot))
            if not shop:
                raise ValueError(f'店铺槽位不存在：{args.shop_slot}')
            shop_id = int(shop['id'])
        reconciled = store.reconcile_pending_links(
            scan_id=args.scan, shop_id=shop_id, campaign_id=args.campaign, now=now)
        sql = 'SELECT id FROM list_scans WHERE 1=1'
        params: list = []
        if args.scan is not None:
            sql += ' AND id=?'
            params.append(int(args.scan))
        if args.campaign is not None:
            sql += ' AND campaign_id=?'
            params.append(int(args.campaign))
        if shop_id is not None:
            sql += ' AND shop_id=?'
            params.append(shop_id)
        sql += ' ORDER BY id DESC LIMIT 20'
        scans = [store.scan_completion_summary(int(row['id']))
                 for row in store.db.execute(sql, params)]
        print(json.dumps({'now': now, 'marked_stale_runs': marked,
                          'reconciled': reconciled, 'scans': scans},
                         ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def cmd_export(args) -> int:
    """只读导出扁平交接 CSV/JSON（供分析 Agent 消费，含结构化条件价与证据哈希）。"""
    store = _db(args)
    try:
        rows = store.export_handoff_rows(
            campaign_id=args.campaign, verified_only=not bool(args.include_unverified))
        progress = store.progress_snapshot(campaign_id=args.campaign)
        out_json = Path(args.out_json) if args.out_json else None
        out_csv = Path(args.out_csv) if args.out_csv else None
        payload = {
            'schema': 'ecom-handoff/1',
            'exported_at': util.now_iso(),
            'db': str(Path(args.db).resolve()),
            'campaign_id': args.campaign,
            'verified_only': not bool(args.include_unverified),
            'row_count': len(rows),
            'progress': progress,
            'semantics': {
                'display_price_not_transaction_price': True,
                'unknown_vs_zero': 'null/空串表示未知，0仅表示页面明确0元',
                'conditional_price_note': 'display_price_status=conditional 为条件价（如店铺入会后/会员价），不等同成交价',
            },
            'rows': rows,
        }
        written: dict[str, Any] = {'row_count': len(rows), 'progress': progress}
        if out_json:
            out_json.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
            out_json.write_bytes(data)
            written['out_json'] = str(out_json.resolve())
            written['out_json_sha256'] = util.sha256_bytes(data)
        if out_csv:
            out_csv.parent.mkdir(parents=True, exist_ok=True)
            cols = [
                'observation_id', 'product_id', 'item_id', 'shop_slot', 'shop_name',
                'shop_id', 'seller_id', 'campaign_id', 'run_id', 'observed_at',
                'identity_status', 'brand_state', 'title_full', 'title_source',
                'display_price_cents', 'display_price_yuan', 'display_price_label',
                'display_price_status', 'display_price_reason', 'is_conditional_price',
                'display_price_not_transaction_price', 'price_conditions_json',
                'prices_json', 'discounts_json', 'sales_raw', 'sales_scope',
                'fields_unknown_json', 'evidence_id', 'evidence_kind', 'evidence_sha256',
            ]
            with out_csv.open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                for r in rows:
                    w.writerow({
                        **{k: ('' if r.get(k) is None else r.get(k)) for k in cols
                           if not k.endswith('_json')},
                        'price_conditions_json': json.dumps(r.get('price_conditions') or [], ensure_ascii=False),
                        'prices_json': json.dumps(r.get('prices') or [], ensure_ascii=False),
                        'discounts_json': json.dumps(r.get('discounts') or [], ensure_ascii=False),
                        'fields_unknown_json': json.dumps(r.get('fields_unknown') or [], ensure_ascii=False),
                    })
            written['out_csv'] = str(out_csv.resolve())
            written['out_csv_sha256'] = util.sha256_bytes(out_csv.read_bytes())
        if not out_json and not out_csv:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(written, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def cmd_list_summary(args) -> int:
    """只读多店列表确定性汇总导出（JSON + Markdown，不写输入库）。"""
    from . import list_summary
    summary = list_summary.build_summary(
        list(args.db or []),
        focus_brand=args.brand or None,
        top_n=int(args.top),
    )
    written = list_summary.write_outputs(
        summary,
        out_json=args.out_json or None,
        out_md=args.out_md or None,
    )
    if not args.out_json and not args.out_md:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    payload = {
        'ok': True,
        'schema': summary['schema'],
        'databases': [
            {
                'path': d['meta']['path'],
                'sha256': d['meta']['sha256'],
                'integrity_check': d['meta']['integrity_check'],
                'shop_name': d['meta']['shop_name'],
                'screens': d['meta']['screens'],
                'end_marker': d['meta']['end_marker'],
                'raw_cards': d['meta']['raw_cards'],
                'products_detail_count': d['meta']['products_detail_count'],
            }
            for d in summary['databases']
        ],
        'written': written,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='python -m research', description='M0.2-A L1/L2 核心采集 CLI（独立新库）')
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('init', help='新建/打开全新独立研究库')
    s.add_argument('--db', default=DEFAULT_DB)
    s.set_defaults(func=cmd_init)

    s = sub.add_parser('add-shop', help='配置店铺槽位（不声明已验证）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--slot', type=int, required=True)
    s.add_argument('--name', required=True)
    s.add_argument('--url', required=True)
    s.add_argument('--brand', required=True)
    s.add_argument('--relation', default='')
    s.add_argument('--brand-policy', default='', choices=['', 'official', 'strict'])
    s.add_argument('--shop-id', default='')
    s.add_argument('--seller-id', default='')
    s.set_defaults(func=cmd_add_shop)

    s = sub.add_parser('shops', help='列出店铺配置')
    s.add_argument('--db', default=DEFAULT_DB)
    s.set_defaults(func=cmd_shops)

    s = sub.add_parser('campaign', help='新建调查轮次')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--name', required=True)
    s.add_argument('--objective', default='')
    s.add_argument('--note', default='')
    s.set_defaults(func=cmd_campaign)

    s = sub.add_parser('run', help='真机运行 L1+L2（必须显式 --confirm-device）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--evidence-dir', default='')
    s.add_argument('--campaign', type=int, required=True)
    s.add_argument('--shop', type=int, required=True)
    s.add_argument('--max-products', type=int, default=10)
    s.add_argument('--max-seconds', type=float, default=900.0)
    s.add_argument('--l1-only', action='store_true')
    s.add_argument('--list-only', action='store_true',
                   help='L1 列表层全店扫描：只读“全部宝贝”列表逐屏 OCR/落库，不进入任何详情；与 --l1-only（进详情的基础信息）口径不同')
    s.add_argument('--max-screens', type=int, default=200,
                   help='--list-only 的屏幕数切片上限（默认 200；达上限保留断点可原地续扫）')
    s.add_argument('--legacy-capture', action='store_true',
                   help='--list-only 对照基线：使用旧式全屏 screencap -p OCR 路径（默认使用原始帧 gzip+裁剪快速路径）')
    s.add_argument('--entry', choices=['auto', 'followed'], default='auto',
                   help='进店入口：auto=默认原入口；followed=强制从我的淘宝→关注店铺→店铺列表拟人进店（禁用 start_url，不回退）')
    s.add_argument('--sort', choices=['default', 'sales'], default='default',
                   help='列表排序：default=页面默认；sales=进入宝贝列表后拟人点击“销量”排序')
    s.add_argument('--no-resume', action='store_true')
    s.add_argument('--direct-item', action='append', default=None,
                   help='定向商品 ID（可重复）：直连商品详情，不依赖动态列表切片；仍做商品ID/店铺归属/标题/品牌身份校验')
    s.add_argument('--confirm-device', action='store_true')
    s.add_argument('--allow-cart-fallback', action='store_true',
                   help='仅在 Owner 确认“加入购物车”只打开规格面板、不写入加购后启用兜底入口')
    s.add_argument('--stop-file', default='',
                   help='协作式优雅停止标记文件路径（默认 <db>.stop）')
    s.add_argument('--account-config', default='',
                   help='Owner 本机目标账号配置文件路径（仅用于已认证会话内普通选择，不记录到日志）')
    s.add_argument('--item-interval-seconds', type=float, default=0.0,
                   help='相邻两件商品详情访问之间的固定可选等待秒数（默认 0，无随机化；不替代平台合规规则，遇限制仍立即停止）')
    s.add_argument('--stale-seconds', type=float, default=180.0)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser('stop', help='向运行中的采集进程发出优雅停止信号（在安全边界保存断点退出）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--stop-file', default='')
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser('status', help='查看店铺/运行/进度/断点/人工通知状态（只读）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--campaign', type=int, default=None)
    s.add_argument('--limit', type=int, default=20)
    s.add_argument('--stale-seconds', type=float, default=180.0)
    s.add_argument('--json', action='store_true')
    s.set_defaults(func=cmd_status)

    s = sub.add_parser('export', help='只读导出 CSV/JSON 扁平交接文件（含条件价与证据哈希）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--campaign', type=int, default=None)
    s.add_argument('--out-csv', default='')
    s.add_argument('--out-json', default='')
    s.add_argument('--include-unverified', action='store_true')
    s.set_defaults(func=cmd_export)

    s = sub.add_parser('list-summary', help='只读多店列表确定性汇总导出（品牌/价带/品类/分口径销量梯队/Top-N，JSON+Markdown）')
    s.add_argument('--db', action='append', required=True,
                   help='输入只读 SQLite 路径（可重复 --db 汇总多店）')
    s.add_argument('--out-json', default='')
    s.add_argument('--out-md', default='')
    s.add_argument('--brand', default='',
                   help='关注品牌（如 helikon，兼容 Helikon/赫利肯；缺省取店铺目标品牌）')
    s.add_argument('--top', type=int, default=15)
    s.set_defaults(func=cmd_list_summary)

    s = sub.add_parser('summary', help='输出一轮调查的 JSON 汇总（仅 verified + valid）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--campaign', type=int, required=True)
    s.set_defaults(func=cmd_summary)

    s = sub.add_parser('verify', help='校验证据引用、截图文件、样本覆盖不变量')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--evidence-dir', default='')
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser('reconcile', help='离线结算陈旧 running 并对未关联卡片做持久证据唯一恢复（无设备动作）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--scan', type=int, default=None)
    s.add_argument('--campaign', type=int, default=None)
    s.add_argument('--shop-slot', type=int, default=None)
    s.add_argument('--now', default='')
    s.add_argument('--stale-seconds', type=float, default=180.0)
    s.set_defaults(func=cmd_reconcile)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except IsolationError as exc:
        print('拒绝：' + str(exc), file=sys.stderr)
        return 4
    except Exception as exc:
        print(f'错误：{type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
