"""L1 列表基础调查：不进入商品详情页，仅读取“全部宝贝”列表并落地字段快照。

本模块只作诊断/基础调查，不能替代 SKU v2 全量组合采价；完整通过也仅表示列表扫描覆盖到末页。
- 列表卡无节点文本：标题、价格、销量、标签来自本机 OCR；商品 ID/图片 URL 不猜测。
- 每屏事务写入快照与下一断点；中断保留此前结果，仅核对店铺/扫描任务/屏幕锚点后原地续扫。
- 连续两次无有效进展即暂停；无可靠末页不报完整；不完整/缺页不推断下架。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

import core
import human
import realwalk
import walk
from ocr import compact

ACTIVITY_SHOP = realwalk.ACTIVITY_SHOP


def init(db: sqlite3.Connection) -> None:
    walk.init(db)


def _col_tag(card: walk.Card) -> str:
    return 'L' if card.tap[0] < 540 else 'R'


def list_key_for(title: str, col: str = '') -> str:
    """弱列表键：仅归一化标题；列位置不作身份/新品判据（换列不生成新品）。"""
    raw = walk.norm_text(title)
    return 'li:' + hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]


def _card_fields(card: walk.Card) -> dict:
    extras = [_clean_extra(x) for x in card.lines[2:] if _clean_extra(x)]
    return {
        'title': card.title, 'col': _col_tag(card),
        'price_text': card.price_text, 'price_label': card.price_label,
        'price_cents': int(card.price_cents) if card.price_cents else None,
        'sales': card.sales or '', 'extras': extras,
        'brand_state': card.brand_state, 'brand_evidence': card.brand_evidence,
    }


def _clean_extra(s: str) -> str:
    return compact(s)[:60]


def field_coverage(items: list[dict]) -> dict:
    """列表层字段覆盖率：分母为本次扫描去重后的列表项数。"""
    n = len(items)
    def cov(pred) -> dict:
        c = sum(1 for it in items if pred(it))
        return {'count': c, 'total': n, 'rate': round(c / n, 4) if n else 0.0}
    return {
        'total_items': n,
        'title': cov(lambda x: bool((x.get('title') or '').strip())),
        'price': cov(lambda x: bool(x.get('price_cents'))),
        'sales': cov(lambda x: bool((x.get('sales') or '').strip())),
        'extras_or_badge': cov(lambda x: bool(x.get('extras'))),
        'brand_known_from_title': cov(lambda x: x.get('brand_state') in ('target', 'other')),
        'brand_target': cov(lambda x: x.get('brand_state') == 'target'),
        'brand_other': cov(lambda x: x.get('brand_state') == 'other'),
        'item_id': cov(lambda x: bool((x.get('item_id') or '').strip())),
        'image_url': cov(lambda x: bool((x.get('image_url') or '').strip())),
        'notes': {
            'title': 'OCR 读取自绘卡片标题行，页面会截断长标题；只作弱线索',
            'price': '来自列表卡价格行（优惠后/补贴后/券后/列表价）；不同时间可能切换标签',
            'sales': '来自列表卡价格行“已售/月销/全网热销”原文；不同口径不换算',
            'extras_or_badge': '榜单/营销/服务标签',
            'brand_known_from_title': '按标题品牌词判断；无品牌词为 unknown（进详情或人工核实）',
            'item_id': '列表自绘卡无节点文本，OCR 无法可靠得到商品 ID（不猜测）；仅详情 Intent 可得',
            'image_url': '列表节点无图片 URL 文本；本地 OCR 不提供图片来源',
        },
    }


def _samples(items: list[dict], k: int = 6) -> list[dict]:
    out = []
    for it in items[:k]:
        out.append({x: it.get(x) for x in ('list_key', 'title', 'col', 'price_text', 'price_label',
                                           'price_cents', 'sales', 'extras', 'brand_state', 'item_id')})
    return out


def _screen_anchor(res) -> str:
    cards, _ = realwalk.extract_cards_ocr(res.lines, {'slot': -1, 'brand': '', 'name': '', 'url': '',
                                                       'relation': '', 'shop_id': '', 'seller_id': ''})
    ordered = sorted(cards.values(), key=lambda c: (c.tap[1], c.tap[0]))
    return '\x1f'.join(walk.norm_text(c.title) for c in ordered)


def _verify_resume_context(db: sqlite3.Connection, shop: dict) -> tuple[dict, object, dict, object] | None:
    """核对当前是否可安全续扫；返回 (scan_row, advance_res, saved_state, current_ocr) 或 None。"""
    row = db.execute('''SELECT s.*, st.last_text_sig AS st_sig, st.anchor_json AS st_anchor,
                               st.status AS st_status, st.shop AS st_shop, st.scan_id AS st_scan
                        FROM list_scans s JOIN scan_state st ON st.scan_id=s.id
                        WHERE s.shop=? AND s.status IN ('运行中','中断','达到上限','停滞无末页标记')
                        ORDER BY s.id DESC LIMIT 1''', (shop['url'],)).fetchone()
    if not row:
        return None
    row = dict(row)
    if not row.get('st_sig'):
        raise ValueError('无法安全续接：缺少保存的屏幕锚点（未新建扫描/未重扫）')
    info = realwalk.act_info()
    if info.get('short') != ACTIVITY_SHOP:
        raise ValueError('当前不在店铺列表页（' + (info.get('short') or '未知') + '）')
    # 1) 店铺身份核对（Intent shopId/sellerId 或页面店名）
    si = realwalk.parse_shop_intent(info.get('intent', ''))
    intent_ok = bool((shop.get('shop_id') and si.get('shop_id') == str(shop.get('shop_id')))
                     or (shop.get('seller_id') and si.get('seller_id') == str(shop.get('seller_id'))))
    res = realwalk.capture_ocr()
    realwalk.check_blocked_ocr(res)
    if not realwalk.is_list_ocr(res):
        raise ValueError('当前页面不是全部宝贝列表')
    ocr_ok = walk.norm_text(shop['name']) in walk.norm_text(realwalk._ocr_text(res))
    if not (intent_ok or ocr_ok):
        raise ValueError('无法核对当前店铺身份与配置一致（不跨店恢复）')
    if not realwalk.can_resume_screen(row['st_sig'], res):
        raise ValueError('当前列表屏与保存的屏幕锚点不一致，无法安全续接')
    return row, res, {'last_text_sig': row['st_sig'], 'anchor_json': row.get('st_anchor') or '{}'}, res


def _persist_screen(db: sqlite3.Connection, shop: dict, scan_id: int, screen_no: int,
                    res, raw_cards: dict[str, walk.Card], unrecognized: int,
                    items: dict[str, dict]) -> None:
    """逐屏事务：写快照、list_items 当前值、扫描计数与下一断点。"""
    now = core.now_iso()
    for card in raw_cards.values():
        f = _card_fields(card)
        key = list_key_for(f['title'], f['col'])
        f['list_key'] = key
        raw_json = json.dumps(getattr(card, 'raw_evidence', {}) or {}, ensure_ascii=False)
        existing_snap = db.execute('SELECT id, seen_count FROM list_snapshots WHERE scan_id=? AND list_key=?',
                                   (scan_id, key)).fetchone()
        if existing_snap:
            db.execute('UPDATE list_snapshots SET seen_count=seen_count+1, title=?, col=?, price_text=?, price_label=?, '
                       'price_cents=?, sales=?, extras=?, brand_state=?, stamp=?, screen_no=?, raw_json=? WHERE id=?',
                       (f['title'], f['col'], f['price_text'], f['price_label'], f.get('price_cents'),
                        f['sales'], json.dumps(f['extras'], ensure_ascii=False), f['brand_state'], now,
                        screen_no, raw_json, existing_snap[0]))
            snap_seen = existing_snap[1] + 1
        else:
            db.execute('''INSERT INTO list_snapshots(scan_id,shop,list_key,title,col,price_text,price_label,
                          price_cents,sales,extras,brand_state,seen_count,stamp,screen_no,raw_json)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (scan_id, shop['url'], key, f['title'], f['col'], f['price_text'], f['price_label'],
                        f.get('price_cents'), f['sales'], json.dumps(f['extras'], ensure_ascii=False),
                        f['brand_state'], 1, now, screen_no, raw_json))
            snap_seen = 1
        old = items.get(key)
        if old:
            old['seen_count'] = old.get('seen_count', 1) + 1
            for fld in ('price_cents', 'price_label', 'price_text', 'sales'):
                if not old.get(fld) and f.get(fld):
                    old[fld] = f[fld]
            if f.get('extras'):
                old['extras'] = list(dict.fromkeys((old.get('extras') or []) + f['extras']))[:6]
            cur = old
        else:
            cur = dict(f)
            cur['seen_count'] = 1
            cur['item_id'] = ''
            cur['image_url'] = ''
            items[key] = cur
        total_seen = db.execute('SELECT COALESCE(SUM(seen_count),0) FROM list_snapshots WHERE shop=? AND list_key=?',
                                (shop['url'], key)).fetchone()[0]
        row = db.execute('SELECT list_key FROM list_items WHERE shop=? AND list_key=?', (shop['url'], key)).fetchone()
        if not row:
            db.execute('''INSERT INTO list_items(shop,list_key,title,col,price_text,price_label,price_cents,
                          sales,extras,brand_state,brand_evidence,item_id,first_scan,last_scan,first_seen,
                          last_seen,status_vs_prev,prev_price_cents,prev_sales,missing_since_scan,seen_count)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (shop['url'], key, cur['title'], cur['col'], cur['price_text'], cur['price_label'],
                        cur.get('price_cents'), cur['sales'], json.dumps(cur.get('extras', []), ensure_ascii=False),
                        cur.get('brand_state', ''), cur.get('brand_evidence', ''), '',
                        scan_id, scan_id, now, now, '', None, '', None, total_seen))
        else:
            db.execute('''UPDATE list_items SET title=?, col=?, price_text=?, price_label=?, price_cents=?,
                          sales=?, extras=?, brand_state=?, brand_evidence=?, last_scan=?, last_seen=?,
                          missing_since_scan=NULL, seen_count=? WHERE shop=? AND list_key=?''',
                       (cur['title'], cur['col'], cur['price_text'], cur['price_label'], cur.get('price_cents'),
                        cur['sales'], json.dumps(cur.get('extras', []), ensure_ascii=False),
                        cur.get('brand_state', ''), cur.get('brand_evidence', ''), scan_id, now,
                        total_seen, shop['url'], key))
    unique_n = len(items)
    cards_seen = sum(int(x.get('seen_count', 1)) for x in items.values())
    db.execute('''UPDATE list_scans SET screens=?, cards_seen=?, cards_unique=?, unrecognized=?,
                  last_screen_sig=? WHERE id=?''',
               (screen_no, cards_seen, unique_n, unrecognized, realwalk.ocr_text_signature(res), scan_id))
    state = {
        'last_text_sig': realwalk.ocr_text_signature(res),
        'screen_anchor': _screen_anchor(res),
        'screen_no': screen_no,
        'cards_unique': unique_n,
        'cards_seen': cards_seen,
        'shop_name': shop['name'],
    }
    db.execute('''INSERT INTO scan_state(shop, scan_id, screens, last_text_sig, updated, note, status, anchor_json)
                  VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(shop) DO UPDATE SET scan_id=excluded.scan_id,
                  screens=excluded.screens, last_text_sig=excluded.last_text_sig, updated=excluded.updated,
                  note=excluded.note, status=excluded.status, anchor_json=excluded.anchor_json''',
               (shop['url'], scan_id, screen_no, state['last_text_sig'], now, shop['name'],
                '可续接', json.dumps(state, ensure_ascii=False)))
    db.commit()


def _record_scan_timing(db: sqlite3.Connection, phase: str, t0: float, scan_id: int, shop: str,
                        note: str = '') -> None:
    try:
        import skuv2
        sid = skuv2.active_survey_id(db) if skuv2.has_v2(db) else None
        skuv2.record_timing(db, phase, time.time() - t0, survey_id=sid, scan_id=scan_id,
                            shop=shop, note=note)
    except Exception:
        pass


def scan_shop(db: sqlite3.Connection, slot: int, max_screens: int = 200,
              max_seconds: float = 900.0, resume: bool = True, new_scan: bool = False) -> dict:
    """公开入口：注入导航/XML读取/OCR 计时钩子；实际逻辑在 _scan_shop_impl。"""
    hold: dict = {'scan_id': None, 'shop': ''}
    try:
        row = db.execute('SELECT url FROM shops WHERE slot=?', (slot,)).fetchone()
        if row:
            hold['shop'] = row[0] or ''
    except Exception:
        pass

    def _sink(phase: str, seconds: float, note: str = '') -> None:
        try:
            import skuv2
            if not skuv2.has_v2(db):
                return
            sid = skuv2.active_survey_id(db)
            skuv2.record_timing(db, phase, seconds, survey_id=sid, scan_id=hold.get('scan_id'),
                                shop=hold.get('shop', ''), note=note)
        except Exception:
            pass

    with realwalk.timing_sink(_sink):
        return _scan_shop_impl(db, slot, max_screens, max_seconds, resume, new_scan, hold)


def _scan_shop_impl(db: sqlite3.Connection, slot: int, max_screens: int, max_seconds: float,
                    resume: bool, new_scan: bool, hold: dict) -> dict:
    """执行一次 L1 列表扫描（不进详情）。支持核验锚点后原地续扫，不静默重开重扫。"""
    init(db)
    shop = walk.get_shop(db, slot)
    shop.setdefault('seller_id', '')
    hold['shop'] = shop['url']
    started_iso = core.now_iso()
    t0 = time.time()
    resume_used = False
    items: dict[str, dict] = {}
    res = None
    scan_id = None
    screens = 0
    reliable_start = False
    gap_detected = False
    unrecognized_total = 0
    status = '运行中'
    stop_reason = ''
    resumed = False
    row = None
    if resume and not new_scan:
        row = _verify_resume_context(db, shop)
        if row:
            scan_row, res, _saved, _cur = row
            scan_id = int(scan_row['id'])
            hold['scan_id'] = scan_id
            screens = int(scan_row['screens'] or 0)
            reliable_start = bool(scan_row.get('reliable_start') or 1)
            gap_detected = bool(scan_row.get('gap_detected') or 0)
            unrecognized_total = int(scan_row.get('unrecognized') or 0)
            resume_used = True
            resumed = True
            for r in db.execute('SELECT * FROM list_snapshots WHERE scan_id=? ORDER BY list_key', (scan_id,)):
                d = dict(r)
                items[d['list_key']] = {
                    'list_key': d['list_key'], 'title': d['title'], 'col': d['col'],
                    'price_text': d['price_text'], 'price_label': d['price_label'],
                    'price_cents': d['price_cents'], 'sales': d['sales'] or '',
                    'extras': json.loads(d['extras'] or '[]'), 'brand_state': d['brand_state'],
                    'brand_evidence': '', 'item_id': '', 'image_url': '',
                    'seen_count': int(d['seen_count'] or 1),
                }
            db.execute("UPDATE list_scans SET status='运行中', resume_used=1 WHERE id=?", (scan_id,))
            db.execute("UPDATE scan_state SET status='续扫中', updated=? WHERE shop=?", (core.now_iso(), shop['url']))
            db.commit()
    if scan_id is None:
        active = db.execute(
            "SELECT id,status FROM list_scans WHERE shop=? AND status IN ('运行中','中断','达到上限','停滞无末页标记') ORDER BY id DESC LIMIT 1",
            (shop['url'],)).fetchone()
        if active and not new_scan:
            raise ValueError('存在未完成列表扫描且未安全续接（当前页/锚点不匹配或指定了 --no-resume）；'
                             '不会静默重扫。请恢复原页面后重试，或显式 --new-scan 放弃旧断点。')
        # 若存在旧的可续接扫描但显式要求新扫描：保留旧记录并标记被替代
        if new_scan:
            old = db.execute("SELECT id FROM list_scans WHERE shop=? AND status IN ('运行中','中断','达到上限','停滞无末页标记') ORDER BY id DESC LIMIT 1",
                             (shop['url'],)).fetchone()
            if old:
                db.execute("UPDATE list_scans SET status='已放弃', stop_reason=?, finished=? WHERE id=?",
                           ('由新扫描显式替代；旧快照保留', core.now_iso(), old[0]))
                db.commit()
        cur = db.execute('''INSERT INTO list_scans(shop, shop_name, started, status) VALUES(?,?,?,?)''',
                         (shop['url'], shop['name'], started_iso, '运行中'))
        scan_id = int(cur.lastrowid)
        hold['scan_id'] = scan_id
        db.commit()
        realwalk.open_shop_real(db, shop)
        res = realwalk.gate_all_items(shop, db)
        reliable_start = True
        scan_state = {'last_text_sig': realwalk.ocr_text_signature(res), 'screen_anchor': _screen_anchor(res),
                      'screen_no': 0, 'shop_name': shop['name']}
        db.execute('''INSERT INTO scan_state(shop, scan_id, screens, last_text_sig, updated, note, status, anchor_json)
                      VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(shop) DO UPDATE SET scan_id=excluded.scan_id,
                      screens=excluded.screens, last_text_sig=excluded.last_text_sig, updated=excluded.updated,
                      note=excluded.note, status=excluded.status, anchor_json=excluded.anchor_json''',
                   (shop['url'], scan_id, 0, scan_state['last_text_sig'], core.now_iso(), shop['name'],
                    '可续接', json.dumps(scan_state, ensure_ascii=False)))
        db.execute('UPDATE list_scans SET reliable_start=1 WHERE id=?', (scan_id,))
        db.commit()
    skipped_current = resumed
    end_reached = False
    try:
        while True:
            if screens >= max_screens or (time.time() - t0) >= max_seconds:
                status = '达到上限'
                stop_reason = f'达到本次扫描上限（screens={max_screens}, seconds={max_seconds:.0f}），保留断点可继续'
                break
            if skipped_current:
                skipped_current = False
                if realwalk.list_end_marker(res.lines):
                    end_reached = True
                    status = '完成'
                    break
            else:
                screens += 1
                ts = time.time()
                sig = realwalk.ocr_text_signature(res)
                raw_cards, unrecognized = realwalk.extract_cards_ocr(res.lines, shop)
                _record_scan_timing(db, 'ocr_extract', ts, scan_id, shop['url'], 'list screen extract')
                if screens == 1 and not resumed:
                    unrecognized_total = 0
                unrecognized_total += unrecognized
                _persist_screen(db, shop, scan_id, screens, res, raw_cards, unrecognized_total, items)
                if realwalk.list_end_marker(res.lines):
                    end_reached = True
                    status = '完成'
                    stop_reason = ''
                    break
            # 滑动推进：连续两次无有效进展即停止（不无限重试/不自动重启）
            advanced = None
            for attempt in range(2):
                ts = time.time()
                human.pause(0.5, 1.2)
                realwalk.swipe(540, 1900, 540, 800, 420)
                human.pause(1.3 + attempt * 0.4, 2.0 + attempt * 0.5)
                try:
                    cand = realwalk.capture_ocr()
                    realwalk.check_blocked_ocr(cand)
                except ValueError:
                    human.pause(0.6, 1.0)
                    _record_scan_timing(db, 'empty_scroll', ts, scan_id, shop['url'],
                                        f'capture failed attempt {attempt + 1}')
                    continue
                ts2 = time.time()
                advanced_now = realwalk.list_advanced(res, cand, shop=shop)
                _record_scan_timing(db, 'ocr_extract', ts2, scan_id, shop['url'], 'list card advance check')
                if advanced_now:
                    advanced = cand
                    break
                _record_scan_timing(db, 'empty_scroll', ts, scan_id, shop['url'],
                                    f'no verifiable new card attempt {attempt + 1}')
            if advanced is None:
                gap_detected = True
                status = '停滞无末页标记'
                stop_reason = '列表连续两次无有效进展且未见可靠末页标记，已停止（不认定完成，不推断下架）'
                break
            res = advanced
        elapsed = round(time.time() - t0, 1)
        items_list = list(items.values())
        full_pass = bool(status == '完成' and end_reached and reliable_start and not gap_detected)
        summary = _finish_scan(db, shop, scan_id, items_list, status, stop_reason, screens,
                               unrecognized_total, end_reached, elapsed, resume_used, full_pass,
                               reliable_start=reliable_start, gap_detected=gap_detected)
        try:
            import skuv2
            if skuv2.has_v2(db):
                sid = skuv2.active_survey_id(db)
                if sid is not None:
                    summary['v2_ingest'] = skuv2.ingest_list_scan(db, sid, scan_id)
        except Exception as exc:
            summary['v2_ingest_error'] = f'{type(exc).__name__}: {str(exc)[:120]}'
        return summary
    except Exception as exc:
        elapsed = round(time.time() - t0, 1)
        now = core.now_iso()
        db.execute('''UPDATE list_scans SET finished=?, status=?, stop_reason=?, screens=?, elapsed_s=?,
                      resume_used=?, gap_detected=1 WHERE id=?''',
                   (now, '中断', str(exc)[:300], screens, elapsed, int(resume_used), scan_id))
        if res is not None:
            db.execute('''INSERT INTO scan_state(shop, scan_id, screens, last_text_sig, updated, note, status, anchor_json)
                          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(shop) DO UPDATE SET scan_id=excluded.scan_id,
                          screens=excluded.screens, last_text_sig=excluded.last_text_sig, updated=excluded.updated,
                          note=excluded.note, status=excluded.status, anchor_json=excluded.anchor_json''',
                       (shop['url'], scan_id, screens, realwalk.ocr_text_signature(res), now, shop['name'],
                        '可续接（中断）', json.dumps({'screen_anchor': _screen_anchor(res),
                                                    'last_text_sig': realwalk.ocr_text_signature(res)},
                                                   ensure_ascii=False)))
        db.commit()
        raise


def _finish_scan(db: sqlite3.Connection, shop: dict, scan_id: int, items_list: list[dict],
                 status: str, stop_reason: str, screens: int, unrecognized_total: int,
                 end_reached: bool, elapsed: float, resume_used: bool, full_pass: bool,
                 *, reliable_start: bool = True, gap_detected: bool = False) -> dict:
    now = core.now_iso()
    full_pass = bool(full_pass and status == '完成' and end_reached and reliable_start and not gap_detected)
    db.execute('''UPDATE list_scans SET finished=?, status=?, stop_reason=?, screens=?, cards_seen=?,
                  cards_unique=?, unrecognized=?, end_marker=?, elapsed_s=?, resume_used=?,
                  reliable_start=?, gap_detected=? WHERE id=?''',
               (now, status, stop_reason[:300], screens, sum(x.get('seen_count', 1) for x in items_list),
                len(items_list), unrecognized_total, int(end_reached), elapsed, int(resume_used),
                int(reliable_start), int(gap_detected), scan_id))
    prev_scan = db.execute('''SELECT MAX(id) FROM list_scans WHERE shop=? AND id<>? AND status='完成'
                              AND end_marker=1 AND COALESCE(reliable_start,1)=1
                              AND COALESCE(gap_detected,0)=0''',
                           (shop['url'], scan_id)).fetchone()[0]
    prev = {}
    if prev_scan:
        for row in db.execute('''SELECT list_key, title, price_cents, sales FROM list_snapshots
                                 WHERE shop=? AND scan_id=?''', (shop['url'], prev_scan)):
            prev[row[0]] = {'title': row[1], 'price_cents': row[2], 'sales': row[3] or ''}
    counts = {'新增': 0, '变化': 0, '未变化': 0, '疑似下架': 0}
    seen_keys = set()
    for it in items_list:
        key = it['list_key']
        seen_keys.add(key)
        old_row = db.execute('''SELECT price_cents, sales, title, first_scan, status_vs_prev FROM list_items
                                WHERE shop=? AND list_key=?''', (shop['url'], key)).fetchone()
        if prev_scan:
            p = prev.get(key)
            if p is None:
                status_vs, prev_price, prev_sales = '新增', None, ''
            else:
                prev_price, prev_sales = p.get('price_cents'), p.get('sales', '')
                if prev_price != it.get('price_cents') or (prev_sales or '') != (it.get('sales') or ''):
                    status_vs = '变化'
                else:
                    status_vs = '未变化'
        else:
            if old_row is None:
                status_vs, prev_price, prev_sales = '新增', None, ''
            else:
                prev_price, prev_sales = old_row[0], old_row[1] or ''
                status_vs = '变化' if (prev_price != it.get('price_cents') or prev_sales != (it.get('sales') or '')) else '未变化'
        raw_json = json.dumps(it.get('raw_evidence', {}) or {}, ensure_ascii=False)
        db.execute('''INSERT INTO list_snapshots(scan_id,shop,list_key,title,col,price_text,price_label,
                      price_cents,sales,extras,brand_state,seen_count,stamp,screen_no,raw_json)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(scan_id,list_key) DO NOTHING''',
                   (scan_id, shop['url'], key, it['title'], it.get('col', ''), it.get('price_text', ''),
                    it.get('price_label', ''), it.get('price_cents'), it.get('sales', ''),
                    json.dumps(it.get('extras', []), ensure_ascii=False), it.get('brand_state', ''),
                    it.get('seen_count', 1), now, screens, raw_json))
        total_seen = db.execute('SELECT COALESCE(SUM(seen_count),0) FROM list_snapshots WHERE shop=? AND list_key=?',
                                (shop['url'], key)).fetchone()[0] or it.get('seen_count', 1)
        if old_row is None:
            db.execute('''INSERT INTO list_items(shop, list_key, title, col, price_text, price_label, price_cents,
                          sales, extras, brand_state, brand_evidence, item_id, first_scan, last_scan, first_seen,
                          last_seen, status_vs_prev, prev_price_cents, prev_sales, missing_since_scan, seen_count)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (shop['url'], key, it['title'], it.get('col', ''), it.get('price_text', ''),
                        it.get('price_label', ''), it.get('price_cents'), it.get('sales', ''),
                        json.dumps(it.get('extras', []), ensure_ascii=False), it.get('brand_state', ''),
                        it.get('brand_evidence', ''), it.get('item_id', ''),
                        scan_id, scan_id, now, now, status_vs, prev_price, prev_sales,
                        None, total_seen))
        else:
            db.execute('''UPDATE list_items SET title=?, col=?, price_text=?, price_label=?, price_cents=?, sales=?,
                          extras=?, brand_state=?, brand_evidence=?, last_scan=?, last_seen=?, status_vs_prev=?,
                          prev_price_cents=?, prev_sales=?, missing_since_scan=NULL, seen_count=? WHERE shop=? AND list_key=?''',
                       (it['title'], it.get('col', ''), it.get('price_text', ''), it.get('price_label', ''),
                        it.get('price_cents'), it.get('sales', ''),
                        json.dumps(it.get('extras', []), ensure_ascii=False),
                        it.get('brand_state', ''), it.get('brand_evidence', ''), scan_id, now, status_vs,
                        prev_price, prev_sales, total_seen, shop['url'], key))
        counts[status_vs] = counts.get(status_vs, 0) + 1
    delisted = 0
    if full_pass and prev_scan:
        for key, pv in prev.items():
            if key in seen_keys:
                continue
            cur = db.execute('''UPDATE list_items SET status_vs_prev='疑似下架', missing_since_scan=?,
                                prev_price_cents=?, prev_sales=? WHERE shop=? AND list_key=? AND last_scan<>?''',
                             (scan_id, pv.get('price_cents'), pv.get('sales', ''), shop['url'], key, scan_id))
            if cur.rowcount:
                delisted += 1
        counts['疑似下架'] = delisted
    if status == '完成':
        db.execute("UPDATE scan_state SET status='已完成', updated=? WHERE shop=? AND scan_id=?",
                   (now, shop['url'], scan_id))
    db.commit()
    coverage = field_coverage(items_list)
    per100 = round(elapsed / len(items_list) * 100, 1) if items_list else None
    return {
        'scan_id': scan_id, 'shop': shop['name'], 'slot': shop.get('slot'), 'shop_url': shop['url'],
        'status': status, 'stop_reason': stop_reason, 'started': now, 'elapsed_s': elapsed,
        'screens': screens, 'cards_unique': len(items_list),
        'cards_seen_occurrences': sum(x.get('seen_count', 1) for x in items_list),
        'unrecognized_cards': unrecognized_total, 'end_marker': end_reached,
        'resume_used': resume_used, 'full_pass': full_pass,
        'reliable_start': reliable_start, 'gap_detected': gap_detected,
        'prev_completed_scan': prev_scan, 'incremental': counts,
        'per100_items_seconds': per100, 'coverage': coverage,
        'samples': _samples(items_list),
    }
