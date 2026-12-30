"""设备访问抽象与安全闸门。

- 真机只走 ADB + uiautomator XML + 本机 OCR；不切换自动化框架。
- SafetyGate 在任何一次读取/动作抛出 AccessBlocked 后立即锁死；之后所有调用在本地拒绝，
  不再触达底层设备（保证验证页后零后续设备动作）。
- 区域截图只在内存裁剪，只返回必要小图字节；不保存整屏截图。
"""
from __future__ import annotations

import gzip
import os
import re
import struct
import subprocess
import tempfile
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable
import json

import human
from ui import AccessBlocked, BLOCK_RE, UI, parse_ui

TAOBAO_PACKAGE = 'com.taobao.taobao'
ACTIVITY_SHOP = 'ShopActivity'
ACTIVITY_DETAIL = 'TTDetailActivity'
VERIFY_ACTIVITIES = ('Ext2ContainerActivity', 'AlibcLoginActivity')
LOGIN_ACTIVITIES = ('UserLoginActivity', 'AlibcLoginActivity')

VERIFY_TEXT_RE = re.compile(
    r'滑动验证|安全验证|访问受限|访问频繁|操作频繁|验证码|拖动滑块|异常访问|'
    r'请完成验证|风险提示|账号异常|行为验证|人机验证|身份验证|二次验证|'
    r'验证失败|访问异常|拖放|指定区域|完成拼图|图片验证|请完成安全验证|'
    r'点击完成验证|点选.*文字|拖动.*完成|安全验证页'
)
RELOGIN_TEXT_RE = re.compile(
    r'请先登录|立即登录|登录后|请登录|本机号码一键登录|手机号一键登录|'
    r'账号登录|其他登录方式|短信验证码登录|密码登录|重新登录|登录已过期|'
    r'登录失效|授权登录|选择登录账号|切换账号登录'
)
ORDINARY_SELECTOR_CUE_RE = re.compile(r'切换账号|选择账号')
ACTIVE_SESSION_PROOF_RE = re.compile(r'当前登录|已登录|当前账号|退出登录')

PAGE_NORMAL_LIST = 'normal_list'
PAGE_NORMAL_SHOP = 'normal_shop'
PAGE_NORMAL_DETAIL = 'normal_detail'
PAGE_NORMAL_NAV = 'normal_nav'
NAV_ACTIVITIES = ('Welcome', 'TBMainActivity', 'WeexV2Activity')
PAGE_ORDINARY_ACCOUNT_SELECTOR = 'ordinary_account_selector'
PAGE_RELOGIN_AUTH = 'relogin_auth'
PAGE_SECURITY_VERIFY = 'security_verify'
PAGE_UNKNOWN = 'unknown_page'

DEVICE_COUNTER_KEYS = ('act_info', 'dump_ui', 'capture_ocr', 'screencap', 'tap', 'swipe',
                       'drag_scroll', 'back', 'start_url', 'region_png', 'gallery_tap',
                       'fast_capture', 'fast_fallback')


def is_access_blocked(exc: BaseException) -> bool:
    return isinstance(exc, AccessBlocked) or 'AccessBlocked' in [c.__name__ for c in type(exc).__mro__]


def is_verify_activity(short: str) -> bool:
    return bool(short) and (short in VERIFY_ACTIVITIES or 'Security' in short
                            or 'Verify' in short or 'Captcha' in short)


def is_login_activity(short: str) -> bool:
    return bool(short) and (short in LOGIN_ACTIVITIES or 'Login' in short)


def is_blocked_activity(short: str) -> bool:
    return is_verify_activity(short) or is_login_activity(short)


