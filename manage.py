"""固定 Python 命令行入口：环境检查、店铺配置、巡查、报告、OpenCode Go 探针/分析。"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import core
import report
import walk

BASE = Path(__file__).resolve().parent
DEFAULT_DB = BASE / 'samples.sqlite'


def _db_path(args) -> Path:
    return Path(args.db).resolve() if args.db else DEFAULT_DB


def cmd_env(args) -> int:
    print('Python:', sys.version.split()[0], '|', sys.executable)
    adb = core.find_adb()
    print('ADB:', adb or '未找到（可设置 ADB_PATH 或安装 Android SDK Platform-Tools）')
    if adb:
        try:
            devices = core.adb_devices(adb)
            if devices:
                for serial, state, desc in devices:
                    print('  设备:', serial, state, desc)
            else:
                print('  设备: 未检测到已连接/已授权设备（请开启 USB 调试并在手机上授权）')
        except ValueError as exc:
            print('  设备检测失败:', exc)
    exe = shutil.which('opencode')
    print('OpenCode CLI:', exe or '未找到')
    if exe:
        try:
            info = core.probe_opencode(exe)
            print('  version:', info['version'], '| 隔离模式:', '--standalone (v2)' if info['standalone'] else '--pure (v1)')
        except ValueError as exc:
            print('  探测失败:', exc)
        cfg = Path(os.environ.get('USERPROFILE', str(Path.home()))) / '.config' / 'opencode' / 'opencode.jsonc'
        if not cfg.exists():
            cfg = cfg.with_suffix('.json')
        if cfg.exists():
            m = re.search(r'"model"\s*:\s*"([^"]+)"', cfg.read_text(encoding='utf-8', errors='replace'))
            if m:
                print('  OpenCode 默认模型:', m.group(1), '（本工具会显式传 --model，且仅允许 opencode-go/*）')
        try:
            res = subprocess.run([exe, 'auth', 'list'], capture_output=True, timeout=20)
            text = (res.stdout + res.stderr).decode('utf-8', 'replace')
            stored = sum(1 for line in text.splitlines() if re.search(r'\bstored\b', line))
            print('  已存储凭据条目数:', stored, '（不输出凭据内容）')
        except Exception as exc:
            print('  登录状态检测失败:', type(exc).__name__)
    print('本工具仅允许 opencode-go/* 订阅模型；真实调用前必须由本人在 Go 控制台关闭 Use balance。')
    return 0


def cmd_add_shop(args) -> int:
    db = core.connect(_db_path(args))
    try:
        walk.init(db)
        old = {r[0]: (r[1], r[2]) for r in db.execute('SELECT slot,name,url FROM shops').fetchall()}
        # 保留其他已配置槽位
        fields = {}
        for slot, (name, url) in old.items():
            fields[f'name{slot}'] = name
            fields[f'url{slot}'] = url
        fields[f'name{args.slot}'] = args.name
        fields[f'url{args.slot}'] = args.url
        walk.configure(db, fields)
    finally:
        db.close()
    print('已保存店铺槽位', args.slot, args.name, args.url)
    return 0


def cmd_walk(args) -> int:
    if args.no_sku and not args.diagnostic_only:
        print('拒绝调用：正式任务必须全量 SKU；--no-sku 仅供 --diagnostic-only 诊断，禁止静默降级。')
        return 2
    db = core.connect(_db_path(args))
    try:
        survey_id = args.survey_id
        if not args.diagnostic_only:
            try:
                import skuv2
                has_v2 = skuv2.has_v2(db)
                active = skuv2.active_survey_id(db) if has_v2 else None
            except Exception:
                has_v2, active = False, None
            if not has_v2 or (survey_id is None and active is None):
                print('拒绝调用：尚未初始化 SKU v2 调查批次（生产库未迁移）；请先在隔离副本演练迁移，'
                      '诊断请显式 --diagnostic-only。')
                return 2
            if survey_id is None:
                survey_id = active
        if args.diagnostic_only and args.no_sku and survey_id is None and args.survey_id is None:
            try:
                import skuv2
                if skuv2.has_v2(db):
                    survey_id = skuv2.active_survey_id(db)
            except Exception:
                survey_id = None
        walk.init(db)
        result = walk.walk(db, args.slot, limit=args.limit, refresh=args.refresh,
                           capture_reviews=not args.no_reviews, with_sku=not args.no_sku,
                           resume=not args.no_resume, survey_id=survey_id,
                           diagnostic_only=args.diagnostic_only)
        print(result)
        return 0
    except Exception as exc:
        print('巡查停止:', exc)
        return 1
    finally:
        db.close()


def cmd_scan(args) -> int:
    """L1 列表基础调查（诊断）：只扫全部宝贝列表，不进商品详情页。"""
    import listscan
    db = core.connect(_db_path(args))
    try:
        listscan.init(db)
        summary = listscan.scan_shop(db, args.slot, max_screens=args.max_screens,
                                     max_seconds=args.max_seconds, resume=not args.no_resume,
                                     new_scan=args.new_scan)
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        print(text)
        if args.out:
            Path(args.out).write_text(text, encoding='utf-8')
        return 0
    except Exception as exc:
        print('列表扫描停止:', exc)
        return 1
    finally:
        db.close()


def cmd_sku_v2_migrate(args) -> int:
    import skuv2
    p = _db_path(args)
    if p.resolve() == (BASE / 'samples.sqlite').resolve() and not args.force_production:
        print('拒绝直接升级生产库：请先在隔离副本上演练（本轮生产库只准备脚本、不应用）。')
        return 2
    db = core.connect(p)
    try:
        walk.init(db)
        result = skuv2.migrate(db, baseline_sha256=args.baseline_sha)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print('SKU v2 迁移失败:', exc)
        return 1
    finally:
        db.close()


def cmd_sku_v2_report(args) -> int:
    import reports_v2
    db = core.connect(_db_path(args))
    try:
        result = reports_v2.build(db, args.out, baseline_sha256=args.baseline_sha,
                                  manifest_path=args.manifest)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print('SKU v2 报告生成失败:', exc)
        return 1
    finally:
        db.close()


def cmd_inspect(args) -> int:
    db = core.connect(_db_path(args))
    try:
        walk.init(db)
        shop = None
        if args.slot is not None:
            shop = walk.get_shop(db, args.slot)
    finally:
        db.close()
    try:
        ui = walk.read()
    except ValueError as exc:
        print('读取当前页面失败:', exc)
        return 1
    print(json.dumps(walk.describe_screen(ui, shop), ensure_ascii=False, indent=2))
    return 0


def cmd_report(args) -> int:
    db = core.connect(_db_path(args))
    try:
        result = report.build(db, args.out)
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_go_probe(args) -> int:
    if not core.GO_MODEL_RE.fullmatch(args.model or ''):
        print('拒绝调用：模型必须为 opencode-go/模型ID（禁止按量计费或其他供应商）。')
        return 2
    if not args.confirm_no_balance:
        print('拒绝调用：请先在 OpenCode Go 控制台确认 Use balance 已关闭，再加 --confirm-no-balance 发送最小无敏感数据探针。')
        return 2
    try:
        print('最小探针返回:', core.go_probe(args.model, True))
        return 0
    except ValueError as exc:
        print('探针失败:', exc, '| kind=', getattr(exc, 'kind', 'input'))
        return 1


def cmd_go_analyze(args) -> int:
    if not core.GO_MODEL_RE.fullmatch(args.model or ''):
        print('拒绝调用：模型必须为 opencode-go/模型ID（禁止按量计费或其他供应商）。')
        return 2
    if not args.confirm_no_balance:
        print('拒绝调用：请先确认 Go 控制台 Use balance 已关闭，再加 --confirm-no-balance。')
        return 2
    db = core.connect(_db_path(args))
    try:
        rows = db.execute('SELECT * FROM samples ORDER BY stamp,id').fetchall()
        stats = core.summary(rows)
        cov = report.coverage(db)
        cov_brief = [{k: c[k] for k in ('slot', 'list_total', 'discovered', 'visited', 'pending_visit', 'failed',
                                        'other_brand', 'unrecognized_id', 'end_marker', 'complete')} for c in cov]
        survey = None
        use_v2 = False
        skuv2 = None
        try:
            import skuv2 as _skuv2
            skuv2 = _skuv2
            if skuv2.has_v2(db) and skuv2.latest_survey_id(db) is not None:
                use_v2 = True
        except Exception:
            use_v2 = False
        if not stats:
            if use_v2:
                survey = skuv2.go_summary(db)
                if not survey.get('task_status_counts'):
                    print('没有价格样本或 SKU v2 调查数据，无法分析。')
                    return 1
                kind = 'survey_v2'
            else:
                # 无结算/人工样本时，改用真机聚合统计（代号化汇总，不含原始页面/账号）做分析
                survey = report.survey_summary(db)
                if not any(s['visited'] for s in survey['shops']):
                    print('没有价格样本或已访问聚合数据，无法分析。')
                    return 1
                kind = 'survey'
        try:
            if stats:
                answer = core.analyze(stats, args.model, True, coverage=cov_brief)
                kind = ''
            else:
                answer = core.analyze_survey(survey, args.model, True, coverage=cov_brief)
                kind = 'survey_v2' if use_v2 else 'survey'
            db.execute('INSERT INTO analyses(stamp,model,status,kind,result) VALUES(?,?,?,?,?)',
                       (core.now_iso(), args.model, '成功', kind, answer))
            db.commit()
            print(answer)
            return 0
        except ValueError as exc:
            kind = getattr(exc, 'kind', 'input')
            detail = getattr(exc, 'detail', '') or str(exc)
            db.execute('INSERT INTO analyses(stamp,model,status,kind,detail) VALUES(?,?,?,?,?)',
                       (core.now_iso(), args.model, '失败', kind, detail[:600]))
            db.commit()
            print('分析失败:', exc, '| kind=', kind)
            return 1
    finally:
        db.close()


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    parser = argparse.ArgumentParser(description='战术服装竞品调研 · 本地固定流程')
    parser.add_argument('--db', default='', help='SQLite 数据库路径（默认 samples.sqlite）')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('env', help='检查 Python/ADB/OpenCode 环境（不输出密钥）')
    p.set_defaults(func=cmd_env)

    p = sub.add_parser('add-shop', help='配置店铺槽位（0=龙牙官方旗舰店，1-3=Helikon-Tex 授权店）')
    p.add_argument('--slot', type=int, choices=range(4), required=True)
    p.add_argument('--name', required=True)
    p.add_argument('--url', required=True)
    p.set_defaults(func=cmd_add_shop)

    p = sub.add_parser('walk', help='逐店逐件巡查（真机；正式任务默认全量 SKU/详情，可原地续采）')
    p.add_argument('--slot', type=int, choices=range(4), required=True)
    p.add_argument('--limit', type=int, default=100)
    p.add_argument('--refresh', action='store_true')
    p.add_argument('--no-sku', action='store_true',
                   help='仅诊断：跳过 SKU（必须同时 --diagnostic-only；正式任务禁止静默降级）')
    p.add_argument('--no-reviews', action='store_true', help='不采评价（评价已独立排队）')
    p.add_argument('--no-resume', action='store_true', help='忽略上次列表断点，强制重新从店铺顶部开始')
    p.add_argument('--diagnostic-only', action='store_true', help='诊断批次：不计入正式 SKU 完成')
    p.add_argument('--survey-id', type=int, default=None, help='SKU v2 调查批次 ID（默认当前 active）')
    p.set_defaults(func=cmd_walk)

    p = sub.add_parser('scan', help='L1 列表基础调查（诊断）：只扫全部宝贝列表，不进详情页')
    p.add_argument('--slot', type=int, choices=range(4), required=True)
    p.add_argument('--max-screens', type=int, default=200)
    p.add_argument('--max-seconds', type=float, default=900.0)
    p.add_argument('--no-resume', action='store_true', help='不复用保存的列表断点（有活动扫描时拒绝而非静默重扫）')
    p.add_argument('--new-scan', action='store_true', help='显式新建扫描（旧的未完成扫描保留为已放弃）')
    p.add_argument('--out', default='', help='可选：把汇总 JSON 写入文件')
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser('sku-v2-migrate', help='在隔离副本上初始化 SKU v2 结构并迁移旧数据（不应用于生产库）')
    p.add_argument('--baseline-sha', default='')
    p.add_argument('--force-production', action='store_true', help='禁止本轮使用；仅用于明确知情的人工场景')
    p.set_defaults(func=cmd_sku_v2_migrate)

    p = sub.add_parser('sku-v2-report', help='生成 reports/sku-v2 离线报告（HTML/Excel/CSV/JSON）')
    p.add_argument('--out', default=str(BASE / 'reports' / 'sku-v2'))
    p.add_argument('--baseline-sha', default='')
    p.add_argument('--manifest', default=str(BASE / 'artifacts' / 'sku-v2' / 'baseline_manifest.json'))
    p.set_defaults(func=cmd_sku_v2_report)

    p = sub.add_parser('inspect', help='只读输出当前手机页面的脱敏节点摘要（真机校准，不写库）')
    p.add_argument('--slot', type=int, choices=range(4))
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser('report', help='生成 HTML 报告、Excel 明细与来源/缺口 JSON')
    p.add_argument('--out', default=str(BASE / 'reports'))
    p.set_defaults(func=cmd_report)

    p = sub.add_parser('go-probe', help='OpenCode Go 最小无敏感调用探针')
    p.add_argument('--model', default='opencode-go/deepseek-v4.1-flash')
    p.add_argument('--confirm-no-balance', action='store_true')
    p.set_defaults(func=cmd_go_probe)

    p = sub.add_parser('go-analyze', help='用 OpenCode Go 分析当前汇总表')
    p.add_argument('--model', default='opencode-go/deepseek-v4.1-flash')
    p.add_argument('--confirm-no-balance', action='store_true')
    p.set_defaults(func=cmd_go_analyze)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
