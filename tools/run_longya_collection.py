"""龙牙旗舰店全新隔离采集调度（只写新库；遇到异常/验证立即停，不自动重启）。

仅按顺序调用 walk.walk(slot=0)，每轮一个批次并写日志；批次达到上限才继续下一轮。
遇到完成、异常、安全验证/上下文丢失、无进展等状态立即退出，绝不在失败后自动重试。
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import core  # noqa: E402
import skuv2  # noqa: E402
import walk  # noqa: E402

DEFAULT_DB = BASE / 'artifacts' / 'longya-full' / 'samples.sqlite'
ALLOWED_ROOT = (BASE / 'artifacts' / 'longya-full').resolve()
FORBIDDEN = {(BASE / 'samples.sqlite').resolve(),
             (BASE / 'artifacts' / 'sku-v2' / 'samples-work.sqlite').resolve()}


def _write_status(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='龙牙旗舰店全新隔离采集调度（仅新库）')
    ap.add_argument('--db', default=str(DEFAULT_DB))
    ap.add_argument('--limit', type=int, default=20, help='每批 walk 步数上限')
    ap.add_argument('--max-rounds', type=int, default=200)
    ap.add_argument('--rest-min', type=float, default=20.0)
    ap.add_argument('--rest-max', type=float, default=40.0)
    ap.add_argument('--no-reviews', action='store_true', help='本次不采评论（仍采全量 SKU）')
    ap.add_argument('--log', default='')
    args = ap.parse_args(argv)

    db_path = Path(args.db).resolve()
    try:
        db_path.relative_to(ALLOWED_ROOT)
    except ValueError:
        print('拒绝：该调度只允许写 artifacts/longya-full/ 下的隔离新库：', db_path)
        return 2
    if db_path in FORBIDDEN:
        print('拒绝：禁止写生产库或旧隔离工作副本：', db_path)
        return 2
    if not db_path.is_file():
        print('数据库不存在：', db_path)
        return 2

    log_path = Path(args.log).resolve() if args.log else db_path.parent / 'run.log'
    status_path = db_path.parent / 'run_status.json'
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def out(*parts) -> None:
        s = ' '.join(str(x) for x in parts)
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + s
        print(line, flush=True)
        with log_path.open('a', encoding='utf-8') as fh:
            fh.write(line + '\n')

    db = core.connect(db_path)
    try:
        walk.init(db)
        if not skuv2.has_v2(db):
            out('STOP 新库尚未初始化 SKU v2 调查')
            return 2
        sid = skuv2.active_survey_id(db)
        if sid is None:
            out('STOP 新库没有 active 调查批次')
            return 2
        survey = skuv2.get_survey(db, sid)
        if '龙牙' not in (survey['name'] or ''):
            out('STOP 调查批次名称不是龙牙专轮，拒绝运行：', survey['name'])
            return 2
        # 明确只允许龙牙店铺槽位 0；另两店暂缓
        shop = walk.get_shop(db, 0)
        out('START', 'db=' + str(db_path), 'survey_id=' + str(sid), 'shop=' + shop['name'],
            'limit=' + str(args.limit), 'max_rounds=' + str(args.max_rounds),
            'reviews=' + str(not args.no_reviews))
        for rnd in range(1, args.max_rounds + 1):
            if rnd > 1:
                rest = random.uniform(args.rest_min, args.rest_max)
                out(f'rest {rest:.1f}s before round {rnd}')
                time.sleep(rest)
            try:
                result = walk.walk(db, 0, limit=args.limit, refresh=False,
                                   capture_reviews=not args.no_reviews, with_sku=True,
                                   resume=True, survey_id=sid, diagnostic_only=False)
            except Exception as exc:  # 安全验证/上下文丢失/页面异常：立即停止，不自动重启
                b = db.execute('SELECT id,status,stop_reason,steps,visited FROM batches ORDER BY id DESC LIMIT 1').fetchone()
                out('STOP EXC', type(exc).__name__, str(exc)[:300], 'last_batch=' + str(tuple(b) if b else None))
                payload = {'time': core.now_iso(), 'state': 'stopped', 'reason': f'{type(exc).__name__}: {str(exc)[:300]}',
                           'round': rnd, 'last_batch': (dict(b) if b else None)}
                _write_status(status_path, payload)
                return 1
            b = db.execute('SELECT id,status,stop_reason,steps,discovered,visited,started,finished '
                           'FROM batches ORDER BY id DESC LIMIT 1').fetchone()
            bd = dict(b) if b else {}
            metrics = skuv2.survey_metrics(db, sid)
            payload = {
                'time': core.now_iso(), 'round': rnd, 'db': str(db_path), 'survey_id': sid,
                'last_batch': bd, 'task_status_counts': metrics['task_status_counts'],
                'qualified_sku_count': metrics['qualified_sku_count'],
                'sku_observations_total': metrics['sku_observations_total'],
                'sellable_sku_total': metrics['sellable_sku_total'],
                'completion_rate_display': metrics['completion_rate_display'],
                'last_result': str(result)[:400], 'state': 'running',
            }
            _write_status(status_path, payload)
            out('ROUND', rnd, 'BATCH', bd.get('id'), bd.get('status'), 'steps', bd.get('steps'),
                'visited', bd.get('visited'), 'task_status', metrics['task_status_counts'],
                'qualified_sku', metrics['qualified_sku_count'], 'obs', metrics['sku_observations_total'])
            out('RESULT', str(result)[:300])
            if bd.get('status') == '完成':
                payload['state'] = 'done'
                _write_status(status_path, payload)
                out('DONE')
                return 0
            if bd.get('status') != '达到批次上限':
                out('STOP STATUS', bd.get('status'), bd.get('stop_reason') or '')
                payload['state'] = 'stopped'
                payload['reason'] = f"{bd.get('status')}: {bd.get('stop_reason') or ''}"
                _write_status(status_path, payload)
                return 1
        out('STOP MAX_ROUNDS')
        payload = {'time': core.now_iso(), 'state': 'max_rounds', 'round': args.max_rounds}
        _write_status(status_path, payload)
        return 0
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