def classify_page(activity_short: str, *, package: str = '',
                  texts: Iterable[str] = (), is_list: bool = False,
                  allow_nav_activities: bool = False) -> dict[str, Any]:
    """确定性页面分类（默认 fail-closed）。

    分类：
    - security_verify：滑块/验证码/风控/安全验证 -> 立即停止
    - relogin_auth：UserLoginActivity/登录失效/重新认证/一键登录等 -> 立即停止，严禁自动点账号
    - ordinary_account_selector：仅在明确非登录非验证 Activity 且同时出现已认证会话证明与
      普通切换提示、且零登录/验证关键词时认定；仍要求本机显式 Owner 配置与唯一匹配，否则阻断
    - normal_list / normal_shop / normal_detail：正常淘宝店铺/详情页
    - normal_nav：仅在显式 allow_nav_activities=True（进店导航阶段）时放行 Welcome /
      TBMainActivity / WeexV2Activity 等常规淘宝导航页容器；登录/验证 Activity 与
      登录/验证文案始终先于本分支拦截，非淘宝包名也始终阻断
    - unknown_page：空/非淘宝/未识别/含混页面 -> fail-closed
    """
    short = str(activity_short or '').strip()
    pkg = str(package or '').strip()
    joined = ' '.join(str(t or '').strip() for t in (texts or ()) if str(t or '').strip())
    if is_verify_activity(short):
        return {'category': PAGE_SECURITY_VERIFY, 'reason': f'verify_activity:{short}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    vm = VERIFY_TEXT_RE.search(joined)
    if vm:
        return {'category': PAGE_SECURITY_VERIFY, 'reason': f'verify_text:{vm.group(0)}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    if is_login_activity(short) or ('Auth' in short and short != ACTIVITY_SHOP):
        return {'category': PAGE_RELOGIN_AUTH, 'reason': f'login_activity:{short}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    rm = RELOGIN_TEXT_RE.search(joined)
    if rm:
        return {'category': PAGE_RELOGIN_AUTH, 'reason': f'relogin_text:{rm.group(0)}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    if pkg and pkg != TAOBAO_PACKAGE:
        return {'category': PAGE_UNKNOWN, 'reason': f'non_taobao_package:{pkg}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    # 已认证会话内的普通账号选择器：必须具备强正面证据（非登录/非验证/非含混 + 已登录会话证明）
    in_session_activity = bool(short) and (
        'AccountSwitch' in short or short == ACTIVITY_SHOP
    )
    if (in_session_activity and ORDINARY_SELECTOR_CUE_RE.search(joined)
            and ACTIVE_SESSION_PROOF_RE.search(joined)):
        return {'category': PAGE_ORDINARY_ACCOUNT_SELECTOR,
                'reason': f'in_session_selector:{short}',
                'stop_required': False, 'allow_ordinary_account_select': True}
    if ORDINARY_SELECTOR_CUE_RE.search(joined):
        # 出现“切换账号/选择账号”但缺少已认证会话证据 -> 含混即按阻断处理
        return {'category': PAGE_RELOGIN_AUTH,
                'reason': f'ambiguous_account_selector:{short or "unknown"}',
                'stop_required': True, 'allow_ordinary_account_select': False}
    if short == ACTIVITY_DETAIL:
        return {'category': PAGE_NORMAL_DETAIL, 'reason': 'detail_activity',
                'stop_required': False, 'allow_ordinary_account_select': False}
    if short == ACTIVITY_SHOP:
        return {'category': PAGE_NORMAL_LIST if is_list else PAGE_NORMAL_SHOP,
                'reason': 'shop_list' if is_list else 'shop_activity',
                'stop_required': False, 'allow_ordinary_account_select': False}
    if allow_nav_activities and short in NAV_ACTIVITIES:
        return {'category': PAGE_NORMAL_NAV, 'reason': f'nav_activity:{short}',
                'stop_required': False, 'allow_ordinary_account_select': False}
    return {'category': PAGE_UNKNOWN, 'reason': f'unknown_activity:{short or "empty"}',
            'stop_required': True, 'allow_ordinary_account_select': False}


def load_local_account_config(config_path: str | Path | None = None) -> str | None:
    """只从 Owner 显式指定的本机 JSON 配置文件读取目标账号显示标签（不读系统凭据/不猜账号/不落日志）。"""
    raw_path = str(config_path or os.environ.get('ECOM_LOCAL_ACCOUNT_CONFIG') or '').strip()
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding='utf-8-sig'))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    label = str(data.get('target_account_label') or '').strip()
    return label or None


class DeviceStopped(RuntimeError):
    """安全闸门已锁死后的本地拒绝（不产生设备动作）。"""


class SafetyGate:
    """包裹任意设备接口：AccessBlocked 后锁死；记录阻断后的非法调用次数。"""

    def __init__(self, device, *, target_account_label: str | None = None):
        self.device = device
        self.blocked = False
        self.block_reason = ''
        self.block_category = ''
        self.post_block_calls = 0
        self.call_count = 0
        self._target_account_label = (target_account_label or '').strip() or None
        self.ordinary_account_selects = 0
        self.last_info: dict[str, Any] | None = None
        self.last_activity_short = ''
        self.last_package = ''
        self._preflight_ocr: Any = None

    @staticmethod
    def is_account_switch_activity(short: str, package: str = '') -> bool:
        s = str(short or '').strip()
        p = str(package or '').strip()
        return (bool(s) and 'AccountSwitch' in s
                and not is_blocked_activity(s)
                and (not p or p == TAOBAO_PACKAGE))

    def _record_info(self, info: Any) -> tuple[str, str]:
        if isinstance(info, dict):
            self.last_info = dict(info)
            short = str(info.get('short') or '').strip()
            pkg = str(info.get('package') or '').strip()
        else:
            self.last_info = {'short': '', 'package': ''}
            short, pkg = '', ''
        self.last_activity_short = short
        self.last_package = pkg
        return short, pkg

    def check_activity_info(self, info: Any, *, texts: Iterable[str] = (),
                            is_list: bool = False,
                            allow_selector_activity: bool = True,
                            allow_nav_activities: bool = False) -> dict[str, Any]:
        """对页面元信息（及可选文本）执行确定性 classify_page 判定；阻断项立即锁死。"""
        short, pkg = self._record_info(info)
        text_list = [str(t or '').strip() for t in (texts or ()) if str(t or '').strip()]
        cls = classify_page(short, package=pkg, texts=text_list, is_list=is_list,
                            allow_nav_activities=allow_nav_activities)
        cat = cls['category']
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            reason = f"{cat}:{cls['reason']}"
            self.mark_blocked(reason, category=cat)
            raise AccessBlocked(reason)
        if cat == PAGE_UNKNOWN:
            if allow_selector_activity and not text_list and self.is_account_switch_activity(short, pkg):
                return cls
            reason = f"{PAGE_UNKNOWN}:{cls['reason']}"
            self.mark_blocked(reason, category=PAGE_UNKNOWN)
            raise AccessBlocked(reason)
        return cls

    def mark_blocked(self, reason: str, *, category: str = '') -> None:
        self.blocked = True
        self.block_reason = reason or 'AccessBlocked'
        if category:
            self.block_category = category
        elif not self.block_category:
            self.block_category = self.infer_block_category(self.block_reason)

    @staticmethod
    def infer_block_category(reason: str, activity_short: str = '') -> str:
        res = classify_page(activity_short, texts=(reason,))
        cat = res.get('category', '')
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            return cat
        if '登录' in (reason or '') or 'Login' in (reason or ''):
            return PAGE_RELOGIN_AUTH
        if '验证' in (reason or '') or '滑块' in (reason or '') or '受限' in (reason or ''):
            return PAGE_SECURITY_VERIFY
        return PAGE_UNKNOWN

    def handle_ordinary_account_selector(self, info: dict, texts: Iterable[str] = ()) -> dict[str, Any]:
        """仅在已认证会话内非安全非认证普通账号选择器 + 本机明确配置时允许一次正常 UI 选择；否则阻断。"""
        short, pkg = self._record_info(info)
        text_list = [str(t or '').strip() for t in (texts or ()) if str(t or '').strip()]
        cls = classify_page(short, package=pkg, texts=text_list)
        cat = cls['category']
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            reason = f"{cat}:{cls['reason']}"
            self.mark_blocked(reason, category=cat)
            raise AccessBlocked(reason)
        is_switch_candidate = (
            cat == PAGE_UNKNOWN and not text_list and self.is_account_switch_activity(short, pkg)
        )
        if cat == PAGE_UNKNOWN and not is_switch_candidate:
            reason = f"{PAGE_UNKNOWN}:{cls['reason']}"
            self.mark_blocked(reason, category=PAGE_UNKNOWN)
            raise AccessBlocked(reason)
        if cat != PAGE_ORDINARY_ACCOUNT_SELECTOR and not is_switch_candidate:
            return cls
        if self.blocked or self.ordinary_account_selects >= 1 or not self._target_account_label:
            reason = '普通账号选择缺少本机明确配置或已达单次上限，按阻断停止'
            self.mark_blocked(reason, category=PAGE_RELOGIN_AUTH)
            raise AccessBlocked(reason)
        ui = self.dump_ui(attempts=1)
        if ui is None:
            reason = '普通账号选择页面无法读取 UI 节点，按阻断停止'
            self.mark_blocked(reason, category=PAGE_UNKNOWN)
            raise AccessBlocked(reason)
        if any(getattr(n, 'password', False) for n in getattr(ui, 'all_nodes', [])):
            reason = '普通账号选择页面出现密码输入节点，按阻断停止'
            self.mark_blocked(reason, category=PAGE_RELOGIN_AUTH)
            raise AccessBlocked(reason)
        # 二次用完整 UI 节点复核分类，防止出现登录/验证文案或缺少已认证会话证明
        cls2 = classify_page(short, package=pkg, texts=ui.words())
        if cls2['category'] != PAGE_ORDINARY_ACCOUNT_SELECTOR:
            reason = f"{cls2['category']}:{cls2['reason']}"
            self.mark_blocked(reason, category=cls2['category'])
            raise AccessBlocked(reason)
        matches = []
        for n in getattr(ui, 'taobao', []):
            if not getattr(n, 'bounds', None):
                continue
            own = n.own_lines()
            if any(line == self._target_account_label for line in own):
                matches.append(n)
        if len(matches) != 1:
            reason = '普通账号选择未唯一匹配本机配置目标账号，按阻断停止'
            self.mark_blocked(reason, category=PAGE_RELOGIN_AUTH)
            raise AccessBlocked(reason)
        center = matches[0].center()
        if not center:
            reason = '普通账号选择目标节点无有效坐标，按阻断停止'
            self.mark_blocked(reason, category=PAGE_UNKNOWN)
            raise AccessBlocked(reason)
        self.ordinary_account_selects += 1
        self.tap(center[0], center[1])
        after = self.act_info()
        return {'category': PAGE_ORDINARY_ACCOUNT_SELECTOR, 'selected': True,
                'after_activity': (after or {}).get('short', ''), 'after_info': after}

    def _invoke(self, name: str, *args, **kwargs):
        if self.blocked:
            self.post_block_calls += 1
            raise DeviceStopped('安全验证/访问限制后设备已锁死，拒绝后续动作：' + name)
        if name in ('tap', 'swipe', 'drag_scroll', 'back', 'start_url'):
            self._preflight_ocr = None
        self.call_count += 1
        try:
            return getattr(self.device, name)(*args, **kwargs)
        except AccessBlocked as exc:
            self.mark_blocked(str(exc))
            raise
        except Exception as exc:
            if is_access_blocked(exc):
                self.mark_blocked(str(exc))
            raise

    def preflight_check(self, *, allow_nav_activities: bool = False):
        self._preflight_ocr = None
        if allow_nav_activities:
            try:
                info = self._invoke('preflight_check', allow_nav_activities=True)
            except TypeError as exc:
                if 'unexpected keyword' not in str(exc):
                    raise
                info = self._invoke('preflight_check')
        else:
            info = self._invoke('preflight_check')
        self._preflight_ocr = getattr(self.device, '_last_preflight_ocr', None)
        self.check_activity_info(info, allow_selector_activity=True,
                                 allow_nav_activities=allow_nav_activities)
        return info

    def consume_preflight_ocr(self):
        """取出并清空 preflight 刚获取的只读 OCR 结果（任一设备动作后自动失效）。"""
        res = self._preflight_ocr
        self._preflight_ocr = None
        return res

    def act_info(self, *, allow_nav_activities: bool = False):
        info = self._invoke('act_info')
        self.check_activity_info(info, allow_selector_activity=True,
                                 allow_nav_activities=allow_nav_activities)
        return info

    def current_activity_short(self) -> str:
        return self._invoke('current_activity_short')

    def dump_ui(self, *args, **kwargs):
        return self._invoke('dump_ui', *args, **kwargs)

    def capture_ocr(self):
        return self._invoke('capture_ocr')

    def capture_ocr_fast(self):
        """列表页快速截屏 OCR；底层设备不支持时退回标准 capture_ocr。"""
        if not hasattr(self.device, 'capture_ocr_fast'):
            return self._invoke('capture_ocr')
        return self._invoke('capture_ocr_fast')

    def tap(self, x: int, y: int):
        return self._invoke('tap', x, y)

    def swipe(self, *args, **kwargs):
        return self._invoke('swipe', *args, **kwargs)

    def drag_scroll(self, *args, **kwargs):
        """列表逐屏拟人滑动（斜向 input swipe）；设备不支持时退回 swipe。"""
        if not hasattr(self.device, 'drag_scroll'):
            return self._invoke('swipe', 540, 1920, 540, 680, 470)
        return self._invoke('drag_scroll', *args, **kwargs)

    def back(self):
        return self._invoke('back')

    def start_url(self, url: str):
        return self._invoke('start_url', url)

    def capture_region_png(self, kind: str, bounds):
        return self._invoke('capture_region_png', kind, bounds)

    def open_sku_adapter(self, detail_ui, shop, item_id: str, *,
                         allow_cart_fallback: bool = False):
        return self._invoke('open_sku_adapter', detail_ui, shop, item_id, gate=self,
                            allow_cart_fallback=allow_cart_fallback)

    def wait_detail_ui(self, *args, **kwargs):
        return self._invoke('wait_detail_ui', *args, **kwargs)

    def collect_detail_extras(self, *args, **kwargs):
        return self._invoke('collect_detail_extras', *args, **kwargs)


class AdbDevice:
    """真机实现（ADB + uiautomator + Windows OCR）。"""

    def __init__(self, adb_path: str | None = None):
        import core  # 仅复用纯设备发现函数，不触碰旧库
        self.adb = adb_path or core.find_adb()
        if not self.adb:
            raise ValueError('未找到 adb；请配置 ADB_PATH 或安装 Android Platform-Tools')
        core.ensure_single_device(self.adb)
        self.counters: dict[str, int] = {k: 0 for k in DEVICE_COUNTER_KEYS}
        self._last_preflight_ocr: Any = None

    def _run(self, args: list[str], timeout: int = 25) -> bytes:
        try:
            res = subprocess.run([self.adb] + args, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f'ADB 调用失败：{type(exc).__name__}') from exc
        if res.returncode != 0 and not res.stdout:
            raise ValueError('ADB 调用返回失败：' + res.stderr.decode('utf-8', 'replace')[:120])
        return res.stdout

    def _text(self, args: list[str], timeout: int = 25) -> str:
        return self._run(args, timeout=timeout).decode('utf-8', 'replace')

    def act_info(self) -> dict:
        self.counters['act_info'] += 1
        out = self._text(['shell', 'dumpsys', 'activity', 'activities'])
        lines = out.splitlines()
        pkg = act = intent = ''
        for i, line in enumerate(lines):
            m = re.search(r'topResumedActivity=ActivityRecord\{\S+ \S+ ([^/\s]+)/([^\s}]+)', line)
            if not m:
                continue
            pkg, act = m.group(1), m.group(2)
            for j in range(i + 1, min(len(lines), i + 40)):
                s = lines[j].strip()
                if s.startswith('Intent {'):
                    intent = s
                    break
                if s.startswith('* Hist') and j > i + 1:
                    break
            break
        return {'package': pkg, 'activity': act, 'short': act.rsplit('.', 1)[-1] if act else '',
                'intent': intent}

    def current_activity_short(self) -> str:
        return self.act_info().get('short', '')

    def assert_not_blocked_activity(self, info: dict | None = None, *,
                                    allow_nav_activities: bool = False) -> dict:
        info = info or self.act_info()
        short = (info or {}).get('short', '') if isinstance(info, dict) else ''
        pkg = (info or {}).get('package', '') if isinstance(info, dict) else ''
        cls = classify_page(short, package=pkg, allow_nav_activities=allow_nav_activities)
        cat = cls['category']
        if cat in (PAGE_SECURITY_VERIFY, PAGE_RELOGIN_AUTH):
            raise AccessBlocked(f"{cat}:{cls['reason']}")
        if cat == PAGE_UNKNOWN and not SafetyGate.is_account_switch_activity(short, pkg):
            raise AccessBlocked(f"{PAGE_UNKNOWN}:{cls['reason']}")
        return info

    def dump_ui(self, attempts: int = 2) -> UI | None:
        self.counters['dump_ui'] += 1
        raw = b''
        for _ in range(max(1, int(attempts))):
            out = self._text(['shell', 'uiautomator', 'dump', '/sdcard/window_dump.xml'])
            if 'dumped to' in out.lower():
                raw = self._run(['exec-out', 'cat', '/sdcard/window_dump.xml'])
            try:
                self._run(['shell', 'rm', '-f', '/sdcard/window_dump.xml'])
            except Exception:
                pass
            if b'<hierarchy' in raw:
                try:
                    ui = parse_ui(raw)
                    if ui.words():
                        info = self.assert_not_blocked_activity()
                        words = ui.words()
                        cls = classify_page(
                            (info or {}).get('short', ''),
                            package=(info or {}).get('package', ''),
                            texts=words,
                        )
                        if cls['category'] == PAGE_ORDINARY_ACCOUNT_SELECTOR:
                            return ui
                        if cls['stop_required']:
                            raise AccessBlocked(f"{cls['category']}:{cls['reason']}")
                        joined_words = ' '.join(words)
                        if BLOCK_RE.search(joined_words):
                            m = BLOCK_RE.search(joined_words)
                            raise AccessBlocked(m.group(0) if m else '页面验证关键字')
                        return ui
                except AccessBlocked:
                    raise
                except ValueError:
                    pass
            time.sleep(0.3)
        return None

    def capture_ocr(self):
        import ocr
        from ocr import compact
        self.counters['capture_ocr'] += 1
        self.counters['screencap'] += 1
        png = self._run(['exec-out', 'screencap', '-p'], timeout=20)
        if not png:
            raise ValueError('截图失败')
        res = ocr.recognize_png(png)
        joined = ''.join(compact(ln.text) for ln in res.lines)
        m = BLOCK_RE.search(joined)
        if m:
            if not (ORDINARY_SELECTOR_CUE_RE.search(joined)
                    and ACTIVE_SESSION_PROOF_RE.search(joined)
                    and not VERIFY_TEXT_RE.search(joined)
                    and not RELOGIN_TEXT_RE.search(joined)):
                raise AccessBlocked(m.group(0))
        res.image_png = png  # 仅内存像素判定；不落盘、不写数据库
        return res

    def capture_ocr_fast(self):
        """列表页快速截屏 + 本地 OCR（只读，不进入任何页面/按钮）。

        路径：`adb exec-out "screencap | gzip -1"`（原始 RGBA 在设备端轻量压缩，避免设备端 PNG 编码的
        高耗时）→ 本机内存解压并按布局比例裁出列表内容带 → 写系统临时 PNG → 本机 Windows OCR →
        立即删除临时文件。保留与 capture_ocr 相同的阻断关键字检查（AccessBlocked）。
        缺少 Pillow 时退回标准 capture_ocr，不改变安全口径。
        """
        import ocr
        from ocr import compact
        # 1080x2400 布局档案：设备端即裁出列表内容带（去掉顶部状态/搜索栏与底部导航），
        # 只压缩/传输内容带原始 RGBA；纵向裁剪不改变列 x 与相对布局关系。
        self.counters['capture_ocr'] += 1
        self.counters['screencap'] += 1
        self.counters['fast_capture'] = self.counters.get('fast_capture', 0) + 1
        top = 240
        cw, ch = 1080, 2020
        full_w, full_h = 1080, 2400
        profile_ok = False
        gz = b''
        if getattr(self, 'width', 1080) == 1080 and getattr(self, 'height', 2400) == 2400:
            gz = self._run(['exec-out',
                            'screencap | dd bs=4320 skip=240 count=2020 2>/dev/null | gzip -1'],
                           timeout=20)
            if gz:
                try:
                    raw = gzip.decompress(gz)
                    profile_ok = len(raw) == cw * ch * 4
                except OSError:
                    profile_ok = False
        if not profile_ok:
            gz = self._run(['exec-out', 'screencap | gzip -1'], timeout=20)
            if not gz:
                raise ValueError('截图失败')
            try:
                raw = gzip.decompress(gz)
            except OSError as exc:
                raise ValueError('截图压缩数据无法解压') from exc
            if len(raw) < 16:
                raise ValueError('截图原始数据过短')
            w, h, fmt = struct.unpack('<III', raw[:12])
            if not (0 < w <= 4096 and 0 < h <= 8192 and fmt == 1 and len(raw) >= 16 + w * h * 4):
                raise ValueError(f'未知截图格式或尺寸（w={w}, h={h}, fmt={fmt}）')
            top = max(0, min(int(round(h * 240 / 2400.0)), h - 160))
            bottom = max(top + 160, min(int(round(h * 2260 / 2400.0)), h))
            cw, ch = w, bottom - top
            full_w, full_h = w, h
            try:
                from PIL import Image
            except Exception:
                self.counters['fast_fallback'] = self.counters.get('fast_fallback', 0) + 1
                return self.capture_ocr()
            full = Image.frombuffer('RGBA', (w, h), raw[16:16 + w * h * 4], 'raw', 'RGBA', 0, 1).convert('RGB')
            region = full.crop((0, top, w, bottom))
        else:
            try:
                from PIL import Image
            except Exception:
                self.counters['fast_fallback'] = self.counters.get('fast_fallback', 0) + 1
                return self.capture_ocr()
            region = Image.frombuffer('RGBA', (cw, ch), raw, 'raw', 'RGBA', 0, 1).convert('RGB')
        # 无损 BMP 写入系统临时文件（比 PNG 编码更快，OCR 解码更快），识别后立即删除
        fd, path = tempfile.mkstemp(suffix='.bmp', prefix='ecom_ocr_')
        os.close(fd)
        try:
            region.save(path, format='BMP')
            res = ocr.recognize_file(path)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        # 还原裁剪带在整屏中的绝对纵坐标，确保列表点卡 tap_y、锚点比对与整屏截屏一致
        if top > 0:
            for ln in (res.lines or []):
                ln.y += top
                for w_item in (getattr(ln, 'words', None) or []):
                    if isinstance(w_item, dict) and 'y' in w_item:
                        w_item['y'] = int(w_item['y']) + top
        res.width = full_w
        res.height = full_h
        res.image_png = b''
        joined = ''.join(compact(ln.text) for ln in res.lines)
        m = BLOCK_RE.search(joined)
        if m:
            if not (ORDINARY_SELECTOR_CUE_RE.search(joined)
                    and ACTIVE_SESSION_PROOF_RE.search(joined)
                    and not VERIFY_TEXT_RE.search(joined)
                    and not RELOGIN_TEXT_RE.search(joined)):
                raise AccessBlocked(m.group(0))
        return res

    @staticmethod
    def _ocr_text_center(res, target: str):
        """在 OCR 行/词框里查找目标文字（如“图集”）的中心；合并词按字宽比例估算位置。"""
        def _sub_center(text, x, y, w, h):
            c = re.sub(r'\s+', '', str(text or ''))
            if target not in c:
                return None
            n = len(c)
            pos = c.index(target)
            start = x + w * pos / n
            end = x + w * (pos + len(target)) / n
            return int((start + end) / 2), int(y + h / 2)

        for ln in getattr(res, 'lines', None) or []:
            words = list(getattr(ln, 'words', None) or [])
            for i in range(len(words)):
                acc = ''
                boxes = []
                for j in range(i, min(len(words), i + 6)):
                    w = words[j]
                    acc += re.sub(r'\s+', '', str(w.get('t', '')))
                    boxes.append(w)
                    if acc == target:
                        x1 = min(int(b['x']) for b in boxes)
                        y1 = min(int(b['y']) for b in boxes)
                        x2 = max(int(b['x']) + int(b['w']) for b in boxes)
                        y2 = max(int(b['y']) + int(b['h']) for b in boxes)
                        return (x1 + x2) // 2, (y1 + y2) // 2
                    if not target.startswith(acc):
                        break
            for w in words:
                cc = _sub_center(w.get('t', ''), int(w.get('x', 0)), int(w.get('y', 0)),
                                 int(w.get('w', 0)), int(w.get('h', 0)))
                if cc:
                    return cc
            cc = _sub_center(ln.text, ln.x, ln.y, ln.w, ln.h)
            if cc:
                return cc
        return None

    def _tap_static_gallery_if_any(self) -> bool:
        """详情页视频播放会导致 uiautomator dump 等 idle 超时；仅点击“图集”切静态图。"""
        try:
            res = self.capture_ocr()
        except AccessBlocked:
            raise
        except Exception:
            return False
        center = self._ocr_text_center(res, '图集')
        if center is None:
            return False
        x, y = center
        if not (820 <= x <= 1060 and 1250 <= y <= 1500):
            return False
        self.tap(x, y)
        self.counters['gallery_tap'] += 1
        human.pause(0.7, 1.2)
        return True

    def wait_detail_ui(self, timeout: float = 22.0, *, skip_initial_act_check: bool = False) -> UI | None:
        """进入详情页后等待并取得可读 UI；视频页先切“图集”静态图以缩短 dump。

        仅出现底部按钮（加入购物车/领券购买）而价格/销量区尚未渲染时，有限等待最多 3 轮，
        避免在主价区域为空时过早返回半加载 XML。
        skip_initial_act_check=True 仅用于调用方刚刚完成 _wait_detail_activity 确认 TTDetailActivity 后，
        省略首轮 dump 前的一次重复 dumpsys（dump_ui 自身结束后仍强制执行 assert_not_blocked_activity）。
        """
        deadline = time.monotonic() + max(3.0, float(timeout))
        last: UI | None = None
        tried_gallery = False
        partial_polls = 0
        first_iter = True
        primary_tokens = ('¥', '￥', '优惠后', '店铺入会后', '入会价', '优惠前',
                          '已售', '全网热销', '月销')
        while time.monotonic() < deadline:
            if not (first_iter and skip_initial_act_check):
                info = self.act_info()
                short = info.get('short', '')
                if is_verify_activity(short):
                    raise AccessBlocked('安全验证页面：' + short)
                if is_login_activity(short):
                    raise AccessBlocked('登录页面：' + short)
                if short != ACTIVITY_DETAIL:
                    return last
            first_iter = False
            ui = self.dump_ui(attempts=1)
            if ui is not None:
                words = ui.words()
                if words:
                    joined = ' '.join(words)
                    if BLOCK_RE.search(joined):
                        m = BLOCK_RE.search(joined)
                        raise AccessBlocked(m.group(0) if m else '页面验证关键字')
                    last = ui
                    if any(k in joined for k in primary_tokens):
                        return ui
                    if any(k in joined for k in ('加入购物车', '领券购买')):
                        partial_polls += 1
                        if partial_polls >= 3:
                            return ui
                        time.sleep(0.35)
                        continue
            else:
                if not tried_gallery:
                    tried_gallery = True
                    self._tap_static_gallery_if_any()
                time.sleep(0.5)
        return last

    def collect_detail_extras(self, max_swipes: int = 2) -> dict:
        """详情页有限向下滚动补采评价数量/参数/图文卖点原文，随后反向滑动回到顶部。

        只读操作；不点击任何按钮。保存内容仅限解析后的短字段，不保存用户评价昵称/正文。
        """
        from ocr import compact
        from . import parsing
        ui_words: list[str] = []
        ocr_lines: list[str] = []
        swiped = 0
        for _ in range(max(1, int(max_swipes))):
            self.swipe(540, 1900, 540, 900, 460)
            swiped += 1
            human.pause(0.45, 0.95)
            try:
                res = self.capture_ocr()
                ocr_lines.extend(compact(ln.text) for ln in (res.lines or []) if compact(ln.text))
            except AccessBlocked:
                raise
            except Exception:
                pass
            try:
                ui = self.dump_ui(attempts=1)
                if ui:
                    ui_words.extend(ui.words())
            except AccessBlocked:
                raise
            except Exception:
                pass
        for _ in range(swiped):
            self.swipe(540, 900, 540, 1900, 440)
            human.pause(0.30, 0.70)
        extras = parsing.parse_detail_scroll_extras(ui_words, ocr_lines)
        extras['screens'] = swiped
        extras['ocr_line_count'] = len(ocr_lines)
        extras['ui_word_count'] = len(ui_words)
        return extras

    def preflight_check(self, *, allow_nav_activities: bool = False) -> dict:
        self._last_preflight_ocr = None
        info = self.assert_not_blocked_activity(allow_nav_activities=allow_nav_activities)
        try:
            self._last_preflight_ocr = self.capture_ocr()
        except AccessBlocked:
            raise
        except Exception:
            self._last_preflight_ocr = None
        return info

    def start_url(self, url: str) -> None:
        self.counters['start_url'] += 1
        human.pause(0.4, 0.9)
        self._text(['shell', 'am', 'start', '-a', 'android.intent.action.VIEW',
                    '-d', url, '-p', TAOBAO_PACKAGE])
        human.pause(0.4, 0.85)

    def tap(self, x: int, y: int) -> None:
        """拟人点击：落指前停顿 + ±5px 坐标抖动 + 抬手后短停顿；SCALE=0 时零抖动/零等待。"""
        self.counters['tap'] += 1
        humanized = human.scale() > 0
        if humanized:
            human.pause(0.25, 0.75)
            x, y = human.jitter(x, y, 5)
        self._text(['shell', 'input', 'tap', str(int(x)), str(int(y))])
        if humanized:
            human.pause(0.25, 0.60)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int = 470) -> None:
        """拟人滑动：独立起止点微斜弧度与时长抖动 + 滑前滑后停顿；SCALE=0 时零抖动/零等待。"""
        self.counters['swipe'] += 1
        humanized = human.scale() > 0
        if humanized:
            x1, y1, x2, y2, duration = human.swipe_params(x1, y1, x2, y2, duration)
            human.pause(0.25, 0.70)
        self._text(['shell', 'input', 'swipe', str(int(x1)), str(int(y1)),
                    str(int(x2)), str(int(y2)), str(int(duration))])
        if humanized:
            human.pause(0.35, 0.80)

    def drag_scroll(self, x: int = 540, y1: int = 1920, y2: int = 680,
                    hold_seconds: float = 0.15, duration: int = 470) -> None:
        """列表逐屏拟人滑动：统一走斜向拟人 input swipe + 滑后自然惯性静置（完全淘汰 motionevent）。

        保留方法名兼容测试与调用方；ECOM_HUMAN_SCALE=0 时零抖动/零额外等待，
        SCALE>0 时起止点独立抖动带自然拇指微斜弧度，滑后合计约 0.9–1.6s 让惯性自然静止。
        """
        self.counters['drag_scroll'] = self.counters.get('drag_scroll', 0) + 1
        self.swipe(x, y1, x, y2, duration=duration)
        if human.scale() > 0:
            human.pause(0.55, 0.85)

    def back(self) -> None:
        """拟人返回：返回前后加入自然随机短停顿；SCALE=0 时零等待。"""
        self.counters['back'] += 1
        if human.scale() > 0:
            human.pause(0.35, 0.90)
        self._text(['shell', 'input', 'keyevent', '4'])
        if human.scale() > 0:
            human.pause(0.35, 0.75)

    def capture_region_png(self, kind: str, bounds) -> bytes:
        if not bounds or len(bounds) != 4:
            raise ValueError('缺少必要区域 bounds，拒绝保存整屏截图')
        self.counters['region_png'] += 1
        self.counters['screencap'] += 1
        png = self._run(['exec-out', 'screencap', '-p'], timeout=20)
        try:
            from PIL import Image
        except Exception as exc:
            raise ValueError('缺少 PIL，无法裁剪区域截图（拒绝退化为整屏截图）') from exc
        img = Image.open(BytesIO(png)).convert('RGB')
        x1, y1, x2, y2 = [int(v) for v in bounds]
        x1 = max(0, min(img.width - 1, x1)); y1 = max(0, min(img.height - 1, y1))
        x2 = max(x1 + 1, min(img.width, x2)); y2 = max(y1 + 1, min(img.height, y2))
        crop = img.crop((x1, y1, x2, y2))
        bio = BytesIO()
        crop.save(bio, format='PNG')
        data = bio.getvalue()
        from .evidence import png_size
        w, h = png_size(data)
        if w >= 1000 and h >= 2000:
            raise ValueError('区域裁剪结果仍为整屏，拒绝保存')
        return data

    def open_sku_adapter(self, detail_ui, shop, item_id: str, gate=None, *,
                         allow_cart_fallback: bool = False):
        from .sku_real_page import RealPageSkuAdapter
        return RealPageSkuAdapter(gate or self, detail_ui, shop, item_id,
                                  allow_cart_fallback=allow_cart_fallback)
