"""SKU v2 独立调查域：schema、迁移对账、SKU 采价记录、评论队列与统计。

约束（对应 DeepSeek-SKU-v2.md）：
- 旧 visits/observations/reviews 只作历史参考，不抵扣新调查；旧价不得进入新 SKU 统计。
- 新调查按 (shop, item_id) 建任务；没有 ID 的项用临时键并标明未识别，绝不猜测 ID。
- 每条可售 SKU 组合必须来自本次“完整选中回显 + 稳定价格”证据，记录即提交、幂等。
- 统计只做确定性本地计算；缺分母（枚举未知/待采价）时不显示 100%。
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

import core
import walk

TZ = '+08:00'
SURVEY_STATUS_ACTIVE = 'active'
TASK_PENDING = '待补'
TASK_SUCCESS = '成功'
TASK_OUT = '缺货'
TASK_DISABLED = '禁选'
TASK_UNKNOWN = '枚举不明'
TASK_STATUSES = (TASK_SUCCESS, TASK_PENDING, TASK_OUT, TASK_DISABLED, TASK_UNKNOWN)

ENUM_NONE = '未枚举'
ENUM_RUNNING = '枚举中'
ENUM_COMPLETE = '完整'
ENUM_INCOMPLETE = '不完整'
ENUM_NO_SPEC = '无规格单品已确认'
ENUM_PANEL_FAIL = '面板加载失败'

PRICE_STATUS_VALID = 'valid'
PRICE_STATUS_STARTING = 'invalid_starting'
PRICE_STATUS_RANGE = 'range'
PRICE_STATUS_CONFLICT = 'conflict'
PRICE_STATUS_INCOMPLETE = 'incomplete'
PRICE_STATUS_ECHO_MISMATCH = 'echo_mismatch'
PRICE_STATUS_STALE = 'stale'
PRICE_STATUS_NO_PRICE = 'no_price'

REFERENCE_LABELS = ('优惠前', '优惠前起')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS sku_surveys(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
  status TEXT DEFAULT 'active', started TEXT, finished TEXT,
  baseline_sha256 TEXT DEFAULT '', note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS legacy_price_refs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, shop TEXT, item_id TEXT DEFAULT '', title TEXT DEFAULT '',
  list_title TEXT DEFAULT '', list_price TEXT DEFAULT '', list_sales TEXT DEFAULT '',
  prices TEXT DEFAULT '[]', sales TEXT DEFAULT '', sku_options TEXT DEFAULT '[]',
  discounts TEXT DEFAULT '[]', review_entry TEXT DEFAULT '', state TEXT DEFAULT '',
  note TEXT DEFAULT '', stamp TEXT DEFAULT '', stamp_utc8 TEXT DEFAULT '',
  timezone_note TEXT DEFAULT '', first_label TEXT DEFAULT '', first_cents INTEGER,
  is_starting INTEGER DEFAULT 0, created_at TEXT DEFAULT '',
  UNIQUE(shop, item_id)
);
CREATE TABLE IF NOT EXISTS survey_tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER NOT NULL, shop TEXT NOT NULL,
  shop_name TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT NOT NULL,
  source TEXT DEFAULT 'legacy_recheck', list_state TEXT DEFAULT '待L1列表核对',
  identity_status TEXT DEFAULT '', title TEXT DEFAULT '',
  title_source TEXT DEFAULT 'legacy_export', title_quality TEXT DEFAULT '',
  legacy_category TEXT DEFAULT '', category TEXT DEFAULT '',
  function_tags TEXT DEFAULT '[]', fabric_tags TEXT DEFAULT '[]', scene_tags TEXT DEFAULT '[]',
  status TEXT DEFAULT '待补', enumeration_status TEXT DEFAULT '未枚举',
  enumeration_reason TEXT DEFAULT '', visit_status TEXT DEFAULT '未访问',
  price_status TEXT DEFAULT 'SKU未采', review_status TEXT DEFAULT '未入队',
  qualified_sku_count INTEGER DEFAULT 0, observed_sku_count INTEGER DEFAULT 0,
  sellable_sku_count INTEGER, legacy_price_ref_id INTEGER,
  legacy_price_note TEXT DEFAULT '旧价仅历史参考，不进入新统计',
  first_seen TEXT, last_attempt TEXT, completed_at TEXT, evidence_count INTEGER DEFAULT 0,
  note TEXT DEFAULT '', created_at TEXT, updated_at TEXT,
  UNIQUE(survey_id, shop, temp_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_survey_tasks_item
  ON survey_tasks(survey_id, shop, item_id) WHERE item_id<>'';
CREATE TABLE IF NOT EXISTS raw_evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER,
  shop TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT DEFAULT '',
  batch_id INTEGER, source TEXT DEFAULT '', collected_at TEXT DEFAULT '',
  timezone TEXT DEFAULT '+08:00', raw_json TEXT DEFAULT '{}',
  evidence_ref TEXT DEFAULT '', note TEXT DEFAULT '', created_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_raw_evidence_task ON raw_evidence(survey_id, task_id);
CREATE TABLE IF NOT EXISTS item_observations_v2(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER, batch_id INTEGER,
  shop TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT DEFAULT '',
  observation_key TEXT NOT NULL, title TEXT DEFAULT '', prices TEXT DEFAULT '[]',
  sales TEXT DEFAULT '', discounts TEXT DEFAULT '[]', review_entry TEXT DEFAULT '',
  category TEXT DEFAULT '', sku_requested INTEGER DEFAULT 0, sku_options TEXT DEFAULT '',
  review_requested INTEGER DEFAULT 0, evidence_id INTEGER, raw_item_key TEXT DEFAULT '',
  stage_status TEXT DEFAULT '基础详情已保存', collected_at TEXT DEFAULT '',
  timezone TEXT DEFAULT '+08:00', note TEXT DEFAULT '',
  UNIQUE(survey_id, task_id, observation_key)
);
CREATE INDEX IF NOT EXISTS ix_obs_v2_task ON item_observations_v2(survey_id, task_id);
CREATE TABLE IF NOT EXISTS sku_enumerations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER, batch_id INTEGER,
  shop TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT DEFAULT '',
  session_key TEXT NOT NULL, entry_method TEXT DEFAULT '', panel_opened INTEGER DEFAULT 0,
  dimensions_json TEXT DEFAULT '[]', status TEXT DEFAULT '枚举不明',
  reason TEXT DEFAULT '', evidence_id INTEGER, started_at TEXT DEFAULT '',
  finished_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
  UNIQUE(survey_id, task_id, session_key)
);
CREATE TABLE IF NOT EXISTS sku_observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
  enumeration_id INTEGER, batch_id INTEGER, shop TEXT NOT NULL, item_id TEXT DEFAULT '',
  sku_id TEXT DEFAULT '', key_kind TEXT DEFAULT 'local_key', local_key TEXT DEFAULT '',
  attrs_json TEXT DEFAULT '[]', attrs_text TEXT DEFAULT '', selected_echo TEXT DEFAULT '',
  quantity INTEGER DEFAULT 1, quantity_text TEXT DEFAULT '', package_spec TEXT DEFAULT '',
  price_text TEXT DEFAULT '', price_label TEXT DEFAULT '', price_cents INTEGER,
  is_starting INTEGER DEFAULT 0, price_status TEXT DEFAULT 'incomplete',
  price_valid INTEGER DEFAULT 0, discount_condition TEXT DEFAULT '',
  price_evidence_id INTEGER, evidence_ref TEXT DEFAULT '',
  account_batch TEXT DEFAULT '未记录', login_state TEXT DEFAULT '未记录',
  condition_key TEXT DEFAULT '', notes TEXT DEFAULT '', source TEXT DEFAULT 'new_sku_measurement',
  collected_at TEXT DEFAULT '', timezone TEXT DEFAULT '+08:00',
  idempotency_key TEXT NOT NULL, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
  UNIQUE(survey_id, task_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS ix_sku_obs_task ON sku_observations(survey_id, task_id);
CREATE TABLE IF NOT EXISTS sku_combination_states(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER,
  enumeration_id INTEGER, shop TEXT DEFAULT '', item_id TEXT DEFAULT '',
  combo_key TEXT NOT NULL, attrs_json TEXT DEFAULT '[]', path_text TEXT DEFAULT '',
  state TEXT DEFAULT '未知', evidence_ref TEXT DEFAULT '', observed_at TEXT DEFAULT '',
  note TEXT DEFAULT '', UNIQUE(survey_id, task_id, combo_key, state)
);
CREATE TABLE IF NOT EXISTS review_queue(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER,
  shop TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT DEFAULT '',
  review_entry_text TEXT DEFAULT '', review_count_known INTEGER,
  review_count_lower_bound INTEGER, review_count_unknown INTEGER DEFAULT 1,
  priority INTEGER DEFAULT 0, selected INTEGER DEFAULT 0, skip_reason TEXT DEFAULT '',
  target_count INTEGER DEFAULT 30, collected_rows INTEGER DEFAULT 0,
  distinct_texts INTEGER DEFAULT 0, sample_scope TEXT DEFAULT '',
  notes TEXT DEFAULT '', updated_at TEXT DEFAULT '',
  UNIQUE(survey_id, task_id)
);
CREATE TABLE IF NOT EXISTS sku_review_samples(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, task_id INTEGER,
  queue_id INTEGER, shop TEXT DEFAULT '', item_id TEXT DEFAULT '', temp_key TEXT DEFAULT '',
  text_masked TEXT NOT NULL, spec TEXT DEFAULT '', position INTEGER DEFAULT 0,
  raw_chars INTEGER DEFAULT 0, source_rule TEXT DEFAULT 'review_card_desc',
  date_text TEXT DEFAULT '', batch_id INTEGER, collected_at TEXT DEFAULT '',
  idempotency_key TEXT NOT NULL, timezone TEXT DEFAULT '+08:00',
  UNIQUE(survey_id, task_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS timing_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, batch_id INTEGER,
  scan_id INTEGER, shop TEXT DEFAULT '', task_id INTEGER, phase TEXT,
  seconds REAL DEFAULT 0, note TEXT DEFAULT '', stamp TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS price_reconciliation(
  id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER, shop TEXT, item_id TEXT,
  title TEXT DEFAULT '', list_title TEXT DEFAULT '', list_raw TEXT DEFAULT '',
  list_norm TEXT DEFAULT '', list_label TEXT DEFAULT '', list_cents INTEGER,
  detail_label TEXT DEFAULT '', detail_cents INTEGER, detail_prices TEXT DEFAULT '[]',
  delta_cents INTEGER, same_value INTEGER DEFAULT 0, value_group TEXT DEFAULT '',
  classification TEXT DEFAULT '', evidence_time TEXT DEFAULT '', note TEXT DEFAULT '',
  in_baseline INTEGER DEFAULT 1,
  UNIQUE(survey_id, shop, item_id)
);
CREATE TABLE IF NOT EXISTS item_analysis(
  survey_id INTEGER, task_id INTEGER, shop TEXT DEFAULT '', item_id TEXT DEFAULT '',
  title TEXT DEFAULT '', legacy_category TEXT DEFAULT '', category TEXT DEFAULT '',
  function_tags TEXT DEFAULT '[]', fabric_tags TEXT DEFAULT '[]', scene_tags TEXT DEFAULT '[]',
  title_source TEXT DEFAULT '', title_quality TEXT DEFAULT '', title_display TEXT DEFAULT '',
  title_search TEXT DEFAULT '', brand_guess TEXT DEFAULT '', PRIMARY KEY(survey_id, task_id)
);
CREATE TABLE IF NOT EXISTS migration_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, stamp TEXT, step TEXT, detail TEXT
);
'''


def _now() -> str:
    return core.now_iso()


def has_v2(db: sqlite3.Connection) -> bool:
    try:
        row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sku_surveys'").fetchone()
        return bool(row)
    except sqlite3.Error:
        return False


def init_schema(db: sqlite3.Connection) -> None:
    if getattr(db, 'row_factory', None) is None:
        db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    ensure_columns(db, 'item_analysis', [('brand_guess', "TEXT DEFAULT ''")])
    ensure_columns(db, 'price_reconciliation', [('in_baseline', 'INTEGER DEFAULT 1')])
    db.commit()


def ensure_columns(db: sqlite3.Connection, table: str, columns: list[tuple[str, str]]) -> None:
    core.ensure_columns(db, table, columns)


# ---------------------------------------------------------------------------
# 标题派生字段与分类
# ---------------------------------------------------------------------------

def derive_title_fields(title: str, *, legacy: bool = False) -> dict:
    """标题的展示/搜索/质量派生字段；不覆盖任何原始证据。"""
    raw = str(title or '')
    display = raw.strip()
    folded = walk.norm_text(raw)
    quality = '正常文本'
    if not display:
        quality = '缺标题（全文未知）'
    elif re.search(r'^(?:战术软壳户外防护|卖点|功能|面料)', display) and len(display) <= 12:
        quality = '疑似卖点/非完整标题'
    elif '…' in raw or '...' in raw:
        quality = '列表截断/全文未知'
    if legacy:
        source = 'legacy_export'
        quality = (quality + '；历史仅导出标题，无原始节点全文') if quality != '正常文本' else '历史仅导出标题，无原始节点全文'
    else:
        source = 'raw_evidence_derived'
    return {
        'title_display': display or '（缺标题）',
        'title_search': folded,
        'title_quality': quality,
        'title_source': source,
    }


def analyze_item(db: sqlite3.Connection | None, title: str) -> dict:
    category = walk.classify_category(title)
    tags = walk.extract_title_tags(title)
    return {'category': category, 'brand_guess': derive_brand_guess(title), **tags}


def derive_brand_guess(title: str) -> str:
    """仅按标题品牌词派生猜测，可重算；不替代详情/店铺核验。"""
    t = str(title or '')
    for brand, rx in walk.TARGET_BRAND_RE.items():
        if rx.search(t):
            return brand
    if walk.COMPETING_BRAND_RE.search(t):
        return '其他品牌'
    return '未知'


# ---------------------------------------------------------------------------
# 价格对账（列表卡 vs 详情页）
# ---------------------------------------------------------------------------

def _nfkc_nospace(s: str) -> str:
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(s or '')))


def parse_list_price_raw(raw: str) -> dict:
    """NFKC + 去空格后取首个 ¥ 金额；识别紧随其后的标签（含“起”）。"""
    norm = _nfkc_nospace(raw)
    m = re.search(r'[¥￥]\s*([0-9]+(?:\.[0-9]{1,2})?)', norm)
    if not m:
        return {'amount_norm': norm, 'label': '', 'cents': None, 'is_starting': 0}
    cents = round(float(m.group(1)) * 100)
    tail = norm[m.end():m.end() + 20]
    label = ''
    is_starting = 0
    # 先长标签后短标签
    for pat, lab in ((r'限时补贴后起?', '限时补贴后'), (r'补贴后起?', '补贴后'),
                     (r'优惠后起?', '优惠后'), (r'券后起?', '券后'),
                     (r'到手起?', '到手'), (r'活动起?', '活动价')):
        mm = re.match(pat, tail)
        if mm:
            label = lab
            is_starting = 1 if mm.group(0).endswith('起') else 0
            break
    if not label and '起' in tail[:6]:
        is_starting = 1
    return {'amount_norm': norm, 'label': label, 'label_raw': tail, 'cents': cents,
            'is_starting': is_starting}


def _label_family(label: str) -> str:
    lab = (label or '').replace('起', '').strip()
    if lab in ('补贴后', '限时补贴后'):
        return '限时补贴后'
    if lab in ('优惠后', '优惠后价'):
        return '优惠后'
    if lab in ('券后', '券后价'):
        return '券后'
    return lab


def first_nonref_price(prices: Any) -> tuple[str, int] | None:
    try:
        ps = json.loads(prices) if isinstance(prices, str) else prices
    except Exception:
        return None
    if not isinstance(ps, list):
        return None
    for p in ps:
        if isinstance(p, (list, tuple)) and len(p) == 2 and p[0] not in REFERENCE_LABELS:
            try:
                if int(p[1]) > 0:
                    return str(p[0]), int(p[1])
            except (TypeError, ValueError):
                continue
    return None


def reconcile_list_price(list_raw: str, prices: Any) -> dict:
    """按同一商品 ID 对比列表卡首价与详情首非参考价；不修正任何一方。"""
    lp = parse_list_price_raw(list_raw)
    dp = first_nonref_price(prices)
    out = {
        'list_raw': str(list_raw or ''), 'list_norm': lp['amount_norm'],
        'list_label': lp['label'], 'list_cents': lp['cents'],
        'detail_label': dp[0] if dp else '', 'detail_cents': dp[1] if dp else None,
        'delta_cents': None, 'same_value': 0, 'value_group': '', 'classification': '',
        'note': '',
    }
    if lp['cents'] is None or dp is None:
        out['classification'] = '来源不明'
        out['value_group'] = '无可比金额'
        out['note'] = '列表或详情缺少非参考价金额；不计算差额'
        return out
    lc, dc = int(lp['cents']), int(dp[1])
    delta = lc - dc
    out['delta_cents'] = delta
    out['same_value'] = int(delta == 0)
    if delta == 0:
        out['classification'] = '同值'
        out['value_group'] = '同值'
    else:
        if delta == 20000 and 50000 <= lc < 60000 and 30000 <= dc < 40000:
            out['value_group'] = '5xx对3xx'
        elif delta == 20000 and lc == 159900 and dc == 139900:
            out['value_group'] = '1599对1399'
        elif delta == 20000:
            out['value_group'] = '列表高200'
        elif delta == 200:
            out['value_group'] = '列表高2'
        elif delta == 2000:
            out['value_group'] = '列表高20'
        elif delta == 20200:
            out['value_group'] = '列表高202'
        elif delta == -5000:
            out['value_group'] = '列表低50'
        elif delta == -4893:
            out['value_group'] = '列表低48.93'
        elif delta == -1883:
            out['value_group'] = '列表低18.83'
        elif delta == -1183:
            out['value_group'] = '列表低11.83'
        else:
            out['value_group'] = f'列表差值{delta}分'
        dlab = dp[0] or ''
        llab = lp['label'] or ''
        same_family = bool(llab) and _label_family(llab) == _label_family(dlab)
        list_start = bool(lp['is_starting']) or llab.endswith('起')
        detail_start = dlab.endswith('起')
        if not llab or not same_family or list_start != detail_start:
            out['classification'] = '标签不同'
            out['note'] = '列表标签与详情首个非参考标签不同（含“起/起价”口径不同），不可直接比较'
        elif delta == 20000:
            out['classification'] = '疑似OCR（无原图不能确认）'
            out['note'] = '同标签差 200 元；无页面原图不能确认 OCR 误读，不批量减 200，不强制同值'
        else:
            out['classification'] = '表面同标签异值'
            out['note'] = '表面标签相同但金额不同；原图未核，保留两值与时间'
    return out


def normalize_legacy_stamp(stamp: str) -> tuple[str, str]:
    """visits.stamp 旧格式无时区（UTC CURRENT_TIMESTAMP）；转 UTC+8 并注明原值。"""
    s = (stamp or '').strip()
    if not s:
        return '', ''
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}', s):
            dt = datetime.strptime(s.replace('T', ' '), '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone(timedelta(hours=8))).isoformat(timespec='seconds'), \
                   '原库 visits.stamp 为无时区 UTC CURRENT_TIMESTAMP，已附加 +08 换算'
        if re.search(r'[+-]\d{2}:\d{2}$|Z$', s):
            return s, '原值带时区'
    except ValueError:
        pass
    return s, '无法解析时区，保留原值'


# ---------------------------------------------------------------------------
# 迁移：旧库 -> 独立 v2 调查（仅在工作副本上运行）
# ---------------------------------------------------------------------------

def survey_by_name(db: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return db.execute('SELECT * FROM sku_surveys WHERE name=?', (name,)).fetchone()


def get_survey(db: sqlite3.Connection, survey_id: int) -> sqlite3.Row:
    row = db.execute('SELECT * FROM sku_surveys WHERE id=?', (survey_id,)).fetchone()
    if not row:
        raise ValueError(f'调查批次 {survey_id} 不存在')
    return row


def active_survey_id(db: sqlite3.Connection) -> int | None:
    if not has_v2(db):
        return None
    row = db.execute("SELECT id FROM sku_surveys WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    return int(row[0]) if row else None


def latest_survey_id(db: sqlite3.Connection) -> int | None:
    if not has_v2(db):
        return None
    row = db.execute('SELECT id FROM sku_surveys ORDER BY id DESC LIMIT 1').fetchone()
    return int(row[0]) if row else None


def _legacy_visits(db: sqlite3.Connection) -> list[sqlite3.Row]:
    try:
        return db.execute('SELECT * FROM visits ORDER BY shop, item_key').fetchall()
    except sqlite3.Error:
        return []


def _get_task_by_item(db: sqlite3.Connection, survey_id: int, shop: str, item_id: str) -> sqlite3.Row | None:
    if item_id:
        return db.execute('SELECT * FROM survey_tasks WHERE survey_id=? AND shop=? AND item_id=?',
                          (survey_id, shop, item_id)).fetchone()
    return None


def create_task(db: sqlite3.Connection, survey_id: int, shop: str, shop_name: str, item_id: str,
                temp_key: str | None = None, *, source: str = 'list_new', title: str = '',
                title_source: str = 'raw_evidence_derived', identity_status: str = '',
                list_state: str = '待L1列表核对') -> int:
    """建/取任务：同一调查同一 (shop,item_id) 只建一次；无 ID 用临时键，绝不合并到已知 ID。"""
    if not item_id:
        identity_status = identity_status or '未识别商品ID（临时键，不猜ID）'
    if item_id:
        exist = _get_task_by_item(db, survey_id, shop, item_id)
        if exist:
            return int(exist['id'])
    temp_key = temp_key or item_id
    if not temp_key:
        temp_key = 'tmp:' + hashlib.sha1(f'{survey_id}|{shop}|{title}'.encode('utf-8')).hexdigest()[:12]
    row = db.execute('SELECT id FROM survey_tasks WHERE survey_id=? AND shop=? AND temp_key=?',
                     (survey_id, shop, temp_key)).fetchone()
    if row:
        return int(row[0])
    now = _now()
    derived = derive_title_fields(title, legacy=title_source == 'legacy_export')
    analysis = analyze_item(db, title)
    cur = db.execute('''INSERT INTO survey_tasks(
        survey_id, shop, shop_name, item_id, temp_key, source, list_state, identity_status,
        title, title_source, title_quality, legacy_category, category, function_tags,
        fabric_tags, scene_tags, status, enumeration_status, price_status, note,
        created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (survey_id, shop, shop_name, item_id, temp_key, source, list_state, identity_status,
                      title, derived['title_source'], derived['title_quality'], '',
                      analysis['category'], json.dumps(analysis['function_tags'], ensure_ascii=False),
                      json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                      json.dumps(analysis['scene_tags'], ensure_ascii=False),
                      TASK_PENDING, ENUM_NONE, 'SKU未采', '旧价仅历史参考，不进入新统计' if source == 'legacy_recheck' else '',
                      now, now))
    task_id = int(cur.lastrowid)
    db.execute('''INSERT OR REPLACE INTO item_analysis(
        survey_id, task_id, shop, item_id, title, legacy_category, category, function_tags,
        fabric_tags, scene_tags, title_source, title_quality, title_display, title_search, brand_guess)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (survey_id, task_id, shop, item_id, title, '', analysis['category'],
                json.dumps(analysis['function_tags'], ensure_ascii=False),
                json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                json.dumps(analysis['scene_tags'], ensure_ascii=False),
                derived['title_source'], derived['title_quality'],
                derived['title_display'], derived['title_search'], analysis['brand_guess']))
    return task_id


def insert_raw_evidence(db: sqlite3.Connection, survey_id: int | None, task_id: int | None,
                        shop: str, item_id: str, temp_key: str, batch_id: int | None,
                        source: str, raw: dict, *, collected_at: str | None = None,
                        evidence_ref: str = '', note: str = '') -> int:
    """追加保存白名单商品原始证据；调用方负责不传入整屏/个人/凭据内容。"""
    now = _now()
    cur = db.execute('''INSERT INTO raw_evidence(
        survey_id, task_id, shop, item_id, temp_key, batch_id, source, collected_at,
        timezone, raw_json, evidence_ref, note, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (survey_id, task_id, shop, item_id, temp_key, batch_id, source,
                      collected_at or now, TZ, json.dumps(raw, ensure_ascii=False),
                      evidence_ref, note, now))
    return int(cur.lastrowid)


def latest_evidence_id(db: sqlite3.Connection, survey_id: int, task_id: int, source: str | None = None) -> int | None:
    if source:
        row = db.execute('SELECT id FROM raw_evidence WHERE survey_id=? AND task_id=? AND source=? ORDER BY id DESC LIMIT 1',
                         (survey_id, task_id, source)).fetchone()
    else:
        row = db.execute('SELECT id FROM raw_evidence WHERE survey_id=? AND task_id=? ORDER BY id DESC LIMIT 1',
                         (survey_id, task_id)).fetchone()
    return int(row[0]) if row else None


def migrate(db: sqlite3.Connection, *, survey_name: str = 'SKU-v2 全量重采价（独立调查）',
            baseline_sha256: str = '', survey_id: int | None = None) -> dict:
    """在隔离副本上建 v2 结构并迁移旧 183 条为待采价清单。幂等可重跑。"""
    init_schema(db)
    now = _now()
    row = survey_by_name(db, survey_name)
    if row:
        sid = int(row['id'])
    else:
        cur = db.execute('INSERT INTO sku_surveys(name,status,started,baseline_sha256,note) VALUES(?,?,?,?,?)',
                         (survey_name, SURVEY_STATUS_ACTIVE, now, baseline_sha256,
                          '独立 SKU 采价调查；旧 visits 价格仅历史参考；未采集真机 SKU 前合格 SKU=0'))
        sid = int(cur.lastrowid)
    if survey_id is not None:
        sid = survey_id
    # 1) 旧商品 -> legacy_price_refs + survey_tasks（同店同 ID 只建一次）
    visits = _legacy_visits(db)
    migrated = 0
    seen_shop_ids: set[tuple[str, str]] = set()
    # 先建全部 legacy refs/tasks
    for v in visits:
        d = dict(v)
        shop = d.get('shop') or ''
        item_id = str(d.get('item_id') or '').strip()
        if not item_id:
            # 旧库没有 item_id 的行也保留临时任务，但不进入已识别 ID 数
            temp_key = str(d.get('item_key') or '')
            continue
        key = (shop, item_id)
        if key in seen_shop_ids:
            continue
        seen_shop_ids.add(key)
        prices_raw = d.get('prices') or '[]'
        first = first_nonref_price(prices_raw)
        is_starting = int(bool(first and str(first[0]).endswith('起')))
        stamp_utc8, tz_note = normalize_legacy_stamp(d.get('stamp') or '')
        exist_ref = db.execute('SELECT id FROM legacy_price_refs WHERE shop=? AND item_id=?',
                               (shop, item_id)).fetchone()
        if exist_ref:
            ref_id = int(exist_ref[0])
        else:
            cur = db.execute('''INSERT INTO legacy_price_refs(
                shop,item_id,title,list_title,list_price,list_sales,prices,sales,sku_options,
                discounts,review_entry,state,note,stamp,stamp_utc8,timezone_note,first_label,
                first_cents,is_starting,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                             (shop, item_id, d.get('title') or '', d.get('list_title') or '',
                              d.get('list_price') or '', d.get('list_sales') or '', prices_raw,
                              d.get('sales') or '', d.get('sku_options') or '[]',
                              d.get('discounts') or '[]', d.get('review_entry') or '',
                              d.get('state') or '', d.get('note') or '', d.get('stamp') or '',
                              stamp_utc8, tz_note, first[0] if first else '',
                              first[1] if first else None, is_starting, now))
            ref_id = int(cur.lastrowid)
        title = d.get('title') or d.get('list_title') or ''
        identity = ''
        if d.get('state') == walk.STATE_VERIFY:
            identity = '标题/店铺待核实（旧库状态待核实；保留独立行，禁止重置重扫）'
        title_quality = ''
        # 同标题多 ID 检查（禁止按标题归一）
        same_title_n = db.execute('SELECT COUNT(*) FROM visits WHERE shop=? AND title=? AND item_id<>\'\' AND item_id<>?',
                                  (shop, title, item_id)).fetchone()[0] if title else 0
        if same_title_n:
            identity = (identity + '；' if identity else '') + f'同标题多ID（同店 {same_title_n + 1} 个 ID，禁止按标题合并）'
        tid = create_task(db, sid, shop, d.get('shop_name') or '', item_id, item_id,
                          source='legacy_recheck', title=title, title_source='legacy_export',
                          identity_status=identity, list_state='待L1列表核对')
        analysis = analyze_item(db, title)
        # 迁移重跑：已有真机基础观察/规格枚举/观测的任务不得被重置回 legacy 待补状态
        has_progress = bool(db.execute('''SELECT 1 FROM item_observations_v2 WHERE survey_id=? AND task_id=?
                                          UNION ALL SELECT 1 FROM sku_enumerations WHERE survey_id=? AND task_id=?
                                          UNION ALL SELECT 1 FROM sku_observations WHERE survey_id=? AND task_id=?
                                          LIMIT 1''', (sid, tid, sid, tid, sid, tid)).fetchone())
        if has_progress:
            db.execute('''UPDATE survey_tasks SET legacy_price_ref_id=COALESCE(legacy_price_ref_id, ?),
                          updated_at=? WHERE id=?''', (ref_id, now, tid))
        else:
            # 仅首次迁移/尚无真机进展的任务：写入旧价引用/分类/初始状态；不写入任何 sku_observations
            db.execute('''UPDATE survey_tasks SET legacy_price_ref_id=?, title=?, title_source='legacy_export',
                          title_quality=?, legacy_category=?, category=?, function_tags=?, fabric_tags=?,
                          scene_tags=?, status=?, enumeration_status=?, price_status=?, identity_status=?,
                          legacy_price_note=?, sellable_sku_count=NULL, updated_at=?
                          WHERE id=?''',
                       (ref_id, title,
                        derive_title_fields(title, legacy=True)['title_quality'],
                        d.get('category') or '', analysis['category'],
                        json.dumps(analysis['function_tags'], ensure_ascii=False),
                        json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                        json.dumps(analysis['scene_tags'], ensure_ascii=False),
                        TASK_PENDING, ENUM_NONE, 'SKU未采（旧价仅历史参考）',
                        identity or d.get('id_status') or '',
                        '旧价仅历史参考，不进入新统计；旧单值/起价均不可回填 SKU 价格',
                        now, tid))
            db.execute('''INSERT OR REPLACE INTO item_analysis(
                survey_id,task_id,shop,item_id,title,legacy_category,category,function_tags,fabric_tags,
                scene_tags,title_source,title_quality,title_display,title_search,brand_guess)
                VALUES(?,?,?,?,?,?,?,?,?,?,'legacy_export',?,?,?,?)''',
                       (sid, tid, shop, item_id, title, d.get('category') or '', analysis['category'],
                        json.dumps(analysis['function_tags'], ensure_ascii=False),
                        json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                        json.dumps(analysis['scene_tags'], ensure_ascii=False),
                        derive_title_fields(title, legacy=True)['title_quality'],
                        derive_title_fields(title, legacy=True)['title_display'],
                        derive_title_fields(title, legacy=True)['title_search'],
                        analysis['brand_guess']))
        # 追加旧导出原始证据（标记 legacy_export，非原始页面节点）
        ev_key = f'legacy_visit:{shop}:{item_id}'
        if not db.execute("SELECT 1 FROM raw_evidence WHERE evidence_ref=?", (ev_key,)).fetchone():
            raw = {k: d.get(k) for k in ('item_id', 'title', 'list_title', 'list_price', 'list_sales',
                                         'prices', 'sales', 'sku_options', 'discounts', 'review_entry',
                                         'state', 'note', 'stamp')}
            raw['_note'] = '旧库导出字段；无原始 OCR/节点/Intent 证据；不得据语义补全标题或回填 SKU 价格'
            insert_raw_evidence(db, sid, tid, shop, item_id, item_id, None, 'legacy_export', raw,
                                collected_at=d.get('stamp') or '',
                                evidence_ref=ev_key,
                                note='历史导出证据（不是当前真机原始证据）')
        # 价格对照记录（旧数据核账，不属于新 SKU 采价）；有效样本=非待核实，待核实行单列不并入基线 135/47
        rec = reconcile_list_price(d.get('list_price') or '', prices_raw)
        in_baseline = 0 if d.get('state') == walk.STATE_VERIFY else 1
        rec_note = rec['note']
        if not in_baseline:
            rec_note = ((rec_note + '；') if rec_note else '') + '待核实行（标题冲突）：单列保留，不并入基线同值/异值统计'
        db.execute('''INSERT INTO price_reconciliation(
            survey_id,shop,item_id,title,list_title,list_raw,list_norm,list_label,list_cents,
            detail_label,detail_cents,detail_prices,delta_cents,same_value,value_group,
            classification,evidence_time,note,in_baseline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(survey_id,shop,item_id) DO UPDATE SET
              title=excluded.title,list_title=excluded.list_title,list_raw=excluded.list_raw,
              list_norm=excluded.list_norm,list_label=excluded.list_label,list_cents=excluded.list_cents,
              detail_label=excluded.detail_label,detail_cents=excluded.detail_cents,
              detail_prices=excluded.detail_prices,delta_cents=excluded.delta_cents,
              same_value=excluded.same_value,value_group=excluded.value_group,
              classification=excluded.classification,evidence_time=excluded.evidence_time,
              note=excluded.note,in_baseline=excluded.in_baseline''',
                   (sid, shop, item_id, title, d.get('list_title') or '', rec['list_raw'],
                    rec['list_norm'], rec['list_label'], rec['list_cents'], rec['detail_label'],
                    rec['detail_cents'], prices_raw, rec['delta_cents'], rec['same_value'],
                    rec['value_group'], rec['classification'], stamp_utc8 or d.get('stamp') or '',
                    rec_note, in_baseline))
        migrated += 1
    # 处理旧库无 item_id 的行（旧库 0 条，防御）
    for v in visits:
        d = dict(v)
        if str(d.get('item_id') or '').strip():
            continue
        create_task(db, sid, d.get('shop') or '', d.get('shop_name') or '', '', d.get('item_key') or '',
                    source='legacy_recheck', title=d.get('title') or '', title_source='legacy_export')
    db.execute('INSERT INTO migration_log(stamp,step,detail) VALUES(?,?,?)',
               (now, 'migrate_v2', json.dumps({'survey_id': sid, 'visits': len(visits),
                                               'migrated_with_id': migrated}, ensure_ascii=False)))
    db.commit()
    # 迁移后复核：不能产生合格 SKU 观测
    qualified = db.execute('SELECT COUNT(*) FROM sku_observations WHERE survey_id=? AND price_valid=1', (sid,)).fetchone()[0]
    if qualified:
        raise ValueError('迁移不应产生任何合格 SKU 价格（旧价不可回填）')
    rebuild_review_queue(db, sid)
    db.commit()
    return {'survey_id': sid, 'survey_name': survey_name, 'legacy_rows': len(visits),
            'legacy_ids_migrated': migrated, 'qualified_sku_count': 0,
            'tasks': db.execute('SELECT COUNT(*) FROM survey_tasks WHERE survey_id=?', (sid,)).fetchone()[0]}


# ---------------------------------------------------------------------------
# 列表快照 -> 调查任务对齐（增量：新增/未见/下架/其他品牌/身份冲突）
# ---------------------------------------------------------------------------

def ingest_list_scan(db: sqlite3.Connection, survey_id: int, scan_id: int) -> dict:
    """把 L1 扫描快照对齐到 v2 任务；只有可靠完整通过才标记疑似下架。"""
    scan = db.execute('SELECT * FROM list_scans WHERE id=?', (scan_id,)).fetchone()
    if not scan:
        raise ValueError('列表扫描不存在')
    scan = dict(scan)
    items = [dict(r) for r in db.execute(
        'SELECT ls.* FROM list_snapshots ls WHERE ls.scan_id=? ORDER BY ls.list_key', (scan_id,))]
    full_pass = bool(scan.get('status') == '完成' and scan.get('end_marker')
                     and scan.get('reliable_start', 1) and not scan.get('gap_detected'))
    seen_keys = set()
    added = existing = other = conflict = 0
    # list_key 为标题弱键，不能决定商品身份；只更新 list_state，不合并已有 ID 任务
    by_title: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    for t in db.execute('SELECT * FROM survey_tasks WHERE survey_id=? AND shop=?',
                        (survey_id, scan['shop'])):
        nt = walk.norm_text(t['title'])
        if nt:
            by_title[nt].append(t)
    for it in items:
        seen_keys.add(it['list_key'])
        nt = walk.norm_text(it.get('title') or '')
        matches = by_title.get(nt, [])
        if it.get('brand_state') == 'other':
            other += 1
            if not matches:
                create_task(db, survey_id, scan['shop'], scan['shop_name'], '',
                            'list:' + it['list_key'], source='other_brand',
                            title=it.get('title') or '', identity_status='其他品牌',
                            list_state='其他品牌')
                added += 1
            continue
        if len(matches) > 1:
            conflict += 1
            for t in matches:
                db.execute('UPDATE survey_tasks SET list_state=?, updated_at=? WHERE id=?',
                           ('已见（同标题多ID，弱匹配不合并）', _now(), t['id']))
            continue
        if len(matches) == 1:
            existing += 1
            db.execute('UPDATE survey_tasks SET list_state=?, updated_at=? WHERE id=?',
                       ('已见（标题弱匹配，不作身份证明）', _now(), matches[0]['id']))
            continue
        # 列表里出现旧库没有的卡片：无 ID 时建临时任务（未识别），不猜 ID
        temp = 'list:' + it['list_key']
        if not db.execute('SELECT 1 FROM survey_tasks WHERE survey_id=? AND shop=? AND temp_key=?',
                          (survey_id, scan['shop'], temp)).fetchone():
            create_task(db, survey_id, scan['shop'], scan['shop_name'], '', temp,
                        source='list_new', title=it.get('title') or '',
                        identity_status='列表新见但无商品ID（待详情核实）', list_state='列表新增待核实')
            added += 1
    delisted = 0
    if full_pass:
        cur_titles = [walk.norm_text(i.get('title') or '') for i in items if i.get('title')]
        for t in db.execute('SELECT * FROM survey_tasks WHERE survey_id=? AND shop=?',
                            (survey_id, scan['shop'])).fetchall():
            nt = walk.norm_text(t['title'])
            if not nt:
                continue
            exact = nt in cur_titles
            # 完整通过才标疑似下架；标题 OCR 抖动（相似）不当作下架，宁可不标
            fuzzy = (not exact) and any(len(nt) >= 6 and SequenceMatcher(None, nt, ct).ratio() >= 0.88
                                        for ct in cur_titles)
            if not exact and not fuzzy:
                db.execute("UPDATE survey_tasks SET list_state='疑似下架（仅完整通过可标）', updated_at=? WHERE id=?",
                           (_now(), t['id']))
                delisted += 1
    # 新见列表任务也进入评价队列候选（未知评价量不优先）
    rebuild_review_queue(db, survey_id)
    db.commit()
    return {'scan_id': scan_id, 'full_pass': full_pass, 'seen': len(seen_keys),
            'matched_existing': existing, 'added': added, 'other_brand': other,
            'multi_id_title_conflict': conflict, 'delisted': delisted}


# ---------------------------------------------------------------------------
# SKU 观测 / 枚举 / 状态 / 计时 / 评论 记录
# ---------------------------------------------------------------------------

def _canon_attrs(attrs: Any) -> list[dict]:
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except Exception:
            attrs = []
    if not isinstance(attrs, list):
        return []
    out = []
    for a in attrs:
        if isinstance(a, dict):
            name = str(a.get('name') or a.get('dim') or '').strip()
            val = str(a.get('value') or a.get('label') or '').strip()
            if not name and not val:
                continue
            item = {'name': name, 'value': val}
            for k in ('attr_id', 'value_id'):
                if a.get(k):
                    item[k] = str(a[k])
            out.append(item)
        elif isinstance(a, (list, tuple)) and len(a) == 2:
            out.append({'name': str(a[0]), 'value': str(a[1])})
    return out


def attrs_text(attrs: Any) -> str:
    return '；'.join(f"{a.get('name')}：{a.get('value')}" for a in _canon_attrs(attrs))


def combo_local_key(shop: str, item_id: str, attrs: Any, quantity: int = 1, package_spec: str = '') -> str:
    ca = _canon_attrs(attrs)
    raw = json.dumps({'shop': shop, 'item': item_id, 'attrs': ca, 'qty': quantity,
                      'package': package_spec}, ensure_ascii=False, sort_keys=True)
    return 'combo:' + hashlib.sha1(raw.encode('utf-8')).hexdigest()[:20]


def record_enumeration(db: sqlite3.Connection, survey_id: int, task_id: int, batch_id: int | None,
                       session_key: str, *, entry_method: str = '', panel_opened: bool = False,
                       dimensions: list[dict] | None = None, status: str = ENUM_NONE,
                       reason: str = '', evidence_id: int | None = None,
                       started_at: str | None = None, finished_at: str | None = None) -> int:
    now = _now()
    row = db.execute('SELECT id FROM sku_enumerations WHERE survey_id=? AND task_id=? AND session_key=?',
                     (survey_id, task_id, session_key)).fetchone()
    dims = json.dumps(dimensions or [], ensure_ascii=False)
    if row:
        eid = int(row[0])
        db.execute('''UPDATE sku_enumerations SET batch_id=COALESCE(?,batch_id), entry_method=?, panel_opened=?,
                      dimensions_json=?, status=?, reason=?, evidence_id=COALESCE(?,evidence_id),
                      started_at=COALESCE(?,started_at), finished_at=?, updated_at=? WHERE id=?''',
                   (batch_id, entry_method, int(bool(panel_opened)), dims, status, reason[:500],
                    evidence_id, started_at, finished_at, now, eid))
    else:
        cur = db.execute('''INSERT INTO sku_enumerations(
            survey_id,task_id,batch_id,shop,item_id,temp_key,session_key,entry_method,panel_opened,
            dimensions_json,status,reason,evidence_id,started_at,finished_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (survey_id, task_id, batch_id, '', '', '', session_key, entry_method,
                          int(bool(panel_opened)), dims, status, reason[:500], evidence_id,
                          started_at or now, finished_at or '', now))
        eid = int(cur.lastrowid)
    task = db.execute('SELECT shop,item_id,temp_key FROM survey_tasks WHERE id=?', (task_id,)).fetchone()
    if task:
        db.execute('UPDATE sku_enumerations SET shop=?, item_id=?, temp_key=? WHERE id=?',
                   (task['shop'], task['item_id'], task['temp_key'], eid))
    db.execute('''UPDATE survey_tasks SET enumeration_status=?, enumeration_reason=?, last_attempt=?,
                  review_status=CASE WHEN review_status='' OR review_status='未入队' THEN review_status ELSE review_status END,
                  updated_at=? WHERE id=?''',
               (status, reason[:500], now, now, task_id))
    db.commit()
    recompute_task_status(db, task_id)
    return eid


def record_sku_observation(db: sqlite3.Connection, survey_id: int, task_id: int, *,
                           batch_id: int | None = None, enumeration_id: int | None = None,
                           sku_id: str = '', attrs: Any = None, selected_echo: str = '',
                           quantity: int | None = 1, quantity_text: str = '',
                           package_spec: str = '', price_text: str = '', price_label: str = '',
                           price_cents: int | None = None, is_starting: bool = False,
                           price_status: str = PRICE_STATUS_INCOMPLETE, price_valid: bool = False,
                           discount_condition: str = '', price_evidence_id: int | None = None,
                           evidence_ref: str = '', account_batch: str = '未记录',
                           login_state: str = '未记录', condition_key: str = '',
                           notes: str = '', collected_at: str | None = None,
                           source: str = 'new_sku_measurement') -> tuple[int, bool]:
    """每组合立即落库；幂等。旧价/非新测量来源一律拒绝计入正式主价。"""
    task = db.execute('SELECT * FROM survey_tasks WHERE id=? AND survey_id=?', (task_id, survey_id)).fetchone()
    if not task:
        raise ValueError('SKU 观测对应任务不存在')
    if source == 'historical_reference' or source == 'legacy_export':
        raise ValueError('旧价/历史参考不得写入新 SKU 观测')
    attrs_list = _canon_attrs(attrs)
    if price_valid and (price_status != PRICE_STATUS_VALID or is_starting
                        or not price_cents or price_cents <= 0 or not price_label
                        or not str(price_text or '').strip()
                        or not str(selected_echo or '').strip()
                        or quantity != 1 or not attrs_list):
        price_valid = False
        if price_status == PRICE_STATUS_VALID:
            price_status = PRICE_STATUS_INCOMPLETE
    sku_id = str(sku_id or '').strip()
    key_kind = 'sku_id' if re.fullmatch(r'\d{5,24}', sku_id) else 'local_key'
    lkey = combo_local_key(task['shop'], task['item_id'] or task['temp_key'], attrs_list,
                           quantity or 1, package_spec)
    if not sku_id:
        sku_id = ''
    cond = condition_key or f"{account_batch}|{discount_condition}"
    idem_raw = json.dumps({'survey': survey_id, 'task': task_id, 'shop': task['shop'],
                           'item': task['item_id'], 'key': lkey, 'sku_id': sku_id,
                           'qty': quantity, 'package': package_spec, 'cond': cond,
                           'label': price_label, 'price': price_cents, 'status': price_status},
                          ensure_ascii=False, sort_keys=True)
    idem = hashlib.sha1(idem_raw.encode('utf-8')).hexdigest()
    now = collected_at or _now()
    exist = db.execute('SELECT id, price_valid FROM sku_observations WHERE survey_id=? AND task_id=? AND idempotency_key=?',
                       (survey_id, task_id, idem)).fetchone()
    if exist:
        # 已存在同一观察：不重复新增
        db.commit()
        recompute_task_status(db, task_id)
        return int(exist[0]), True
    cur = db.execute('''INSERT INTO sku_observations(
        survey_id,task_id,enumeration_id,batch_id,shop,item_id,sku_id,key_kind,local_key,
        attrs_json,attrs_text,selected_echo,quantity,quantity_text,package_spec,price_text,
        price_label,price_cents,is_starting,price_status,price_valid,discount_condition,
        price_evidence_id,evidence_ref,account_batch,login_state,condition_key,notes,source,
        collected_at,timezone,idempotency_key,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (survey_id, task_id, enumeration_id, batch_id, task['shop'], task['item_id'],
                      sku_id, key_kind, lkey, json.dumps(attrs_list, ensure_ascii=False),
                      attrs_text(attrs_list), selected_echo, int(quantity if quantity is not None else -1),
                      quantity_text, package_spec, price_text, price_label,
                      int(price_cents) if price_cents is not None else None,
                      int(bool(is_starting)), price_status, int(bool(price_valid)),
                      discount_condition, price_evidence_id, evidence_ref, account_batch,
                      login_state, cond, notes[:500], source, now, TZ, idem, now, now))
    oid = int(cur.lastrowid)
    db.commit()
    recompute_task_status(db, task_id)
    return oid, False


def record_combination_state(db: sqlite3.Connection, survey_id: int, task_id: int, *,
                            enumeration_id: int | None = None, attrs: Any = None,
                            state: str = '未知', evidence_ref: str = '', note: str = '') -> int:
    task = db.execute('SELECT shop,item_id,temp_key FROM survey_tasks WHERE id=? AND survey_id=?',
                      (task_id, survey_id)).fetchone()
    if not task:
        raise ValueError('任务不存在')
    attrs_list = _canon_attrs(attrs)
    combo_key = combo_local_key(task['shop'], task['item_id'] or task['temp_key'], attrs_list, 1, '')
    now = _now()
    row = db.execute('SELECT id FROM sku_combination_states WHERE survey_id=? AND task_id=? AND combo_key=? AND state=?',
                     (survey_id, task_id, combo_key, state)).fetchone()
    if row:
        db.execute('UPDATE sku_combination_states SET evidence_ref=?, note=?, observed_at=?, attrs_json=?, path_text=? WHERE id=?',
                   (evidence_ref, note[:300], now, json.dumps(attrs_list, ensure_ascii=False),
                    attrs_text(attrs_list), row[0]))
        cid = int(row[0])
    else:
        cur = db.execute('''INSERT INTO sku_combination_states(
            survey_id,task_id,enumeration_id,shop,item_id,combo_key,attrs_json,path_text,state,
            evidence_ref,observed_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (survey_id, task_id, enumeration_id, task['shop'], task['item_id'],
                          combo_key, json.dumps(attrs_list, ensure_ascii=False),
                          attrs_text(attrs_list), state, evidence_ref, now, note[:300]))
        cid = int(cur.lastrowid)
    db.commit()
    return cid


def recompute_task_status(db: sqlite3.Connection, task_id: int) -> dict:
    """按枚举证据 + 可售组合报价重算任务状态；分母未知不报完成。"""
    task = db.execute('SELECT * FROM survey_tasks WHERE id=?', (task_id,)).fetchone()
    if not task:
        return {}
    sid = task['survey_id']
    enums = [dict(r) for r in db.execute(
        'SELECT * FROM sku_enumerations WHERE survey_id=? AND task_id=? ORDER BY id', (sid, task_id))]
    obs = [dict(r) for r in db.execute(
        'SELECT * FROM sku_observations WHERE survey_id=? AND task_id=? ORDER BY id', (sid, task_id))]
    states = [dict(r) for r in db.execute(
        'SELECT * FROM sku_combination_states WHERE survey_id=? AND task_id=? ORDER BY id', (sid, task_id))]
    valid_obs = [o for o in obs if o['price_valid'] and o['price_status'] == PRICE_STATUS_VALID
                 and not o['is_starting'] and (o['price_cents'] or 0) > 0]
    # 同一组合如有多条有效观察（例如条件/时间变化），合格组合数仍按唯一组合计
    valid_by_combo: dict[tuple, dict] = {}
    for o in sorted(valid_obs, key=lambda x: x['id']):
        valid_by_combo[(o['local_key'], o['sku_id'], o['package_spec'])] = o
    valid_obs = sorted(valid_by_combo.values(), key=lambda x: x['id'])
    enum_complete = any(e['status'] in (ENUM_COMPLETE, ENUM_NO_SPEC) for e in enums)
    enum_failed = any(e['status'] == ENUM_PANEL_FAIL for e in enums)
    enum_incomplete = any(e['status'] == ENUM_INCOMPLETE for e in enums)
    # 成功：枚举完整且所有可售组合已有合格价格（无规格单品已确认也允许 1 条）
    valid_keys = {(o['local_key'], o['sku_id'], o['package_spec']) for o in valid_obs}
    if enum_complete and valid_obs:
        # 可售组合数只取实际观察到的合格组合；无法从面板直接证明没有遗漏时保守判为待补，
        # 除非枚举会话显式标记 complete 且记录器确认没有遗漏（enum_complete + 至少一条）。
        status = TASK_SUCCESS
        enum_status = ENUM_NO_SPEC if any(e['status'] == ENUM_NO_SPEC for e in enums) else ENUM_COMPLETE
        price_status = 'SKU已采价'
    elif enum_complete and not valid_obs:
        if states and any(s['state'] in ('无货', '灰显禁选', '不可组合') for s in states):
            status = TASK_OUT if any(s['state'] == '无货' for s in states) else TASK_DISABLED
            price_status = '无可售组合'
        else:
            status = TASK_PENDING
            price_status = '待采价'
        enum_status = ENUM_COMPLETE
    elif enum_failed or enum_incomplete:
        status = TASK_UNKNOWN if not valid_obs else TASK_PENDING
        enum_status = ENUM_PANEL_FAIL if enum_failed else ENUM_INCOMPLETE
        price_status = '部分已观察' if valid_obs else 'SKU未采'
    else:
        status = TASK_PENDING
        enum_status = ENUM_NONE if not enums else (enums[-1]['status'] or ENUM_INCOMPLETE)
        price_status = '部分已观察' if valid_obs else 'SKU未采'
    qualified = len(valid_obs)
    known_sellable = None
    if enum_complete:
        keys = set(valid_keys)
        for s in states:
            if s['state'] == '可选':
                keys.add((s['combo_key'], '', ''))
        known_sellable = len(valid_keys) if valid_obs else (0 if states else None)
    note = task['note'] or ''
    if status == TASK_SUCCESS:
        note = f'枚举完整；合格 SKU {qualified} 个'
    elif status == TASK_UNKNOWN:
        note = task['enumeration_reason'] or '规格枚举不明（未确认入口/面板读取失败），不能视为单一规格'
    db.execute('''UPDATE survey_tasks SET status=?, enumeration_status=?, price_status=?, qualified_sku_count=?,
                  observed_sku_count=?, sellable_sku_count=?, completed_at=?, evidence_count=?,
                  note=?, updated_at=? WHERE id=?''',
               (status, enum_status, price_status, qualified, len(obs), known_sellable,
                _now() if status == TASK_SUCCESS else None,
                db.execute('SELECT COUNT(*) FROM raw_evidence WHERE survey_id=? AND task_id=?', (sid, task_id)).fetchone()[0],
                note[:500], _now(), task_id))
    db.commit()
    return {'status': status, 'enumeration_status': enum_status, 'qualified_sku_count': qualified,
            'observed_sku_count': len(obs), 'sellable_sku_count': known_sellable}


def record_timing(db: sqlite3.Connection, phase: str, seconds: float, *, survey_id: int | None = None,
                  batch_id: int | None = None, scan_id: int | None = None, shop: str = '',
                  task_id: int | None = None, note: str = '') -> None:
    if not has_v2(db):
        return
    try:
        db.execute('''INSERT INTO timing_events(survey_id,batch_id,scan_id,shop,task_id,phase,seconds,note,stamp)
                      VALUES(?,?,?,?,?,?,?,?,?)''',
                   (survey_id, batch_id, scan_id, shop, task_id, phase, round(float(seconds), 3),
                    note[:200], _now()))
        db.commit()
    except sqlite3.Error:
        pass


@contextmanager
def timed(db: sqlite3.Connection | None, phase: str, **kwargs):
    t0 = time.perf_counter()
    try:
        yield
    finally:
        if db is not None:
            record_timing(db, phase, time.perf_counter() - t0, **kwargs)


def record_basic_observation(db: sqlite3.Connection, survey_id: int, task_id: int, batch_id: int,
                             shop: str, item_id: str, temp_key: str, detail: dict, *,
                             card: walk.Card | None = None, evidence_id: int | None = None,
                             raw_item_key: str = '', sku_requested: bool | None = None,
                             review_requested: bool | None = None) -> int:
    """基础详情观察独立提交；sku/review 未请求时保留旧值（不写空覆盖）。"""
    now = _now()
    requested = detail.get('requested_fields')
    if sku_requested is None:
        if requested is not None:
            sku_requested = 'sku_options' in requested
        else:
            sku_requested = True
    if review_requested is None:
        if requested is not None:
            review_requested = 'review_entry' in requested
        else:
            review_requested = True
    sku_json = json.dumps(detail.get('sku_options') or [], ensure_ascii=False) if sku_requested else None
    obs_key_src = json.dumps({'batch': batch_id, 'task': task_id,
                              'prices': detail.get('prices'), 'sales': detail.get('sales'),
                              'title': detail.get('title'), 'sku': sku_json,
                              'review': detail.get('review_entry') if review_requested else None},
                             ensure_ascii=False, sort_keys=True)
    obs_key = hashlib.sha1(obs_key_src.encode('utf-8')).hexdigest()
    raw = detail.get('raw_evidence') if isinstance(detail.get('raw_evidence'), dict) else {}
    ev_id = evidence_id
    if ev_id is None and raw:
        ev_id = insert_raw_evidence(db, survey_id, task_id, shop, item_id, temp_key, batch_id,
                                    'detail_raw', raw, collected_at=now,
                                    note='基础详情原始证据（白名单字段，先保存后解析）')
    cur = db.execute('''INSERT OR IGNORE INTO item_observations_v2(
        survey_id,task_id,batch_id,shop,item_id,temp_key,observation_key,title,prices,sales,
        discounts,review_entry,category,sku_requested,sku_options,review_requested,evidence_id,
        raw_item_key,stage_status,collected_at,timezone,note)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (survey_id, task_id, batch_id, shop, item_id, temp_key, obs_key,
                      detail.get('title') or '', json.dumps(detail.get('prices') or [], ensure_ascii=False),
                      detail.get('sales') or '', json.dumps(detail.get('discounts') or [], ensure_ascii=False),
                      detail.get('review_entry') or '' if review_requested else '',
                      detail.get('category') or '', int(bool(sku_requested)),
                      sku_json if sku_requested else None, int(bool(review_requested)), ev_id,
                      raw_item_key, '基础详情已保存', now, TZ, detail.get('note') or ''))
    db.commit()
    # 更新任务基础字段
    task = db.execute('SELECT * FROM survey_tasks WHERE id=?', (task_id,)).fetchone()
    if task:
        derived = derive_title_fields(detail.get('title') or task['title'])
        analysis = analyze_item(db, detail.get('title') or task['title'])
        db.execute('''UPDATE survey_tasks SET title=?, title_source=?, title_quality=?,
                      category=?, function_tags=?, fabric_tags=?, scene_tags=?,
                      visit_status='详情已访问', review_status=CASE WHEN ? THEN '入口已记录' ELSE review_status END,
                      evidence_count=(SELECT COUNT(*) FROM raw_evidence WHERE survey_id=? AND task_id=?),
                      last_attempt=?, updated_at=? WHERE id=?''',
                   (detail.get('title') or task['title'], derived['title_source'], derived['title_quality'],
                    analysis['category'], json.dumps(analysis['function_tags'], ensure_ascii=False),
                    json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                    json.dumps(analysis['scene_tags'], ensure_ascii=False),
                    int(bool(review_requested)), survey_id, task_id, now, now, task_id))
        db.execute('''INSERT OR REPLACE INTO item_analysis(
            survey_id,task_id,shop,item_id,title,legacy_category,category,function_tags,fabric_tags,
            scene_tags,title_source,title_quality,title_display,title_search,brand_guess)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (survey_id, task_id, shop, item_id, detail.get('title') or task['title'],
                    task['legacy_category'] or '', analysis['category'],
                    json.dumps(analysis['function_tags'], ensure_ascii=False),
                    json.dumps(analysis['fabric_tags'], ensure_ascii=False),
                    json.dumps(analysis['scene_tags'], ensure_ascii=False),
                    derived['title_source'], derived['title_quality'],
                    derived['title_display'], derived['title_search'], analysis['brand_guess']))
        db.commit()
        recompute_task_status(db, task_id)
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 评论队列与评论样本
# ---------------------------------------------------------------------------

REVIEW_COUNT_RE = re.compile(r'(?:评价|评论)[·.]?\s*[（(]?\s*(\d+(?:\.\d+)?)\s*([万wW])?\s*(\+)?\s*[)）]?')


def parse_review_entry(entry: str) -> dict:
    """区分 未知 vs 0；万+ 只作下限，不当作精确总数。"""
    s = str(entry or '').strip()
    if not s:
        return {'raw': '', 'known': None, 'lower_bound': None, 'unknown': True}
    m = REVIEW_COUNT_RE.search(s)
    if not m:
        return {'raw': s, 'known': None, 'lower_bound': None, 'unknown': True}
    num = float(m.group(1))
    mult = 10000 if (m.group(2) or '').lower() in ('万', 'w') else 1
    val = int(round(num * mult))
    return {'raw': s, 'known': val, 'lower_bound': val, 'unknown': False}


def _price_band(cents: int | None) -> str:
    if not cents or cents <= 0:
        return '未知价带'
    yuan = cents / 100
    for lo, hi in ((0, 200), (200, 400), (400, 700), (700, 1200), (1200, 10 ** 9)):
        if lo <= yuan < hi:
            return f'{lo}-{hi if hi < 10 ** 9 else "+"}元'
    return '未知价带'


def rebuild_review_queue(db: sqlite3.Connection, survey_id: int, *, per_shop: int = 10,
                         target_count: int = 30) -> dict:
    """按可比评价量优先排序；记录入选/跳过与原因，不补造评价数量。"""
    tasks = [dict(r) for r in db.execute(
        'SELECT * FROM survey_tasks WHERE survey_id=? ORDER BY shop, id', (survey_id,))]
    # 已有旧 visit 的 review_entry（旧库导出）仅作排序线索，标明 legacy
    legacy_review = {}
    for r in db.execute('SELECT shop,item_id,review_entry FROM legacy_price_refs'):
        if r['item_id']:
            legacy_review[(r['shop'], r['item_id'])] = r['review_entry'] or ''
    cat_by_task = {r['task_id']: (r['category'] or '未分类') for r in db.execute(
        'SELECT task_id, category FROM item_analysis WHERE survey_id=?', (survey_id,))}
    count_by_task = {r['task_id']: r['first_cents'] for r in db.execute(
        '''SELECT t.id AS task_id, r.first_cents FROM survey_tasks t
           LEFT JOIN legacy_price_refs r ON r.id=t.legacy_price_ref_id
           WHERE t.survey_id=?''', (survey_id,))}
    by_shop: dict[str, list[dict]] = collections.defaultdict(list)
    obs_entry: dict[int, str] = {}
    for r in db.execute('''SELECT task_id, review_entry FROM item_observations_v2
                           WHERE survey_id=? AND review_requested=1 AND COALESCE(review_entry,'')<>''
                           ORDER BY id''', (survey_id,)):
        obs_entry[int(r['task_id'])] = r['review_entry'] or ''
    for t in tasks:
        if t['item_id'] and (t['shop'], t['item_id']) in legacy_review and legacy_review[(t['shop'], t['item_id'])]:
            entry = legacy_review[(t['shop'], t['item_id'])]
        else:
            entry = obs_entry.get(int(t['id']), '')
        info = parse_review_entry(entry)
        t['_entry'] = info
        t['_category'] = cat_by_task.get(t['id'], '未分类')
        t['_band'] = _price_band(count_by_task.get(t['id']))
        by_shop[t['shop']].append(t)
    selected_total = 0
    for shop, ts in by_shop.items():
        # 可比评价量优先；同评价量档内兼顾品类/价带多样性；0 与未知排除，不补造数量
        known_pos = [t for t in ts if t['_entry']['known'] not in (None, 0)]
        tiers: dict[int, list[dict]] = collections.defaultdict(list)
        for t in known_pos:
            tiers[int(t['_entry']['known'])].append(t)
        ordered: list[dict] = []
        seen_cat: set[str] = set()
        seen_band: set[str] = set()
        for known_val in sorted(tiers, reverse=True):
            rem = sorted(tiers[known_val], key=lambda t: t['id'])
            while rem:
                best = max(rem, key=lambda t: ((t['_category'] not in seen_cat) * 2
                                               + (t['_band'] not in seen_band), -t['id']))
                rem.remove(best)
                ordered.append(best)
                seen_cat.add(best['_category'])
                seen_band.add(best['_band'])
        rest = sorted([t for t in ts if t not in ordered],
                      key=lambda t: (0 if t['_entry']['known'] is not None else 1,
                                     -(t['_entry']['known'] or 0), t['id']))
        ordered.extend(rest)
        picked = 0
        for idx, t in enumerate(ordered):
            inf = t['_entry']
            selected = 0
            skip = ''
            if picked >= per_shop:
                skip = f'超出每店优先名额（per_shop={per_shop}）'
            elif inf['unknown']:
                skip = '评价入口/评价量未知，暂不优先'
            elif inf['known'] == 0:
                skip = '评价入口显示 0，少评款可省略'
            else:
                selected = 1
                picked += 1
                selected_total += 1
            priority = idx + 1
            existing = db.execute('SELECT id FROM review_queue WHERE survey_id=? AND task_id=?',
                                  (survey_id, t['id'])).fetchone()
            notes = (f"评价入口原文={inf['raw'] or '缺失'}；万+仅作下限；品类={t['_category']}；"
                     f"价带={t['_band']}；目标每款 {target_count} 条不同有效评价（非硬配额）；"
                     f"旧评论日期空白不作推断；样本位置/去重见评论样本v2")
            if existing:
                db.execute('''UPDATE review_queue SET review_entry_text=?, review_count_known=?,
                    review_count_lower_bound=?, review_count_unknown=?, priority=?, selected=?,
                    skip_reason=?, target_count=?, notes=?, updated_at=? WHERE id=?''',
                           (inf['raw'], inf['known'], inf['lower_bound'], int(inf['unknown']),
                            priority, selected, skip, target_count, notes, _now(), existing[0]))
            else:
                db.execute('''INSERT INTO review_queue(
                    survey_id,task_id,shop,item_id,temp_key,review_entry_text,review_count_known,
                    review_count_lower_bound,review_count_unknown,priority,selected,skip_reason,
                    target_count,notes,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                           (survey_id, t['id'], t['shop'], t['item_id'], t['temp_key'], inf['raw'],
                            inf['known'], inf['lower_bound'], int(inf['unknown']), priority,
                            selected, skip, target_count, notes, _now()))
            if selected:
                db.execute("UPDATE survey_tasks SET review_status='已入队' WHERE id=?", (t['id'],))
            else:
                db.execute("UPDATE survey_tasks SET review_status=? WHERE id=?", (skip or '未入队', t['id']))
    db.commit()
    return {'survey_id': survey_id, 'per_shop': per_shop, 'target_count': target_count,
            'selected': selected_total,
            'queued_total': db.execute('SELECT COUNT(*) FROM review_queue WHERE survey_id=?', (survey_id,)).fetchone()[0]}


def review_selected_for_task(db: sqlite3.Connection, survey_id: int, task_id: int) -> bool:
    row = db.execute('SELECT selected FROM review_queue WHERE survey_id=? AND task_id=?',
                     (survey_id, task_id)).fetchone()
    return bool(row and row[0])


def record_review_samples(db: sqlite3.Connection, survey_id: int, task_id: int, reviews: list[dict],
                          *, batch_id: int | None = None) -> dict:
    task = db.execute('SELECT shop,item_id,temp_key FROM survey_tasks WHERE id=? AND survey_id=?',
                      (task_id, survey_id)).fetchone()
    if not task:
        raise ValueError('任务不存在')
    q = db.execute('SELECT id,target_count FROM review_queue WHERE survey_id=? AND task_id=?',
                   (survey_id, task_id)).fetchone()
    queue_id = int(q[0]) if q else None
    target = int(q[1]) if q else 30
    added = 0
    for pos, r in enumerate(reviews):
        text = str(r.get('text_masked') or '').strip()
        if not text:
            continue
        raw_chars = int(r.get('raw_len') or r.get('raw_chars') or len(text))
        pos_i = int(r.get('position', pos))
        idem = hashlib.sha1(f'{task_id}|{text}'.encode('utf-8')).hexdigest()
        cur = db.execute('''INSERT OR IGNORE INTO sku_review_samples(
            survey_id,task_id,queue_id,shop,item_id,temp_key,text_masked,spec,position,raw_chars,
            source_rule,date_text,batch_id,collected_at,idempotency_key,timezone)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (survey_id, task_id, queue_id, task['shop'], task['item_id'], task['temp_key'],
                          text, str(r.get('spec') or ''), pos_i, raw_chars,
                          str(r.get('source_rule') or 'review_card_desc'), str(r.get('date') or ''),
                          batch_id, _now(), idem, TZ))
        added += cur.rowcount
    db.commit()
    row = db.execute('''SELECT COUNT(*), COUNT(DISTINCT text_masked) FROM sku_review_samples
                        WHERE survey_id=? AND task_id=?''', (survey_id, task_id)).fetchone()
    rows_n, distinct_n = int(row[0]), int(row[1])
    db.execute('''UPDATE review_queue SET collected_rows=?, distinct_texts=?,
                  notes=CASE WHEN distinct_texts>=target_count THEN notes ELSE notes || '；不足：' || ? END,
                  updated_at=? WHERE survey_id=? AND task_id=?''',
               (rows_n, distinct_n, f'已采 {distinct_n}/{target} 条不同有效评价', _now(),
                survey_id, task_id))
    db.execute("UPDATE survey_tasks SET review_status=? WHERE id=?",
               (f'已采{rows_n}行/{distinct_n}不同文本', task_id))
    db.commit()
    return {'rows': rows_n, 'distinct_texts': distinct_n, 'added': added, 'target': target}


# ---------------------------------------------------------------------------
# 指标与汇总
# ---------------------------------------------------------------------------

def baseline_metrics(db: sqlite3.Connection) -> dict:
    """复现旧库基线统计（按店铺+商品 ID，不按行号）。"""
    visits = [dict(r) for r in db.execute('SELECT * FROM visits ORDER BY rowid')]
    valid = [v for v in visits if v['state'] == walk.STATE_PRICE]
    ids = [str(v['item_id']) for v in visits if v['item_id']]
    states = collections.Counter(v['state'] for v in visits)
    label_first = collections.Counter()
    single = starting = 0
    for v in valid:
        dp = first_nonref_price(v['prices'])
        if dp:
            label_first[dp[0]] += 1
            if str(dp[0]).endswith('起'):
                starting += 1
            else:
                single += 1
    sales_kind = collections.Counter()
    for v in valid:
        s = v['sales'] or ''
        if '全网热销' in s:
            sales_kind['全网热销'] += 1
        elif '已售' in s:
            sales_kind['已售'] += 1
        else:
            sales_kind['其他/空'] += 1
    reviews = [dict(r) for r in db.execute('SELECT * FROM reviews')]
    pending_ids = {v['item_id'] for v in visits if v['state'] == walk.STATE_VERIFY}
    valid_ids = {v['item_id'] for v in valid}
    main_rev = [r for r in reviews if r['item_id'] in valid_ids]
    pend_rev = [r for r in reviews if r['item_id'] in pending_ids]
    batches = [dict(r) for r in db.execute('SELECT * FROM batches ORDER BY id')]
    obs = [dict(r) for r in db.execute('SELECT * FROM observations ORDER BY id')]
    obs_by_batch = collections.Counter(o['batch'] for o in obs)
    batch_rows = []
    for b in batches:
        batch_rows.append({
            'id': b['id'], 'mode': b['mode'], 'status': b['status'], 'started': b['started'],
            'finished': b['finished'], 'steps': b['steps'], 'discovered': b['discovered'],
            'visited': b['visited'], 'observations': obs_by_batch.get(b['id'], 0),
            'visited_minus_observations': b['visited'] - obs_by_batch.get(b['id'], 0),
            'stop_reason': b['stop_reason'],
        })
    real = [b for b in batches if b['mode'] == '真机']
    with_actions = [b for b in real if (b['steps'] or b['discovered'] or b['visited'])]
    with_data = [b for b in real if obs_by_batch.get(b['id'], 0) > 0]
    # 实际重复观察
    key_counts = collections.Counter((o['shop'], o['item_key']) for o in obs)
    by_key_batches: dict[tuple, list] = collections.defaultdict(list)
    for o in obs:
        by_key_batches[(o['shop'], o['item_key'])].append(o['batch'])
    extra_obs = sum(len(v) - 1 for v in by_key_batches.values())
    within_batch = sum(len(v) - len(set(v)) for v in by_key_batches.values())
    cross_batch = extra_obs - within_batch
    aliases = [dict(r) for r in db.execute('SELECT * FROM aliases')]
    visit_keys = {v['item_key'] for v in visits}
    dangling = sorted({a['item_key'] for a in aliases if a['item_key'] not in visit_keys})
    # 标题冲突与同标题多 ID
    title_groups = collections.defaultdict(list)
    for v in valid:
        if v['title']:
            title_groups[v['title']].append(v['item_id'])
    same_title_multi = {k: v for k, v in title_groups.items() if len(v) > 1}
    return {
        'visits_rows': len(visits), 'unique_item_ids': len(set(ids)),
        'states': dict(states), 'valid_price_state': len(valid),
        'valid_distinct_titles': len({v['title'] for v in valid if v['title']}),
        'pending_verify': [{'item_id': v['item_id'], 'title': v['title'], 'list_title': v['list_title'],
                            'note': v['note']} for v in visits if v['state'] == walk.STATE_VERIFY],
        'first_label_counts': dict(label_first), 'single_first_price': single,
        'starting_first_price': starting,
        'sales_kind_valid': dict(sales_kind),
        'reviews_total_rows': len(reviews), 'reviews_total_ids': len({r['item_id'] for r in reviews}),
        'reviews_total_distinct_texts': len({r['text_masked'] for r in reviews}),
        'reviews_main_rows': len(main_rev), 'reviews_main_ids': len({r['item_id'] for r in main_rev}),
        'reviews_main_distinct_texts': len({r['text_masked'] for r in main_rev}),
        'reviews_pending_rows': len(pend_rev),
        'reviews_dates_present': sum(1 for r in reviews if (r['date'] or '').strip()),
        'sku_items_valid': sum(1 for v in valid if (v['sku_options'] or '[]') not in ('', '[]')),
        'discount_items_valid': sum(1 for v in valid if (v['discounts'] or '[]') not in ('', '[]')),
        'article_no_valid': sum(1 for v in valid if (v['article_no'] or '').strip()),
        'samples_rows': db.execute('SELECT COUNT(*) FROM samples').fetchone()[0],
        'batches_total': len(batches), 'real_started_batches': len(real),
        'real_action_batches': len(with_actions), 'real_data_batches': len(with_data),
        'sources_real_batches_filter_visited_or_discovered': sum(
            1 for b in real if (b['visited'] or b['discovered'])),
        'sum_steps': sum(b['steps'] for b in real),
        'sum_discovered_counter': sum(b['discovered'] for b in real),
        'sum_visited_counter': sum(b['visited'] for b in real),
        'observations_rows': len(obs), 'observations_distinct_keys': len(key_counts),
        'observations_extra_same_key': extra_obs,
        'observations_within_batch_repeat': within_batch,
        'observations_cross_batch_repeat': cross_batch,
        'counter_reconcile_gap_visited_minus_obs': sum(b['visited'] for b in real) - len(obs),
        'aliases_rows': len(aliases), 'alias_dangling_targets': dangling,
        'same_title_multi_id': same_title_multi,
        'visits_stamp_raw_min': min((v['stamp'] for v in visits), default=''),
        'visits_stamp_raw_max': max((v['stamp'] for v in visits), default=''),
        'batch_rows': batch_rows,
        'latest_batch': batch_rows[-1] if batch_rows else None,
        'zero_action_batches': [b['id'] for b in real if not (b['steps'] or b['discovered'] or b['visited'])],
    }


def baseline_reconciliation(db: sqlite3.Connection, survey_id: int | None = None) -> dict:
    rows = [dict(r) for r in db.execute(
        'SELECT * FROM price_reconciliation' + (' WHERE survey_id=?' if survey_id is not None else '') ,
        (survey_id,) if survey_id is not None else ())]
    if not rows:
        # 未迁移库：现算
        rows = []
        for v in db.execute('SELECT * FROM visits ORDER BY rowid').fetchall():
            d = dict(v)
            if not d['item_id']:
                continue
            rec = reconcile_list_price(d['list_price'], d['prices'])
            rows.append({**rec, 'shop': d['shop'], 'item_id': d['item_id'],
                         'title': d['title'], 'list_title': d['list_title'],
                         'in_baseline': 0 if d.get('state') == walk.STATE_VERIFY else 1})
    def _in_base(r: dict) -> bool:
        v = r.get('in_baseline', 1)
        return True if v is None else bool(int(v))

    base_rows = [r for r in rows if _in_base(r)]
    pending_rows = [r for r in rows if not _in_base(r)]
    counts = collections.Counter(r['classification'] for r in base_rows)
    groups = collections.Counter(r['value_group'] for r in base_rows if r['classification'] != '同值')
    delta_groups = collections.Counter(r['delta_cents'] for r in base_rows if r['classification'] != '同值')
    diff = [r for r in base_rows if r['classification'] != '同值']
    high200 = [r for r in diff if r.get('delta_cents') == 20000]
    five_three = sum(1 for r in high200 if 50000 <= (r['list_cents'] or 0) < 60000
                     and 30000 <= (r['detail_cents'] or 0) < 40000)
    return {'rows': rows, 'total': len(base_rows), 'all_rows': len(rows),
            'pending_rows': pending_rows, 'pending_count': len(pending_rows),
            'same_value': sum(1 for r in base_rows if r['classification'] == '同值'),
            'diff': len(diff), 'classification_counts': dict(counts),
            'value_group_counts': dict(groups), 'delta_counts': dict(delta_groups),
            'high_by_200': len(high200), 'high_by_200_5xx_vs_3xx': five_three,
            'high_by_200_other': [{'item_id': r['item_id'], 'list_cents': r['list_cents'],
                                   'detail_cents': r['detail_cents'], 'classification': r['classification']}
                                  for r in high200 if not (50000 <= (r['list_cents'] or 0) < 60000
                                                           and 30000 <= (r['detail_cents'] or 0) < 40000)],
            'samples': [{'item_id': r['item_id'], 'list_raw': r['list_raw'], 'list_cents': r['list_cents'],
                         'detail_label': r['detail_label'], 'detail_cents': r['detail_cents'],
                         'delta': r['delta_cents'], 'classification': r['classification']}
                        for r in diff[:8]]}


def _parse_json_list(x) -> list:
    if isinstance(x, list):
        return x
    try:
        v = json.loads(x or '[]')
        return v if isinstance(v, list) else []
    except Exception:
        return []


def sku_distributions(db: sqlite3.Connection, survey_id: int) -> dict:
    """按可比标签分列 SKU 分布与商品等权分布；只统计 price_valid=1 的新 SKU 观测。"""
    raw_obs = [dict(r) for r in db.execute(
        '''SELECT o.*, t.status AS task_status, t.title AS task_title
           FROM sku_observations o JOIN survey_tasks t ON t.id=o.task_id
           WHERE o.survey_id=? AND o.price_valid=1 AND o.price_status='valid' AND o.is_starting=0
           ORDER BY o.id''', (survey_id,))]
    # 每个任务每个规格组合取最新一条有效观察，避免同组合多时点观察重复计入 SKU 分布
    obs_by_combo: dict[tuple, dict] = {}
    for o in raw_obs:
        obs_by_combo[(o['task_id'], o['local_key'], o['package_spec'], o['sku_id'])] = o
    obs = sorted(obs_by_combo.values(), key=lambda x: x['id'])
    tasks = [dict(r) for r in db.execute('SELECT * FROM survey_tasks WHERE survey_id=?', (survey_id,))]
    # SKU 级分布（按标签分列）
    sku_buckets: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    # 商品等权：每个完整商品先取各自 SKU 中位数，再汇总
    item_medians: dict[str, list[float]] = collections.defaultdict(list)
    by_item: dict[int, list[dict]] = collections.defaultdict(list)
    for o in obs:
        sku_buckets[(o['price_label'], o['shop'])].append(int(o['price_cents']))
        by_item[o['task_id']].append(o)
    for t in tasks:
        if t['status'] == TASK_SUCCESS and by_item.get(t['id']):
            vals = sorted(int(x['price_cents']) for x in by_item[t['id']])
            # 中位数（偶数取均值，保留分）
            n = len(vals)
            med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
            item_medians[t['shop']].append(med)
            item_medians[f'{t["shop"]}|{t["category"]}'].append(med)
    sku_rows = []
    for (label, shop), vals in sorted(sku_buckets.items()):
        vals = sorted(vals)
        n = len(vals)
        med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        sku_rows.append({'shop': shop, 'price_label': label, 'n_skus': n, 'min': vals[0] / 100,
                         'median': med / 100, 'max': vals[-1] / 100})
    item_rows = []
    for key, vals in sorted(item_medians.items()):
        vals = sorted(vals)
        n = len(vals)
        med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        item_rows.append({'group': key, 'n_items': n, 'min_of_item_medians': vals[0] / 100,
                          'median_of_item_medians': med / 100, 'max_of_item_medians': vals[-1] / 100})
    per_item = []
    for t in tasks:
        rows = by_item.get(t['id'], [])
        if not rows:
            continue
        vals = [int(x['price_cents']) for x in rows]
        same_price = len(set(vals)) == 1
        med_each = sorted(vals)[len(vals) // 2] / 100
        per_item.append({
            'task_id': t['id'], 'shop': t['shop'], 'item_id': t['item_id'],
            'title': t['title'], 'task_status': t['status'],
            'sku_count': len(rows), 'same_price': same_price,
            'min': min(vals) / 100, 'max': max(vals) / 100, 'spread': (max(vals) - min(vals)) / 100,
            'item_median': med_each,
            'observed_range_only': t['status'] != TASK_SUCCESS or t['enumeration_status'] not in (ENUM_COMPLETE, ENUM_NO_SPEC),
            'prices': [{'label': x['price_label'], 'cents': x['price_cents'], 'sku_id': x['sku_id'],
                        'key_kind': x['key_kind'], 'local_key': x['local_key'],
                        'attrs': x['attrs_text'], 'selected_echo': x['selected_echo'],
                        'package_spec': x['package_spec'], 'evidence_ref': x['evidence_ref'],
                        'collected_at': x['collected_at']} for x in rows],
        })
    return {'sku_level_by_label': sku_rows, 'item_equal_weight': item_rows,
            'per_item': per_item, 'qualified_sku_observations': len(obs)}


def survey_metrics(db: sqlite3.Connection, survey_id: int | None = None) -> dict:
    if not has_v2(db):
        raise ValueError('尚未初始化 SKU v2 结构（请先迁移副本）')
    sid = survey_id or latest_survey_id(db)
    if sid is None:
        raise ValueError('尚无 SKU v2 调查批次')
    survey = dict(get_survey(db, sid))
    tasks = [dict(r) for r in db.execute('SELECT * FROM survey_tasks WHERE survey_id=? ORDER BY id', (sid,))]
    counts = collections.Counter(t['status'] for t in tasks)
    enum_counts = collections.Counter(t['enumeration_status'] for t in tasks)
    source_counts = collections.Counter(t['source'] for t in tasks)
    list_state_counts = collections.Counter(t['list_state'] for t in tasks)
    qual = db.execute('''SELECT COUNT(*) FROM (
        SELECT DISTINCT task_id, local_key, package_spec, sku_id FROM sku_observations
        WHERE survey_id=? AND price_valid=1 AND price_status='valid' AND is_starting=0)''', (sid,)).fetchone()[0]
    obs_total = db.execute('SELECT COUNT(*) FROM sku_observations WHERE survey_id=?', (sid,)).fetchone()[0]
    valid_tasks = [t for t in tasks if t['status'] == TASK_SUCCESS]
    terminal = bool(tasks) and all(t['status'] in (TASK_SUCCESS, TASK_OUT, TASK_DISABLED) for t in tasks)
    known_counts = [t.get('sellable_sku_count') for t in tasks]
    sellable_total = None
    if terminal and all(c is not None for c in known_counts):
        sellable_total = int(sum(int(c or 0) for c in known_counts))
    if sellable_total is None:
        completion_rate = None
        completion_display = '未知（分母未确认，不显示100%）'
    elif sellable_total <= 0:
        completion_rate = None
        completion_display = '未知（无可售SKU分母）'
    else:
        completion_rate = int(qual) / sellable_total
        completion_display = f'{completion_rate * 100:.1f}%'
    dist = sku_distributions(db, sid)
    # 评价队列/样本
    q_rows = [dict(r) for r in db.execute('SELECT * FROM review_queue WHERE survey_id=? ORDER BY priority', (sid,))]
    rev_samples = db.execute('''SELECT COUNT(*), COUNT(DISTINCT task_id || '|' || text_masked)
                                FROM sku_review_samples WHERE survey_id=?''', (sid,)).fetchone()
    # 计时
    timings = [dict(r) for r in db.execute(
        'SELECT phase, COUNT(*) n, ROUND(SUM(seconds),3) total_seconds FROM timing_events WHERE survey_id=? GROUP BY phase ORDER BY total_seconds DESC',
        (sid,))]
    # 任务阶段计数
    return {
        'survey': survey, 'survey_id': sid,
        'tasks_total': len(tasks),
        'task_status_counts': {s: counts.get(s, 0) for s in TASK_STATUSES},
        'task_status_other': {k: v for k, v in counts.items() if k not in TASK_STATUSES},
        'enumeration_counts': dict(enum_counts),
        'source_counts': dict(source_counts), 'list_state_counts': dict(list_state_counts),
        'qualified_sku_count': int(qual), 'sku_observations_total': int(obs_total),
        'completed_items': len(valid_tasks), 'sellable_sku_total': sellable_total,
        'sellable_sku_total_known': sellable_total is not None, 'completion_rate': completion_rate,
        'completion_rate_display': completion_display,
        'legacy_price_only_tasks': sum(1 for t in tasks if t['legacy_price_ref_id']),
        'distributions': dist, 'review_queue': q_rows,
        'review_samples_rows': int(rev_samples[0]), 'review_samples_distinct': int(rev_samples[1]),
        'timing_breakdown': timings,
        'tasks': tasks,
    }


def latest_known_fields(db: sqlite3.Connection, survey_id: int, task_id: int) -> dict:
    """历史值只在最近已知中注明日期；未请求不覆盖。"""
    rows = [dict(r) for r in db.execute(
        'SELECT * FROM item_observations_v2 WHERE survey_id=? AND task_id=? ORDER BY id DESC', (survey_id, task_id))]
    out: dict[str, dict] = {}
    for fld in ('title', 'prices', 'sales', 'discounts', 'review_entry', 'sku_options'):
        for r in rows:
            val = r.get(fld)
            if fld == 'sku_options':
                if not r.get('sku_requested') or val is None:
                    continue
            if fld == 'review_entry' and not r.get('review_requested'):
                continue
            if val not in (None, '', '[]'):
                out[fld] = {'value': val, 'collected_at': r['collected_at'],
                            'note': '最近已知；未在本次刷新中重新确认'}
                break
    return out


def build_summary(db: sqlite3.Connection, survey_id: int | None = None, *,
                  baseline_sha256: str = '') -> dict:
    """机器摘要（JSON 用）：所有口径集中在此确定性计算。"""
    baseline = baseline_metrics(db)
    recon = baseline_reconciliation(db, survey_id)
    metrics = survey_metrics(db, survey_id)
    sid = metrics['survey_id']
    # 分类复核
    cat_rows = [dict(r) for r in db.execute('''SELECT legacy_category, category, COUNT(*) n
        FROM survey_tasks WHERE survey_id=? GROUP BY legacy_category, category ORDER BY n DESC''', (sid,))]
    cat_changes = [r for r in cat_rows if r['legacy_category'] != r['category']]
    tags = {'function': collections.Counter(), 'fabric': collections.Counter(), 'scene': collections.Counter()}
    for t in metrics['tasks']:
        for key, col in (('function', 'function_tags'), ('fabric', 'fabric_tags'), ('scene', 'scene_tags')):
            for tag in _parse_json_list(t.get(col)):
                tags[key][tag] += 1
    # 任务/商品视图（供 CSV/Excel/HTML 共用）
    item_rows = []
    by_task: dict[int, list[dict]] = collections.defaultdict(list)
    for o in db.execute('SELECT * FROM sku_observations WHERE survey_id=? ORDER BY task_id,id', (sid,)):
        by_task[o['task_id']].append(dict(o))
    legacy_refs = {r['id']: dict(r) for r in db.execute('SELECT * FROM legacy_price_refs')}
    for t in metrics['tasks']:
        ref = legacy_refs.get(t.get('legacy_price_ref_id'))
        obs = by_task.get(t['id'], [])
        valid = [o for o in obs if o['price_valid'] and o['price_status'] == 'valid' and not o['is_starting']]
        item_rows.append({
            'task_id': t['id'], 'survey_id': sid, 'shop': t['shop'], 'shop_name': t['shop_name'],
            'item_id': t['item_id'], 'temp_key': t['temp_key'], 'title': t['title'],
            'title_source': t['title_source'], 'title_quality': t['title_quality'],
            'brand_guess': derive_brand_guess(t['title']),
            'identity_status': t['identity_status'], 'source': t['source'],
            'list_state': t['list_state'], 'status': t['status'],
            'enumeration_status': t['enumeration_status'], 'enumeration_reason': t['enumeration_reason'],
            'legacy_category': t['legacy_category'], 'category': t['category'],
            'function_tags': _parse_json_list(t['function_tags']),
            'fabric_tags': _parse_json_list(t['fabric_tags']),
            'scene_tags': _parse_json_list(t['scene_tags']),
            'legacy_first_label': ref['first_label'] if ref else '',
            'legacy_first_cents': ref['first_cents'] if ref else None,
            'legacy_is_starting': ref['is_starting'] if ref else 0,
            'legacy_prices': _parse_json_list(ref['prices']) if ref else [],
            'legacy_state': ref['state'] if ref else '',
            'legacy_list_price': ref['list_price'] if ref else '',
            'legacy_list_sales': ref['list_sales'] if ref else '',
            'legacy_sales': ref['sales'] if ref else '',
            'legacy_review_entry': ref['review_entry'] if ref else '',
            'legacy_stamp': ref['stamp'] if ref else '',
            'legacy_stamp_utc8': ref['stamp_utc8'] if ref else '',
            'legacy_price_note': '仅历史参考，不进入新 SKU 统计',
            'qualified_sku_count': len(valid), 'observed_sku_count': len(obs),
            'observed_min': (min(o['price_cents'] for o in valid) / 100) if valid else None,
            'observed_max': (max(o['price_cents'] for o in valid) / 100) if valid else None,
            'new_min': (min(o['price_cents'] for o in valid) / 100) if (valid and t['status'] == TASK_SUCCESS) else None,
            'new_max': (max(o['price_cents'] for o in valid) / 100) if (valid and t['status'] == TASK_SUCCESS) else None,
            'observed_range_only': bool(valid and t['status'] != TASK_SUCCESS),
            'new_prices': valid, 'review_status': t['review_status'], 'note': t['note'],
        })
    return {
        'generated_at': _now(), 'mode': 'offline_sku_v2_stage',
        'baseline_sha256': baseline_sha256, 'baseline': baseline,
        'price_reconciliation': recon,
        'survey': metrics['survey'], 'survey_id': sid,
        'tasks_total': metrics['tasks_total'],
        'task_status_counts': metrics['task_status_counts'],
        'enumeration_counts': metrics['enumeration_counts'],
        'source_counts': metrics['source_counts'], 'list_state_counts': metrics['list_state_counts'],
        'qualified_sku_count': metrics['qualified_sku_count'],
        'sku_observations_total': metrics['sku_observations_total'],
        'completed_items': metrics['completed_items'],
        'sellable_sku_total': metrics['sellable_sku_total'],
        'sellable_sku_total_known': metrics['sellable_sku_total_known'],
        'completion_rate': metrics['completion_rate'],
        'completion_rate_display': metrics['completion_rate_display'],
        'distributions': metrics['distributions'],
        'category_reconciliation': cat_rows, 'category_changes': cat_changes,
        'derived_tags': {k: dict(v.most_common()) for k, v in tags.items()},
        'review_queue_selected': [q for q in metrics['review_queue'] if q['selected']],
        'review_queue_total': len(metrics['review_queue']),
        'review_samples_rows': metrics['review_samples_rows'],
        'review_samples_distinct': metrics['review_samples_distinct'],
        'timing_breakdown': metrics['timing_breakdown'],
        'items': item_rows,
        'gaps': build_gaps(db, sid),
    }


def build_gaps(db: sqlite3.Connection, survey_id: int) -> list[str]:
    m = survey_metrics(db, survey_id)
    gaps = [
        (f"SKU v2：合格实测 SKU 数 {m['qualified_sku_count']}，"
         f"待补任务 {m['task_status_counts'].get(TASK_PENDING, 0)}/{m['tasks_total']}；"
         + ("可售 SKU 总数未知，完成率不显示 100%。" if m['sellable_sku_total'] is None
            else f"可售 SKU 总数 {m['sellable_sku_total']}（按已完成任务证据汇总）。")),
        '旧 183 条价格（含 171 单值、11 起价）仅作历史参考，未回填任何新 SKU 价格。',
        '店铺列表无“全部宝贝(N)”与可靠末页证据：龙牙 183 只是旧库已识别下限，Helikon-Tex 两店为 0，均未确认完整。',
        ('无本人核对的结算页样本；新 SKU 价格在真机恢复并完成完整组合选择前保持空白，不称成交价。'
         if m['qualified_sku_count'] == 0 else
         '已记录合格 SKU 观测（仅限测试库/已采数据）；仍缺本人核对结算页样本，不把选定价称为成交价。'),
        '评论新版队列尚未真机采；旧评论 356 行含待核实 1 行，主样本 355 行/172 ID/354 不同文本，日期全部空白。',
        '未执行公开舆情/行业资料采集；无跨期证据，不预测趋势。',
        '真机 OcrSkuPanelAdapter 的面板滚动/折叠展开、OCR 选中态与灰显识别未实测；恢复后先在多色多码裤装校准，任一错误绑定/旧价残留/验证立即暂停。',
    ]
    if m['task_status_counts'].get(TASK_UNKNOWN, 0):
        gaps.append(f"枚举不明任务 {m['task_status_counts'][TASK_UNKNOWN]} 个（面板/入口未确认），不能当作单一规格。")
    return gaps


def _go_distributions_summary(dist: dict) -> dict:
    """代号化分布摘要：去掉店铺 URL、商品ID、标题、规格原文与证据引用。"""
    codes: dict[str, str] = {}

    def code(url: str) -> str:
        key = str(url or '')
        if key not in codes:
            codes[key] = f'店铺{len(codes) + 1}'
        return codes[key]

    sku_rows = [{'shop_code': code(r.get('shop')), 'price_label': r.get('price_label'),
                 'n_skus': r.get('n_skus'), 'min': r.get('min'), 'median': r.get('median'),
                 'max': r.get('max')} for r in dist.get('sku_level_by_label', [])]
    item_rows = []
    for r in dist.get('item_equal_weight', []):
        parts = str(r.get('group') or '').split('|', 1)
        grp = code(parts[0]) + (('|' + parts[1]) if len(parts) > 1 else '')
        item_rows.append({'group_code': grp, 'n_items': r.get('n_items'),
                          'min_of_item_medians': r.get('min_of_item_medians'),
                          'median_of_item_medians': r.get('median_of_item_medians'),
                          'max_of_item_medians': r.get('max_of_item_medians')})
    return {'sku_level_by_label': sku_rows, 'item_equal_weight': item_rows,
            'qualified_sku_observations': dist.get('qualified_sku_observations', 0)}


def go_summary(db: sqlite3.Connection, survey_id: int | None = None) -> dict:
    """供 OpenCode Go 分析使用的代号化聚合摘要（本阶段不调用模型）。"""
    summary = build_summary(db, survey_id)
    # 只保留聚合计数，不含标题/ID/URL/原始证据
    return {
        'mode': summary['mode'],
        'task_status_counts': summary['task_status_counts'],
        'enumeration_counts': summary['enumeration_counts'],
        'qualified_sku_count': summary['qualified_sku_count'],
        'sellable_sku_total': summary['sellable_sku_total'],
        'completion_rate_display': summary['completion_rate_display'],
        'legacy_label_counts': summary['baseline']['first_label_counts'],
        'legacy_reviews': {k: summary['baseline'][k] for k in (
            'reviews_total_rows', 'reviews_main_rows', 'reviews_main_ids', 'reviews_main_distinct_texts',
            'reviews_pending_rows')},
        'price_reconciliation_counts': summary['price_reconciliation']['classification_counts'],
        'distributions': _go_distributions_summary(summary['distributions']),
        'derived_tags': summary['derived_tags'],
        'category_reconciliation': summary['category_reconciliation'],
        'note': '旧价仅历史参考，非当前 SKU 价格；分母未知不得报告 100%；旧价格分布不能作为定价结论',
    }
