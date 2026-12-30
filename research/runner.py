"""有界采集编排：店铺身份确认 → 列表发现（检查点）→ L1 详情 → L2 代表性 SKU → 返回列表。

安全/恢复原则：
- 任一步遇 AccessBlocked：立即停止全部设备动作（不返回/不重试/不关面板），
  当前 run 记 blocked_verify，保存已有证据与断点，等待 Owner。
- 异常硬终止后 run 可能停在 running；下次启动先按心跳标 interrupted_unknown，
  不自动续跑；Owner 显式发起新 run 后才按检查点续接。
- 列表屏幕/卡片、L1 观察、SKU 组合逐条及时持久化；中断后不重复已完成组合/L1。
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import human
from ui import AccessBlocked, BLOCK_RE

from . import parsing, sku, util
from .device import (
    PAGE_ORDINARY_ACCOUNT_SELECTOR,
    PAGE_RELOGIN_AUTH,
    PAGE_SECURITY_VERIFY,
    PAGE_UNKNOWN,
    TAOBAO_PACKAGE,
    SafetyGate,
    classify_page,
    is_access_blocked,
    is_login_activity,
    is_verify_activity,
)
from .store import Store
from .timing import TimingRecorder


class ShopIdentityError(RuntimeError):
    """店铺身份无法确认或与配置冲突；必须暂停等 Owner。"""


class RunLockedError(RuntimeError):
    """已有活跃 run（单设备锁）。"""


class ReturnToListError(RuntimeError):
    """详情处理完成后有限安全导航仍无法回到店铺全部宝贝列表。"""


class GracefulStopRequested(Exception):
    """收到主动停止请求（stop 文件或 CLI 优雅停止信号），保存断点并正常退出。"""


def _ocr_joined(res) -> str:
    return ''.join(util.compact(ln.text) for ln in (getattr(res, 'lines', None) or []))


def _is_login_activity(short: str) -> bool:
    """淘宝账号选择/登录页：首次出现即立即停止全部设备动作，不做延迟轮询或重试。"""
    return is_login_activity(short)


def _ocr_texts(res) -> list[str]:
    return [str(ln.text) for ln in (getattr(res, 'lines', None) or []) if str(getattr(ln, 'text', '') or '').strip()]


def _same_title_anchor(a: str, b: str) -> bool:
    """判定两张列表卡归一化标题是否为同一商品的滚屏重叠锚点（参考 realwalk._same_title_anchor）。"""
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 6 and longer.startswith(shorter):
        return True
    # 明确包含不同数字型号/序号（且非单纯截断）时拒绝误判为重叠卡
    nums_a = re.findall(r'\d+', a)
    nums_b = re.findall(r'\d+', b)
    if nums_a and nums_b and nums_a != nums_b:
        return False
    return SequenceMatcher(None, a, b).ratio() >= 0.86


def _match_visited_overlap(card: dict, visited_anchors: list[dict]) -> dict | None:
    """同轮滚屏重叠卡匹配：仅与更早屏幕已访问过的卡片比对（同屏不同卡绝不跳过）。

    数据库实体身份仍严格以 item_id 为准；此处仅作同轮防复访点击跳过，不合并商品实体。
    """
    if not visited_anchors:
        return None
    card_screen = int(card.get('screen_no') or 0)
    card_norm = util.norm_label(card.get('title_raw', ''))
    if not card_norm:
        return None
    card_price = card.get('price_cents')
    for anchor in visited_anchors:
        if card_screen <= int(anchor.get('screen_no') or 0):
            continue
        anchor_price = anchor.get('price_cents')
        both_priced = card_price is not None and anchor_price is not None
        if both_priced and int(card_price) != int(anchor_price):
            continue
        a_norm = str(anchor.get('title_norm') or '')
        d_norm = str(anchor.get('detail_title_norm') or '')
        if both_priced:
            title_hit = _same_title_anchor(card_norm, a_norm) or (
                bool(d_norm) and len(card_norm) >= 6
                and _same_title_anchor(card_norm, d_norm[:len(card_norm) + 4])
            )
        else:
            # 缺少任一价格时收紧门槛，防止误跳过不同商品
            title_hit = (card_norm == a_norm) or (
                bool(a_norm) and SequenceMatcher(None, card_norm, a_norm).ratio() >= 0.92
            )
        if title_hit:
            return anchor
    return None


def _check_ocr_blocked(res, *, activity_short: str = 'ShopActivity',
                       package: str = TAOBAO_PACKAGE, is_list: bool = False) -> dict[str, Any]:
    texts = _ocr_texts(res)
    cls = classify_page(activity_short, package=package, texts=texts, is_list=is_list)
    if cls['category'] in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
        raise AccessBlocked(f"{cls['category']}:{cls['reason']}")
    if cls['category'] == PAGE_ORDINARY_ACCOUNT_SELECTOR:
        return cls
    m = BLOCK_RE.search(_ocr_joined(res))
    if m:
        raise AccessBlocked(m.group(0))
    return cls


class Runner:
    def __init__(self, store: Store, evidence, device, *, clock: Callable[[], float] = util.monotonic,
                 now_fn: Callable[[], str] = util.now_iso, sleep_fn: Callable[[float], None] = time.sleep,
                 stale_after_seconds: float = 180.0, allow_cart_fallback: bool = False,
                 legacy_list_capture: bool = False,
                 stop_file: str | Path | None = None,
                 notice_file: str | Path | None = None,
                 target_account_label: str | None = None,
                 item_interval_seconds: float = 0.0,
                 entry: str = 'auto', sort: str = 'default'):
        self.store = store
        self.evidence = evidence
        self.gate = (device if isinstance(device, SafetyGate)
                     else SafetyGate(device, target_account_label=target_account_label))
        if entry not in ('auto', 'followed'):
            raise ValueError('entry 仅支持 auto/followed')
        if sort not in ('default', 'sales'):
            raise ValueError('sort 仅支持 default/sales')
        self.entry = entry
        self.sort = sort
        self.clock = clock
        self.now_fn = now_fn
        self.sleep = sleep_fn
        self.stale_after_seconds = float(stale_after_seconds)
        if float(item_interval_seconds) < 0:
            raise ValueError('item_interval_seconds 不能为负数')
        self.item_interval_seconds = float(item_interval_seconds)
        # “加入购物车”仅作为 Owner 已确认的无写入兜底：默认关闭，需显式开启
        self.allow_cart_fallback = bool(allow_cart_fallback)
        # L1 列表扫描对照/基线：True=旧式全屏 screencap -p OCR 路径；False=快速原始帧 gzip+裁剪路径
        self.legacy_list_capture = bool(legacy_list_capture)
        self.stop_file = Path(stop_file) if stop_file else None
        if notice_file:
            self.notice_file: Path | None = Path(notice_file)
        elif store.path and str(store.path) != ':memory:':
            self.notice_file = Path(store.path).resolve().parent / 'operator_notice.json'
        else:
            self.notice_file = None
        self._external_stop_flag = False

    def request_stop(self) -> None:
        self._external_stop_flag = True

    def _check_stop_requested(self) -> None:
        if self._external_stop_flag:
            raise GracefulStopRequested('收到主动停止信号')
        if self.stop_file and self.stop_file.exists():
            raise GracefulStopRequested(f'检测到停止标记文件：{self.stop_file.name}')

    def _clear_stop_file(self) -> None:
        if self.stop_file and self.stop_file.exists():
            try:
                self.stop_file.unlink()
            except OSError:
                pass

    def _wait_item_interval(self, ctx: dict, timing: TimingRecorder, deadline: float) -> None:
        """相邻两件商品详情访问之间的固定可选等待（确定性、无随机化、响应优雅停止与时限）。"""
        total = float(self.item_interval_seconds)
        if total <= 0.0 or int(ctx.get('products_processed', 0)) <= 0:
            return
        self._check_stop_requested()
        if self.clock() >= deadline:
            return
        waited = 0.0
        with timing.phase('page_wait', 'configured item interval'):
            while waited < total:
                self._check_stop_requested()
                if self.clock() >= deadline:
                    break
                step = min(0.5, total - waited)
                self.sleep(step)
                waited += step
        timing.counter('item_interval_waits')

    def _check_page(self, ctx: dict, info: dict | None, *, texts: list[str] | tuple[str, ...] = (),
                    is_list: bool = False,
                    allow_nav_activities: bool = False) -> tuple[dict, bool]:
        """实时页面检查点：统一走 classify_page() 与普通账号选择门禁。返回 (当前 info, 是否已处理普通账号选择)。"""
        info_dict = dict(info) if isinstance(info, dict) else {'package': '', 'short': ''}
        short = str(info_dict.get('short') or '').strip()
        pkg = str(info_dict.get('package') or '').strip()
        last_ctx = ctx.setdefault('last_context', {})
        last_ctx['activity_short'] = short
        last_ctx['package'] = pkg
        text_list = [str(t or '').strip() for t in (texts or ()) if str(t or '').strip()]
        cls = classify_page(short, package=pkg, texts=text_list, is_list=is_list,
                            allow_nav_activities=allow_nav_activities)
        cat = cls['category']
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            reason = f"{cat}:{cls['reason']}"
            self.gate.mark_blocked(reason, category=cat)
            raise AccessBlocked(reason)
        if cat == PAGE_ORDINARY_ACCOUNT_SELECTOR or (
            cat == PAGE_UNKNOWN and not text_list
            and self.gate.is_account_switch_activity(short, pkg)
        ):
            sel = self.gate.handle_ordinary_account_selector(info_dict, texts=text_list)
            after_info = sel.get('after_info') if isinstance(sel, dict) else None
            if not isinstance(after_info, dict):
                after_info = self.gate.act_info()
            last_ctx['activity_short'] = str(after_info.get('short') or '').strip()
            last_ctx['package'] = str(after_info.get('package') or '').strip()
            try:
                self.store.record_run_event(
                    ctx['run_id'], 'ordinary_account_select',
                    unit_key=f"run:{ctx['run_id']}", outcome='selected',
                    reason_code=PAGE_ORDINARY_ACCOUNT_SELECTOR,
                    detail=f"from={short} to={last_ctx['activity_short']}",
                    now=self.now_fn())
            except Exception:
                pass
            return after_info, True
        if cat == PAGE_UNKNOWN:
            reason = f"{PAGE_UNKNOWN}:{cls['reason']}"
            self.gate.mark_blocked(reason, category=PAGE_UNKNOWN)
            raise AccessBlocked(reason)
        return info_dict, False

    def _check_ocr_page(self, ctx: dict, res, *, info: dict | None = None,
                        is_list: bool = False,
                        allow_nav_activities: bool = False) -> tuple[dict | None, bool]:
        """OCR 实时页面检查点：阻断文案零额外设备调用直接拦停；强正面普通账号选择器触发门禁。"""
        texts = _ocr_texts(res)
        last_ctx = ctx.get('last_context') or {}
        if isinstance(info, dict):
            short = str(info.get('short') or '').strip()
            pkg = str(info.get('package') or '').strip()
        else:
            short = str(last_ctx.get('activity_short') or 'ShopActivity').strip()
            pkg = str(last_ctx.get('package') or TAOBAO_PACKAGE).strip()
        cls = classify_page(short, package=pkg, texts=texts, is_list=is_list,
                            allow_nav_activities=allow_nav_activities)
        cat = cls['category']
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            reason = f"{cat}:{cls['reason']}"
            self.gate.mark_blocked(reason, category=cat)
            raise AccessBlocked(reason)
        if cat == PAGE_ORDINARY_ACCOUNT_SELECTOR:
            cur_info = info if isinstance(info, dict) else self.gate.act_info()
            return self._check_page(ctx, cur_info, texts=texts, is_list=is_list,
                                    allow_nav_activities=allow_nav_activities)
        if isinstance(info, dict) and cat == PAGE_UNKNOWN:
            return self._check_page(ctx, info, texts=texts, is_list=is_list,
                                    allow_nav_activities=allow_nav_activities)
        m = BLOCK_RE.search(_ocr_joined(res))
        if m:
            reason = m.group(0)
            self.gate.mark_blocked(reason, category=self.gate.infer_block_category(reason, short))
            raise AccessBlocked(reason)
        return info, False

    def _write_operator_notice(self, *, needs_human_action: bool, page_category: str,
                               stop_code: str, stop_detail: str, shop: dict,
                               run_id: int, scan_id: int | None,
                               anchor: dict | None = None,
                               verification_queue: dict | None = None) -> None:
        if not self.notice_file:
            return
        payload = {
            'schema': 'ecom-operator-notice/1',
            'updated_at': self.now_fn(),
            'needs_human_action': bool(needs_human_action),
            'page_category': page_category,
            'stop_code': stop_code,
            'stop_detail': str(stop_detail or '')[:500],
            'run_id': run_id,
            'scan_id': scan_id,
            'shop': {
                'slot': shop.get('slot'), 'name': shop.get('name', ''),
                'shop_id': shop.get('shop_id', ''), 'seller_id': shop.get('seller_id', ''),
            },
            'anchor': anchor or {},
            'verification_queue': verification_queue or {},
            'action_required': (
                '请由 Owner 在手机上正常完成淘宝认证/验证并确认回到正常店铺页面，'
                '确认无其他进程占用后再显式启动新的断点续扫命令；程序不会自动登录或绕过验证。'
                if needs_human_action else '无需人工认证；如需继续可显式启动断点续扫。'
            ),
        }
        try:
            self.notice_file.parent.mkdir(parents=True, exist_ok=True)
            self.notice_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            pass

    # ------------------------------------------------------------------ 公共入口
    def run(self, campaign_id: int, slot: int, *, max_products: int = 20,
            max_seconds: float = 900.0, mode: str = 'l1_l2', resume: bool = True,
            stale_after_seconds: float | None = None,
            direct_items: list[str] | None = None,
            max_screens: int = 200) -> dict[str, Any]:
        campaign = self.store.get_campaign(campaign_id)
        if not campaign:
            raise ValueError(f'campaign 不存在：{campaign_id}')
        shop = self.store.get_shop(slot)
        if not shop:
            raise ValueError(f'店铺槽位 {slot} 未配置：请先 add-shop')
        direct_items = [str(x).strip() for x in (direct_items or []) if str(x).strip()]
        if direct_items:
            for it in direct_items:
                if not re.fullmatch(r'\d{5,24}', it):
                    raise ValueError(f'定向商品 ID 非法：{it!r}（仅支持数字商品 ID）')
            max_products = min(int(max_products), len(direct_items)) if max_products else len(direct_items)
        threshold = self.stale_after_seconds if stale_after_seconds is None else float(stale_after_seconds)
        now = self.now_fn()
        marked = self.store.mark_stale_runs(now, threshold_seconds=threshold)
        running = self.store.list_running_runs()
        if running:
            ids = ','.join(str(r['id']) for r in running)
            raise RunLockedError(f'已有活跃运行 run={ids}（单设备锁）；如为陈旧运行请等待心跳超时后重试')
        wall_start = self.clock()
        stats_start = self._metrics_snapshot()
        run_id = self.store.create_run(
            campaign_id, shop['id'], mode=mode, max_products=max_products,
            max_seconds=max_seconds, pid=os.getpid(), now=now)
        timing = TimingRecorder(self.store, run_id, clock=self.clock, now_fn=self.now_fn,
                                unit_key=f'run:{run_id}')
        ctx: dict[str, Any] = {
            'run_id': run_id, 'campaign_id': campaign_id, 'campaign': campaign, 'shop': shop,
            'timing': timing, 'products_processed': 0, 'consecutive_detail_failures': 0,
            'scan_id': None, 'l1_complete': False, 'l1_status': 'not_started',
            'items_processed': [], 'marked_stale_before': marked, 'blocked': False,
            'last_context': {}, 'anchor_verified': False, 'last_anchor': {},
        }
        summary: dict[str, Any] = {
            'run_id': run_id, 'campaign_id': campaign_id, 'shop': shop['name'],
            'mode': mode, 'status': 'running', 'stop_code': '', 'stop_detail': '',
            'marked_stale_runs': marked, 'entry_mode': self.entry,
            'sort_mode': 'default',
        }
        try:
            # 离线恢复（无设备动作）：若上次中断留下“观察/实体已确证但卡片未关联”，
            # 先用持久证据唯一匹配闭环，不重复观察、不跨店、不误绑定。
            reconciled = self.store.reconcile_pending_links(
                shop_id=shop['id'], campaign_id=campaign_id, now=now)
            summary['reconciled_links'] = reconciled
            for item in reconciled.get('linked') or []:
                self.store.record_run_event(
                    run_id, 'reconcile_link', unit_key=f"card:{item.get('card_id')}",
                    outcome='recovered', reason_code='persisted_evidence_unique',
                    detail=f"product_id={item.get('product_id')} evidence_id={item.get('evidence_id')}",
                    now=self.now_fn())
            preflight_info = self.gate.preflight_check(
                allow_nav_activities=(self.entry == 'followed'))
            preflight_ocr = self.gate.consume_preflight_ocr()
            preflight_info, handled_pre_sel = self._check_page(
                ctx, preflight_info, allow_nav_activities=(self.entry == 'followed'))
            if handled_pre_sel:
                preflight_ocr = None
            ctx['preflight_info'] = preflight_info
            ctx['preflight_ocr'] = preflight_ocr
            if mode == 'l1_list':
                result = self._run_list_impl(
                    ctx, max_screens=max_screens, max_seconds=max_seconds,
                    resume=resume, timing=timing)
            elif direct_items:
                result = self._run_direct_impl(
                    ctx, direct_items, max_products=max_products, max_seconds=max_seconds,
                    mode=mode, timing=timing)
            else:
                result = self._run_impl(ctx, max_products=max_products, max_seconds=max_seconds,
                                        mode=mode, resume=resume, timing=timing)
            wall_ms = max(0, int((self.clock() - wall_start) * 1000))
            status = result['status']
            summary.update(result)
            summary['status'] = status
            summary['run_status'] = status
            summary['entry_mode'] = self.entry
            summary['sort_mode'] = ctx.get('sort_mode', 'default')
            summary['scan_id'] = ctx.get('scan_id')
            summary['items'] = ctx.get('items_processed', [])
            summary['product_timings'] = ctx.get('product_timings', [])
            summary['l2'] = ctx.get('l2_summaries', [])
            summary['l1_complete'] = ctx.get('l1_complete', False)
            summary['l1_status'] = ctx.get('l1_status', 'not_started')
            summary['wall_ms'] = wall_ms
            summary['counters'] = self.store.get_counters(run_id)
            summary['device_stats'] = self._metrics_diff(stats_start)
            summary['timing'] = self.store.timing_summary(run_id)
            summary['timing_sum_ms'] = sum(summary['timing'].values())
            summary.update(self._scan_summaries(ctx))
            if status == 'completed_slice':
                self.store.finish_run(run_id, 'completed_slice', stop_code=result.get('stop_code', ''),
                                      stop_detail=result.get('stop_detail', ''), wall_ms=wall_ms,
                                      summary=summary, now=self.now_fn())
            else:
                self.store.finish_run(run_id, 'paused_owner', stop_code=result.get('stop_code', ''),
                                      stop_detail=result.get('stop_detail', ''), wall_ms=wall_ms,
                                      summary=summary, now=self.now_fn())
            self._write_operator_notice(
                needs_human_action=False, page_category='normal_list',
                stop_code=result.get('stop_code', ''), stop_detail=result.get('stop_detail', ''),
                shop=ctx['shop'], run_id=run_id, scan_id=ctx.get('scan_id'),
                anchor=ctx.get('last_anchor'), verification_queue=summary.get('verification_queue'))
            return summary
        except GracefulStopRequested as exc:
            wall_ms = max(0, int((self.clock() - wall_start) * 1000))
            scan_id = ctx.get('scan_id')
            anchor = ctx.get('last_anchor') or {}
            if scan_id:
                try:
                    scan_row = self.store.get_list_scan(int(scan_id))
                    if scan_row and not scan_row.get('finished_at'):
                        if not anchor:
                            anchor = json.loads(scan_row.get('anchor_json') or '{}')
                        self.store.finish_list_scan(
                            int(scan_id), 'paused_owner', end_marker=bool(scan_row.get('end_marker')),
                            gap_detected=True, wall_ms=wall_ms,
                            stop_reason=f'主动停止（{exc}），已保存断点可续扫', anchor=anchor,
                            now=self.now_fn())
                except Exception:
                    pass
            self._clear_stop_file()
            self.store.record_run_event(
                run_id, 'owner_stop', outcome='paused_owner', reason_code='owner_stop',
                detail=str(exc)[:300], now=self.now_fn())
            summary.update({
                'status': 'paused_owner', 'run_status': 'paused_owner', 'stop_code': 'owner_stop',
                'stop_detail': str(exc)[:500], 'wall_ms': wall_ms,
                'entry_mode': self.entry, 'sort_mode': ctx.get('sort_mode', 'default'),
                'scan_id': scan_id, 'scan_status': 'paused_owner' if scan_id else '',
                'items': ctx.get('items_processed', []),
                'product_timings': ctx.get('product_timings', []),
                'l2': ctx.get('l2_summaries', []),
                'counters': self.store.get_counters(run_id),
                'device_stats': self._metrics_diff(stats_start),
                'timing': self.store.timing_summary(run_id),
            })
            summary['timing_sum_ms'] = sum(summary['timing'].values())
            summary.update(self._scan_summaries(ctx))
            self.store.finish_run(run_id, 'paused_owner', stop_code='owner_stop',
                                  stop_detail=str(exc)[:500], wall_ms=wall_ms,
                                  summary=summary, now=self.now_fn())
            self._write_operator_notice(
                needs_human_action=False, page_category='normal_list',
                stop_code='owner_stop', stop_detail=str(exc),
                shop=ctx['shop'], run_id=run_id, scan_id=scan_id,
                anchor=anchor, verification_queue=summary.get('verification_queue'))
            return summary
        except AccessBlocked as exc:
            if isinstance(self.gate.last_info, dict):
                act_short = str(self.gate.last_info.get('short') or '')
            else:
                act_short = str(ctx.get('last_context', {}).get('activity_short') or '')
            page_cat = self.gate.block_category or self.gate.infer_block_category(str(exc), act_short)
            self.gate.mark_blocked(str(exc), category=page_cat)
            # 阻断后零设备调用：只写数据库证据/断点/通知状态
            wall_ms = max(0, int((self.clock() - wall_start) * 1000))
            self.store.increment_counter(run_id, 'blocked_verify', 1)
            ctx['blocked'] = True
            scan_id = ctx.get('scan_id')
            anchor = ctx.get('last_anchor') or {}
            actual_scan_status = ''
            if scan_id:
                try:
                    scan_row = self.store.get_list_scan(int(scan_id))
                    if scan_row and not scan_row.get('finished_at'):
                        if not anchor:
                            anchor = json.loads(scan_row.get('anchor_json') or '{}')
                        self.store.update_scan_anchor(
                            int(scan_id), anchor=anchor,
                            stop_reason=f'{page_cat}：{str(exc)[:220]}')
                    if scan_row:
                        actual_scan_status = str(scan_row.get('status') or '')
                except Exception:
                    pass
            db_errors: list[str] = []
            try:
                ev_id = self.evidence.record_json(
                    'blocked_page',
                    {'reason': str(exc)[:300],
                     'page_category': page_cat,
                     'activity_short': act_short,
                     'shop_id': ctx['shop'].get('shop_id', ''),
                     'seller_id': ctx['shop'].get('seller_id', ''),
                     'scan_id': scan_id,
                     'anchor': anchor,
                     'note': '检测到登录/安全验证/访问限制后立即停止设备操作；未保存账号或整屏敏感信息'},
                    source='safety_gate', campaign_id=campaign_id, run_id=run_id,
                    shop_id=shop['id'], product_id=None, note='安全验证/访问受限暂停证据')
                summary['blocked_evidence_id'] = ev_id
            except Exception as db_exc:
                # 不静默吞掉数据库写入异常：记录并继续尽力结算运行状态，最后显式报错
                db_errors.append(f"blocked evidence: {type(db_exc).__name__}: {db_exc}")
                summary['blocked_evidence_error'] = db_errors[-1]
            self.store.record_run_event(run_id, 'blocked_verify', outcome='stopped',
                                        reason_code=page_cat or 'access_blocked',
                                        detail=str(exc)[:300], now=self.now_fn())
            summary.update({
                'status': 'blocked_verify', 'run_status': 'blocked_verify',
                'stop_code': 'access_blocked',
                'page_category': page_cat,
                'stop_detail': str(exc)[:500], 'wall_ms': wall_ms,
                'entry_mode': self.entry, 'sort_mode': ctx.get('sort_mode', 'default'),
                'scan_id': scan_id,
                'scan_status': actual_scan_status,
                'needs_human_action': True,
                'items': ctx.get('items_processed', []),
                'product_timings': ctx.get('product_timings', []),
                'counters': self.store.get_counters(run_id),
                'device_stats': self._metrics_diff(stats_start),
                'timing': self.store.timing_summary(run_id),
                'blocked_evidence_id': summary.get('blocked_evidence_id'),
            })
            summary['timing_sum_ms'] = sum(summary['timing'].values())
            summary.update(self._scan_summaries(ctx))
            self.store.finish_run(run_id, 'blocked_verify', stop_code='access_blocked',
                                  stop_detail=str(exc)[:500], wall_ms=wall_ms,
                                  summary=summary, now=self.now_fn())
            self._write_operator_notice(
                needs_human_action=True, page_category=page_cat,
                stop_code='access_blocked', stop_detail=str(exc),
                shop=ctx['shop'], run_id=run_id, scan_id=scan_id,
                anchor=anchor, verification_queue=summary.get('verification_queue'))
            if db_errors:
                raise RuntimeError('阻断状态证据落库失败：' + '；'.join(db_errors))
            return summary
        except ShopIdentityError as exc:
            wall_ms = max(0, int((self.clock() - wall_start) * 1000))
            self.store.record_run_event(run_id, 'shop_identity_failed', outcome='paused',
                                        reason_code='shop_identity', detail=str(exc)[:300],
                                        now=self.now_fn())
            summary.update({'status': 'paused_owner', 'run_status': 'paused_owner',
                            'stop_code': 'shop_identity',
                            'stop_detail': str(exc)[:500], 'wall_ms': wall_ms,
                            'entry_mode': self.entry, 'sort_mode': ctx.get('sort_mode', 'default'),
                            'counters': self.store.get_counters(run_id),
                            'device_stats': self._metrics_diff(stats_start),
                            'timing': self.store.timing_summary(run_id)})
            summary.update(self._scan_summaries(ctx))
            self.store.finish_run(run_id, 'paused_owner', stop_code='shop_identity',
                                  stop_detail=str(exc)[:500], wall_ms=wall_ms,
                                  summary=summary, now=self.now_fn())
            return summary
        except ReturnToListError as exc:
            self._settle_error(run_id=run_id, ctx=ctx, summary=summary, exc=exc,
                               stats_start=stats_start, wall_start=wall_start,
                               stop_code='return_to_list_failed', event_kind='navigation_error')
            return summary
        except Exception as exc:
            self._settle_error(run_id=run_id, ctx=ctx, summary=summary, exc=exc,
                               stats_start=stats_start, wall_start=wall_start,
                               stop_code='unexpected_error', event_kind='run_error')
            return summary
        finally:
            pass

    def _scan_summaries(self, ctx: dict) -> dict[str, Any]:
        scan_id = ctx.get('scan_id')
        if not scan_id:
            return {}
        try:
            return {
                'completion': self.store.scan_completion_summary(int(scan_id)),
                'verification_queue': self.store.verification_queue_summary(scan_id=int(scan_id)),
            }
        except Exception:
            return {}

    def _settle_error(self, *, run_id: int, ctx: dict, summary: dict, exc: BaseException,
                      stats_start: dict, wall_start: float, stop_code: str,
                      event_kind: str) -> None:
        """异常终态结算：绝不残留 running；已提交的卡/实体/观察保持原子一致。"""
        wall_ms = max(0, int((self.clock() - wall_start) * 1000))
        detail = f'{type(exc).__name__}: {exc}'
        try:
            self.store.record_run_event(
                run_id, event_kind, outcome='blocked_error', reason_code=stop_code,
                detail=detail[:300], now=self.now_fn())
        except Exception:
            pass
        scan_id = ctx.get('scan_id')
        scan_status = ''
        if scan_id:
            try:
                scan_row = self.store.get_list_scan(int(scan_id))
                if scan_row and not scan_row.get('finished_at'):
                    anchor = ctx.get('last_anchor') or json.loads(scan_row.get('anchor_json') or '{}')
                    self.store.finish_list_scan(
                        int(scan_id), 'paused_owner', end_marker=bool(scan_row.get('end_marker')),
                        gap_detected=True, wall_ms=wall_ms,
                        stop_reason=f'异常终止（{stop_code}），保留断点可续扫', anchor=anchor,
                        now=self.now_fn())
                    scan_status = 'paused_owner'
                elif scan_row:
                    scan_status = str(scan_row.get('status') or '')
            except Exception:
                pass
        summary.update({
            'status': 'blocked_error', 'run_status': 'blocked_error', 'stop_code': stop_code,
            'stop_detail': detail[:500], 'wall_ms': wall_ms,
            'entry_mode': self.entry, 'sort_mode': ctx.get('sort_mode', 'default'),
            'scan_id': scan_id, 'scan_status': scan_status,
            'l1_complete': False, 'l1_status': 'blocked_error',
            'items': ctx.get('items_processed', []),
            'product_timings': ctx.get('product_timings', []),
            'l2': ctx.get('l2_summaries', []),
            'counters': self.store.get_counters(run_id),
            'device_stats': self._metrics_diff(stats_start),
            'timing': self.store.timing_summary(run_id),
        })
        summary['timing_sum_ms'] = sum(summary['timing'].values())
        summary.update(self._scan_summaries(ctx))
        self.store.finish_run(run_id, 'blocked_error', stop_code=stop_code,
                              stop_detail=detail[:500], wall_ms=wall_ms,
                              summary=summary, now=self.now_fn())

    # ------------------------------------------------------------------ 指标快照
    @staticmethod
    def _metrics_snapshot() -> dict:
        import ocr as ocr_mod
        return {'ocr': ocr_mod.stats_snapshot()}

    def _metrics_diff(self, start: dict) -> dict:
        import ocr as ocr_mod
        dev = getattr(self.gate.device, 'counters', None) or {}
        out: dict[str, Any] = {'device': {k: int(v) for k, v in dev.items()}}
        cur = ocr_mod.stats_snapshot()
        prev = (start or {}).get('ocr') or {}
        out['ocr'] = {
            'recognize_calls': int(cur.get('recognize_calls', 0) - prev.get('recognize_calls', 0)),
            'recognize_ms': round(float(cur.get('recognize_ms', 0.0) - prev.get('recognize_ms', 0.0)), 1),
        }
        return out

    def _wait_short_activity(self, expected, tries: int = 8):
        info = self.gate.act_info()
        for _ in range(max(0, tries)):
            if info.get('short', '') in expected:
                return info
            self.sleep(0.15)
            info = self.gate.act_info()
        return info

    def _wait_detail_activity(self, ctx: dict | None = None, tries: int = 12, interval: float = 0.25):
        """点击列表卡/直连后只读等待详情页出现（不点击、不返回）。

        严格安全边界：首次检测到任何安全验证页、登录页或未知页即刻经 classify_page()
        抛出 AccessBlocked 并锁死 SafetyGate，后续零设备动作。
        SCALE>0 时先等待页面切换动画自然过渡（0.6–0.9s），避免 0ms 即密轮询 dumpsys。
        """
        if human.scale() > 0:
            human.pause(0.6, 0.9)
        info = self.gate.act_info()
        shop_ticks = 0
        for i in range(max(1, int(tries))):
            if ctx is not None:
                info, _ = self._check_page(ctx, info)
            else:
                self.gate.check_activity_info(info, allow_selector_activity=False)
            short = info.get('short', '')
            if short == 'TTDetailActivity':
                return info
            if short == 'ShopActivity':
                shop_ticks += 1
                if shop_ticks >= 8:
                    return info
            else:
                return info
            if i == int(tries) - 1:
                break
            self.sleep(interval)
            info = self.gate.act_info()
        return info

    # ------------------------------------------------------------------ 实现
    def _run_impl(self, ctx: dict, *, max_products: int, max_seconds: float, mode: str,
                  resume: bool, timing: TimingRecorder) -> dict[str, Any]:
        store = self.store
        gate = self.gate
        campaign_id = ctx['campaign_id']
        run_id = ctx['run_id']
        shop = ctx['shop']
        deadline = self.clock() + float(max_seconds)
        seen_safe = 0

        def check_limits() -> bool:
            return (ctx['products_processed'] >= int(max_products)
                    or self.clock() >= deadline)

        def check_safe_info(info: dict, *, texts: list[str] | tuple[str, ...] = (),
                            is_list: bool = False) -> dict:
            checked, _ = self._check_page(ctx, info, texts=texts, is_list=is_list)
            return checked

        # 1) 尝试原地续扫或重新定位店铺
        scan = store.get_resumable_scan(shop['id']) if resume else None
        resumed_in_place = False
        res = None
        last_screen_info: dict | None = None
        preflight_info = ctx.get('preflight_info')
        preflight_ocr = ctx.pop('preflight_ocr', None)
        if scan:
            try:
                info = (check_safe_info(preflight_info, is_list=True)
                        if isinstance(preflight_info, dict) and preflight_info.get('short')
                        else check_safe_info(gate.act_info(), is_list=True))
                if info.get('short') == 'ShopActivity':
                    if preflight_ocr is not None:
                        cand = preflight_ocr
                        preflight_ocr = None
                    else:
                        cand = self._list_capture(timing)
                    info_after, handled_sel = self._check_ocr_page(ctx, cand, info=info, is_list=True)
                    if handled_sel:
                        info = info_after or check_safe_info(gate.act_info(), is_list=True)
                        cand = self._list_capture(timing)
                        self._check_ocr_page(ctx, cand, info=info, is_list=True)
                    anchor = json.loads(scan.get('anchor_json') or '{}')
                    matched, match_kind = parsing.list_anchor_matches(anchor, cand.lines, shop)
                    if (matched and parsing.is_list_ocr(cand.lines)
                            and self._shop_context_matches(info, cand, shop)):
                        resumed_in_place = True
                        res = cand
                        last_screen_info = info
                        ctx['scan_id'] = int(scan['id'])
                        ctx['anchor_verified'] = True
                        ctx['resumed_scan_id'] = int(scan['id'])
                        ctx['last_anchor'] = anchor
                        store.update_scan_resume(scan['id'], run_id=run_id, status='in_progress')
                        timing.counter('scan_resumed_in_place')
                        store.record_run_event(run_id, 'scan_resume', unit_key=f"scan:{scan['id']}",
                                               outcome='in_place', reason_code=match_kind,
                                               now=self.now_fn())
                    else:
                        # 保留当前只读 OCR 给下方“复用当前可信目标店铺”判定，避免重复截屏
                        preflight_ocr = cand
                        preflight_info = info
            except AccessBlocked:
                raise
            except Exception:
                resumed_in_place = False
        if not resumed_in_place:
            ctx['anchor_verified'] = False
            ctx['resumed_scan_id'] = None
            ctx['last_anchor'] = {}
            # 2) 仅在新扫描（非断点失效后的重扫）时复用当前可信目标店铺/列表；
            # 若已有旧扫描但锚点失效（说明当前可能停在列表中间某屏），必须通过正常导航回到店铺顶部重扫，防止漏采前屏。
            reused = (self._try_reuse_current_shop(
                ctx, shop, timing, campaign_id, run_id,
                preflight_info=preflight_info, preflight_ocr=preflight_ocr)
                if (scan is None and self.entry != 'followed') else None)
            if reused is not None:
                shop, reused_res, reused_info, is_list_ready = reused
                ctx['shop'] = shop
                if check_limits_wall_only(self.clock(), deadline):
                    return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                            'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                if is_list_ready:
                    res = reused_res
                    last_screen_info = reused_info
                else:
                    res = self._enter_all_items(ctx, shop, timing, initial_res=reused_res,
                                                initial_info=reused_info)
                    last_screen_info = ctx.pop('_last_list_info', None)
            else:
                # 正常导航打开店铺并核对身份与店铺页 ID/卖家 ID；followed 强制从关注店铺进店，绝不回退 start_url
                if self.entry == 'followed':
                    shop = self._open_shop_via_followed(ctx, shop, timing)
                    ctx['shop'] = shop
                    if check_limits_wall_only(self.clock(), deadline):
                        return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                                'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                    res = self._enter_all_items(ctx, shop, timing,
                                                initial_res=ctx.pop('_last_shop_ocr', None),
                                                initial_info=ctx.pop('_last_shop_info', None))
                    last_screen_info = ctx.pop('_last_list_info', None)
                else:
                    with timing.phase('navigation', 'open shop url'):
                        gate.start_url(shop['url'])
                    self.sleep(0.05)
                    shop = self._verify_shop(ctx, shop, timing, campaign_id, run_id)
                    ctx['shop'] = shop
                    if check_limits_wall_only(self.clock(), deadline):
                        return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                                'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                    res = self._enter_all_items(ctx, shop, timing,
                                                initial_res=ctx.pop('_last_shop_ocr', None),
                                                initial_info=ctx.pop('_last_shop_info', None))
                    last_screen_info = ctx.pop('_last_list_info', None)
                if self.sort == 'sales':
                    res = self._apply_sales_sort(ctx, shop, timing, res)
            old_scan_id = int(scan['id']) if scan else None
            if scan:
                store.finish_list_scan(
                    scan['id'], 'rescan_replaced', end_marker=bool(scan.get('end_marker')),
                    gap_detected=True, wall_ms=int(scan.get('wall_ms') or 0),
                    stop_reason='中断后重扫定位替代；旧快照保留', now=self.now_fn())
            scan_id = store.create_list_scan(
                campaign_id, run_id, shop['id'], resumed_from_scan_id=old_scan_id,
                rescan=bool(scan), now=self.now_fn())
            ctx['scan_id'] = scan_id
            scan = store.get_list_scan(scan_id)
            store.record_run_event(run_id, 'list_scan_start', unit_key=f'scan:{scan_id}',
                                   outcome='rescan' if old_scan_id else 'fresh',
                                   reason_code='rescan_after_interrupt' if old_scan_id else '',
                                   now=self.now_fn())
        scan_id = int(ctx['scan_id'])
        scan = store.get_list_scan(scan_id)
        scan_started = self.clock()
        screen_no = int(scan['screens'] or 0)
        current_screen_persisted = resumed_in_place
        end_marker = False
        visited_card_anchors: list[dict] = ctx.setdefault('visited_card_anchors', [])
        current_shop_info: dict | None = last_screen_info

        # 3) 列表逐屏循环
        while True:
            self._check_stop_requested()
            if not current_screen_persisted:
                if res is None:
                    res = self._list_capture(timing)
                    last_screen_info = None
                _, handled_sel = self._check_ocr_page(ctx, res, info=last_screen_info, is_list=True)
                if handled_sel:
                    res = self._list_capture(timing)
                    last_screen_info = None
                    self._check_ocr_page(ctx, res, is_list=True)
                raw_info = last_screen_info if last_screen_info is not None else gate.act_info()
                last_screen_info = None
                info = check_safe_info(raw_info, texts=_ocr_texts(res), is_list=True)
                current_shop_info = info
                if info.get('short') == 'TTDetailActivity':
                    raise RuntimeError('列表扫描时意外处于详情页')
                # 先写原始 OCR 证据并提交，再解析
                with timing.phase('db_commit', 'list screen raw evidence'):
                    raw_lines = [{'text': ln.text, 'compact': util.compact(ln.text),
                                  'x': ln.x, 'y': ln.y, 'w': ln.w, 'h': ln.h}
                                 for ln in res.lines]
                    screen_ev = self.evidence.record_json(
                        'list_ocr_screen',
                        {'screen_text_lines': raw_lines[:400], 'width': getattr(res, 'width', 0),
                         'height': getattr(res, 'height', 0),
                         'note': '列表双列自绘卡 OCR 原文；标题可能被页面截断，仅作发现线索'},
                        source='list_ocr', campaign_id=campaign_id, run_id=run_id,
                        shop_id=shop['id'], note='列表屏 OCR 原始证据')
                screen_no += 1
                with timing.phase('ocr_extract', 'extract list cards'):
                    cards_parsed, unrecognized = parsing.extract_list_cards(
                        res.lines, shop, screen_no=screen_no)
                    end_marker = parsing.list_end_marker(res.lines)
                with timing.phase('db_commit', 'persist list screen'):
                    rec = store.record_list_screen(
                        scan_id, screen_no=screen_no,
                        signature=parsing.list_signature(res.lines), cards=cards_parsed,
                        end_marker=end_marker, evidence_id=screen_ev,
                        unrecognized=unrecognized, now=self.now_fn())
                timing.counter('list_screen_persisted')
                if rec['repeat_cards']:
                    timing.counter('repeat_card_skipped', rec['repeat_cards'])
                anchor = {'screen_no': screen_no, 'screen_sig': parsing.list_signature(res.lines),
                          'end_marker': end_marker,
                          'cards_anchor': parsing.build_cards_anchor(cards_parsed)}
                store.update_scan_anchor(scan_id, anchor=anchor)
                ctx['last_anchor'] = anchor
                store.heartbeat_run(run_id, now=self.now_fn(), steps_delta=1,
                                    last_unit_key=f'list_screen:{screen_no}')
                current_screen_persisted = True
            else:
                end_marker = parsing.list_end_marker(res.lines)
                anchor = json.loads((store.get_list_scan(scan_id) or {}).get('anchor_json') or '{}')
                ctx['last_anchor'] = anchor
                current_shop_info = last_screen_info
                last_screen_info = None

            # 当前屏待处理卡：新卡 + 原地可信锚点续扫时实际消费待核实/失败队列
            screen_initial_res = res
            screen_rows = [dict(r) for r in store.db.execute(
                'SELECT * FROM list_cards WHERE scan_id=? AND screen_no=? ORDER BY id',
                (scan_id, screen_no))]
            if resumed_in_place:
                pending_cards = [c for c in screen_rows
                                 if c['status'] in ('pending', 'pending_identity', 'failed_detail')]
                retry_cards = [c for c in pending_cards if c['status'] != 'pending']
                if retry_cards:
                    timing.counter('queue_cards_retried', len(retry_cards))
            else:
                pending_cards = [c for c in screen_rows if c['status'] == 'pending']
            for card in pending_cards:
                self._check_stop_requested()
                if check_limits():
                    store.update_scan_anchor(scan_id, anchor=anchor)
                    return {'status': 'completed_slice', 'stop_code': 'slice_limit',
                            'stop_detail': '达到切片商品数/时限上限，保留列表断点',
                            'scan_id': scan_id, 'scan_status': 'in_progress'}
                # 同轮滚屏重叠卡点击前去重：直接跳过不点进详情，不消耗切片额度、不按标题合并实体
                overlap = _match_visited_overlap(card, visited_card_anchors)
                if overlap is not None:
                    store.update_card_resolution(
                        int(card['id']), 'overlap_skipped', product_id=None,
                        note=f"同轮滚屏重叠卡点击前跳过（匹配 screen={overlap['screen_no']} card={overlap['card_id']}）",
                        now=self.now_fn())
                    timing.counter('overlap_card_skipped')
                    timing.counter('slice_skipped_not_counted')
                    store.record_run_event(
                        run_id, 'card_skip', unit_key=f"product:{card['card_key']}",
                        outcome='overlap_skipped', reason_code='scroll_overlap_anchor',
                        detail=(f"matched_screen={overlap['screen_no']} "
                                f"matched_card={overlap['card_id']} "
                                f"title={str(card.get('title_raw') or '')[:40]}"),
                        now=self.now_fn())
                    store.heartbeat_run(run_id, now=self.now_fn(), steps_delta=1,
                                        last_unit_key=f"overlap_skip:{card['card_key']}")
                    continue
                self._wait_item_interval(ctx, timing, deadline)
                if check_limits():
                    store.update_scan_anchor(scan_id, anchor=anchor)
                    return {'status': 'completed_slice', 'stop_code': 'slice_limit',
                            'stop_detail': '达到切片商品数/时限上限，保留列表断点',
                            'scan_id': scan_id, 'scan_status': 'in_progress'}
                outcome = self._process_card(
                    ctx, card, shop, mode, timing, scan_id,
                    known_shop_info=current_shop_info)
                # 复用 _return_to_list 已经拍好的列表 OCR 与已确认的 ShopActivity 状态
                if outcome.get('res_back') is not None:
                    res = outcome['res_back']
                if outcome.get('return_info') is not None:
                    current_shop_info = outcome['return_info']
                elif outcome.get('status') not in ('other_brand', 'same_scan_reused'):
                    current_shop_info = None
                if outcome.get('entered_detail') and outcome.get('status') not in ('failed_detail', 'other_brand'):
                    visited_card_anchors.append({
                        'screen_no': int(card.get('screen_no') or screen_no),
                        'card_id': int(card['id']),
                        'title_raw': str(card.get('title_raw') or ''),
                        'title_norm': util.norm_label(card.get('title_raw', '')),
                        'detail_title_norm': util.norm_label(outcome.get('title_full') or ''),
                        'price_cents': card.get('price_cents'),
                    })
                # 切片计数只统计实际处理的商品；已完成/已定身份/其他品牌的跳过卡不消耗切片额度
                skip_statuses = ('skipped_completed', 'skipped_identity_resolved', 'other_brand',
                                 'same_scan_reused', 'overlap_skipped')
                if outcome.get('status') not in skip_statuses and outcome.get('count_toward_slice', True):
                    ctx['products_processed'] += 1
                else:
                    timing.counter('slice_skipped_not_counted')
                if outcome.get('paused'):
                    # 连续两次详情打开失败：暂停等 Owner
                    store.update_scan_anchor(scan_id, anchor=anchor)
                    store.finish_list_scan(
                        scan_id, 'paused_owner', end_marker=end_marker, gap_detected=True,
                        wall_ms=int(round((self.clock() - scan_started) * 1000)),
                        stop_reason=outcome.get('reason', '连续详情打开失败暂停'), anchor=anchor,
                        now=self.now_fn())
                    return {'status': 'paused_owner', 'stop_code': 'detail_open_failed_twice',
                            'stop_detail': outcome.get('reason', '连续两次详情打开失败'),
                            'scan_id': scan_id, 'scan_status': 'paused_owner'}
                store.heartbeat_run(run_id, now=self.now_fn(), steps_delta=1,
                                    last_unit_key=f"product:{outcome.get('product_id') or card['card_key']}")
            # 处理完当前屏卡片
            self._check_stop_requested()
            if check_limits():
                store.update_scan_anchor(scan_id, anchor=anchor)
                return {'status': 'completed_slice', 'stop_code': 'slice_limit',
                        'stop_detail': '达到切片商品数/时限上限，保留列表断点',
                        'scan_id': scan_id, 'scan_status': 'in_progress'}
            # 若最后一次 _return_to_list 拍回的 res_back 已包含新卡片（例如返回后列表视口已推进），
            # 必须先持久化并处理新屏卡片，再判断该新屏的末页标记（避免跳过新屏直接结束）
            if (res is not None and screen_initial_res is not None and res is not screen_initial_res
                    and parsing.list_advanced(screen_initial_res.lines, res.lines, shop)):
                timing.counter('res_back_reused_as_next_screen')
                last_screen_info = current_shop_info
                current_screen_persisted = False
                continue
            if res is not None and parsing.list_end_marker(res.lines):
                end_marker = True
            if end_marker:
                pre_completion = store.scan_completion_summary(scan_id, end_marker=True)
                gap_reasons = list(pre_completion.get('gap_reasons') or [])
                scan_status = ('complete' if (pre_completion.get('end_marker_seen') and not gap_reasons)
                               else 'partial')
                wall_ms = max(0, int((self.clock() - scan_started) * 1000))
                stop_reason = '' if scan_status == 'complete' else ('缺口: ' + ','.join(gap_reasons))
                store.finish_list_scan(
                    scan_id, scan_status, end_marker=True, gap_detected=scan_status != 'complete',
                    wall_ms=wall_ms, stop_reason=stop_reason, anchor=anchor, now=self.now_fn())
                completion = store.scan_completion_summary(scan_id)
                timing.counter('list_scan_' + scan_status)
                ctx['l1_complete'] = scan_status == 'complete'
                ctx['l1_status'] = scan_status
                ctx['completion'] = completion
                store.record_run_event(run_id, 'list_scan_finish', unit_key=f'scan:{scan_id}',
                                       outcome=scan_status, reason_code='end_marker',
                                       detail=stop_reason[:300], now=self.now_fn())
                return {'status': 'completed_slice', 'stop_code': 'list_completed' if scan_status == 'complete' else 'list_partial',
                        'stop_detail': ('到达可靠末页且已确认/关联/核心字段完整'
                                        if scan_status == 'complete'
                                        else '到达末页但仍有待核实/冲突/失败/未识别/核心字段缺失：' + ','.join(gap_reasons)),
                        'scan_id': scan_id, 'scan_status': scan_status,
                        'l1_complete': ctx['l1_complete'], 'l1_status': scan_status,
                        'completion': completion}
            # 滑动推进：合理一整屏步幅（约 1240px），最多两次，无新卡且无末页即暂停
            advanced_res = None
            before_res = res
            human.pause(0.5, 1.1)
            for attempt in range(2):
                self._check_stop_requested()
                with timing.phase('navigation', 'list humanized scroll'):
                    gate.drag_scroll(540, 1920, 680)
                timing.counter('list_swipe')
                if human.scale() <= 0:
                    self.sleep(0.05)
                cand = self._list_capture(timing)
                _, handled_sel = self._check_ocr_page(ctx, cand, is_list=True)
                if handled_sel:
                    cand = self._list_capture(timing)
                    self._check_ocr_page(ctx, cand, is_list=True)
                timing.counter('list_ocr_after_swipe')
                info_after_swipe = check_safe_info(gate.act_info(), texts=_ocr_texts(cand), is_list=True)
                if parsing.list_advanced(before_res.lines, cand.lines, shop):
                    advanced_res = cand
                    last_screen_info = info_after_swipe
                    break
                timing.counter('empty_scroll')
                store.record_run_event(run_id, 'list_no_progress', unit_key=f'scan:{scan_id}',
                                       outcome='no_advance', reason_code='empty_scroll',
                                       detail=f'attempt={attempt + 1}', now=self.now_fn())
            if advanced_res is None and not self.legacy_list_capture:
                # 快速裁剪路径未见推进时，用标准全屏 OCR 确认一次带外末页标记（保留末页安全逻辑）
                with timing.phase('ocr_list', 'full screen confirm OCR'):
                    full = gate.capture_ocr()
                _, handled_sel = self._check_ocr_page(ctx, full, is_list=True)
                if handled_sel:
                    with timing.phase('ocr_list', 'full screen confirm OCR'):
                        full = gate.capture_ocr()
                    self._check_ocr_page(ctx, full, is_list=True)
                info_full = check_safe_info(gate.act_info(), texts=_ocr_texts(full), is_list=True)
                if parsing.list_end_marker(full.lines) and not parsing.list_end_marker(before_res.lines):
                    advanced_res = full
                    last_screen_info = info_full
            if advanced_res is None:
                timing.counter('no_progress_pause')
                store.update_scan_anchor(scan_id, anchor=anchor)
                store.finish_list_scan(
                    scan_id, 'paused_no_progress', end_marker=False, gap_detected=True,
                    wall_ms=int(round((self.clock() - scan_started) * 1000)),
                    stop_reason='列表连续两次无有效进展且未见可靠末页标记，暂停（不认定完成/不推断下架）',
                    anchor=anchor, now=self.now_fn())
                return {'status': 'paused_owner', 'stop_code': 'list_no_progress',
                        'stop_detail': '列表连续两次无有效进展且无末页标记',
                        'scan_id': scan_id, 'scan_status': 'paused_no_progress',
                        'l1_complete': False}
            res = advanced_res
            current_screen_persisted = False

    # ------------------------------------------------------------------ 店铺/列表
    @staticmethod
    def _shop_context_matches(info: dict, res, shop: dict) -> bool:
        if util.norm_label(shop.get('name', '')) in util.norm_label(_ocr_joined(res)):
            return True
        ids = parsing.parse_shop_intent(info.get('intent', ''))
        if shop.get('shop_id') and ids.get('shop_id') and str(shop['shop_id']) == str(ids['shop_id']):
            return True
        if shop.get('seller_id') and ids.get('seller_id') and str(shop['seller_id']) == str(ids['seller_id']):
            return True
        return False

    def _try_reuse_current_shop(self, ctx: dict, shop: dict, timing: TimingRecorder,
                                campaign_id: int, run_id: int, *,
                                preflight_info: dict | None,
                                preflight_ocr: Any) -> tuple[dict, Any, dict, bool] | None:
        """若当前已处于可信目标店铺（含已处于“全部宝贝”列表），严格核验身份后复用，避免无条件重开 URL。

        安全与真实性红线：
        - 仅在已取得当前 ShopActivity 元信息与只读 OCR 时评估；未知店铺/未知页面/ID 冲突绝不跳过核验；
        - 列表页顶部店铺名折叠时，必须要求 Intent 的 shopId 或 sellerId 与配置显式一致且无冲突；
        - 复用仍落库 `shop_identity` 原始证据并更新 `shops` 校验状态。
        """
        if not isinstance(preflight_info, dict) or preflight_info.get('short') != 'ShopActivity':
            return None
        if preflight_ocr is None:
            return None
        info = dict(preflight_info)
        cand = preflight_ocr
        is_list_cand = parsing.is_list_ocr(cand.lines)
        info_after, handled_ocr = self._check_ocr_page(ctx, cand, info=info, is_list=is_list_cand)
        if handled_ocr:
            info = info_after or self._check_page(ctx, self.gate.act_info(), is_list=is_list_cand)[0]
            with timing.phase('ocr_list', 'current shop context OCR'):
                cand = self.gate.capture_ocr()
            is_list_cand = parsing.is_list_ocr(cand.lines)
            self._check_ocr_page(ctx, cand, info=info, is_list=is_list_cand)
        if info.get('short') != 'ShopActivity':
            return None
        ids = parsing.parse_shop_intent(info.get('intent', ''))
        page_shop_id = ids.get('shop_id', '')
        page_seller_id = ids.get('seller_id', '')
        # 任一配置 ID 与当前页面冲突 -> 拒绝复用，回退到正常 start_url 导航
        if shop.get('shop_id') and page_shop_id and str(shop['shop_id']) != page_shop_id:
            return None
        if shop.get('seller_id') and page_seller_id and str(shop['seller_id']) != page_seller_id:
            return None
        joined = _ocr_joined(cand)
        name_ok = bool(shop.get('name') and util.norm_label(shop['name']) in util.norm_label(joined))
        shop_id_match = bool(shop.get('shop_id') and page_shop_id and str(shop['shop_id']) == page_shop_id)
        seller_id_match = bool(shop.get('seller_id') and page_seller_id and str(shop['seller_id']) == page_seller_id)
        if not (name_ok or (is_list_cand and (shop_id_match or seller_id_match))):
            return None
        final_shop_id = shop.get('shop_id') or page_shop_id
        final_seller_id = shop.get('seller_id') or page_seller_id
        if name_ok and (final_shop_id or final_seller_id):
            status, verified, level = 'verified', True, 'name_and_intent_id'
        elif is_list_cand and (shop_id_match or seller_id_match):
            status, verified, level = 'verified', True, 'intent_id_and_list_context'
        else:
            status, verified, level = 'name_only', False, 'name_only'
        payload = {
            'slot': shop['slot'], 'configured_name': shop['name'], 'configured_shop_id': shop.get('shop_id', ''),
            'configured_seller_id': shop.get('seller_id', ''), 'page_shop_id': page_shop_id,
            'page_seller_id': page_seller_id, 'name_matched': name_ok,
            'list_context_matched': bool(is_list_cand), 'reused_current_context': True,
            'activity_short': info.get('short', ''), 'verify_status': status,
            'verify_level': level,
            'note': '当前已在目标店铺页/全部宝贝列表：核对店铺名或配置 Intent shopId/sellerId 一致后复用，未无条件重开外部 URL',
        }
        with timing.phase('db_commit', 'shop verification evidence'):
            ev_id = self.evidence.record_json(
                'shop_identity', payload, source='shop_page_reuse_ocr_and_intent',
                campaign_id=campaign_id, run_id=run_id, shop_id=shop['id'],
                note='店铺身份确认证据（复用当前可信店铺上下文）')
            self.store.update_shop_verification(
                shop['id'], shop_id=final_shop_id, seller_id=final_seller_id, status=status,
                verified=verified, verify_level=level, evidence=payload, evidence_id=ev_id)
        timing.counter('shop_context_reused')
        timing.counter('shop_verified' if verified else 'shop_name_only')
        self.store.record_run_event(
            run_id, 'shop_context_reuse', unit_key=f"shop:{shop['slot']}",
            outcome='list_reused' if is_list_cand else 'shop_home_reused',
            reason_code=level, detail=f"shop_id={final_shop_id} seller_id={final_seller_id}",
            now=self.now_fn())
        ctx['shop_context_verified'] = True
        updated = self.store.get_shop(shop['slot'])
        return (updated or shop), cand, info, bool(is_list_cand)

    def _verify_shop(self, ctx: dict, shop: dict, timing, campaign_id: int, run_id: int) -> dict:
        gate = self.gate
        info: dict = {}
        name_ok = False
        joined = ''
        last_res = None
        for i in range(8):
            self._check_stop_requested()
            info, handled_sel = self._check_page(ctx, gate.act_info())
            short = info.get('short', '')
            with timing.phase('ocr_list', 'shop page OCR'):
                res = gate.capture_ocr()
            last_res = res
            info_after, handled_ocr = self._check_ocr_page(ctx, res, info=info, is_list=False)
            if handled_ocr:
                info = info_after or info
                continue
            joined = _ocr_joined(res)
            name_ok = util.norm_label(shop['name']) in util.norm_label(joined)
            if short == 'ShopActivity' and name_ok:
                break
            if short == 'ShopActivity' and i >= 3 and not name_ok:
                with timing.phase('xml_dump', 'shop page ui'):
                    ui = gate.dump_ui()
                if ui:
                    info_ui, handled_ui = self._check_page(ctx, info, texts=ui.words())
                    if handled_ui:
                        info = info_ui
                        continue
                    words = ' '.join(ui.words())
                    name_ok = util.norm_label(shop['name']) in util.norm_label(words)
                    if name_ok:
                        break
            self.sleep(0.4 if short == 'ShopActivity' else 0.15)
        if info.get('short') != 'ShopActivity' or not name_ok:
            raise ShopIdentityError(
                f"店铺页身份未确认：期望店名={shop['name']}，当前页面={info.get('short') or '未知'}")
        ids = parsing.parse_shop_intent(info.get('intent', ''))
        page_shop_id = ids.get('shop_id', '')
        page_seller_id = ids.get('seller_id', '')
        if shop.get('shop_id') and page_shop_id and str(shop['shop_id']) != page_shop_id:
            raise ShopIdentityError(f"店铺ID与配置不一致：配置={shop['shop_id']} 页面={page_shop_id}")
        if shop.get('seller_id') and page_seller_id and str(shop['seller_id']) != page_seller_id:
            raise ShopIdentityError(f"卖家ID与配置不一致：配置={shop['seller_id']} 页面={page_seller_id}")
        final_shop_id = shop.get('shop_id') or page_shop_id
        final_seller_id = shop.get('seller_id') or page_seller_id
        if name_ok and (final_shop_id or final_seller_id):
            status, verified, level = 'verified', True, 'name_and_intent_id'
        elif name_ok:
            status, verified, level = 'name_only', False, 'name_only'
        else:
            raise ShopIdentityError('店铺名称未匹配配置，拒绝继续')
        payload = {
            'slot': shop['slot'], 'configured_name': shop['name'], 'configured_shop_id': shop.get('shop_id', ''),
            'configured_seller_id': shop.get('seller_id', ''), 'page_shop_id': page_shop_id,
            'page_seller_id': page_seller_id, 'name_matched': name_ok,
            'activity_short': info.get('short', ''), 'verify_status': status,
            'verify_level': level,
            'note': '店铺页 OCR/UI 店名与 Intent shopId/sellerId 白名单核对；未出现“官方/授权已证实”外推',
        }
        with timing.phase('db_commit', 'shop verification evidence'):
            ev_id = self.evidence.record_json(
                'shop_identity', payload, source='shop_page_ocr_and_intent',
                campaign_id=campaign_id, run_id=run_id, shop_id=shop['id'],
                note='店铺身份确认证据')
            self.store.update_shop_verification(
                shop['id'], shop_id=final_shop_id, seller_id=final_seller_id, status=status,
                verified=verified, verify_level=level, evidence=payload, evidence_id=ev_id)
        timing.counter('shop_verified' if verified else 'shop_name_only')
        ctx['_last_shop_ocr'] = last_res
        ctx['_last_shop_info'] = info
        ctx['shop_context_verified'] = True
        updated = self.store.get_shop(shop['slot'])
        return updated or shop

    def _apply_sales_sort(self, ctx: dict, shop: dict, timing, res) -> Any:
        """列表页点“销量”排序：兼容 OCR 拆字“钅肖量”，拟人点击后等待并重 OCR 确认仍在列表页。"""
        gate = self.gate
        target = parsing.locate_sort_word(getattr(res, 'lines', None) or [], '销量')
        if target is None:
            # 当前抓取可能尚未包含排序栏：重新抓一屏列表页 OCR 再定位
            with timing.phase('ocr_list', 'sort locate OCR'):
                fresh = self._list_capture(timing)
            _, handled_sel = self._check_ocr_page(ctx, fresh, is_list=True)
            if handled_sel:
                with timing.phase('ocr_list', 'sort locate OCR'):
                    fresh = self._list_capture(timing)
                self._check_ocr_page(ctx, fresh, is_list=True)
            info = self._list_check_info(ctx, texts=_ocr_texts(fresh))
            if info.get('short') != 'ShopActivity' or not parsing.is_list_ocr(fresh.lines):
                raise RuntimeError('切换销量排序前未确认仍在店铺列表页')
            res = fresh
            target = parsing.locate_sort_word(getattr(res, 'lines', None) or [], '销量')
        if target is None:
            raise RuntimeError('未在列表页排序栏定位到“销量”')
        human.pause(0.8, 1.8)
        with timing.phase('navigation', 'tap sort sales'):
            gate.tap(int(target['x']), int(target['y']))
        timing.counter('sort_sales_tap')
        human.pause(1.2, 2.2)
        with timing.phase('ocr_list', 'sort sales confirm OCR'):
            fresh = self._list_capture(timing)
        _, handled_sel = self._check_ocr_page(ctx, fresh, is_list=True)
        if handled_sel:
            with timing.phase('ocr_list', 'sort sales confirm OCR'):
                fresh = self._list_capture(timing)
            self._check_ocr_page(ctx, fresh, is_list=True)
        info = self._list_check_info(ctx, texts=_ocr_texts(fresh))
        if info.get('short') != 'ShopActivity' or not parsing.is_list_ocr(fresh.lines):
            raise RuntimeError('切换销量排序后未确认仍在店铺列表页')
        ctx['sort_mode'] = 'sales'
        payload = {
            'sort_mode': 'sales', 'sort_word': '销量',
            'tap_xy': [int(target['x']), int(target['y'])],
            'matched_line_text': str(target.get('line_text') or ''),
            'shop_name': str(shop.get('name') or ''),
            'reconfirmed_activity': str(info.get('short') or ''),
            'reconfirmed_list_ocr': True,
            'note': '在店铺宝贝列表页拟人点击“销量”排序（兼容 OCR 钅肖量拆字），等待后重 OCR 确认仍在列表页',
        }
        with timing.phase('db_commit', 'sort sales evidence'):
            ev_id = self.evidence.record_json(
                'sort_mode', payload, source='list_sort_ocr',
                campaign_id=ctx['campaign_id'], run_id=ctx['run_id'],
                shop_id=shop['id'], note='销量排序切换确认证据')
        ctx['sort_evidence_id'] = ev_id
        timing.counter('sort_sales')
        try:
            self.store.record_run_event(
                ctx['run_id'], 'sort_switch', unit_key=f"shop:{shop.get('slot')}",
                outcome='sales', reason_code='ocr_locate_tap_reconfirm',
                detail=f"tap={target['x']},{target['y']} line={str(target.get('line_text') or '')[:60]}",
                now=self.now_fn())
        except Exception:
            pass
        return fresh

    def _open_shop_via_followed(self, ctx: dict, shop: dict, timing) -> dict:
        """全拟人化「我的淘宝 → 关注店铺 → 关注店铺列表 → 点击目标店铺」进店（零 start_url）。"""
        gate = self.gate
        target_norm = util.norm_label(shop.get('name', ''))
        if not target_norm:
            raise ShopIdentityError('店铺名为空，无法从关注店铺列表进店')

        def act() -> dict:
            return gate.act_info(allow_nav_activities=True)

        def capture(info: dict):
            with timing.phase('ocr_list', 'followed nav OCR'):
                res = gate.capture_ocr()
            self._check_ocr_page(ctx, res, info=info, allow_nav_activities=True)
            return res

        def is_main(res) -> bool:
            for ln in (getattr(res, 'lines', None) or []):
                if '我的淘宝' in util.compact(getattr(ln, 'text', '')) and getattr(ln, 'cy', 0) >= 1900:
                    return True
            return False

        def is_followed(res, info: dict) -> bool:
            if str(info.get('short') or '') == 'WeexV2Activity':
                return True
            joined = ''.join(util.compact(getattr(ln, 'text', '')) for ln in
                             (getattr(res, 'lines', None) or []))
            return ('进店' in joined and ('关注' in joined or '推荐' in joined)) or (
                '推荐' in joined and '常逛' in joined and '买过' in joined)

        def find_target_line(res):
            for ln in (getattr(res, 'lines', None) or []):
                c = util.compact(getattr(ln, 'text', ''))
                if c and target_norm in util.norm_label(c):
                    return ln
            return None

        info = act()
        res = capture(info)
        in_followed = is_followed(res, info)
        on_main = is_main(res) if not in_followed else False
        if not in_followed and not on_main:
            for _ in range(6):
                self._check_stop_requested()
                with timing.phase('navigation', 'followed back to main'):
                    gate.back()
                timing.counter('back')
                human.pause(0.7, 1.4)
                info = act()
                res = capture(info)
                if is_main(res):
                    on_main = True
                    break
        if not in_followed:
            if not on_main:
                raise ShopIdentityError('无法经拟人返回回到淘宝主导航页（未看到底部我的淘宝）')
            my_line = next((ln for ln in (getattr(res, 'lines', None) or [])
                            if '我的淘宝' in util.compact(getattr(ln, 'text', ''))
                            and getattr(ln, 'cy', 0) >= 1900), None)
            if my_line is None:
                raise ShopIdentityError('主导航页未定位到底部“我的淘宝”入口')
            human.pause(0.8, 1.6)
            with timing.phase('navigation', 'tap my taobao'):
                gate.tap(int(my_line.cx), int(my_line.cy))
            timing.counter('followed_my_taobao_tap')
            human.pause(1.2, 2.2)
            info = act()
            res = capture(info)
            follow_line = None
            for _ in range(3):
                for ln in (getattr(res, 'lines', None) or []):
                    c = util.compact(getattr(ln, 'text', ''))
                    if '关注店铺' in c and getattr(ln, 'cy', 0) >= 450:
                        if follow_line is None or (600 <= getattr(ln, 'cy', 0) <= 1200
                                                   and not (600 <= getattr(follow_line, 'cy', 0) <= 1200)):
                            follow_line = ln
                if follow_line is not None:
                    break
                human.pause(0.6, 1.1)
                info = act()
                res = capture(info)
            if follow_line is None:
                raise ShopIdentityError('我的淘宝页未找到“关注店铺”入口')
            human.pause(0.8, 1.6)
            with timing.phase('navigation', 'tap followed shops'):
                gate.tap(int(follow_line.cx), int(follow_line.cy))
            timing.counter('followed_entry_tap')
            human.pause(1.2, 2.2)
            info = act()
            res = capture(info)
            for _ in range(3):
                if is_followed(res, info):
                    in_followed = True
                    break
                human.pause(0.6, 1.1)
                info = act()
                res = capture(info)
            if not in_followed:
                raise ShopIdentityError('点击“关注店铺”后未进入关注店铺列表')

        target_line = find_target_line(res)
        for _ in range(3):
            if target_line is not None:
                break
            self._check_stop_requested()
            human.pause(0.8, 1.5)
            with timing.phase('navigation', 'followed list scroll'):
                gate.drag_scroll(540, 1900, 900)
            timing.counter('followed_list_scroll')
            info = act()
            res = capture(info)
            target_line = find_target_line(res)
        if target_line is None:
            raise ShopIdentityError(f"关注店铺列表未见目标店铺：{shop.get('name')}")

        verified_info = None
        used_line = target_line
        for _attempt in range(2):
            self._check_stop_requested()
            used_line = target_line
            human.pause(1.0, 2.2)
            with timing.phase('navigation', 'tap followed shop'):
                gate.tap(int(used_line.cx), int(used_line.cy))
            timing.counter('followed_shop_tap')
            human.pause(1.5, 2.8)
            info = act()
            for _ in range(8):
                if info.get('short') == 'ShopActivity':
                    break
                self.sleep(0.35)
                info = act()
            if info.get('short') != 'ShopActivity':
                raise ShopIdentityError(
                    f"点击关注店铺后未进入店铺页：{info.get('short') or '未知'}")
            res = capture(info)
            matched = False
            for _ in range(4):
                if target_norm in util.norm_label(_ocr_joined(res)):
                    matched = True
                    break
                human.pause(0.6, 1.1)
                info = act()
                if info.get('short') != 'ShopActivity':
                    break
                res = capture(info)
            if matched:
                verified_info = info
                break
            # 可能被限时红包/活动弹层遮挡：拟人返回关注店铺列表后重试一次（不点击任何弹层按钮）
            with timing.phase('navigation', 'followed entry retry back'):
                gate.back()
            timing.counter('back')
            human.pause(0.9, 1.8)
            info = act()
            res = capture(info)
            if not is_followed(res, info):
                raise ShopIdentityError('店铺页店名未确认且未返回关注店铺列表，停止进入')
            target_line = find_target_line(res)
            if target_line is None:
                raise ShopIdentityError(f"关注店铺列表重试时未见目标店铺：{shop.get('name')}")
        if verified_info is None:
            raise ShopIdentityError(f"店铺页未确认目标店铺名一致：{shop.get('name')}")
        payload = {
            'entry': 'followed_shops_list', 'requested_shop': str(shop.get('name') or ''),
            'matched_followed_line': str(util.compact(getattr(used_line, 'text', ''))),
            'tap_xy': [int(used_line.cx), int(used_line.cy)],
            'landing_activity': str(verified_info.get('short') or ''),
            'shop_name_confirmed_in_shop_page': True,
            'start_url_used': False,
            'note': '从我的淘宝→关注店铺→关注店铺列表拟人点击目标店铺进入 ShopActivity 并确认店名一致；全程零 start_url',
        }
        with timing.phase('db_commit', 'followed entry evidence'):
            ev_id = self.evidence.record_json(
                'followed_shop_entry', payload, source='followed_shops_list_ocr',
                campaign_id=ctx['campaign_id'], run_id=ctx['run_id'], shop_id=shop['id'],
                note='关注店铺列表拟人进店证据（零外部 start_url）')
        ctx['followed_entry_evidence_id'] = ev_id
        timing.counter('followed_shop_entry')
        return self._verify_shop(ctx, shop, timing, ctx['campaign_id'], ctx['run_id'])

    def _enter_all_items(self, ctx: dict, shop: dict, timing, *,
                         initial_res: Any = None, initial_info: dict | None = None) -> Any:
        gate = self.gate
        for attempt in range(6):
            self._check_stop_requested()
            if attempt == 0 and initial_res is not None:
                info = (self._check_page(ctx, initial_info)[0]
                        if isinstance(initial_info, dict) and initial_info.get('short')
                        else self._check_page(ctx, gate.act_info())[0])
                res = initial_res
            else:
                info, _ = self._check_page(ctx, gate.act_info())
                with timing.phase('ocr_list', 'gate list OCR'):
                    res = gate.capture_ocr()
            _, handled_ocr = self._check_ocr_page(ctx, res, info=info)
            if handled_ocr:
                initial_res = None
                continue
            if parsing.is_list_ocr(res.lines):
                ctx['_last_list_info'] = info
                return res
            target = None
            for ln in res.lines:
                c = util.compact(ln.text)
                if c in ('全部宝贝', '宝贝') and 100 <= ln.cy <= 2300:
                    target = ln.center()
                    break
            if target is None:
                with timing.phase('xml_dump', 'gate list UI'):
                    ui = gate.dump_ui()
                if ui:
                    for n in ui.taobao:
                        if not getattr(n, 'bounds', None):
                            continue
                        if any(util.compact(x) in ('全部宝贝', '宝贝') for x in
                               (getattr(n, 'text', ''), getattr(n, 'desc', ''))):
                            target = n.center()
                            if target:
                                break
            if target is None:
                if human.scale() > 0:
                    human.pause(0.4, 0.9)
                else:
                    self.sleep(0.05)
                continue
            human.pause(0.5, 1.2)
            with timing.phase('navigation', 'tap all items'):
                gate.tap(target[0], target[1])
            timing.counter('tap_all_items')
            if human.scale() > 0:
                human.pause(0.9, 1.6)
            else:
                self.sleep(0.55)
        raise RuntimeError('未找到店铺“全部宝贝”入口/列表未出现')

    # ------------------------------------------------------------------ L1 列表层全店扫描（不进详情）
    def _list_capture(self, timing: TimingRecorder):
        """按配置路径截屏+OCR：legacy=既有全屏 screencap -p OCR；fast=原始帧 gzip+裁剪列表带。"""
        if self.legacy_list_capture:
            with timing.phase('ocr_list', 'list screen OCR'):
                return self.gate.capture_ocr()
        with timing.phase('ocr_list', 'list screen OCR (gzip raw + crop)'):
            return self.gate.capture_ocr_fast()

    def _list_check_info(self, ctx: dict, *, texts: list[str] | tuple[str, ...] = ()) -> dict:
        info, _ = self._check_page(ctx, self.gate.act_info(), texts=texts, is_list=True)
        return info

    def _persist_list_screen(self, *, campaign_id: int, run_id: int, shop_id: int, scan_id: int,
                             screen_no: int, res, cards: list[dict], unrecognized: int,
                             end_marker: bool, signature: str, raw_lines: list[dict],
                             timing: TimingRecorder) -> dict:
        """先写白名单 OCR 原始证据，再单事务写屏幕/卡片/锚点/心跳。"""
        with timing.phase('db_commit', 'list screen raw evidence'):
            screen_ev = self.evidence.record_json(
                'list_ocr_screen',
                {'screen_text_lines': raw_lines[:400], 'width': getattr(res, 'width', 0),
                 'height': getattr(res, 'height', 0),
                 'note': '列表双列自绘卡 OCR 原文（快速路径仅列表内容带）；标题可能被页面截断，仅作发现线索'},
                source='list_ocr', campaign_id=campaign_id, run_id=run_id,
                shop_id=shop_id, note='列表屏 OCR 原始证据')
        with timing.phase('db_commit', 'persist list screen'):
            rec = self.store.record_list_screen(
                scan_id, screen_no=screen_no, signature=signature, cards=cards,
                end_marker=end_marker, evidence_id=screen_ev, unrecognized=unrecognized,
                now=self.now_fn(), card_status='listed_only')
        timing.counter('list_screen_persisted')
        if rec['repeat_cards']:
            timing.counter('repeat_card_skipped', rec['repeat_cards'])
        anchor = {'screen_no': screen_no, 'screen_sig': signature, 'end_marker': bool(end_marker),
                  'cards_anchor': parsing.build_cards_anchor(cards)}
        self.store.update_scan_anchor(scan_id, anchor=anchor)
        self.store.heartbeat_run(run_id, now=self.now_fn(), steps_delta=1,
                                 last_unit_key=f'list_screen:{screen_no}')
        return anchor

    @staticmethod
    def _raw_lines(res) -> list[dict]:
        return [{'text': ln.text, 'compact': util.compact(ln.text),
                 'x': ln.x, 'y': ln.y, 'w': ln.w, 'h': ln.h} for ln in res.lines]

    def _finish_list_complete(self, ctx: dict, scan_id: int, anchor: dict, scan_started: float,
                              timing: TimingRecorder) -> dict:
        wall_ms = max(0, int(round((self.clock() - scan_started) * 1000)))
        self.store.finish_list_scan(scan_id, 'complete', end_marker=True, gap_detected=False,
                                    wall_ms=wall_ms, stop_reason='', anchor=anchor,
                                    now=self.now_fn())
        timing.counter('list_scan_complete')
        ctx['l1_complete'] = True
        ctx['l1_status'] = 'complete'
        self.store.record_run_event(ctx['run_id'], 'list_scan_finish', unit_key=f'scan:{scan_id}',
                                    outcome='complete', reason_code='end_marker', now=self.now_fn())
        return {'status': 'completed_slice', 'stop_code': 'list_completed',
                'stop_detail': '到达可靠末页：列表层 L1 全店扫描完成', 'scan_id': scan_id,
                'scan_status': 'complete', 'l1_complete': True, 'l1_status': 'complete'}

    @staticmethod
    def _list_only_cards(cards: list[dict]) -> list[dict]:
        """仅列表层扫描的待核实观测键：沿用位置观测键，禁止按标题哈希合并不同商品。

        旧实现用 `lk:sha1(标题)` 跨屏去重，会把同标题不同商品误合并并丢弃后续观测；
        现在每张卡保留屏幕/列/价格行位置键（obs:*）与标题/价格/销量的非身份 fingerprint，
        仅作为待核实观测（card_status=listed_only），不创建已确认商品实体。
        """
        out: list[dict] = []
        seen: dict[str, int] = {}
        for i, c in enumerate(cards):
            c2 = dict(c)
            key = str(c2.get('card_key') or '')
            if not key or key.startswith('lk:'):
                # 兜底也只用位置上下文，绝不用标题/标题哈希
                col = c2.get('col') or 'L'
                y = int(c2.get('tap_y') or i)
                key = f"obs:0:{col}:{y}"
            n = seen.get(key, 0) + 1
            seen[key] = n
            c2['card_key'] = key if n == 1 else f'{key}#{n}'
            c2['occurrence'] = n
            out.append(c2)
        return out

    def _run_list_impl(self, ctx: dict, *, max_screens: int, max_seconds: float,
                       resume: bool, timing: TimingRecorder) -> dict[str, Any]:
        """L1 列表层全店扫描：只读“全部宝贝”列表逐屏 OCR/解析/落库，不进入任何详情/面板。

        - 每屏保存原始 OCR 证据、屏幕/卡片（card_status=listed_only）、锚点与心跳；
        - 可靠末页标记 → complete；连续两次无有效进展 → paused_no_progress（不认定完成）；
        - 切片/时限到达 → 保留 in_progress 断点，可在当前屏锚点一致时原地续扫；
        - 遇 AccessBlocked 由 run() 统一停止并锁死设备，不再有任何设备动作。
        """
        store = self.store
        gate = self.gate
        campaign_id = ctx['campaign_id']
        run_id = ctx['run_id']
        shop = ctx['shop']
        deadline = self.clock() + float(max_seconds)

        scan = store.get_resumable_scan(shop['id']) if resume else None
        resumed_in_place = False
        res = None
        preflight_info = ctx.get('preflight_info')
        preflight_ocr = ctx.pop('preflight_ocr', None)
        if scan:
            try:
                info = (self._check_page(ctx, preflight_info, is_list=True)[0]
                        if isinstance(preflight_info, dict) and preflight_info.get('short')
                        else self._list_check_info(ctx))
                if info.get('short') == 'ShopActivity':
                    if preflight_ocr is not None:
                        cand = preflight_ocr
                        preflight_ocr = None
                    else:
                        with timing.phase('ocr_list', 'resume anchor OCR'):
                            cand = gate.capture_ocr_fast() if not self.legacy_list_capture else gate.capture_ocr()
                    info_after, handled_sel = self._check_ocr_page(ctx, cand, info=info, is_list=True)
                    if handled_sel:
                        info = info_after or self._list_check_info(ctx)
                        with timing.phase('ocr_list', 'resume anchor OCR'):
                            cand = gate.capture_ocr_fast() if not self.legacy_list_capture else gate.capture_ocr()
                        self._check_ocr_page(ctx, cand, info=info, is_list=True)
                    anchor_saved = json.loads(scan.get('anchor_json') or '{}')
                    matched, match_kind = parsing.list_anchor_matches(anchor_saved, cand.lines, shop)
                    if (matched and parsing.is_list_ocr(cand.lines)
                            and self._shop_context_matches(info, cand, shop)):
                        resumed_in_place = True
                        res = cand
                        ctx['scan_id'] = int(scan['id'])
                        ctx['last_anchor'] = anchor_saved
                        store.update_scan_resume(scan['id'], run_id=run_id, status='in_progress')
                        timing.counter('scan_resumed_in_place')
                        store.record_run_event(run_id, 'scan_resume', unit_key=f"scan:{scan['id']}",
                                               outcome='in_place', reason_code=match_kind,
                                               now=self.now_fn())
                    else:
                        preflight_ocr = cand
                        preflight_info = info
            except AccessBlocked:
                raise
            except Exception:
                resumed_in_place = False
        if not resumed_in_place:
            reused = (self._try_reuse_current_shop(
                ctx, shop, timing, campaign_id, run_id,
                preflight_info=preflight_info, preflight_ocr=preflight_ocr)
                if (scan is None and self.entry != 'followed') else None)
            if reused is not None:
                shop, reused_res, reused_info, is_list_ready = reused
                ctx['shop'] = shop
                if check_limits_wall_only(self.clock(), deadline):
                    return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                            'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                res = reused_res if is_list_ready else self._enter_all_items(
                    ctx, shop, timing, initial_res=reused_res, initial_info=reused_info)
            else:
                if self.entry == 'followed':
                    shop = self._open_shop_via_followed(ctx, shop, timing)
                    ctx['shop'] = shop
                    if check_limits_wall_only(self.clock(), deadline):
                        return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                                'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                    res = self._enter_all_items(ctx, shop, timing,
                                                initial_res=ctx.pop('_last_shop_ocr', None),
                                                initial_info=ctx.pop('_last_shop_info', None))
                else:
                    with timing.phase('navigation', 'open shop url'):
                        gate.start_url(shop['url'])
                    self.sleep(0.05)
                    shop = self._verify_shop(ctx, shop, timing, campaign_id, run_id)
                    ctx['shop'] = shop
                    if check_limits_wall_only(self.clock(), deadline):
                        return {'status': 'completed_slice', 'stop_code': 'time_limit_before_list',
                                'stop_detail': '切片时限到达，未开始列表扫描', 'scan_id': ctx.get('scan_id')}
                    res = self._enter_all_items(ctx, shop, timing,
                                                initial_res=ctx.pop('_last_shop_ocr', None),
                                                initial_info=ctx.pop('_last_shop_info', None))
                if self.sort == 'sales':
                    res = self._apply_sales_sort(ctx, shop, timing, res)
            old_scan_id = int(scan['id']) if scan else None
            if scan:
                store.finish_list_scan(
                    scan['id'], 'rescan_replaced', end_marker=bool(scan.get('end_marker')),
                    gap_detected=True, wall_ms=int(scan.get('wall_ms') or 0),
                    stop_reason='中断后重扫定位替代；旧快照保留', now=self.now_fn())
            scan_id = store.create_list_scan(
                campaign_id, run_id, shop['id'], resumed_from_scan_id=old_scan_id,
                rescan=bool(scan), now=self.now_fn())
            ctx['scan_id'] = scan_id
            store.record_run_event(run_id, 'list_scan_start', unit_key=f'scan:{scan_id}',
                                   outcome='rescan' if old_scan_id else 'fresh',
                                   reason_code='rescan_after_interrupt' if old_scan_id else '',
                                   now=self.now_fn())

        scan_id = int(ctx['scan_id'])
        scan_row = store.get_list_scan(scan_id) or {}
        scan_started = self.clock()
        screen_no = int(scan_row.get('screens') or 0)
        current_screen_persisted = resumed_in_place
        prefetched = None
        anchor: dict[str, Any] = {}
        prev_cards: list[dict] = []
        prev_end = False

        while True:
            self._check_stop_requested()
            if not current_screen_persisted:
                if res is None:
                    res = self._list_capture(timing)
                _, handled_sel = self._check_ocr_page(ctx, res, is_list=True)
                if handled_sel:
                    res = self._list_capture(timing)
                    self._check_ocr_page(ctx, res, is_list=True)
                    prefetched = None
                info = self._list_check_info(ctx, texts=_ocr_texts(res))
                if info.get('short') != 'ShopActivity':
                    raise RuntimeError('列表扫描时页面不在店铺页：' + (info.get('short') or '未知'))
                if prefetched is not None:
                    cards, unrecognized, end_marker, signature = prefetched
                    prefetched = None
                else:
                    with timing.phase('ocr_extract', 'extract list cards'):
                        cards, unrecognized = parsing.extract_list_cards(
                            res.lines, shop, screen_no=screen_no + 1)
                        end_marker = parsing.list_end_marker(res.lines)
                        signature = parsing.list_signature(res.lines)
                screen_no += 1
                anchor = self._persist_list_screen(
                    campaign_id=campaign_id, run_id=run_id, shop_id=shop['id'], scan_id=scan_id,
                    screen_no=screen_no, res=res, cards=self._list_only_cards(cards),
                    unrecognized=unrecognized, end_marker=bool(end_marker),
                    signature=signature, raw_lines=self._raw_lines(res), timing=timing)
                ctx['last_anchor'] = anchor
                prev_cards = cards
                prev_end = bool(end_marker)
                current_screen_persisted = True
            else:
                with timing.phase('ocr_extract', 'extract list cards (resume anchor)'):
                    prev_cards, _unrec = parsing.extract_list_cards(
                        res.lines, shop, screen_no=screen_no)
                    prev_end = bool(parsing.list_end_marker(res.lines))
                    saved = json.loads((store.get_list_scan(scan_id) or {}).get('anchor_json') or '{}')
                    anchor = {'screen_no': screen_no,
                              'screen_sig': saved.get('screen_sig') or parsing.list_signature(res.lines),
                              'end_marker': prev_end}
                    ctx['last_anchor'] = anchor
            self._check_stop_requested()
            if prev_end:
                return self._finish_list_complete(ctx, scan_id, anchor, scan_started, timing)
            if screen_no >= int(max_screens) or self.clock() >= deadline:
                store.update_scan_anchor(scan_id, anchor=anchor)
                return {'status': 'completed_slice', 'stop_code': 'slice_limit',
                        'stop_detail': f'达到列表扫描切片上限（screens={screen_no}, max_screens={max_screens}, '
                                       f'max_seconds={max_seconds}），保留断点可续扫',
                        'scan_id': scan_id, 'scan_status': 'in_progress',
                        'l1_complete': False}

            advanced = None
            human.pause(0.6, 1.4)
            human.micro_break_if_due(screen_no)
            for attempt in range(2):
                self._check_stop_requested()
                if self.legacy_list_capture:
                    # 基线路径：斜向拟人 input swipe
                    with timing.phase('navigation', 'list swipe'):
                        gate.swipe(540, 1920, 540, 680, 470)
                    timing.counter('list_swipe')
                    if human.scale() > 0:
                        human.pause(0.55, 0.85)
                    else:
                        self.sleep(0.05)
                else:
                    # 优化路径：斜向拟人 input swipe + 滑后自然惯性静置
                    with timing.phase('navigation', 'list humanized scroll'):
                        gate.drag_scroll(540, 1920, 680)
                    timing.counter('list_swipe')
                cand = self._list_capture(timing)
                _, handled_sel = self._check_ocr_page(ctx, cand, is_list=True)
                if handled_sel:
                    cand = self._list_capture(timing)
                    self._check_ocr_page(ctx, cand, is_list=True)
                self._list_check_info(ctx, texts=_ocr_texts(cand))
                with timing.phase('ocr_extract', 'list advance check'):
                    cand_cards, cand_unrec = parsing.extract_list_cards(
                        cand.lines, shop, screen_no=screen_no + 1)
                    cand_end = parsing.list_end_marker(cand.lines)
                    ok = parsing.cards_advanced(prev_cards, cand_cards, before_end=prev_end,
                                                cand_end=cand_end)
                    if self.legacy_list_capture:
                        # 基线路径：不预取，下一屏落库时再次聚类解析（与既有 runner 逐屏流程一致）
                        cand_pack = None
                    else:
                        cand_sig = parsing.list_signature(cand.lines)
                        cand_pack = (cand_cards, cand_unrec, bool(cand_end), cand_sig)
                if ok:
                    advanced = (cand, cand_pack)
                    break
                timing.counter('empty_scroll')
                store.record_run_event(run_id, 'list_no_progress', unit_key=f'scan:{scan_id}',
                                       outcome='no_advance', reason_code='empty_scroll',
                                       detail=f'attempt={attempt + 1} screen={screen_no}',
                                       now=self.now_fn())
            if advanced is None and not self.legacy_list_capture:
                # 快速路径只 OCR 列表内容带：末页标记若位于带外，用标准全屏 OCR 确认一次再判定（不降低判定标准）
                with timing.phase('ocr_list', 'full screen confirm OCR'):
                    full = gate.capture_ocr()
                _, handled_sel = self._check_ocr_page(ctx, full, is_list=True)
                if handled_sel:
                    with timing.phase('ocr_list', 'full screen confirm OCR'):
                        full = gate.capture_ocr()
                    self._check_ocr_page(ctx, full, is_list=True)
                self._list_check_info(ctx, texts=_ocr_texts(full))
                if parsing.list_end_marker(full.lines) and not parsing.list_end_marker(res.lines):
                    with timing.phase('ocr_extract', 'extract list cards (end screen)'):
                        end_cards, end_unrec = parsing.extract_list_cards(
                            full.lines, shop, screen_no=screen_no + 1)
                        end_sig = parsing.list_signature(full.lines)
                    if end_sig != (anchor.get('screen_sig') or ''):
                        screen_no += 1
                        anchor = self._persist_list_screen(
                            campaign_id=campaign_id, run_id=run_id, shop_id=shop['id'],
                            scan_id=scan_id, screen_no=screen_no, res=full,
                            cards=self._list_only_cards(end_cards), unrecognized=end_unrec,
                            end_marker=True, signature=end_sig,
                            raw_lines=self._raw_lines(full), timing=timing)
                    return self._finish_list_complete(ctx, scan_id, anchor, scan_started, timing)
            if advanced is None:
                timing.counter('no_progress_pause')
                wall_ms = max(0, int(round((self.clock() - scan_started) * 1000)))
                store.finish_list_scan(
                    scan_id, 'paused_no_progress', end_marker=False, gap_detected=True,
                    wall_ms=wall_ms,
                    stop_reason='列表连续两次无有效进展且未见可靠末页标记，暂停（不认定完成/不推断下架）',
                    anchor=anchor, now=self.now_fn())
                store.record_run_event(run_id, 'list_scan_finish', unit_key=f'scan:{scan_id}',
                                       outcome='paused_no_progress', reason_code='list_no_progress',
                                       now=self.now_fn())
                return {'status': 'paused_owner', 'stop_code': 'list_no_progress',
                        'stop_detail': '列表连续两次无有效进展且无末页标记', 'scan_id': scan_id,
                        'scan_status': 'paused_no_progress', 'l1_complete': False}
            res, prefetched = advanced
            current_screen_persisted = False

    # ------------------------------------------------------------------ 定向商品（直连详情，不依赖动态列表切片）
    def _run_direct_impl(self, ctx: dict, items: list[str], *, max_products: int,
                         max_seconds: float, mode: str, timing: TimingRecorder) -> dict[str, Any]:
        store = self.store
        run_id = ctx['run_id']
        shop = ctx['shop']
        deadline = self.clock() + float(max_seconds)
        for item_id in items:
            self._check_stop_requested()
            if ctx['products_processed'] >= int(max_products):
                return {'status': 'completed_slice', 'stop_code': 'slice_limit',
                        'stop_detail': '达到定向商品数量上限', 'scan_id': None}
            if self.clock() >= deadline:
                return {'status': 'completed_slice', 'stop_code': 'time_limit',
                        'stop_detail': '切片时限到达，定向商品未全部处理完', 'scan_id': None}
            self._wait_item_interval(ctx, timing, deadline)
            if self.clock() >= deadline:
                return {'status': 'completed_slice', 'stop_code': 'time_limit',
                        'stop_detail': '切片时限到达，定向商品未全部处理完', 'scan_id': None}
            url = f'https://item.taobao.com/item.htm?id={item_id}'
            outcome = self._process_card(ctx, None, shop, mode, timing, 0,
                                         direct_url=url, direct_key=item_id)
            skip_statuses = ('skipped_completed', 'skipped_identity_resolved', 'other_brand',
                             'same_scan_reused')
            if outcome.get('status') not in skip_statuses and outcome.get('count_toward_slice', True):
                ctx['products_processed'] += 1
            if outcome.get('paused'):
                return {'status': 'paused_owner', 'stop_code': 'detail_open_failed_twice',
                        'stop_detail': outcome.get('reason', '连续两次详情打开失败'),
                        'scan_id': None}
            store.heartbeat_run(run_id, now=self.now_fn(), steps_delta=1,
                                last_unit_key=f"product:direct:{item_id}")
            self._check_stop_requested()
        return {'status': 'completed_slice', 'stop_code': 'direct_items_done',
                'stop_detail': f'定向商品处理完成（{len(items)} 件）', 'scan_id': None}

    def _verify_direct_shop_context(self, ctx: dict, ui, shop: dict, timing: TimingRecorder) -> dict | None:
        """定向详情页：点底部“店铺”按钮进入该商品所属店铺页，核对店铺归属（Intent ID 或店铺页 OCR 配置店铺名）后返回详情。"""
        gate = self.gate
        target = None
        for n in getattr(ui, 'taobao', []):
            if not getattr(n, 'bounds', None):
                continue
            desc = getattr(n, 'desc', '') or ''
            text = getattr(n, 'text', '') or ''
            label = desc + '|' + text
            if '店铺' in label and n.bounds[1] >= 2150 and (not desc or desc.startswith('店铺,') or text == '店铺'):
                target = n
                if desc.startswith('店铺,'):
                    break
        if target is None:
            return None
        x1, y1, x2, y2 = target.bounds
        with timing.phase('navigation', 'direct shop entry tap'):
            gate.tap((x1 + x2) // 2, (y1 + y2) // 2)
        timing.counter('direct_shop_entry')
        self.sleep(0.6)
        info = self._wait_short_activity(('ShopActivity',), tries=10)
        info, _ = self._check_page(ctx, info)
        short = info.get('short', '')
        ids = parsing.parse_shop_intent(info.get('intent', ''))
        seller_ok = bool(shop.get('seller_id') and ids.get('seller_id')
                         and str(ids['seller_id']) == str(shop['seller_id']))
        shop_ok = bool(shop.get('shop_id') and ids.get('shop_id')
                       and str(ids['shop_id']) == str(shop['shop_id']))
        name_seen = False
        if short == 'ShopActivity':
            try:
                with timing.phase('ocr_list', 'direct shop page OCR'):
                    sres = gate.capture_ocr()
                self._check_ocr_page(ctx, sres, info=info, is_list=False)
                target_norm = util.norm_label(shop.get('name', ''))
                name_seen = bool(target_norm and target_norm in util.norm_label(_ocr_joined(sres)))
            except AccessBlocked:
                raise
            except Exception:
                name_seen = False
        shop_verified = bool(seller_ok or (shop_ok and name_seen) or (short == 'ShopActivity' and name_seen))
        evidence = {
            'entry': 'detail_bottom_shop_button', 'activity_short': short,
            'shop_id': ids.get('shop_id', ''), 'seller_id': ids.get('seller_id', ''),
            'seller_match': seller_ok, 'shop_match': shop_ok, 'shop_name_seen': name_seen,
            'shop_verified': shop_verified,
            'verification_method': ('intent_ids' if (seller_ok or shop_ok)
                                    else ('detail_shop_button_shop_name_ocr' if shop_verified else 'unverified')),
            'note': '定向商品详情页点击“店铺”进入该商品所属店铺页：优先核对 Intent 的 shopId/sellerId；'
                    '本页 Intent 仅含 extras 时以店铺页 OCR/UI 中匹配配置店铺名（龙牙官方旗舰店）作为店铺归属证据',
        }
        info2: dict = {}
        try:
            with timing.phase('navigation', 'direct shop back to detail'):
                gate.back()
            timing.counter('back')
            self.sleep(0.5)
            info2 = self._wait_short_activity(('TTDetailActivity',), tries=10)
        except AccessBlocked:
            raise
        except Exception:
            info2 = {}
        ui2 = None
        if info2.get('short') == 'TTDetailActivity':
            try:
                ui2 = gate.dump_ui()
            except AccessBlocked:
                raise
            except Exception:
                ui2 = None
        evidence['back_activity'] = info2.get('short', '')
        return {'ui': ui2, 'seller_id': ids.get('seller_id', '') if seller_ok else '',
                'shop_verified': shop_verified, 'evidence': evidence}

    # ------------------------------------------------------------------ 单卡处理
    def _process_card(self, ctx: dict, card: dict | None, shop: dict, mode: str,
                      timing: TimingRecorder, scan_id: int, *,
                      direct_url: str = '', direct_key: str = '',
                      known_shop_info: dict | None = None) -> dict[str, Any]:
        store = self.store
        gate = self.gate
        campaign_id = ctx['campaign_id']
        run_id = ctx['run_id']
        direct = bool(direct_url)
        card_id = int(card['id']) if card else 0
        unit_key = f"product:direct:{direct_key}" if direct else f"product:{card['card_key']}"
        timing.unit_key = unit_key
        # 明确其他品牌：仅保留发现记录，不进详情（仅列表卡路径）
        if not direct and card.get('brand_hint') == 'other':
            store.update_card_resolution(card_id, 'other_brand', note=card.get('brand_evidence', ''),
                                         now=self.now_fn())
            timing.counter('other_brand_skipped')
            store.record_run_event(run_id, 'card_skip', unit_key=unit_key, outcome='other_brand',
                                   reason_code='list_brand_evidence',
                                   detail=card.get('brand_evidence', ''), now=self.now_fn())
            return {'status': 'other_brand', 'product_id': None, 'paused': False}
        # 位置键/card_key 仅本次扫描观测：仅“同扫描 + 可信锚点原地续扫”可复用已确证关联；
        # 新扫描必须重新进入详情核对真实 item_id + 卖家归属，禁止按旧位置静默绑定旧商品。
        same_scan_trusted = bool(not direct and ctx.get('anchor_verified')
                                 and ctx.get('resumed_scan_id') == scan_id)
        if same_scan_trusted:
            prior = store.find_same_scan_verified_link(scan_id, card['card_key'])
            if (prior and prior.get('identity_status') == 'verified' and prior.get('item_id')
                    and prior.get('observation_exists')):
                l2_done = prior.get('l2_status') in ('complete', 'limited_complete')
                status = 'completed' if (mode == 'l1_l2' and l2_done) else 'l1_complete'
                store.update_card_resolution(card_id, status, product_id=int(prior['product_id']),
                                             note='同扫描可信锚点恢复复用，不重复进详情/观察',
                                             now=self.now_fn())
                timing.counter('same_scan_anchor_reused')
                store.record_run_event(run_id, 'card_skip', unit_key=unit_key,
                                       outcome='same_scan_reused',
                                       reason_code='same_scan_trusted_anchor',
                                       detail=f"product_id={prior['product_id']}", now=self.now_fn())
                return {'status': 'same_scan_reused', 'product_id': int(prior['product_id']),
                        'paused': False}
        if not direct and card.get('status') != 'pending':
            timing.counter('queue_card_retried')
        # 打开详情：有限重试（单卡最多2次）
        ui = None
        intent: dict = {}
        t0 = self.clock()
        for attempt in range(2):
            if (attempt == 0 and not direct and isinstance(known_shop_info, dict)
                    and known_shop_info.get('short') == 'ShopActivity'):
                info, _ = self._check_page(ctx, known_shop_info)
                known_shop_info = None
            else:
                info, _ = self._check_page(ctx, gate.act_info())
            short = info.get('short', '')
            if not direct and short != 'ShopActivity':
                # 不在店铺列表时绝不再按列表坐标盲点；仅有限返回后由下一次受限尝试处理
                store.record_run_event(run_id, 'detail_open_attempt', unit_key=unit_key,
                                       outcome='failed', reason_code='not_shop_activity',
                                       detail=f"attempt={attempt + 1} activity={short or '未知'}",
                                       now=self.now_fn())
                try:
                    with timing.phase('navigation', 'recover back to list'):
                        gate.back()
                    timing.counter('back')
                except AccessBlocked:
                    raise
                except Exception:
                    pass
                self.sleep(0.45)
                self._wait_short_activity(('ShopActivity',), tries=8)
                continue
            if direct:
                with timing.phase('navigation', 'open direct item'):
                    gate.start_url(direct_url)
                timing.counter('detail_open_attempt')
            else:
                # App 内列表点卡：点卡前自然阅读停顿（受 ECOM_HUMAN_SCALE 控制，测试=0 无等待）
                human.pause(1.2, 2.8)
                with timing.phase('navigation', 'tap list card'):
                    gate.tap(int(card.get('tap_x') or 0), int(card.get('tap_y') or 0))
                timing.counter('detail_open_attempt')
            info = self._wait_detail_activity(ctx)
            if info.get('short') != 'TTDetailActivity':
                store.record_run_event(run_id, 'detail_open_attempt', unit_key=unit_key,
                                       outcome='failed', reason_code='not_detail_activity',
                                       detail=f"attempt={attempt + 1} activity={info.get('short', '')}",
                                       now=self.now_fn())
                continue
            # 进入详情页后短暂停顿待渲染就绪，再读 XML（自然阅读停留与概率轻滑在读取后执行，避免标题截图偏移）
            human.pause(0.5, 1.1)
            with timing.phase('xml_dump', 'detail xml dump'):
                if hasattr(gate.device, 'wait_detail_ui'):
                    ui = gate.wait_detail_ui(22.0, skip_initial_act_check=True)
                else:
                    ui = gate.dump_ui()
            if ui is None:
                store.record_run_event(run_id, 'detail_open_attempt', unit_key=unit_key,
                                       outcome='failed', reason_code='dump_ui_none',
                                       detail=f'attempt={attempt + 1}', now=self.now_fn())
                # 回到列表后再重试，避免在详情页上盲点列表坐标
                try:
                    cur_short = gate.act_info().get('short', '')
                    if cur_short != 'ShopActivity':
                        with timing.phase('navigation', 'recover back to list'):
                            gate.back()
                        self.sleep(0.5)
                        self._wait_short_activity(('ShopActivity',), tries=8)
                except AccessBlocked:
                    raise
                except Exception:
                    pass
                continue
            ui_words = ui.words()
            info, _ = self._check_page(ctx, info, texts=ui_words)
            words = ' '.join(ui_words)
            if BLOCK_RE.search(words):
                m = BLOCK_RE.search(words)
                raise AccessBlocked(m.group(0) if m else '验证页面关键字')
            intent = parsing.parse_detail_intent(info.get('intent', ''))
            timing.counter('detail_enter')
            ctx['consecutive_detail_failures'] = 0
            break
        if ui is None:
            ctx['consecutive_detail_failures'] = int(ctx.get('consecutive_detail_failures', 0)) + 1
            if not direct:
                store.update_card_resolution(card_id, 'failed_detail',
                                             note='详情打开/读取连续失败（已有限重试）', now=self.now_fn())
            timing.counter('detail_open_failed')
            # 尝试回到列表上下文
            try:
                if gate.act_info().get('short') != 'ShopActivity':
                    with timing.phase('navigation', 'recover back to list'):
                        gate.back()
            except AccessBlocked:
                raise
            except Exception:
                pass
            if int(ctx.get('consecutive_detail_failures', 0)) >= 2:
                store.record_run_event(run_id, 'detail_pause', unit_key=unit_key,
                                       outcome='paused_owner', reason_code='detail_open_failed_twice',
                                       detail='连续两张卡详情打开失败，暂停等 Owner',
                                       now=self.now_fn())
                return {'status': 'failed_detail', 'product_id': None, 'paused': True,
                        'reason': '连续两次详情打开失败，暂停等待 Owner'}
            return {'status': 'failed_detail', 'product_id': None, 'paused': False}
        # 原始详情证据先于解析落库
        direct_identity = None
        direct_shop_verified = False
        if direct and (not intent.get('seller_id') or not intent.get('title')):
            # 直连 Intent 缺少 list 卡片附带的 title/pic_path：从详情页底部“店铺”按钮进入该商品所属店铺页，
            # 以店铺 Intent 的 shopId/sellerId 或店铺页配置店铺名核对后再返回详情（不伪造 Intent 参数）。
            verified = self._verify_direct_shop_context(ctx, ui, shop, timing)
            if verified:
                direct_identity = verified.get('evidence')
                direct_shop_verified = bool(verified.get('shop_verified'))
                if verified.get('ui') is not None:
                    ui = verified['ui']
                store.record_run_event(
                    run_id, 'direct_identity', unit_key=unit_key,
                    outcome='verified' if direct_shop_verified else 'pending',
                    reason_code='detail_shop_entry', detail=json.dumps(verified.get('evidence') or {}, ensure_ascii=False)[:300],
                    now=self.now_fn())
        ev_payload = parsing.collect_detail_evidence(ui, intent, card, shop)
        if direct_identity:
            ev_payload['direct_identity_verification'] = direct_identity
        with timing.phase('db_commit', 'detail raw evidence'):
            detail_ev = self.evidence.record_json(
                'detail_xml_whitelist', ev_payload, source='detail_ui_intent',
                campaign_id=campaign_id, run_id=run_id, shop_id=shop['id'],
                note='详情页白名单原文与 Intent 参数（解析前保存）')
        with timing.phase('ocr_extract', 'parse detail'):
            detail = parsing.parse_detail(ui, intent, card, shop, direct=direct,
                                          direct_shop_verified=direct_shop_verified)
        # 详情页有限滚动补采（仅真机设备提供该方法；离线 FakeDevice 保持原流程）；先收集再与 L1 同事务提交
        extras_data = None
        # L1-only 只采核心身份/标题/展示价/销量；评价数量/参数/卖点属 L2 范围，跳过滚动补采
        # 以减少无效滚动、整屏 OCR 与 UI 读取（仍保留顶部主页面已暴露的字段）。
        if hasattr(gate.device, 'collect_detail_extras') and mode != 'l1_only':
            try:
                with timing.phase('page_wait', 'detail extras scroll'):
                    extras = gate.collect_detail_extras() or {}
                if extras.get('review_entry_raw') and not detail.get('review_entry_raw'):
                    detail['review_entry_raw'] = str(extras['review_entry_raw'])[:80]
                for attr in extras.get('attributes') or []:
                    if attr and attr not in detail['attributes']:
                        detail['attributes'].append(attr)
                if extras.get('review_entry_raw') or extras.get('attributes') or extras.get('selling_point_lines'):
                    extras_data = {
                        'review_entry_raw': extras.get('review_entry_raw', ''),
                        'review_detail_raw': extras.get('review_detail_raw', ''),
                        'attributes': extras.get('attributes', []),
                        'selling_point_lines': extras.get('selling_point_lines', []),
                        'screens': extras.get('screens', 0),
                        'ocr_line_count': extras.get('ocr_line_count', 0),
                        'ui_word_count': extras.get('ui_word_count', 0),
                        'note': '详情页向下有限滚动(最多2屏)后的评价数量/结构化参数/详情图文卖点OCR原文；已回滚到顶部后再开SKU面板',
                    }
            except AccessBlocked:
                raise
            except Exception:
                extras_data = None
        item_id = detail['item_id'] or None
        identity_notes = '；'.join(detail['identity_reasons'])
        prior_product = (store.get_product_by_item(shop['id'], detail['item_id'])
                         if detail['identity_status'] == 'verified' and item_id else None)
        prior_l1 = ([o for o in store.get_product_observations(int(prior_product['id']))
                     if int(o['campaign_id']) == int(campaign_id)] if prior_product else [])
        known_before = prior_product is not None
        l2_only_resume = bool(prior_l1) and (
            prior_l1[-1]['identity_status'] == detail['identity_status'])
        if not direct and known_before:
            timing.counter('revisit_reverified')
        if detail['identity_status'] != 'verified' and item_id:
            identity_notes = (identity_notes + f'；详情Intent商品ID={item_id}（未并入已确认实体）').strip('；')
        observed_at = self.now_fn()
        fields_requested = [
            'title_full', 'title_source', 'title_raw_intent', 'title_nodes_raw',
            'prices', 'display_price_cents', 'display_price_label', 'sales_raw',
            'review_entry_raw', 'discounts', 'attributes', 'sku_hint', 'image_ref',
            'display_price_status', 'display_price_reason', 'display_price_conflict',
            'display_price_currency', 'display_price_source', 'price_conditions',
            'sales_scope', 'intent_price_raw', 'intent_price_role']
        fields_unknown = [k for k, v in {
            'sales_raw': detail['sales_raw'], 'review_entry_raw': detail['review_entry_raw'],
            'attributes': detail['attributes'], 'discounts': detail['discounts'],
        }.items() if not v]
        if detail.get('display_price_status') not in ('ok', 'conditional'):
            fields_unknown.append('display_price')
        fields = {
            'title_full': detail['title_full'],
            'title_source': detail['title_source'],
            'title_raw_intent': detail['title_intent_raw'],
            'title_nodes_raw': ev_payload.get('title_nodes_raw', []),
            'prices': detail['prices'],
            'display_price_cents': detail['display_price_cents'],
            'display_price_label': detail['display_price_label'],
            'display_price_status': detail['display_price_status'],
            'display_price_reason': detail['display_price_reason'],
            'display_price_conflict': detail['display_price_conflict'],
            'display_price_currency': detail['display_price_currency'],
            'display_price_source': detail['display_price_source'],
            'price_conditions': detail.get('price_conditions', []),
            'sales_raw': detail['sales_raw'],
            'sales_scope': detail.get('sales_scope', ''),
            'intent_price_raw': detail.get('intent_price_raw', ''),
            'intent_price_role': detail.get('intent_price_role', 'auxiliary_only'),
            'review_entry_raw': detail['review_entry_raw'],
            'discounts': detail['discounts'],
            'attributes': detail['attributes'],
            'sku_hint': detail['sku_hint'],
            'image_ref': detail['image_ref'],
        }
        semantics_notes = '；'.join([
            f"price_status={detail['display_price_status']}",
            f"price_reason={detail['display_price_reason']}",
            f"price_currency={detail['display_price_currency']}",
            f"price_source={detail['display_price_source']}",
            f"price_conflict={1 if detail['display_price_conflict'] else 0}",
            f"price_observed_at={observed_at}",
            f"sales_scope={detail.get('sales_scope') or 'unknown'}",
            f"intent_price_role={detail.get('intent_price_role', 'auxiliary_only')}",
            f"quantity_spec_scope={detail.get('quantity_spec_scope', 'L2')}",
            'display_price_not_transaction_price',
        ])
        obs_notes = '；'.join(x for x in [
            ('；'.join(detail['identity_reasons']) if detail['identity_status'] != 'verified' else ''),
            semantics_notes,
        ] if x)
        temp_key = (f"unresolved:direct:{direct_key}" if direct
                    else f"unresolved:{scan_id}:{card_id}")
        initial_card_status = (
            'l1_complete' if detail['identity_status'] == 'verified' else
            'conflict' if detail['identity_status'] == 'conflict' else
            'other_brand' if detail['identity_status'] == 'other_brand' else 'pending_identity')
        unit_ms = int(round((self.clock() - t0) * 1000))
        obs_payload = {
            'campaign_id': campaign_id, 'run_id': run_id,
            'identity_status': detail['identity_status'],
            'brand_state': detail['brand_state'], 'fields': fields,
            'evidence_id': detail_ev,
            'observation_kind': 'l1_initial' if not prior_l1 else 'l1_identity_update',
            'fields_requested': fields_requested, 'fields_unknown': fields_unknown,
            'source_level': 'detail_ui_intent_whitelist', 'unit_wall_ms': unit_ms,
            'notes': obs_notes[:500], 'observed_at': observed_at,
        }
        # 卡片/实体/观察同一事务提交（原子边界）；中断只会全部回滚，不会出现半套状态
        with timing.phase('db_commit', 'commit identity + card + L1 observation'):
            commit_res = store.commit_card_l1(
                card_id if not direct else 0, shop_id=shop['id'],
                identity_status=detail['identity_status'], brand_state=detail['brand_state'],
                seller_id=detail['seller_id'], item_id=detail['item_id'] or '',
                temp_key=temp_key, title_display=detail['title_full'],
                title_source=detail['title_source'], title_quality=detail['title_quality'],
                card_status=initial_card_status, notes=identity_notes[:500], now=observed_at,
                observation=obs_payload,
                observation_kind='l1_initial' if not prior_l1 else 'l1_identity_update')
        product_id = int(commit_res['product_id'])
        l1_obs_id = commit_res.get('observation_id')
        if commit_res.get('observation_inserted'):
            timing.counter('l1_observations')
        else:
            timing.counter('l1_resume_skipped')
        if commit_res.get('observation_skipped_duplicate_run'):
            timing.counter('l1_duplicate_in_run_skipped')
        # 标题区域截图（必要小图）与 extras 证据在提交后立即落库（失败不破坏已提交身份/观察一致性）
        title_shot = None
        bounds = detail.get('title_bounds')
        if bounds:
            try:
                with timing.phase('page_wait', 'title region screenshot'):
                    png = gate.capture_region_png('title', bounds)
                if png:
                    with timing.phase('db_commit', 'title screenshot evidence'):
                        title_shot = self.evidence.record_region_screenshot(
                            'screenshot_title', png,
                            region={'x1': bounds[0], 'y1': bounds[1], 'x2': bounds[2], 'y2': bounds[3],
                                    'kind': 'title'},
                            source='detail_title_region', campaign_id=campaign_id, run_id=run_id,
                            shop_id=shop['id'], product_id=product_id,
                            note='完整商品标题区域截图')
                    timing.counter('screenshot_title')
            except AccessBlocked:
                raise
            except Exception:
                title_shot = None
        scroll_extras_ev = None
        if extras_data is not None:
            try:
                with timing.phase('db_commit', 'detail extras evidence'):
                    scroll_extras_ev = self.evidence.record_json(
                        'detail_scroll_extras', extras_data,
                        source='detail_scroll_ocr_ui', campaign_id=campaign_id,
                        run_id=run_id, shop_id=shop['id'], product_id=product_id,
                        note='详情页有限滚动补采原始证据')
                    timing.counter('detail_scroll_extras')
            except AccessBlocked:
                raise
            except Exception:
                scroll_extras_ev = None
        if commit_res.get('observation_inserted'):
            ctx.setdefault('items_processed', []).append({
                'card_id': card_id, 'direct': direct, 'product_id': product_id, 'item_id': detail['item_id'],
                'title': detail['title_full'], 'identity_status': detail['identity_status'],
                'l1_observation_id': l1_obs_id, 'title_screenshot_evidence_id': title_shot,
                'display_price_cents': detail['display_price_cents'],
                'display_price_label': detail['display_price_label'],
                'display_price_status': detail['display_price_status'],
                'display_price_reason': detail['display_price_reason'],
                'display_price_conflict': detail['display_price_conflict'],
                'sales_raw': detail['sales_raw'], 'sales_scope': detail.get('sales_scope', ''),
            })
        identity = detail['identity_status']
        l2_summary = None
        card_status = initial_card_status if identity != 'verified' else 'l1_complete'
        cov_existing = (store.get_sku_coverage(campaign_id, product_id)
                        if identity == 'verified' and mode == 'l1_l2' else None)
        l2_work_needed = bool(identity == 'verified' and mode == 'l1_l2' and not (
            cov_existing and cov_existing.get('l2_status') in ('complete', 'limited_complete')))
        if identity == 'verified' and mode == 'l1_l2':
            if cov_existing and cov_existing.get('l2_status') in ('complete', 'limited_complete'):
                timing.counter('l2_already_complete_skipped')
                card_status = 'completed'
            else:
                if l2_only_resume:
                    timing.counter('l2_resume_only')
                adapter = gate.open_sku_adapter(
                    ui, shop, detail['item_id'], allow_cart_fallback=self.allow_cart_fallback)
                engine = sku.SamplingEngine(
                    store, self.evidence, campaign_id=campaign_id, run_id=run_id,
                    shop_id=shop['id'], product_id=product_id, adapter=adapter,
                    timing=timing, clock=self.clock, now_fn=self.now_fn,
                    unit_key=unit_key, resume=True,
                    probe_oos=bool(getattr(adapter, 'supports_oos_probe', False)))
                l2_summary = engine.run()
                if l2_summary is not None:
                    try:
                        l2_summary['adapter_stats'] = {
                            'read_count': int(getattr(adapter, '_read_count', 0) or 0),
                            'select_count': int(getattr(adapter, '_select_count', 0) or 0),
                            'entry_method': str(getattr(adapter, 'entry_method', '')),
                            'inventory_meta': getattr(adapter, '_inv_meta', {}),
                        }
                    except Exception:
                        pass
                store.record_run_event(
                    run_id, 'sku_session', unit_key=unit_key,
                    outcome=l2_summary.get('completion_status', ''),
                    reason_code=l2_summary.get('status', ''),
                    detail=l2_summary.get('reason', '')[:300], now=self.now_fn())
                l2_status = l2_summary.get('completion_status')
                card_status = 'completed' if l2_status in ('complete', 'limited_complete') else 'l2_partial'
        elif identity == 'verified':
            card_status = 'l1_complete'
        elif identity == 'other_brand':
            card_status = 'other_brand'
        elif identity == 'conflict':
            card_status = 'conflict'
        else:
            card_status = 'pending_identity'
        # 卡片终态先于返回列表落库：返回失败时卡/实体/观察仍一致闭环，不留半套状态
        if not direct:
            store.update_card_resolution(card_id, card_status, product_id=product_id,
                                         note=('l2=' + str(l2_summary.get('completion_status'))
                                               if l2_summary else identity), now=self.now_fn())
        # 详情页完成读取与截图后：长尾自然阅读停留 + 约 35% 概率小幅拟人轻滑浏览（SCALE=0 时不执行）
        if human.scale() > 0:
            human.read_pause()
            if random.random() < 0.35:
                bx = random.randint(460, 620)
                by1 = random.randint(1520, 1680)
                by2 = by1 - random.randint(220, 380)
                bdur = random.randint(380, 560)
                with timing.phase('navigation', 'detail natural browse swipe'):
                    gate.swipe(bx, by1, bx, by2, bdur)
                timing.counter('detail_browse_swipe')
                human.pause(0.8, 1.6)
        # 回到列表（定向商品不需要返回列表：退出当前详情即可；如被阻断在异常路径上，AccessBlocked 直接冒泡）
        return_info: dict | None = None
        if direct:
            try:
                if gate.act_info().get('short') == 'TTDetailActivity':
                    with timing.phase('navigation', 'direct leave detail'):
                        gate.back()
                    timing.counter('back')
                    if human.scale() > 0:
                        human.pause(0.35, 0.75)
                    else:
                        self.sleep(0.3)
            except AccessBlocked:
                raise
            except Exception:
                pass
            res_back = None
        else:
            res_back = self._return_to_list(ctx, shop, timing)
            return_info = ctx.pop('_last_return_info', None)
            # 访问若干件后按概率短暂微休息（受 ECOM_HUMAN_SCALE 控制，测试=0 无等待）
            human.micro_break_if_due(int(ctx.get('products_processed', 0)) + 1)
        unit_ms = int(round((self.clock() - t0) * 1000))
        l2_row = None
        if l2_summary and l2_summary.get('session_id'):
            try:
                l2_row = store.get_sku_session(int(l2_summary['session_id']))
            except Exception:
                l2_row = None
        ctx.setdefault('product_timings', []).append({
            'product_id': product_id, 'item_id': detail.get('item_id') or '',
            'title': detail.get('title_full') or '', 'wall_ms': unit_ms,
            'card_status': card_status,
            'l2_completion': (l2_summary or {}).get('completion_status', ''),
            'l2_wall_ms': None if l2_row is None else l2_row.get('wall_ms'),
            'l2_session_id': (l2_summary or {}).get('session_id'),
        })
        if l2_only_resume:
            timing.counter('l2_resumed_products')
        timing.unit_key = f'run:{run_id}'
        if l2_summary is not None:
            ctx.setdefault('l2_summaries', []).append(l2_summary)
        count_toward_slice = not (known_before and not l2_work_needed)
        return {'status': card_status, 'product_id': product_id, 'paused': False,
                'l2_summary': l2_summary, 'count_toward_slice': count_toward_slice,
                'res_back': res_back, 'return_info': return_info,
                'entered_detail': True, 'title_full': detail.get('title_full') or ''}

    def _return_to_list(self, ctx: dict, shop: dict, timing: TimingRecorder):
        """有限、安全地从详情返回店铺全部宝贝列表。

        正常店铺首页/弹层场景：先核对列表 OCR；若是首页/弹层，尝试“全部宝贝”入口，
        失败时仅用系统返回键关闭弹层后重试（不点交易/账户/关注等按钮）。次数用尽或
        非 AccessBlocked 导航失败抛 ReturnToListError，由 run() 结算为 blocked_error。
        """
        gate = self.gate
        last_error = ''
        next_info: dict | None = None
        for attempt in range(4):
            raw_info = next_info if next_info is not None else gate.act_info()
            next_info = None
            info, _ = self._check_page(ctx, raw_info)
            short = info.get('short', '')
            if short == 'ShopActivity':
                res = None
                try:
                    res = self._list_capture(timing)
                    info_after, handled_ocr = self._check_ocr_page(ctx, res, info=info)
                    if handled_ocr:
                        info = info_after or info
                        continue
                except AccessBlocked:
                    raise
                except Exception as exc:
                    last_error = f'{type(exc).__name__}: {exc}'
                # 本轮已核验当前店铺上下文（复用或打开店铺页时核对店名/ID）；从详情返回的
                # 同一 ShopActivity 列表页即使顶部店铺名折叠、Intent 无 ID，也沿用本轮已核验上下文。
                context_ok = bool(ctx.get('shop_context_verified'))
                if (res is not None and parsing.is_list_ocr(res.lines)
                        and (context_ok or self._shop_context_matches(info, res, shop))):
                    ctx['_last_return_info'] = info
                    return res
                # 正常店铺首页/弹层：先走“全部宝贝”入口；失败则有限安全返回关闭弹层后重试
                try:
                    entered = self._enter_all_items(ctx, shop, timing, initial_res=res, initial_info=info)
                    info2 = ctx.pop('_last_list_info', None) or gate.act_info()
                    if (parsing.is_list_ocr(entered.lines)
                            and (context_ok or self._shop_context_matches(info2, entered, shop))):
                        ctx['_last_return_info'] = info2
                        return entered
                    last_error = '进入后未确认为当前店铺列表页'
                except AccessBlocked:
                    raise
                except Exception as exc:
                    last_error = f'{type(exc).__name__}: {exc}'
                timing.counter('return_shop_home_recovery')
                if attempt < 3:
                    try:
                        with timing.phase('navigation', 'dismiss shop overlay/back'):
                            gate.back()
                        timing.counter('back')
                        if human.scale() > 0:
                            human.pause(0.45, 0.85)
                        else:
                            self.sleep(0.25)
                        next_info = self._wait_short_activity(('ShopActivity',), tries=8)
                    except AccessBlocked:
                        raise
                    except Exception as exc:
                        last_error = f'{type(exc).__name__}: {exc}'
                    continue
                break
            # 仍在详情/弹层/其它临时页面：只做有限次正常返回，等待实际回到 ShopActivity（避免 TTDetailActivity 立即返回触发双按返回）
            try:
                with timing.phase('navigation', 'back to list'):
                    gate.back()
                timing.counter('back')
            except AccessBlocked:
                raise
            except Exception as exc:
                last_error = f'{type(exc).__name__}: {exc}'
            if human.scale() > 0:
                human.pause(0.45, 0.85)
            else:
                self.sleep(0.25)
            try:
                next_info = self._wait_short_activity(('ShopActivity',), tries=8)
            except AccessBlocked:
                raise
            except Exception as exc:
                last_error = f'{type(exc).__name__}: {exc}'
        raise ReturnToListError(
            '无法确认返回店铺全部宝贝列表' + (f'（{last_error[:200]}）' if last_error else ''))


def check_limits_wall_only(now: float, deadline: float) -> bool:
    return now >= deadline
