"""简单 CLI：新建独立研究库、配置店铺/调查、受控真机运行、只读状态与证据校验。

说明：本轮不启动真机采集；`run` 必须显式提供 --confirm-device，否则直接拒绝。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import SCHEMA_VERSION, util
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
    try:
        ev_dir = Path(args.evidence_dir) if args.evidence_dir else Path(args.db).resolve().parent / 'evidence'
        evidence = EvidenceStore(store, ev_dir)
        device = AdbDevice()
        r = runner_mod.Runner(store, evidence, device, stale_after_seconds=args.stale_seconds,
                              allow_cart_fallback=bool(args.allow_cart_fallback),
                              legacy_list_capture=bool(getattr(args, 'legacy_capture', False)))
        mode = ('l1_list' if getattr(args, 'list_only', False)
                else ('l1_only' if args.l1_only else 'l1_l2'))
        summary = r.run(
            args.campaign, args.shop, max_products=args.max_products,
            max_seconds=args.max_seconds, mode=mode,
            resume=not args.no_resume, direct_items=getattr(args, 'direct_item', None),
            max_screens=getattr(args, 'max_screens', 200))
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
        return 0 if summary.get('status') in ('completed_slice',) else 3
    finally:
        store.close()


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
        payload = {'schema_version': store.schema_version(), 'shops': shops, 'runs': runs,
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
    # 所有带截图的证据文件校验
    for ev in store.list_evidence():
        if ev['file_path'] and not evidence.verify_file(ev):
            issues.append(f"证据文件缺失或哈希不符：evidence_id={ev['id']} {ev['file_path']}")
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
    s.add_argument('--no-resume', action='store_true')
    s.add_argument('--direct-item', action='append', default=None,
                   help='定向商品 ID（可重复）：直连商品详情，不依赖动态列表切片；仍做商品ID/店铺归属/标题/品牌身份校验')
    s.add_argument('--confirm-device', action='store_true')
    s.add_argument('--allow-cart-fallback', action='store_true',
                   help='仅在 Owner 确认“加入购物车”只打开规格面板、不写入加购后启用兜底入口')
    s.add_argument('--stale-seconds', type=float, default=180.0)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser('status', help='查看店铺/运行状态（只读）')
    s.add_argument('--db', default=DEFAULT_DB)
    s.add_argument('--limit', type=int, default=20)
    s.add_argument('--stale-seconds', type=float, default=180.0)
    s.add_argument('--json', action='store_true')
    s.set_defaults(func=cmd_status)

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
