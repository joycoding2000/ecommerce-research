"""全新独立调查库（research_v1）与状态/检查点/计时持久化。

硬约束：
- 只接受新建或 schema_version=research_v1 的库；旧 samples.sqlite 等一律以只读方式探测后拒绝，
  绝不执行建表/写入/迁移。
- 原始证据、商品观察、SKU 观察只追加（SQLite 触发器禁止 UPDATE/DELETE）。
- 所有写入异常向上抛出，不静默吞错。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from . import SCHEMA_VERSION, util

LEAF_PHASES = (
    'page_wait', 'xml_dump', 'ocr_list', 'ocr_panel', 'ocr_extract', 'navigation',
    'sku_select', 'sku_read', 'db_commit', 'rest', 'blocked',
)

SCHEMA_SQL = r"""
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  objective TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'planned',
  started_at TEXT,
  finished_at TEXT,
  timezone TEXT NOT NULL DEFAULT '+08:00',
  config_json TEXT NOT NULL DEFAULT '{}',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shops(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slot INTEGER NOT NULL UNIQUE,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  brand_target TEXT NOT NULL,
  relation TEXT NOT NULL DEFAULT 'owner_specified',
  brand_policy TEXT NOT NULL DEFAULT 'strict',
  shop_id TEXT NOT NULL DEFAULT '',
  seller_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'configured',
  verified INTEGER NOT NULL DEFAULT 0,
  verify_level TEXT NOT NULL DEFAULT '',
  verify_evidence_json TEXT NOT NULL DEFAULT '{}',
  verify_evidence_id INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  status TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'l1_l2',
  started_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL,
  finished_at TEXT,
  wall_ms INTEGER NOT NULL DEFAULT 0,
  stop_code TEXT NOT NULL DEFAULT '',
  stop_detail TEXT NOT NULL DEFAULT '',
  steps INTEGER NOT NULL DEFAULT 0,
  last_unit_key TEXT NOT NULL DEFAULT '',
  pid INTEGER,
  resumed_from_run_id INTEGER,
  max_products INTEGER,
  max_seconds REAL,
  summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS raw_evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER,
  run_id INTEGER,
  shop_id INTEGER,
  product_id INTEGER,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,
  collected_at TEXT NOT NULL,
  timezone TEXT NOT NULL DEFAULT '+08:00',
  payload_json TEXT NOT NULL,
  truncated INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  file_path TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL DEFAULT '',
  byte_size INTEGER NOT NULL DEFAULT 0,
  width INTEGER,
  height INTEGER
);

CREATE TABLE IF NOT EXISTS list_scans(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  status TEXT NOT NULL DEFAULT 'in_progress',
  started_at TEXT NOT NULL,
  finished_at TEXT,
  screens INTEGER NOT NULL DEFAULT 0,
  cards_seen INTEGER NOT NULL DEFAULT 0,
  cards_unique INTEGER NOT NULL DEFAULT 0,
  unrecognized INTEGER NOT NULL DEFAULT 0,
  end_marker INTEGER NOT NULL DEFAULT 0,
  reliable_start INTEGER NOT NULL DEFAULT 1,
  gap_detected INTEGER NOT NULL DEFAULT 0,
  wall_ms INTEGER NOT NULL DEFAULT 0,
  stop_reason TEXT NOT NULL DEFAULT '',
  anchor_json TEXT NOT NULL DEFAULT '{}',
  resumed_from_scan_id INTEGER,
  rescan_after_interrupt INTEGER NOT NULL DEFAULT 0,
  resume_used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS list_screens(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scan_id INTEGER NOT NULL REFERENCES list_scans(id),
  screen_no INTEGER NOT NULL,
  signature TEXT NOT NULL,
  card_count INTEGER NOT NULL DEFAULT 0,
  new_cards INTEGER NOT NULL DEFAULT 0,
  end_marker INTEGER NOT NULL DEFAULT 0,
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  created_at TEXT NOT NULL,
  UNIQUE(scan_id, screen_no)
);

CREATE TABLE IF NOT EXISTS list_cards(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scan_id INTEGER NOT NULL REFERENCES list_scans(id),
  screen_no INTEGER NOT NULL,
  card_key TEXT NOT NULL,
  occurrence INTEGER NOT NULL DEFAULT 1,
  col TEXT NOT NULL DEFAULT '',
  tap_x INTEGER,
  tap_y INTEGER,
  title_raw TEXT NOT NULL DEFAULT '',
  price_text TEXT NOT NULL DEFAULT '',
  price_label TEXT NOT NULL DEFAULT '',
  price_cents INTEGER,
  sales_raw TEXT NOT NULL DEFAULT '',
  extras_json TEXT NOT NULL DEFAULT '[]',
  rank_raw TEXT NOT NULL DEFAULT '',
  brand_hint TEXT NOT NULL DEFAULT 'unknown',
  brand_evidence TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  product_id INTEGER,
  resolution_note TEXT NOT NULL DEFAULT '',
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(scan_id, card_key)
);

CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  item_id TEXT,
  temp_key TEXT NOT NULL DEFAULT '',
  identity_status TEXT NOT NULL,
  brand_state TEXT NOT NULL DEFAULT 'unknown',
  seller_id TEXT NOT NULL DEFAULT '',
  title_display TEXT NOT NULL DEFAULT '',
  title_source TEXT NOT NULL DEFAULT '',
  title_quality TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  l2_status TEXT NOT NULL DEFAULT 'not_started',
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '',
  UNIQUE(shop_id, item_id)
);

CREATE TABLE IF NOT EXISTS product_observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id),
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  observed_at TEXT NOT NULL,
  observation_kind TEXT NOT NULL DEFAULT 'l1_initial',
  identity_status TEXT NOT NULL,
  brand_state TEXT NOT NULL DEFAULT '',
  title_full TEXT,
  title_source TEXT,
  title_raw_intent TEXT,
  title_nodes_raw_json TEXT,
  prices_json TEXT,
  display_price_cents INTEGER,
  display_price_label TEXT,
  display_price_status TEXT NOT NULL DEFAULT '',
  display_price_reason TEXT NOT NULL DEFAULT '',
  price_conditions_json TEXT NOT NULL DEFAULT '[]',
  sales_raw TEXT,
  sales_scope TEXT NOT NULL DEFAULT '',
  review_entry_raw TEXT,
  discounts_json TEXT,
  attributes_json TEXT,
  sku_hint TEXT,
  image_ref TEXT,
  source_level TEXT NOT NULL DEFAULT '',
  fields_requested_json TEXT NOT NULL DEFAULT '[]',
  fields_unknown_json TEXT NOT NULL DEFAULT '[]',
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  unit_wall_ms INTEGER,
  notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sku_sessions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  session_no INTEGER NOT NULL DEFAULT 1,
  resumed_from_session_id INTEGER,
  entry_method TEXT NOT NULL DEFAULT '',
  panel_opened INTEGER NOT NULL DEFAULT 0,
  dimensions_json TEXT NOT NULL DEFAULT '[]',
  expected_counts_json TEXT NOT NULL DEFAULT '{}',
  validation_json TEXT NOT NULL DEFAULT '{}',
  plan_json TEXT NOT NULL DEFAULT '{}',
  target_min INTEGER NOT NULL DEFAULT 3,
  target_max INTEGER NOT NULL DEFAULT 5,
  planned_n INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'in_progress',
  completion_status TEXT NOT NULL DEFAULT 'not_started',
  reason TEXT NOT NULL DEFAULT '',
  issues_json TEXT NOT NULL DEFAULT '[]',
  inventory_evidence_id INTEGER,
  evidence_id INTEGER,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  wall_ms INTEGER NOT NULL DEFAULT 0,
  resume_count INTEGER NOT NULL DEFAULT 0,
  UNIQUE(campaign_id, product_id, session_no)
);

CREATE TABLE IF NOT EXISTS sku_plan_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sku_sessions(id),
  seq INTEGER NOT NULL,
  attrs_json TEXT NOT NULL,
  attrs_key TEXT NOT NULL,
  is_primary INTEGER NOT NULL DEFAULT 1,
  role TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_price_result TEXT NOT NULL DEFAULT '',
  observation_id INTEGER,
  reason TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  UNIQUE(session_id, attrs_key),
  UNIQUE(session_id, seq)
);

CREATE TABLE IF NOT EXISTS sku_observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES sku_sessions(id),
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  attrs_json TEXT NOT NULL,
  attrs_key TEXT NOT NULL,
  sku_id TEXT NOT NULL DEFAULT '',
  key_kind TEXT NOT NULL DEFAULT 'local_key',
  selected_echo TEXT NOT NULL DEFAULT '',
  selection_evidence_json TEXT NOT NULL DEFAULT '[]',
  quantity INTEGER,
  package_spec TEXT NOT NULL DEFAULT '',
  price_text_raw TEXT NOT NULL DEFAULT '',
  price_label TEXT NOT NULL DEFAULT '',
  price_cents INTEGER,
  price_type TEXT NOT NULL DEFAULT '',
  price_result TEXT NOT NULL,
  price_valid INTEGER NOT NULL DEFAULT 0 CHECK(price_valid IN (0, 1)),
  reason TEXT NOT NULL DEFAULT '',
  condition_text TEXT NOT NULL DEFAULT '',
  condition_observed INTEGER NOT NULL DEFAULT 0,
  screenshots_json TEXT NOT NULL DEFAULT '[]',
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  collected_at TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  UNIQUE(session_id, attrs_key),
  CHECK(price_valid = 0 OR (price_result = 'valid' AND price_cents IS NOT NULL AND price_cents > 0))
);

CREATE TABLE IF NOT EXISTS product_sku_coverage(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id),
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  session_id INTEGER REFERENCES sku_sessions(id),
  scope TEXT NOT NULL DEFAULT 'representative_sample',
  planned_n INTEGER NOT NULL DEFAULT 0,
  attempted_n INTEGER NOT NULL DEFAULT 0,
  observed_valid_n INTEGER NOT NULL DEFAULT 0,
  observed_out_of_stock_n INTEGER NOT NULL DEFAULT 0,
  observed_disabled_n INTEGER NOT NULL DEFAULT 0,
  observed_invalid_n INTEGER NOT NULL DEFAULT 0,
  sellable_total INTEGER,
  complete_claim INTEGER NOT NULL DEFAULT 0 CHECK(complete_claim IN (0, 1)),
  l2_status TEXT NOT NULL DEFAULT 'not_started',
  completion_status TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  UNIQUE(campaign_id, product_id),
  CHECK(sellable_total IS NULL OR scope = 'full_enumeration')
);

CREATE TABLE IF NOT EXISTS review_observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id),
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  observed_at TEXT NOT NULL,
  capture_anchor_at TEXT NOT NULL DEFAULT '',
  filter_context_json TEXT NOT NULL DEFAULT '{}',
  text_masked TEXT NOT NULL,
  spec_masked TEXT NOT NULL DEFAULT '',
  review_date_raw TEXT NOT NULL DEFAULT '',
  review_date_value TEXT,
  review_date_precision TEXT NOT NULL DEFAULT '',
  review_date_kind TEXT NOT NULL DEFAULT '',
  review_date_state TEXT NOT NULL DEFAULT 'unknown',
  review_kind_raw_json TEXT NOT NULL DEFAULT '[]',
  review_kind TEXT NOT NULL DEFAULT 'unknown',
  review_kind_state TEXT NOT NULL DEFAULT 'unknown',
  dedup_key TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'review_card_ui',
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  notes TEXT NOT NULL DEFAULT '',
  UNIQUE(product_id, dedup_key)
);

CREATE TABLE IF NOT EXISTS product_parameters(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id),
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
  run_id INTEGER NOT NULL REFERENCES runs(id),
  shop_id INTEGER NOT NULL REFERENCES shops(id),
  observed_at TEXT NOT NULL,
  key_raw TEXT NOT NULL,
  key_norm TEXT NOT NULL,
  value_raw TEXT NOT NULL,
  value_norm TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'product_params_panel_ui',
  evidence_id INTEGER NOT NULL REFERENCES raw_evidence(id),
  dedup_key TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '',
  UNIQUE(product_id, dedup_key)
);

CREATE TABLE IF NOT EXISTS run_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  unit_key TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  outcome TEXT NOT NULL DEFAULT '',
  reason_code TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS timing_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  phase TEXT NOT NULL,
  started_at TEXT NOT NULL,
  duration_ms INTEGER NOT NULL CHECK(duration_ms >= 0),
  note TEXT NOT NULL DEFAULT '',
  unit_key TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS run_counters(
  run_id INTEGER NOT NULL REFERENCES runs(id),
  name TEXT NOT NULL,
  value INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(run_id, name)
);

CREATE INDEX IF NOT EXISTS idx_list_scans_shop ON list_scans(shop_id, id);
CREATE INDEX IF NOT EXISTS idx_list_cards_scan ON list_cards(scan_id, screen_no);
CREATE INDEX IF NOT EXISTS idx_products_shop ON products(shop_id);
CREATE INDEX IF NOT EXISTS idx_obs_product ON product_observations(product_id, id);
CREATE INDEX IF NOT EXISTS idx_sku_obs_session ON sku_observations(session_id, id);
CREATE INDEX IF NOT EXISTS idx_timing_run ON timing_events(run_id);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id);
CREATE INDEX IF NOT EXISTS idx_review_obs_product ON review_observations(product_id, id);
CREATE INDEX IF NOT EXISTS idx_product_params_product ON product_parameters(product_id, id);

CREATE TRIGGER IF NOT EXISTS raw_evidence_no_update
BEFORE UPDATE ON raw_evidence BEGIN SELECT RAISE(ABORT, 'raw_evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS raw_evidence_no_delete
BEFORE DELETE ON raw_evidence BEGIN SELECT RAISE(ABORT, 'raw_evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS product_observations_no_update
BEFORE UPDATE ON product_observations BEGIN SELECT RAISE(ABORT, 'product_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS product_observations_no_delete
BEFORE DELETE ON product_observations BEGIN SELECT RAISE(ABORT, 'product_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS sku_observations_no_update
BEFORE UPDATE ON sku_observations BEGIN SELECT RAISE(ABORT, 'sku_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS sku_observations_no_delete
BEFORE DELETE ON sku_observations BEGIN SELECT RAISE(ABORT, 'sku_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS review_observations_no_update
BEFORE UPDATE ON review_observations BEGIN SELECT RAISE(ABORT, 'review_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS review_observations_no_delete
BEFORE DELETE ON review_observations BEGIN SELECT RAISE(ABORT, 'review_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS product_parameters_no_update
BEFORE UPDATE ON product_parameters BEGIN SELECT RAISE(ABORT, 'product_parameters is append-only'); END;
CREATE TRIGGER IF NOT EXISTS product_parameters_no_delete
BEFORE DELETE ON product_parameters BEGIN SELECT RAISE(ABORT, 'product_parameters is append-only'); END;

CREATE VIEW IF NOT EXISTS v_product_latest AS
SELECT p.id AS product_id, p.shop_id, p.item_id, p.identity_status, p.brand_state,
       p.seller_id, p.l2_status, p.title_display, p.title_source,
       (SELECT o.title_full FROM product_observations o WHERE o.product_id = p.id
          AND o.title_full IS NOT NULL AND o.title_full <> '' ORDER BY o.id DESC LIMIT 1) AS title_full,
       (SELECT o.title_raw_intent FROM product_observations o WHERE o.product_id = p.id
          AND o.title_raw_intent IS NOT NULL AND o.title_raw_intent <> '' ORDER BY o.id DESC LIMIT 1) AS title_raw_intent,
       (SELECT o.prices_json FROM product_observations o WHERE o.product_id = p.id
          AND o.prices_json IS NOT NULL AND o.prices_json <> '' ORDER BY o.id DESC LIMIT 1) AS prices_json,
       (SELECT o.display_price_cents FROM product_observations o WHERE o.product_id = p.id
          AND o.display_price_cents IS NOT NULL ORDER BY o.id DESC LIMIT 1) AS display_price_cents,
       (SELECT o.display_price_label FROM product_observations o WHERE o.product_id = p.id
          AND o.display_price_label IS NOT NULL AND o.display_price_label <> '' ORDER BY o.id DESC LIMIT 1) AS display_price_label,
       (SELECT o.sales_raw FROM product_observations o WHERE o.product_id = p.id
          AND o.sales_raw IS NOT NULL AND o.sales_raw <> '' ORDER BY o.id DESC LIMIT 1) AS sales_raw,
       (SELECT o.review_entry_raw FROM product_observations o WHERE o.product_id = p.id
          AND o.review_entry_raw IS NOT NULL AND o.review_entry_raw <> '' ORDER BY o.id DESC LIMIT 1) AS review_entry_raw,
       (SELECT o.discounts_json FROM product_observations o WHERE o.product_id = p.id
          AND o.discounts_json IS NOT NULL AND o.discounts_json <> '' ORDER BY o.id DESC LIMIT 1) AS discounts_json,
       (SELECT o.attributes_json FROM product_observations o WHERE o.product_id = p.id
          AND o.attributes_json IS NOT NULL AND o.attributes_json <> '' ORDER BY o.id DESC LIMIT 1) AS attributes_json,
       (SELECT o.sku_hint FROM product_observations o WHERE o.product_id = p.id
          AND o.sku_hint IS NOT NULL AND o.sku_hint <> '' ORDER BY o.id DESC LIMIT 1) AS sku_hint,
       (SELECT o.image_ref FROM product_observations o WHERE o.product_id = p.id
          AND o.image_ref IS NOT NULL AND o.image_ref <> '' ORDER BY o.id DESC LIMIT 1) AS image_ref,
       (SELECT o.evidence_id FROM product_observations o WHERE o.product_id = p.id
          ORDER BY o.id DESC LIMIT 1) AS latest_evidence_id,
       (SELECT o.observed_at FROM product_observations o WHERE o.product_id = p.id
          ORDER BY o.id DESC LIMIT 1) AS latest_observed_at
FROM products p;

CREATE VIEW IF NOT EXISTS v_valid_sku_prices AS
SELECT o.id AS observation_id, o.product_id, o.shop_id, p.item_id, p.identity_status,
       o.campaign_id, o.run_id, o.session_id, o.attrs_json, o.attrs_key,
       o.price_label, o.price_cents, o.price_type, o.price_text_raw,
       o.condition_text, o.condition_observed, o.quantity, o.evidence_id, o.collected_at
FROM sku_observations o JOIN products p ON p.id = o.product_id
WHERE o.price_valid = 1 AND o.price_result = 'valid' AND o.evidence_id IS NOT NULL
  AND EXISTS (SELECT 1 FROM raw_evidence e WHERE e.id = o.evidence_id);
"""


class IsolationError(ValueError):
    """拒绝打开非 research_v1 的旧库或混杂库。"""


class CardIdentityError(ValueError):
    """待核实卡片跨店归属、无真实 ID 或卖家不一致时拒绝合并实体。"""


class Store:
    def __init__(self, db: sqlite3.Connection, path: str | Path):
        self.db = db
        self.path = str(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys = ON')

    # ------------------------------------------------------------------ 打开/建库
    @classmethod
    def connect(cls, path: str | Path) -> 'Store':
        p = Path(path)
        is_memory = str(path) == ':memory:'
        if not is_memory:
            if p.exists() and p.stat().st_size > 0:
                # 先以只读 URI 检查是否已有 research_v1 meta；绝不向旧库写入
                ro = sqlite3.connect(f'file:{p.resolve().as_posix()}?mode=ro', uri=True)
                try:
                    has_meta = bool(ro.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                    ).fetchone())
                    version = ''
                    if has_meta:
                        row = ro.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                        version = row[0] if row else ''
                except sqlite3.DatabaseError as exc:
                    raise IsolationError(f'拒绝打开非研究库/损坏文件：{p}（{type(exc).__name__}）') from exc
                finally:
                    ro.close()
                if version != SCHEMA_VERSION:
                    raise IsolationError(
                        f'拒绝打开旧库或非 {SCHEMA_VERSION} 库：{p}。请使用全新独立数据库路径。')
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(p) if not is_memory else ':memory:', timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        db.executescript(SCHEMA_SQL)
        cls._ensure_v1_columns(db)
        db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,))
        db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('profile', 'fresh-isolated')")
        db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)", (util.now_iso(),))
        db.commit()
        return cls(db, path)

    @staticmethod
    def _ensure_v1_columns(db: sqlite3.Connection) -> None:
        """为既有 research_v1 新库平滑补齐结构化价格/销量语义列（不触碰非 research_v1 旧库）。"""
        cols = {row['name'] for row in db.execute('PRAGMA table_info(product_observations)')}
        additions = (
            ('display_price_status', "TEXT NOT NULL DEFAULT ''"),
            ('display_price_reason', "TEXT NOT NULL DEFAULT ''"),
            ('price_conditions_json', "TEXT NOT NULL DEFAULT '[]'"),
            ('sales_scope', "TEXT NOT NULL DEFAULT ''"),
        )
        for name, ddl in additions:
            if name not in cols:
                db.execute(f'ALTER TABLE product_observations ADD COLUMN {name} {ddl}')

    def close(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass

    def __del__(self):
        try:
            self.db.close()
        except Exception:
            pass

    def schema_version(self) -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return row[0] if row else ''

    # ------------------------------------------------------------------ campaigns / shops
    def create_campaign(self, name: str, objective: str = '', note: str = '') -> int:
        if not (name or '').strip():
            raise ValueError('campaign 名称不能为空')
        now = util.now_iso()
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO campaigns(name, objective, status, started_at, note, created_at)
                   VALUES(?, ?, 'running', ?, ?, ?)''',
                (name.strip(), objective.strip(), now, note.strip(), now))
        return int(cur.lastrowid)

    def get_campaign(self, campaign_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM campaigns WHERE id=?', (campaign_id,)).fetchone()
        return dict(row) if row else None

    def list_campaigns(self) -> list[dict]:
        return [dict(r) for r in self.db.execute('SELECT * FROM campaigns ORDER BY id')]

    def upsert_shop(self, slot: int, name: str, url: str, brand_target: str, *,
                    relation: str = 'owner_specified', brand_policy: str = 'strict',
                    shop_id: str = '', seller_id: str = '') -> int:
        if slot < 0 or slot > 2:
            raise ValueError('店铺槽位只允许 0..2')
        if not name.strip() or not url.strip() or not brand_target.strip():
            raise ValueError('店铺名称/URL/目标品牌不能为空')
        now = util.now_iso()
        with self.db:
            row = self.db.execute('SELECT * FROM shops WHERE slot=?', (slot,)).fetchone()
            if row:
                old = dict(row)
                if shop_id and old['shop_id'] and shop_id != old['shop_id']:
                    raise ValueError('shop_id 与已配置不一致，拒绝覆盖')
                if seller_id and old['seller_id'] and seller_id != old['seller_id']:
                    raise ValueError('seller_id 与已配置不一致，拒绝覆盖')
                self.db.execute(
                    '''UPDATE shops SET name=?, url=?, brand_target=?, relation=?, brand_policy=?,
                       shop_id=?, seller_id=?, updated_at=? WHERE slot=?''',
                    (name.strip(), url.strip(), brand_target.strip(), relation, brand_policy,
                     shop_id or old['shop_id'], seller_id or old['seller_id'], now, slot))
                return int(old['id'])
            cur = self.db.execute(
                '''INSERT INTO shops(slot, name, url, brand_target, relation, brand_policy,
                   shop_id, seller_id, status, verified, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,'configured',0,?,?)''',
                (slot, name.strip(), url.strip(), brand_target.strip(), relation, brand_policy,
                 shop_id, seller_id, now, now))
        return int(cur.lastrowid)

    def get_shop(self, slot: int) -> dict | None:
        row = self.db.execute('SELECT * FROM shops WHERE slot=?', (slot,)).fetchone()
        return dict(row) if row else None

    def get_shop_by_id(self, shop_db_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM shops WHERE id=?', (shop_db_id,)).fetchone()
        return dict(row) if row else None

    def list_shops(self) -> list[dict]:
        return [dict(r) for r in self.db.execute('SELECT * FROM shops ORDER BY slot')]

    def update_shop_verification(self, shop_db_id: int, *, shop_id: str, seller_id: str,
                                 status: str, verified: bool, verify_level: str,
                                 evidence: dict, evidence_id: int) -> None:
        now = util.now_iso()
        with self.db:
            self.db.execute(
                '''UPDATE shops SET shop_id=?, seller_id=?, status=?, verified=?, verify_level=?,
                   verify_evidence_json=?, verify_evidence_id=?, updated_at=? WHERE id=?''',
                (shop_id, seller_id, status, 1 if verified else 0, verify_level,
                 json.dumps(evidence, ensure_ascii=False), evidence_id, now, shop_db_id))

    # ------------------------------------------------------------------ runs / 心跳 / 陈旧运行
    def create_run(self, campaign_id: int, shop_id: int, *, mode: str = 'l1_l2',
                   max_products: int | None = None, max_seconds: float | None = None,
                   pid: int | None = None, resumed_from_run_id: int | None = None,
                   now: str | None = None) -> int:
        ts = now or util.now_iso()
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO runs(campaign_id, shop_id, status, mode, started_at, heartbeat_at,
                   pid, resumed_from_run_id, max_products, max_seconds)
                   VALUES(?,?, 'running', ?, ?, ?, ?, ?, ?, ?)''',
                (campaign_id, shop_id, mode, ts, ts, pid, resumed_from_run_id, max_products, max_seconds))
        return int(cur.lastrowid)

    def get_run(self, run_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM runs ORDER BY id DESC LIMIT ?', (limit,))]

    def list_running_runs(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM runs WHERE status='running' ORDER BY id")]

    def mark_stale_runs(self, now: str, threshold_seconds: float = 180.0) -> list[int]:
        """把心跳过期的 running 运行标 interrupted_unknown；保留检查点，不自动续跑。"""
        now_dt = util.parse_iso(now)
        if now_dt is None:
            raise ValueError('now 必须为 ISO 时间')
        marked: list[int] = []
        for row in self.list_running_runs():
            hb = util.parse_iso(row.get('heartbeat_at') or '')
            if hb is None or (now_dt - hb).total_seconds() >= threshold_seconds:
                with self.db:
                    cur = self.db.execute(
                        '''UPDATE runs SET status='interrupted_unknown', finished_at=?,
                           stop_code='stale_heartbeat',
                           stop_detail='启动时发现陈旧 running 心跳，已标 interrupted_unknown 并保留检查点'
                           WHERE id=? AND status='running' ''',
                        (now, row['id']))
                if cur.rowcount:
                    marked.append(int(row['id']))
        return marked

    def heartbeat_run(self, run_id: int, now: str | None = None, *,
                      steps_delta: int = 0, last_unit_key: str | None = None) -> None:
        ts = now or util.now_iso()
        with self.db:
            if last_unit_key is not None:
                self.db.execute(
                    'UPDATE runs SET heartbeat_at=?, steps=steps+?, last_unit_key=? WHERE id=?',
                    (ts, steps_delta, last_unit_key, run_id))
            else:
                self.db.execute(
                    'UPDATE runs SET heartbeat_at=?, steps=steps+? WHERE id=?',
                    (ts, steps_delta, run_id))

    def finish_run(self, run_id: int, status: str, *, stop_code: str = '',
                   stop_detail: str = '', wall_ms: int = 0, summary: dict | None = None,
                   now: str | None = None) -> None:
        if status not in ('completed_slice', 'paused_owner', 'blocked_verify', 'blocked_error',
                          'interrupted_unknown'):
            raise ValueError('非法终止运行状态：' + str(status))
        ts = now or util.now_iso()
        with self.db:
            self.db.execute(
                '''UPDATE runs SET status=?, finished_at=?, heartbeat_at=?, stop_code=?,
                   stop_detail=?, wall_ms=?, summary_json=? WHERE id=?''',
                (status, ts, ts, stop_code, stop_detail[:1000], int(wall_ms),
                 json.dumps(summary or {}, ensure_ascii=False), run_id))

    def record_run_event(self, run_id: int, kind: str, *, unit_key: str = '', outcome: str = '',
                         reason_code: str = '', detail: str = '', now: str | None = None) -> int:
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO run_events(run_id, unit_key, kind, outcome, reason_code, detail, created_at)
                   VALUES(?,?,?,?,?,?,?)''',
                (run_id, unit_key, kind, outcome, reason_code, detail[:800], now or util.now_iso()))
        return int(cur.lastrowid)

    # ------------------------------------------------------------------ 原始证据（只追加）
    def insert_evidence(self, *, kind: str, source: str, campaign_id: int | None,
                        run_id: int | None, shop_id: int | None, product_id: int | None,
                        payload: dict[str, Any], collected_at: str, truncated: bool = False,
                        note: str = '', file_path: str = '', sha256: str = '',
                        byte_size: int = 0, width: int | None = None,
                        height: int | None = None) -> int:
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO raw_evidence(campaign_id, run_id, shop_id, product_id, kind, source,
                   collected_at, payload_json, truncated, note, file_path, sha256, byte_size, width, height)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (campaign_id, run_id, shop_id, product_id, kind, source, collected_at,
                 json.dumps(payload, ensure_ascii=False, sort_keys=True), 1 if truncated else 0,
                 note[:400], file_path, sha256, int(byte_size), width, height))
        return int(cur.lastrowid)

    def get_evidence(self, evidence_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM raw_evidence WHERE id=?', (evidence_id,)).fetchone()
        return dict(row) if row else None

    def list_evidence(self, campaign_id: int | None = None, kind: str | None = None) -> list[dict]:
        sql = 'SELECT * FROM raw_evidence WHERE 1=1'
        args: list[Any] = []
        if campaign_id is not None:
            sql += ' AND campaign_id=?'
            args.append(campaign_id)
        if kind:
            sql += ' AND kind=?'
            args.append(kind)
        sql += ' ORDER BY id'
        return [dict(r) for r in self.db.execute(sql, args)]

    # ------------------------------------------------------------------ 列表扫描/检查点
    def create_list_scan(self, campaign_id: int, run_id: int, shop_id: int, *,
                         resumed_from_scan_id: int | None = None, rescan: bool = False,
                         now: str | None = None) -> int:
        ts = now or util.now_iso()
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO list_scans(campaign_id, run_id, shop_id, status, started_at,
                   resumed_from_scan_id, rescan_after_interrupt)
                   VALUES(?,?,?,'in_progress',?,?,?)''',
                (campaign_id, run_id, shop_id, ts, resumed_from_scan_id, 1 if rescan else 0))
        return int(cur.lastrowid)

    def get_list_scan(self, scan_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM list_scans WHERE id=?', (scan_id,)).fetchone()
        return dict(row) if row else None

    def get_resumable_scan(self, shop_id: int) -> dict | None:
        row = self.db.execute(
            '''SELECT * FROM list_scans WHERE shop_id=? AND status IN
               ('in_progress','partial','paused_no_progress','paused_owner','blocked_verify','interrupted')
               ORDER BY id DESC LIMIT 1''', (shop_id,)).fetchone()
        return dict(row) if row else None

    def update_scan_resume(self, scan_id: int, *, run_id: int, status: str = 'in_progress') -> None:
        with self.db:
            if status == 'in_progress':
                self.db.execute(
                    "UPDATE list_scans SET run_id=?, status=?, resume_used=1, finished_at=NULL, stop_reason='' WHERE id=?",
                    (run_id, status, scan_id))
            else:
                self.db.execute(
                    'UPDATE list_scans SET run_id=?, status=?, resume_used=1 WHERE id=?',
                    (run_id, status, scan_id))

    def record_list_screen(self, scan_id: int, *, screen_no: int, signature: str,
                           cards: list[dict], end_marker: bool, evidence_id: int,
                           unrecognized: int = 0, now: str | None = None,
                           card_status: str = 'pending') -> dict[str, Any]:
        """同一事务写入屏幕与去重后的卡片；重复卡不新增，返回新增卡与重复计数。

        card_status='pending' 表示等待进入详情（L1+L2 列表流程）；仅列表铺底（L1 列表层，不进详情）
        使用 'listed_only'，明确区分未进详情，不冒充已访问/已核价。
        """
        ts = now or util.now_iso()
        new_cards: list[dict] = []
        repeat_cards = 0
        with self.db:
            existing_screen = self.db.execute(
                'SELECT id FROM list_screens WHERE scan_id=? AND screen_no=?',
                (scan_id, screen_no)).fetchone()
            if existing_screen:
                raise ValueError('列表屏号已存在，不允许覆盖历史屏幕')
            self.db.execute(
                '''INSERT INTO list_screens(scan_id, screen_no, signature, card_count,
                   new_cards, end_marker, evidence_id, created_at) VALUES(?,?,?,?,?,?,?,?)''',
                (scan_id, screen_no, signature, len(cards), 0, 1 if end_marker else 0,
                 evidence_id, ts))
            for card in cards:
                key = card['card_key']
                exists = self.db.execute(
                    'SELECT id FROM list_cards WHERE scan_id=? AND card_key=?',
                    (scan_id, key)).fetchone()
                if exists:
                    repeat_cards += 1
                    continue
                cur = self.db.execute(
                    '''INSERT INTO list_cards(scan_id, screen_no, card_key, occurrence, col,
                       tap_x, tap_y, title_raw, price_text, price_label, price_cents, sales_raw,
                       extras_json, rank_raw, brand_hint, brand_evidence, status, evidence_id,
                       created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (scan_id, screen_no, key, int(card.get('occurrence', 1)), card.get('col', ''),
                     int(card.get('tap_x') or 0), int(card.get('tap_y') or 0),
                     card.get('title_raw', ''), card.get('price_text', ''), card.get('price_label', ''),
                     card.get('price_cents'), card.get('sales_raw', ''),
                     json.dumps(card.get('extras', []), ensure_ascii=False),
                     card.get('rank_raw', ''), card.get('brand_hint', 'unknown'),
                     card.get('brand_evidence', ''), card_status, evidence_id, ts, ts))
                new_cards.append({**card, 'id': int(cur.lastrowid), 'evidence_id': evidence_id})
            self.db.execute(
                'UPDATE list_screens SET new_cards=? WHERE scan_id=? AND screen_no=?',
                (len(new_cards), scan_id, screen_no))
            stats = self.db.execute(
                '''SELECT COUNT(*) AS n, COALESCE(SUM(occurrence),0) AS seen FROM list_cards
                   WHERE scan_id=?''', (scan_id,)).fetchone()
            self.db.execute(
                '''UPDATE list_scans SET screens=?, cards_seen=?, cards_unique=?,
                   unrecognized=unrecognized+?, end_marker=MAX(end_marker, ?) WHERE id=?''',
                (screen_no, int(stats['seen'] or 0), int(stats['n'] or 0), int(unrecognized),
                 1 if end_marker else 0, scan_id))
        return {'new_cards': new_cards, 'repeat_cards': repeat_cards,
                'cards_unique': len(new_cards), 'repeat_count': repeat_cards}

    def update_scan_anchor(self, scan_id: int, *, anchor: dict[str, Any], stop_reason: str = '',
                           screens: int | None = None) -> None:
        with self.db:
            self.db.execute(
                'UPDATE list_scans SET anchor_json=?, stop_reason=? WHERE id=?',
                (json.dumps(anchor, ensure_ascii=False), stop_reason[:300], scan_id))
            if screens is not None:
                self.db.execute('UPDATE list_scans SET screens=? WHERE id=?', (screens, scan_id))

    def finish_list_scan(self, scan_id: int, status: str, *, end_marker: bool,
                         gap_detected: bool, wall_ms: int = 0, stop_reason: str = '',
                         anchor: dict[str, Any] | None = None, now: str | None = None) -> None:
        ts = now or util.now_iso()
        with self.db:
            self.db.execute(
                '''UPDATE list_scans SET status=?, finished_at=?, end_marker=?,
                   gap_detected=?, wall_ms=?, stop_reason=?, anchor_json=COALESCE(?, anchor_json)
                   WHERE id=?''',
                (status, ts, 1 if end_marker else 0, 1 if gap_detected else 0, int(wall_ms),
                 stop_reason[:300],
                 json.dumps(anchor, ensure_ascii=False) if anchor is not None else None, scan_id))

    def get_list_cards(self, scan_id: int, status: str | None = None) -> list[dict]:
        sql = 'SELECT * FROM list_cards WHERE scan_id=?'
        args: list[Any] = [scan_id]
        if status:
            sql += ' AND status=?'
            args.append(status)
        sql += ' ORDER BY id'
        return [dict(r) for r in self.db.execute(sql, args)]

    def update_card_resolution(self, card_id: int, status: str, *, product_id: int | None = None,
                               note: str = '', now: str | None = None) -> None:
        with self.db:
            self._update_card_resolution_in_tx(card_id, status, product_id=product_id,
                                               note=note, now=now)

    def _update_card_resolution_in_tx(self, card_id: int, status: str, *,
                                      product_id: int | None = None, note: str = '',
                                      now: str | None = None) -> None:
        self.db.execute(
            '''UPDATE list_cards SET status=?, product_id=COALESCE(?, product_id),
               resolution_note=?, updated_at=? WHERE id=?''',
            (status, product_id, note[:300], now or util.now_iso(), card_id))

    def get_list_screens(self, scan_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM list_screens WHERE scan_id=? ORDER BY screen_no', (scan_id,))]

    # ------------------------------------------------------------------ 身份闭环 / 待核实队列
    def get_card_with_scan(self, card_id: int) -> dict | None:
        row = self.db.execute(
            '''SELECT lc.*, ls.shop_id AS scan_shop_id, ls.campaign_id AS scan_campaign_id,
                      ls.run_id AS scan_run_id
               FROM list_cards lc JOIN list_scans ls ON ls.id=lc.scan_id WHERE lc.id=?''',
            (card_id,)).fetchone()
        return dict(row) if row else None

    def get_verification_queue(self, *, scan_id: int | None = None,
                               shop_id: int | None = None,
                               statuses: Iterable[str] | None = None) -> list[dict]:
        """待核实/待处理卡片队列（只读）；默认返回全部状态，可按状态过滤。"""
        sql = ('SELECT lc.*, ls.shop_id AS scan_shop_id, ls.status AS scan_status '
               'FROM list_cards lc JOIN list_scans ls ON ls.id=lc.scan_id WHERE 1=1')
        args: list[Any] = []
        if scan_id is not None:
            sql += ' AND lc.scan_id=?'
            args.append(scan_id)
        if shop_id is not None:
            sql += ' AND ls.shop_id=?'
            args.append(shop_id)
        if statuses:
            sts = list(statuses)
            if sts:
                sql += ' AND lc.status IN (%s)' % ','.join('?' for _ in sts)
                args.extend(sts)
        sql += ' ORDER BY lc.scan_id, lc.screen_no, lc.id'
        return [dict(r) for r in self.db.execute(sql, args)]

    def resolve_card_identity(self, card_id: int, *, shop_id: int, item_id: str = '',
                              seller_id: str = '', identity_status: str = 'verified',
                              brand_state: str = 'unknown', title_display: str = '',
                              title_source: str = '', title_quality: str = '',
                              card_status: str = '', notes: str = '',
                              now: str | None = None) -> dict[str, Any]:
        """待核实卡片 → 真实商品身份闭环（幂等、拒绝跨店/无 ID 合并）。

        - verified 必须同时具备真实数字 item_id（5–24 位）与店铺 seller_id 一致；
        - 仅 verified 可并入 (shop_id, item_id) 唯一商品实体；其余状态只更新卡片队列，
          不创建/合并商品实体（无 ID 弱卡/冲突卡不计入已确认唯一商品）；
        - 同一 card_id 重复解析为同一商品幂等返回；已绑定已确证商品不得改绑/降级；
          旧扫描遗留的未确证临时绑定允许在真实身份确证后升级为已确证实体；
        - 解析为不同商品/跨店/卖家不一致抛 CardIdentityError，绝不静默改绑。
        """
        with self.db:
            return self._resolve_card_identity_in_tx(
                card_id, shop_id=shop_id, item_id=item_id, seller_id=seller_id,
                identity_status=identity_status, brand_state=brand_state,
                title_display=title_display, title_source=title_source,
                title_quality=title_quality, card_status=card_status, notes=notes, now=now)

    def _resolve_card_identity_in_tx(self, card_id: int, *, shop_id: int, item_id: str = '',
                                     seller_id: str = '', identity_status: str = 'verified',
                                     brand_state: str = 'unknown', title_display: str = '',
                                     title_source: str = '', title_quality: str = '',
                                     card_status: str = '', notes: str = '',
                                     now: str | None = None) -> dict[str, Any]:
        ts = now or util.now_iso()
        card = self.get_card_with_scan(card_id)
        if not card:
            raise ValueError(f'列表卡不存在：{card_id}')
        if int(card['scan_shop_id']) != int(shop_id):
            raise CardIdentityError(
                f"跨店卡片归属被拒绝：card={card_id} scan_shop_id={card['scan_shop_id']} shop_id={shop_id}")
        shop = self.get_shop_by_id(int(shop_id))
        if not shop:
            raise ValueError(f'店铺不存在：{shop_id}')
        item_id = (item_id or '').strip()
        seller_id = (seller_id or '').strip()
        bound_id = int(card['product_id']) if card.get('product_id') else None
        bound_row = self.get_product(bound_id) if bound_id is not None else None
        bound_verified = bool(bound_row and bound_row.get('identity_status') == 'verified'
                              and bound_row.get('item_id'))
        if identity_status != 'verified':
            status = card_status or (
                'conflict' if identity_status == 'conflict' else
                'other_brand' if identity_status == 'other_brand' else
                'pending_identity')
            note = (notes or f'未确证身份（{identity_status}），不合并商品实体').strip()
            if bound_verified:
                raise CardIdentityError(
                    f'已绑定已确证商品的卡片不得改回未验证状态：card={card_id}')
            self._update_card_resolution_in_tx(card_id, status, note=note, now=ts)
            return {'card_id': card_id, 'status': status,
                    'product_id': card.get('product_id'),
                    'created': False, 'idempotent': True, 'identity_status': identity_status}
        if not re.fullmatch(r'\d{5,24}', item_id):
            raise CardIdentityError('真实商品 ID 缺失或非法：禁止用 OCR/标题哈希合并实体')
        configured_seller = str(shop.get('seller_id') or '').strip()
        if not configured_seller or not seller_id:
            raise CardIdentityError('店铺卖家 ID 未确证：禁止合并商品实体')
        if str(seller_id) != configured_seller:
            raise CardIdentityError(
                f"卖家 ID 与店铺不一致，拒绝归属/合并：shop={configured_seller} detail={seller_id}")
        existing_product = self.get_product_by_item(int(shop_id), item_id)
        status = card_status or 'l1_complete'
        if bound_id is not None and bound_verified:
            if existing_product and int(existing_product['id']) == bound_id:
                if card.get('status') != status:
                    self._update_card_resolution_in_tx(
                        card_id, status, product_id=bound_id,
                        note=notes or '身份闭环幂等重放', now=ts)
                return {'card_id': card_id, 'status': status, 'product_id': bound_id,
                        'created': False, 'idempotent': True, 'identity_status': 'verified'}
            raise CardIdentityError(
                f'同一卡片已绑定其它商品，拒绝改绑：card={card_id} bound={bound_id} new={item_id}')
        # 同店同 item_id 已存在则复用（同 ID 标题改变/重复观测归并到同一实体）
        product_id = self._upsert_product_in_tx(
            int(shop_id), item_id=item_id, identity_status='verified', brand_state=brand_state,
            seller_id=seller_id, title_display=title_display, title_source=title_source,
            title_quality=title_quality, notes=notes, now=ts)
        self._update_card_resolution_in_tx(
            card_id, status, product_id=product_id,
            note=notes or '真实 item_id + 店铺 seller_id 已确证', now=ts)
        return {'card_id': card_id, 'status': status, 'product_id': product_id,
                'created': existing_product is None, 'idempotent': False,
                'identity_status': 'verified'}

    def commit_card_l1(self, card_id: int, *, shop_id: int, identity_status: str,
                       brand_state: str = 'unknown', seller_id: str = '', item_id: str = '',
                       temp_key: str = '', title_display: str = '', title_source: str = '',
                       title_quality: str = '', card_status: str = '', notes: str = '',
                       now: str | None = None, observation: dict[str, Any] | None = None,
                       observation_kind: str = 'l1_initial') -> dict[str, Any]:
        """单事务提交「卡片归属 + 商品实体 + L1 观察」一致边界。

        - verified 走 `_resolve_card_identity_in_tx` 同一套校验（真实数字 item_id + 店铺 seller_id、
          拒绝跨店/卖家不一致/已确证改绑）；
        - pending/conflict/other_brand 使用本卡观测级临时实体（temp_key 必含 scan/card 上下文），
          不并入已确证历史；旧临时绑定的卡片在真实身份确证后可升级绑定；
        - observation 与卡/实体在同一 SQLite 事务中提交；同一 run 内同商品已有观察则不重复写入；
          card_id<=0 用于定向商品（无列表卡），不做卡片更新。
        """
        ts = now or util.now_iso()
        with self.db:
            obs = dict(observation or {})
            run_id = obs.get('run_id')
            campaign_id = obs.get('campaign_id')
            if card_id and card_id > 0:
                if identity_status == 'verified':
                    res = self._resolve_card_identity_in_tx(
                        card_id, shop_id=shop_id, item_id=item_id, seller_id=seller_id,
                        identity_status='verified', brand_state=brand_state,
                        title_display=title_display, title_source=title_source,
                        title_quality=title_quality,
                        card_status=card_status or 'l1_complete', notes=notes, now=ts)
                else:
                    card = self.get_card_with_scan(card_id)
                    if not card:
                        raise ValueError(f'列表卡不存在：{card_id}')
                    if int(card['scan_shop_id']) != int(shop_id):
                        raise CardIdentityError(
                            f"跨店卡片归属被拒绝：card={card_id} scan_shop_id={card['scan_shop_id']} shop_id={shop_id}")
                    for_check = self._resolve_card_identity_in_tx(
                        card_id, shop_id=shop_id, identity_status=identity_status,
                        brand_state=brand_state, card_status=card_status, notes=notes, now=ts)
                    status = for_check['status']
                    product_id = self._upsert_product_in_tx(
                        int(shop_id), item_id=None, temp_key=temp_key or f'unresolved:card:{card_id}',
                        identity_status=identity_status, brand_state=brand_state,
                        seller_id=seller_id, title_display=title_display,
                        title_source=title_source, title_quality=title_quality,
                        notes=notes, now=ts)
                    self._update_card_resolution_in_tx(
                        card_id, status, product_id=product_id, note=notes or f'未确证身份（{identity_status}）', now=ts)
                    res = {'card_id': card_id, 'status': status, 'product_id': product_id,
                           'created': False, 'idempotent': False,
                           'identity_status': identity_status}
                product_id = int(res['product_id'])
            else:
                if identity_status == 'verified':
                    existing = self.get_product_by_item(int(shop_id), item_id)
                    product_id = self._upsert_product_in_tx(
                        int(shop_id), item_id=item_id, identity_status='verified',
                        brand_state=brand_state, seller_id=seller_id,
                        title_display=title_display, title_source=title_source,
                        title_quality=title_quality, notes=notes, now=ts)
                    res = {'card_id': 0, 'status': card_status or 'l1_complete',
                           'product_id': product_id, 'created': existing is None,
                           'idempotent': False,
                           'identity_status': 'verified'}
                else:
                    product_id = self._upsert_product_in_tx(
                        int(shop_id), item_id=None, temp_key=temp_key or 'unresolved:direct',
                        identity_status=identity_status, brand_state=brand_state,
                        seller_id=seller_id, title_display=title_display,
                        title_source=title_source, title_quality=title_quality,
                        notes=notes, now=ts)
                    res = {'card_id': 0, 'status': card_status or identity_status,
                           'product_id': product_id, 'created': False, 'idempotent': False,
                           'identity_status': identity_status}
                product_id = int(product_id)
            existing_obs = None
            if run_id is not None:
                existing_obs = self.db.execute(
                    'SELECT id FROM product_observations WHERE product_id=? AND run_id=? ORDER BY id LIMIT 1',
                    (product_id, int(run_id))).fetchone()
            obs_id = None
            inserted = False
            if obs and existing_obs is None:
                obs_id = self._record_product_observation_in_tx(
                    product_id=product_id,
                    campaign_id=int(campaign_id),
                    run_id=int(run_id),
                    identity_status=str(obs.pop('identity_status', identity_status)),
                    brand_state=str(obs.pop('brand_state', brand_state)),
                    fields=obs.pop('fields', {}) or {},
                    evidence_id=int(obs.pop('evidence_id')),
                    observation_kind=str(obs.pop('observation_kind', observation_kind)),
                    fields_requested=obs.pop('fields_requested', ()) or (),
                    fields_unknown=obs.pop('fields_unknown', ()) or (),
                    source_level=str(obs.pop('source_level', 'detail_ui_intent_whitelist')),
                    unit_wall_ms=obs.pop('unit_wall_ms', None),
                    notes=str(obs.pop('notes', '') or ''),
                    observed_at=obs.pop('observed_at', None),
                )
                inserted = True
            res = dict(res)
            res.update({'product_id': product_id, 'observation_id': obs_id,
                        'observation_inserted': inserted,
                        'observation_skipped_duplicate_run': bool(obs and existing_obs is not None)})
            return res

    def verification_queue_summary(self, *, scan_id: int | None = None,
                                   campaign_id: int | None = None,
                                   shop_id: int | None = None) -> dict[str, Any]:
        """待核实队列/确认商品计数（单列；未知分母不猜覆盖率）。"""
        where = ['1=1']
        args: list[Any] = []
        if scan_id is not None:
            where.append('ls.id=?')
            args.append(scan_id)
        if campaign_id is not None:
            where.append('ls.campaign_id=?')
            args.append(campaign_id)
        if shop_id is not None:
            where.append('ls.shop_id=?')
            args.append(shop_id)
        cond = ' AND '.join(where)
        by_status = {r['status']: int(r['n']) for r in self.db.execute(
            f'''SELECT lc.status AS status, COUNT(*) AS n FROM list_cards lc
                JOIN list_scans ls ON ls.id=lc.scan_id WHERE {cond} GROUP BY lc.status''', args)}
        total = sum(by_status.values())
        pending_states = ('pending', 'listed_only', 'pending_identity')
        pending = sum(by_status.get(s, 0) for s in pending_states)
        conflict = by_status.get('conflict', 0)
        failed = by_status.get('failed_detail', 0)
        confirmed = int(self.db.execute(
            f'''SELECT COUNT(DISTINCT p.id) AS n FROM list_cards lc
                JOIN list_scans ls ON ls.id=lc.scan_id
                JOIN products p ON p.id=lc.product_id
                WHERE {cond} AND p.identity_status='verified'
                  AND p.item_id IS NOT NULL AND p.item_id<>'' ''', args).fetchone()['n'] or 0)
        linked_confirmed = int(self.db.execute(
            f'''SELECT COUNT(*) AS n FROM list_cards lc
                JOIN list_scans ls ON ls.id=lc.scan_id
                JOIN products p ON p.id=lc.product_id
                WHERE {cond} AND p.identity_status='verified' ''', args).fetchone()['n'] or 0)
        linked_any = int(self.db.execute(
            f'''SELECT COUNT(*) AS n FROM list_cards lc JOIN list_scans ls ON ls.id=lc.scan_id
                WHERE {cond} AND lc.product_id IS NOT NULL''', args).fetchone()['n'] or 0)
        return {'cards_total': total, 'by_status': by_status, 'pending_verification': pending,
                'conflict': conflict, 'failed': failed,
                'cards_linked_product': linked_confirmed,
                'cards_linked_unresolved_product': max(0, linked_any - linked_confirmed),
                'confirmed_products': confirmed,
                'note': 'listed_only/pending/pending_identity 为待核实观测，不计入已确认唯一商品；'
                        '无可靠末页时分母未知，不猜覆盖率'}

    def scan_completion_summary(self, scan_id: int, *, end_marker: bool | None = None) -> dict[str, Any]:
        """分离末页已见、已确认关联、待核实/冲突/失败/未识别/核心字段缺失；缺口不称完整。"""
        scan = self.get_list_scan(scan_id)
        if not scan:
            raise ValueError(f'列表扫描不存在：{scan_id}')
        end_seen = bool(scan.get('end_marker')) if end_marker is None else bool(end_marker)
        by_status = {r['status']: int(r['n']) for r in self.db.execute(
            'SELECT status, COUNT(*) AS n FROM list_cards WHERE scan_id=? GROUP BY status', (scan_id,))}
        cards_total = sum(by_status.values())
        pending = by_status.get('pending', 0)
        listed_only = by_status.get('listed_only', 0)
        pending_identity = by_status.get('pending_identity', 0)
        conflict = by_status.get('conflict', 0)
        failed = by_status.get('failed_detail', 0)
        other_brand = by_status.get('other_brand', 0)
        if end_seen and by_status.get('listed_only', 0) and cards_total == listed_only:
            # 仅列表铺底模式（l1_list）：未进详情，不冒充已确认；由调用方决定口径
            confirmed_cards = 0
        verified_rows = [dict(r) for r in self.db.execute(
            '''SELECT lc.id AS card_id, p.id AS product_id, p.item_id, p.title_display
               FROM list_cards lc JOIN products p ON p.id=lc.product_id
               WHERE lc.scan_id=? AND p.identity_status='verified'
                 AND p.item_id IS NOT NULL AND p.item_id<>'' ORDER BY lc.id''', (scan_id,))]
        confirmed_cards = len(verified_rows)
        confirmed_products = len({int(r['product_id']) for r in verified_rows})
        core_missing_fields: dict[str, int] = {}
        core_missing_cards = 0
        for row in verified_rows:
            obs = self.db.execute(
                '''SELECT * FROM product_observations WHERE product_id=? AND campaign_id=?
                   ORDER BY id DESC LIMIT 1''', (int(row['product_id']), int(scan['campaign_id']))).fetchone()
            missing: list[str] = []
            if obs is None:
                missing = ['observation', 'title_full', 'display_price', 'sales_raw']
            else:
                if not (obs['title_full'] or '').strip():
                    missing.append('title_full')
                price_cents = obs['display_price_cents']
                if price_cents is None or int(price_cents) <= 0:
                    missing.append('display_price')
                if not (obs['sales_raw'] or '').strip():
                    missing.append('sales_raw')
            if missing:
                core_missing_cards += 1
                for name in missing:
                    core_missing_fields[name] = core_missing_fields.get(name, 0) + 1
        unrecognized = int(scan.get('unrecognized') or 0)
        unresolved = pending + listed_only + pending_identity + conflict + failed
        gap_reasons: list[str] = []
        if not end_seen:
            gap_reasons.append('end_marker_not_seen')
        if pending:
            gap_reasons.append('pending_cards')
        if listed_only:
            gap_reasons.append('listed_only_cards')
        if pending_identity:
            gap_reasons.append('pending_identity')
        if conflict:
            gap_reasons.append('conflict')
        if failed:
            gap_reasons.append('failed_detail')
        if unrecognized:
            gap_reasons.append('unrecognized_cards')
        if core_missing_cards:
            gap_reasons.append('core_fields_missing')
        ready = bool(end_seen and not gap_reasons)
        complete = bool(ready and str(scan.get('status') or '') == 'complete')
        return {
            'scan_id': scan_id, 'scan_status': scan.get('status', ''),
            'end_marker_seen': end_seen,
            'ready_to_complete': ready,
            'cards_total': cards_total,
            'cards_pending': pending,
            'cards_listed_only': listed_only,
            'cards_confirmed_linked': confirmed_cards,
            'confirmed_products': confirmed_products,
            'pending_verification': pending + listed_only + pending_identity,
            'pending_identity': pending_identity,
            'conflict': conflict, 'failed': failed, 'other_brand': other_brand,
            'cards_linked_unverified': max(0, sum(
                1 for _r in self.db.execute(
                    '''SELECT lc.id FROM list_cards lc LEFT JOIN products p ON p.id=lc.product_id
                       WHERE lc.scan_id=? AND lc.product_id IS NOT NULL
                         AND (p.identity_status IS NULL OR p.identity_status<>'verified')''',
                    (scan_id,)))),
            'unrecognized': unrecognized,
            'core_fields_missing': core_missing_cards,
            'core_fields_missing_fields': core_missing_fields,
            'unresolved_cards': unresolved,
            'gap_reasons': gap_reasons,
            'complete': complete,
            'note': '待核实/冲突/失败/未识别/核心字段缺失均不算完成；未见可靠末页时分母未知，不猜覆盖率',
        }

    def find_same_scan_verified_link(self, scan_id: int, card_key: str) -> dict[str, Any] | None:
        """仅同扫描同 card_key 的已确证关联（供可信锚点原地续扫复用，绝不跨扫描）。"""
        rows = self.db.execute(
            '''SELECT lc.id AS card_id, lc.status AS card_status, lc.product_id,
                      p.identity_status, p.item_id, p.l2_status,
                      EXISTS(SELECT 1 FROM product_observations o
                             WHERE o.product_id=p.id AND o.run_id=ls.run_id) AS observation_in_run,
                      EXISTS(SELECT 1 FROM product_observations o WHERE o.product_id=p.id) AS observation_exists
               FROM list_cards lc JOIN list_scans ls ON ls.id=lc.scan_id
               JOIN products p ON p.id=lc.product_id
               WHERE lc.scan_id=? AND lc.card_key=? AND lc.product_id IS NOT NULL''',
            (int(scan_id), card_key)).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def reconcile_pending_links(self, *, scan_id: int | None = None, shop_id: int | None = None,
                                campaign_id: int | None = None,
                                now: str | None = None) -> dict[str, Any]:
        """离线恢复：用持久详情白名单证据把“观察/实体已确证但卡片未关联”的卡唯一匹配闭环。

        只做唯一证据匹配（item_id + seller_id + 时间不早于卡片 + 标题兼容）；歧义或无证据
        一律不绑定；绝不新增 product_observations（不重复观察），不跨店。
        """
        from . import parsing
        ts = now or util.now_iso()
        sql = 'SELECT * FROM list_scans WHERE 1=1'
        args: list[Any] = []
        if scan_id is not None:
            sql += ' AND id=?'
            args.append(int(scan_id))
        if shop_id is not None:
            sql += ' AND shop_id=?'
            args.append(int(shop_id))
        if campaign_id is not None:
            sql += ' AND campaign_id=?'
            args.append(int(campaign_id))
        sql += ' ORDER BY id'
        linked: list[dict[str, Any]] = []
        ambiguous: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        with self.db:
            scans = [dict(r) for r in self.db.execute(sql, args)]
            for scan in scans:
                cards = [dict(r) for r in self.db.execute(
                    '''SELECT * FROM list_cards WHERE scan_id=?
                       AND (status IN ('pending','pending_identity','failed_detail') OR product_id IS NULL)
                       ORDER BY id''', (int(scan['id']),))]
                for card in cards:
                    if not card.get('product_id'):
                        continue
                    p = self.get_product(int(card['product_id']))
                    if (p and p.get('identity_status') == 'verified' and p.get('item_id')
                            and card['status'] not in ('l1_complete', 'completed', 'l2_partial')):
                        has_obs = self.db.execute(
                            'SELECT 1 FROM product_observations WHERE product_id=? AND campaign_id=? LIMIT 1',
                            (int(p['id']), int(scan['campaign_id']))).fetchone()
                        if has_obs:
                            self._update_card_resolution_in_tx(
                                int(card['id']), 'l1_complete', product_id=int(p['id']),
                                note='reconcile: 已绑定确证商品且观察存在，幂等关闭卡片', now=ts)
                            linked.append({'scan_id': int(scan['id']), 'card_id': int(card['id']),
                                           'product_id': int(p['id']), 'item_id': p['item_id'],
                                           'evidence_id': None, 'note': 'closed_existing_verified_link'})
                unlinked = [c for c in cards
                            if not c.get('product_id') and c.get('status') in ('pending', 'pending_identity')]
                if not unlinked:
                    continue
                prods = [dict(r) for r in self.db.execute(
                    '''SELECT p.* FROM products p WHERE p.shop_id=? AND p.identity_status='verified'
                       AND p.item_id IS NOT NULL AND p.item_id<>''
                       AND EXISTS(SELECT 1 FROM product_observations o
                                  WHERE o.product_id=p.id AND o.campaign_id=?) ORDER BY p.id''',
                    (int(scan['shop_id']), int(scan['campaign_id'])))]
                evs: list[dict[str, Any]] = []
                for r in self.db.execute(
                        '''SELECT id, run_id, collected_at, payload_json FROM raw_evidence
                           WHERE campaign_id=? AND shop_id=? AND kind='detail_xml_whitelist'
                           ORDER BY id''', (int(scan['campaign_id']), int(scan['shop_id']))):
                    try:
                        payload = json.loads(r['payload_json'] or '{}')
                    except (TypeError, ValueError):
                        continue
                    iw = payload.get('intent_whitelist') or {}
                    evs.append({
                        'id': int(r['id']), 'run_id': r['run_id'],
                        'collected_at': str(r['collected_at'] or ''),
                        'item_id': str(iw.get('item_id') or ''),
                        'seller_id': str(iw.get('seller_id') or ''),
                        'title': str(iw.get('title_decoded_once') or iw.get('title') or ''),
                    })
                shop = self.get_shop_by_id(int(scan['shop_id'])) or {}
                configured_seller = str(shop.get('seller_id') or '').strip()
                linked_prod_ids = {int(r['product_id']) for r in self.db.execute(
                    'SELECT product_id FROM list_cards WHERE scan_id=? AND product_id IS NOT NULL',
                    (int(scan['id']),))}
                raw_matches: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
                for card in unlinked:
                    cands: list[tuple[dict[str, Any], dict[str, Any]]] = []
                    for p in prods:
                        if int(p['id']) in linked_prod_ids:
                            continue
                        for ev in evs:
                            if ev['item_id'] != str(p['item_id']):
                                continue
                            if not configured_seller or ev['seller_id'] != configured_seller:
                                continue
                            if (ev['collected_at'] and card.get('created_at')
                                    and ev['collected_at'] < str(card['created_at'])):
                                continue
                            if not parsing.titles_compatible(card.get('title_raw', ''),
                                                             ev['title'] or p.get('title_display', '')):
                                continue
                            cands.append((p, ev))
                            break
                    raw_matches[int(card['id'])] = cands
                product_match_counts: dict[int, int] = {}
                for cands in raw_matches.values():
                    for p, _ev in cands:
                        product_match_counts[int(p['id'])] = product_match_counts.get(int(p['id']), 0) + 1
                for card in unlinked:
                    cands = raw_matches.get(int(card['id'])) or []
                    if len(cands) == 1 and product_match_counts.get(int(cands[0][0]['id']), 0) == 1:
                        p, ev = cands[0]
                        self._update_card_resolution_in_tx(
                            int(card['id']), 'l1_complete', product_id=int(p['id']),
                            note=(f"reconcile: 由持久详情证据 evidence={ev['id']} 唯一匹配恢复关联；"
                                  '未重复观察、未跨店'), now=ts)
                        linked_prod_ids.add(int(p['id']))
                        linked.append({'scan_id': int(scan['id']), 'card_id': int(card['id']),
                                       'product_id': int(p['id']), 'item_id': p['item_id'],
                                       'evidence_id': ev['id'],
                                       'note': 'recovered_link_no_reobservation'})
                    elif len(cands) > 1 or (len(cands) == 1 and product_match_counts.get(
                            int(cands[0][0]['id']), 0) > 1):
                        ambiguous.append({'scan_id': int(scan['id']), 'card_id': int(card['id']),
                                          'candidate_product_ids': [int(p['id']) for p, _e in cands],
                                          'reason': 'ambiguous_match'})
                    else:
                        skipped.append({'scan_id': int(scan['id']), 'card_id': int(card['id']),
                                        'reason': 'no_unique_evidence_match'})
        return {'linked': linked, 'ambiguous': ambiguous, 'skipped': skipped,
                'linked_count': len(linked), 'ambiguous_count': len(ambiguous)}

    # ------------------------------------------------------------------ 商品/观察
    def upsert_product(self, shop_id: int, *, item_id: str | None, temp_key: str = '',
                       identity_status: str, brand_state: str, seller_id: str = '',
                       title_display: str = '', title_source: str = '',
                       title_quality: str = '', notes: str = '',
                       now: str | None = None) -> int:
        with self.db:
            return self._upsert_product_in_tx(
                shop_id, item_id=item_id, temp_key=temp_key,
                identity_status=identity_status, brand_state=brand_state,
                seller_id=seller_id, title_display=title_display,
                title_source=title_source, title_quality=title_quality,
                notes=notes, now=now)

    def _upsert_product_in_tx(self, shop_id: int, *, item_id: str | None, temp_key: str = '',
                              identity_status: str, brand_state: str, seller_id: str = '',
                              title_display: str = '', title_source: str = '',
                              title_quality: str = '', notes: str = '',
                              now: str | None = None) -> int:
        ts = now or util.now_iso()
        item_id = (item_id or '').strip() or None
        if item_id:
            row = self.db.execute(
                'SELECT * FROM products WHERE shop_id=? AND item_id=?', (shop_id, item_id)).fetchone()
        else:
            row = self.db.execute(
                'SELECT * FROM products WHERE shop_id=? AND item_id IS NULL AND temp_key=?',
                (shop_id, temp_key)).fetchone() if temp_key else None
        if row is None:
            cur = self.db.execute(
                '''INSERT INTO products(shop_id, item_id, temp_key, identity_status, brand_state,
                   seller_id, title_display, title_source, title_quality, first_seen_at,
                   last_seen_at, notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (shop_id, item_id, temp_key, identity_status, brand_state, seller_id,
                 title_display, title_source, title_quality, ts, ts, notes))
            return int(cur.lastrowid)
        old = dict(row)
        merged_identity = self._merge_identity(old['identity_status'], identity_status)
        # 标题只在有完整详情标题时更新，绝不用列表截断标题覆盖
        new_title = old['title_display']
        new_title_source = old['title_source']
        new_title_quality = old['title_quality']
        if title_display and (title_source in ('intent_title', 'ui_title')
                              or not old['title_display']):
            new_title = title_display
            new_title_source = title_source
            new_title_quality = title_quality
        self.db.execute(
            '''UPDATE products SET identity_status=?, brand_state=?, seller_id=?,
               title_display=?, title_source=?, title_quality=?, last_seen_at=?,
               notes=CASE WHEN ?<>'' THEN ? ELSE notes END WHERE id=?''',
            (merged_identity, brand_state or old['brand_state'],
             seller_id or old['seller_id'], new_title, new_title_source, new_title_quality,
             ts, notes, notes[:500], old['id']))
        return int(old['id'])

    @staticmethod
    def _merge_identity(old: str, new: str) -> str:
        if old == 'conflict' or new == 'conflict':
            return 'conflict'
        if old == 'other_brand' or new == 'other_brand':
            return 'other_brand'
        if old == 'verified' or new == 'verified':
            return 'verified'
        return new or old

    def record_product_observation(self, *, product_id: int, campaign_id: int, run_id: int,
                                   identity_status: str, brand_state: str,
                                   fields: dict[str, Any], evidence_id: int,
                                   observation_kind: str = 'l1_initial',
                                   fields_requested: Iterable[str] = (),
                                   fields_unknown: Iterable[str] = (),
                                   source_level: str = 'detail_ui_intent_whitelist',
                                   unit_wall_ms: int | None = None, notes: str = '',
                                   observed_at: str | None = None) -> int:
        """追加一条 L1/刷新快照。未请求/未知字段写 NULL，不写空串覆盖历史有效值。"""
        with self.db:
            return self._record_product_observation_in_tx(
                product_id=product_id, campaign_id=campaign_id, run_id=run_id,
                identity_status=identity_status, brand_state=brand_state, fields=fields,
                evidence_id=evidence_id, observation_kind=observation_kind,
                fields_requested=fields_requested, fields_unknown=fields_unknown,
                source_level=source_level, unit_wall_ms=unit_wall_ms, notes=notes,
                observed_at=observed_at)

    def _record_product_observation_in_tx(self, *, product_id: int, campaign_id: int, run_id: int,
                                          identity_status: str, brand_state: str,
                                          fields: dict[str, Any], evidence_id: int,
                                          observation_kind: str = 'l1_initial',
                                          fields_requested: Iterable[str] = (),
                                          fields_unknown: Iterable[str] = (),
                                          source_level: str = 'detail_ui_intent_whitelist',
                                          unit_wall_ms: int | None = None, notes: str = '',
                                          observed_at: str | None = None) -> int:
        def j(name: str) -> str | None:
            if name not in fields:
                return None
            val = fields.get(name)
            if val is None:
                return None
            if isinstance(val, (list, dict)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        def nullable(name: str) -> Any:
            return fields.get(name) if name in fields else None

        cur = self.db.execute(
            '''INSERT INTO product_observations(product_id, campaign_id, run_id, observed_at,
               observation_kind, identity_status, brand_state, title_full, title_source,
               title_raw_intent, title_nodes_raw_json, prices_json, display_price_cents,
               display_price_label, display_price_status, display_price_reason,
               price_conditions_json, sales_raw, sales_scope, review_entry_raw, discounts_json,
               attributes_json, sku_hint, image_ref, source_level, fields_requested_json,
               fields_unknown_json, evidence_id, unit_wall_ms, notes)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (product_id, campaign_id, run_id, observed_at or util.now_iso(), observation_kind,
             identity_status, brand_state,
             j('title_full'), j('title_source'), j('title_raw_intent'),
             j('title_nodes_raw_json') if 'title_nodes_raw_json' in fields
             else (json.dumps(fields['title_nodes_raw'], ensure_ascii=False)
                   if 'title_nodes_raw' in fields else None),
             j('prices_json') if 'prices_json' in fields
             else (json.dumps(fields['prices'], ensure_ascii=False) if 'prices' in fields else None),
             nullable('display_price_cents'), j('display_price_label'),
             str(fields.get('display_price_status') or ''),
             str(fields.get('display_price_reason') or ''),
             (j('price_conditions_json') if 'price_conditions_json' in fields
              else json.dumps(fields.get('price_conditions') or [], ensure_ascii=False)),
             j('sales_raw'), str(fields.get('sales_scope') or ''),
             j('review_entry_raw'),
             j('discounts_json') if 'discounts_json' in fields
             else (json.dumps(fields['discounts'], ensure_ascii=False)
                   if 'discounts' in fields else None),
             j('attributes_json') if 'attributes_json' in fields
             else (json.dumps(fields['attributes'], ensure_ascii=False)
                   if 'attributes' in fields else None),
             j('sku_hint'), j('image_ref'), source_level,
             json.dumps(list(fields_requested), ensure_ascii=False),
             json.dumps(list(fields_unknown), ensure_ascii=False),
             evidence_id, unit_wall_ms, notes[:500]))
        return int(cur.lastrowid)

    def get_product(self, product_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM products WHERE id=?', (product_id,)).fetchone()
        return dict(row) if row else None

    def get_product_by_item(self, shop_id: int, item_id: str) -> dict | None:
        row = self.db.execute('SELECT * FROM products WHERE shop_id=? AND item_id=?',
                              (shop_id, item_id)).fetchone()
        return dict(row) if row else None

    def list_products(self, shop_id: int | None = None) -> list[dict]:
        if shop_id is None:
            rows = self.db.execute('SELECT * FROM products ORDER BY id')
        else:
            rows = self.db.execute('SELECT * FROM products WHERE shop_id=? ORDER BY id', (shop_id,))
        return [dict(r) for r in rows]

    def get_product_latest(self, product_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM v_product_latest WHERE product_id=?',
                              (product_id,)).fetchone()
        return dict(row) if row else None

    def get_product_observations(self, product_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM product_observations WHERE product_id=? ORDER BY id', (product_id,))]

    # ------------------------------------------------------------------ L2 评价/参数（离线候选）
    def record_review_observation(self, *, product_id: int, campaign_id: int, run_id: int,
                                  shop_id: int, observed_at: str | None,
                                  evidence_id: int, card: dict[str, Any],
                                  filter_context: dict[str, Any] | None = None,
                                  source: str = 'review_card_ui',
                                  notes: str = '') -> dict[str, Any]:
        """追加一条脱敏评价观察；必须有证据锚点；同商品按脱敏正文去重。"""
        from . import l2_parsing
        text_masked = str(card.get('text_masked') or '').strip()
        if not text_masked:
            raise ValueError('评价脱敏正文不能为空')
        if not self.get_evidence(int(evidence_id)):
            raise ValueError('评价观察必须引用已存在的原始证据 evidence_id')
        date_state = str(card.get('review_date_state') or l2_parsing.FIELD_UNKNOWN)
        if date_state not in l2_parsing.VALID_DATE_STATES:
            raise ValueError('非法评价日期状态')
        date_kind = str(card.get('review_date_kind') or '')
        date_value = card.get('review_date_value') or None
        anchor = str(card.get('capture_anchor_at') or observed_at or '')
        if date_value is not None:
            if not anchor or util.parse_iso(anchor) is None:
                raise ValueError('规范日期必须有有效采集锚点')
            if date_kind == 'relative' and date_state != l2_parsing.FIELD_PRESENT:
                raise ValueError('相对日期规范值必须处于 present 状态')
        review_kind = str(card.get('review_kind') or l2_parsing.REVIEW_KIND_UNKNOWN)
        if review_kind not in l2_parsing.VALID_REVIEW_KINDS:
            raise ValueError('非法评价类型')
        labels = card.get('labels_json')
        if not isinstance(labels, list):
            labels = []
        dedup_key = str(card.get('dedup_key') or util.sha256_text(text_masked))
        ts = observed_at or util.now_iso()
        with self.db:
            cur = self.db.execute(
                '''INSERT OR IGNORE INTO review_observations(
                   product_id, campaign_id, run_id, shop_id, observed_at, capture_anchor_at,
                   filter_context_json, text_masked, spec_masked, review_date_raw,
                   review_date_value, review_date_precision, review_date_kind, review_date_state,
                   review_kind_raw_json, review_kind, review_kind_state, dedup_key, source,
                   evidence_id, notes)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (product_id, campaign_id, run_id, shop_id, ts, anchor,
                 json.dumps(filter_context or {}, ensure_ascii=False),
                 text_masked, str(card.get('spec_masked') or ''),
                 str(card.get('review_date_raw') or ''), date_value,
                 str(card.get('review_date_precision') or ''), date_kind, date_state,
                 json.dumps(labels, ensure_ascii=False), review_kind,
                 str(card.get('review_kind_state') or l2_parsing.FIELD_UNKNOWN),
                 dedup_key, source, int(evidence_id), notes[:500]))
            inserted = cur.rowcount == 1
            row = self.db.execute(
                'SELECT id FROM review_observations WHERE product_id=? AND dedup_key=?',
                (product_id, dedup_key)).fetchone()
        return {'inserted': inserted, 'id': int(row[0]) if row else None}

    def get_review_observations(self, product_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM review_observations WHERE product_id=? ORDER BY id', (product_id,))]

    def record_product_parameters(self, *, product_id: int, campaign_id: int, run_id: int,
                                  shop_id: int, observed_at: str | None,
                                  evidence_id: int, parsed: dict[str, Any],
                                  source: str = 'product_params_panel_ui',
                                  notes: str = '') -> dict[str, Any]:
        """追加显式页面参数；仅接受白名单键与原文值，必须有证据锚点，不接收标题推断值。"""
        from . import l2_parsing
        if not self.get_evidence(int(evidence_id)):
            raise ValueError('商品参数必须引用已存在的原始证据 evidence_id')
        items = parsed.get('items') if isinstance(parsed, dict) else None
        if not isinstance(items, list):
            raise ValueError('参数结构必须包含 items 列表')
        ts = observed_at or util.now_iso()
        inserted = 0
        ids: list[int] = []
        with self.db:
            for it in items:
                key_raw = str(it.get('key_raw') or '').strip()
                val_raw = str(it.get('value_raw') or '').strip()
                if not key_raw or not val_raw:
                    raise ValueError('参数键与原文值不能为空')
                key_norm = str(it.get('key_norm') or l2_parsing.normalize_param_key(key_raw))
                if key_norm not in l2_parsing.PARAM_KEY_CODES:
                    raise ValueError('非页面明确商品参数键，拒绝入库')
                val_norm = str(it.get('value_norm') or val_raw)
                dedup = util.sha256_text(f'{int(evidence_id)}|{key_norm}|{val_raw}')
                cur = self.db.execute(
                    '''INSERT OR IGNORE INTO product_parameters(
                       product_id, campaign_id, run_id, shop_id, observed_at, key_raw, key_norm,
                       value_raw, value_norm, source, evidence_id, dedup_key, notes)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (product_id, campaign_id, run_id, shop_id, ts, key_raw, key_norm,
                     val_raw, val_norm, source, int(evidence_id), dedup, notes[:500]))
                if cur.rowcount == 1:
                    inserted += 1
                    ids.append(int(cur.lastrowid))
        return {'inserted': inserted, 'skipped': len(items) - inserted, 'ids': ids}

    def get_product_parameters(self, product_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM product_parameters WHERE product_id=? ORDER BY id', (product_id,))]

    def update_product_l2_status(self, product_id: int, status: str, note: str = '') -> None:
        with self.db:
            self.db.execute(
                "UPDATE products SET l2_status=?, notes=CASE WHEN ?<>'' THEN ? ELSE notes END WHERE id=?",
                (status, note, note[:500], product_id))

    # ------------------------------------------------------------------ SKU 会话/计划/观察
    def get_latest_sku_session(self, campaign_id: int, product_id: int) -> dict | None:
        row = self.db.execute(
            '''SELECT * FROM sku_sessions WHERE campaign_id=? AND product_id=?
               ORDER BY session_no DESC LIMIT 1''', (campaign_id, product_id)).fetchone()
        return dict(row) if row else None

    def get_sku_session(self, session_id: int) -> dict | None:
        row = self.db.execute('SELECT * FROM sku_sessions WHERE id=?', (session_id,)).fetchone()
        return dict(row) if row else None

    def get_plan_items(self, session_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM sku_plan_items WHERE session_id=? ORDER BY seq', (session_id,))]

    def create_sku_session(self, *, campaign_id: int, run_id: int, shop_id: int, product_id: int,
                           entry_method: str, panel_opened: bool, target_min: int, target_max: int,
                           resumed_from_session_id: int | None = None,
                           now: str | None = None) -> int:
        ts = now or util.now_iso()
        with self.db:
            row = self.db.execute(
                'SELECT COALESCE(MAX(session_no),0) FROM sku_sessions WHERE campaign_id=? AND product_id=?',
                (campaign_id, product_id)).fetchone()
            session_no = int(row[0] or 0) + 1
            cur = self.db.execute(
                '''INSERT INTO sku_sessions(campaign_id, run_id, shop_id, product_id, session_no,
                   resumed_from_session_id, entry_method, panel_opened, target_min, target_max,
                   status, completion_status, started_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,'in_progress','not_started',?)''',
                (campaign_id, run_id, shop_id, product_id, session_no, resumed_from_session_id,
                 entry_method, 1 if panel_opened else 0, target_min, target_max, ts))
        return int(cur.lastrowid)

    def set_sku_plan(self, session_id: int, *, dimensions: list[dict], expected_counts: dict,
                     validation: dict, plan: dict, plan_items: list[dict],
                     inventory_evidence_id: int | None) -> None:
        """在点击任何规格前持久化计划与候选组合。"""
        now = util.now_iso()
        with self.db:
            self.db.execute(
                '''UPDATE sku_sessions SET dimensions_json=?, expected_counts_json=?,
                   validation_json=?, plan_json=?, planned_n=?, inventory_evidence_id=?
                   WHERE id=?''',
                (json.dumps(dimensions, ensure_ascii=False),
                 json.dumps(expected_counts, ensure_ascii=False),
                 json.dumps(validation, ensure_ascii=False),
                 json.dumps(plan, ensure_ascii=False), int(plan.get('planned_n', 0)),
                 inventory_evidence_id, session_id))
            for item in plan_items:
                self.db.execute(
                    '''INSERT INTO sku_plan_items(session_id, seq, attrs_json, attrs_key,
                       is_primary, role, status, updated_at)
                       VALUES(?,?,?,?,?,?,'pending',?)''',
                    (session_id, int(item['seq']), json.dumps(item['attrs'], ensure_ascii=False),
                     item['attrs_key'], 1 if item.get('is_primary', True) else 0,
                     item.get('role', ''), now))

    def touch_sku_session_resume(self, session_id: int, *, run_id: int, inventory_evidence_id: int | None,
                                 validation: dict | None = None) -> None:
        with self.db:
            self.db.execute(
                '''UPDATE sku_sessions SET run_id=?, status='in_progress', resume_count=resume_count+1,
                   inventory_evidence_id=COALESCE(?, inventory_evidence_id),
                   validation_json=CASE WHEN ? IS NOT NULL THEN ? ELSE validation_json END
                   WHERE id=?''',
                (run_id, inventory_evidence_id,
                 json.dumps(validation, ensure_ascii=False) if validation is not None else None,
                 json.dumps(validation, ensure_ascii=False) if validation is not None else None,
                 session_id))

    def start_plan_attempt(self, plan_item_id: int) -> int:
        """点击前登记一次尝试（返回累计次数）。异常中断后可由下次恢复继续。"""
        with self.db:
            self.db.execute(
                '''UPDATE sku_plan_items SET attempts=attempts+1, status='attempting', updated_at=?
                   WHERE id=?''', (util.now_iso(), plan_item_id))
            row = self.db.execute('SELECT attempts FROM sku_plan_items WHERE id=?',
                                  (plan_item_id,)).fetchone()
        if row is None:
            raise ValueError('计划项不存在')
        return int(row[0])

    def update_plan_item(self, plan_item_id: int, *, status: str, reason: str = '',
                         last_price_result: str = '', observation_id: int | None = None) -> None:
        with self.db:
            row = self.db.execute('SELECT session_id FROM sku_plan_items WHERE id=?',
                                  (plan_item_id,)).fetchone()
            self.db.execute(
                '''UPDATE sku_plan_items SET status=?, reason=?, last_price_result=?,
                   observation_id=COALESCE(?, observation_id), updated_at=? WHERE id=?''',
                (status, reason[:400], last_price_result,
                 observation_id, util.now_iso(), plan_item_id))
            if row:
                self._refresh_coverage_locked(int(row[0]), final=False)

    def get_existing_sku_observation(self, session_id: int, attrs_key: str) -> dict | None:
        row = self.db.execute(
            'SELECT * FROM sku_observations WHERE session_id=? AND attrs_key=?',
            (session_id, attrs_key)).fetchone()
        return dict(row) if row else None

    def record_sku_observation(self, *, session_id: int, plan_item_id: int, campaign_id: int,
                               run_id: int, shop_id: int, product_id: int,
                               attrs: list[dict], attrs_key: str, selected_echo: str,
                               selection_evidence: list[dict], quantity: int | None,
                               package_spec: str, price_text_raw: str, price_label: str,
                               price_cents: int | None, price_type: str, price_result: str,
                               price_valid: bool, reason: str, condition_text: str,
                               condition_observed: bool, screenshots: list[int] | str,
                               evidence_id: int, sku_id: str = '') -> int:
        """同一事务：观察插入 + 计划项更新 + 覆盖计数更新；幂等键防重。"""
        now = util.now_iso()
        attrs_json = json.dumps(attrs, ensure_ascii=False)
        idem = util.sha256_text(f'{session_id}|{attrs_key}|qty=1|plan')
        with self.db:
            existing = self.db.execute(
                'SELECT id FROM sku_observations WHERE session_id=? AND attrs_key=?',
                (session_id, attrs_key)).fetchone()
            if existing:
                return int(existing[0])
            cur = self.db.execute(
                '''INSERT INTO sku_observations(session_id, campaign_id, run_id, shop_id, product_id,
                   attrs_json, attrs_key, sku_id, key_kind, selected_echo, selection_evidence_json,
                   quantity, package_spec, price_text_raw, price_label, price_cents, price_type,
                   price_result, price_valid, reason, condition_text, condition_observed,
                   screenshots_json, evidence_id, collected_at, idempotency_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (session_id, campaign_id, run_id, shop_id, product_id, attrs_json, attrs_key,
                 sku_id, 'local_key', selected_echo,
                 json.dumps(selection_evidence, ensure_ascii=False), quantity, package_spec,
                 price_text_raw, price_label, price_cents, price_type, price_result,
                 1 if price_valid else 0, reason[:500], condition_text,
                 1 if condition_observed else 0,
                 json.dumps(screenshots, ensure_ascii=False) if isinstance(screenshots, list)
                 else screenshots,
                 evidence_id, now, idem))
            obs_id = int(cur.lastrowid)
            self.db.execute(
                '''UPDATE sku_plan_items SET status=?, reason=?, last_price_result=?,
                   observation_id=?, updated_at=? WHERE id=?''',
                (price_result if price_valid else self._plan_status_for(price_result),
                 reason[:400], price_result, obs_id, now, plan_item_id))
            self._refresh_coverage_locked(session_id, final=False)
        return obs_id

    @staticmethod
    def _plan_status_for(price_result: str) -> str:
        if price_result in ('out_of_stock', 'disabled'):
            return price_result
        if price_result in ('starting', 'range', 'conflict', 'pre_discount_only', 'incomplete',
                            'context_lost', 'no_price', 'selection_mismatch'):
            return 'invalid'
        return 'invalid'

    def _refresh_coverage_locked(self, session_id: int, *, final: bool) -> dict[str, Any]:
        s = self.db.execute('SELECT * FROM sku_sessions WHERE id=?', (session_id,)).fetchone()
        if s is None:
            raise ValueError('SKU 会话不存在')
        obs = self.db.execute(
            '''SELECT COUNT(*) AS n,
                      SUM(CASE WHEN price_valid=1 THEN 1 ELSE 0 END) AS valid_n,
                      SUM(CASE WHEN price_result='out_of_stock' THEN 1 ELSE 0 END) AS oos_n,
                      SUM(CASE WHEN price_result='disabled' THEN 1 ELSE 0 END) AS dis_n,
                      SUM(CASE WHEN price_valid=0 AND price_result NOT IN ('out_of_stock','disabled')
                          THEN 1 ELSE 0 END) AS inv_n
               FROM sku_observations WHERE session_id=?''', (session_id,)).fetchone()
        plan = self.db.execute(
            '''SELECT COUNT(*) AS n, SUM(CASE WHEN attempts>0 THEN 1 ELSE 0 END) AS att
               FROM sku_plan_items WHERE session_id=?''', (session_id,)).fetchone()
        valid_n = int(obs['valid_n'] or 0)
        oos_n = int(obs['oos_n'] or 0)
        dis_n = int(obs['dis_n'] or 0)
        inv_n = int(obs['inv_n'] or 0)
        planned_n = int(s['planned_n'] or 0)
        l2 = 'in_progress' if not final else s['completion_status']
        mapping = {'complete': 'complete', 'limited_complete': 'limited_complete',
                   'partial': 'partial', 'failed': 'failed'}
        l2_status = mapping.get(l2, 'in_progress')
        now = util.now_iso()
        self.db.execute(
            '''INSERT INTO product_sku_coverage(product_id, campaign_id, session_id, scope,
               planned_n, attempted_n, observed_valid_n, observed_out_of_stock_n,
               observed_disabled_n, observed_invalid_n, sellable_total, complete_claim,
               l2_status, completion_status, note, updated_at)
               VALUES(?,?,?,'representative_sample',?,?,?,?,?,?,NULL,0,?,?,?,?)
               ON CONFLICT(campaign_id, product_id) DO UPDATE SET
                 session_id=excluded.session_id, scope=excluded.scope, planned_n=excluded.planned_n,
                 attempted_n=excluded.attempted_n, observed_valid_n=excluded.observed_valid_n,
                 observed_out_of_stock_n=excluded.observed_out_of_stock_n,
                 observed_disabled_n=excluded.observed_disabled_n,
                 observed_invalid_n=excluded.observed_invalid_n,
                 sellable_total=NULL, complete_claim=0, l2_status=excluded.l2_status,
                 completion_status=excluded.completion_status, note=excluded.note,
                 updated_at=excluded.updated_at''',
            (s['product_id'], s['campaign_id'], session_id, planned_n, int(plan['att'] or 0),
             valid_n, oos_n, dis_n, inv_n, l2_status, s['completion_status'],
             'L2 代表性样本；sellable_total 仅全枚举校验通过时才有值，本阶段恒为 NULL', now))
        return {'valid_n': valid_n, 'oos_n': oos_n, 'disabled_n': dis_n, 'invalid_n': inv_n,
                'attempted_n': int(plan['att'] or 0), 'planned_n': planned_n,
                'all_combos_resolved': self._all_combos_resolved_locked(session_id)}

    def _all_combos_resolved_locked(self, session_id: int) -> bool:
        row = self.db.execute(
            '''SELECT COUNT(*) AS n, SUM(CASE WHEN status IN
               ('valid','out_of_stock','disabled','invalid') THEN 1 ELSE 0 END) AS resolved
               FROM sku_plan_items WHERE session_id=?''', (session_id,)).fetchone()
        total_plan = int(row['n'] or 0)
        dims = self.db.execute('SELECT dimensions_json FROM sku_sessions WHERE id=?',
                               (session_id,)).fetchone()
        try:
            dims_list = json.loads(dims[0]) if dims else []
        except Exception:
            dims_list = []
        total_space = 1
        for d in dims_list:
            total_space *= max(0, len(d.get('options') or []))
        if total_plan == 0 or total_space == 0 or total_plan < total_space:
            return False
        return int(row['resolved'] or 0) == total_plan

    def finalize_sku_session(self, session_id: int, *, status: str, completion_status: str,
                             reason: str, issues: list[dict], evidence_id: int | None,
                             wall_ms: int, stats: dict[str, Any] | None = None) -> dict[str, Any]:
        now = util.now_iso()
        with self.db:
            self.db.execute(
                '''UPDATE sku_sessions SET status=?, completion_status=?, reason=?,
                   issues_json=?, evidence_id=?, finished_at=?, wall_ms=? WHERE id=?''',
                (status, completion_status, reason[:800],
                 json.dumps(issues, ensure_ascii=False), evidence_id, now, int(wall_ms), session_id))
            cov = self._refresh_coverage_locked(session_id, final=True)
            s = self.db.execute('SELECT product_id FROM sku_sessions WHERE id=?',
                                (session_id,)).fetchone()
            l2 = completion_status
            self.db.execute(
                'UPDATE products SET l2_status=? WHERE id=?', (l2, s['product_id']))
        return cov

    def get_sku_coverage(self, campaign_id: int, product_id: int) -> dict | None:
        row = self.db.execute(
            'SELECT * FROM product_sku_coverage WHERE campaign_id=? AND product_id=?',
            (campaign_id, product_id)).fetchone()
        return dict(row) if row else None

    def get_resumable_sku_context(self, campaign_id: int, product_id: int) -> dict | None:
        session = self.get_latest_sku_session(campaign_id, product_id)
        if not session:
            return None
        cov = self.get_sku_coverage(campaign_id, product_id)
        if cov and cov.get('l2_status') in ('complete', 'limited_complete'):
            return None
        items = self.get_plan_items(session['id'])
        retryable = [it for it in items if self._plan_item_retryable(it)]
        return {'session': session, 'coverage': cov, 'plan_items': items,
                'retryable': retryable}

    @staticmethod
    def _plan_item_retryable(item: dict, max_attempts: int = 2) -> bool:
        status = item.get('status')
        attempts = int(item.get('attempts') or 0)
        if status in ('pending', 'retry', 'attempting'):
            return attempts < max_attempts
        if status == 'failed':
            return False
        return False

    def get_sku_observations(self, session_id: int | None = None,
                             product_id: int | None = None) -> list[dict]:
        sql = 'SELECT * FROM sku_observations WHERE 1=1'
        args: list[Any] = []
        if session_id is not None:
            sql += ' AND session_id=?'
            args.append(session_id)
        if product_id is not None:
            sql += ' AND product_id=?'
            args.append(product_id)
        sql += ' ORDER BY id'
        return [dict(r) for r in self.db.execute(sql, args)]

    def query_valid_prices(self, campaign_id: int | None = None) -> list[dict]:
        sql = "SELECT * FROM v_valid_sku_prices WHERE identity_status='verified'"
        args: list[Any] = []
        if campaign_id is not None:
            sql += ' AND campaign_id=?'
            args.append(campaign_id)
        sql += ' ORDER BY observation_id'
        return [dict(r) for r in self.db.execute(sql, args)]

    # ------------------------------------------------------------------ 计时/计数/事件查询
    def record_timing(self, run_id: int, phase: str, duration_ms: int, *,
                      started_at: str | None = None, note: str = '',
                      unit_key: str = '') -> int:
        if phase not in LEAF_PHASES:
            raise ValueError('只允许记录互斥叶阶段：' + str(phase))
        with self.db:
            cur = self.db.execute(
                '''INSERT INTO timing_events(run_id, phase, started_at, duration_ms, note, unit_key)
                   VALUES(?,?,?,?,?,?)''',
                (run_id, phase, started_at or util.now_iso(), max(0, int(duration_ms)),
                 note[:200], unit_key))
        return int(cur.lastrowid)

    def list_timing(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM timing_events WHERE run_id=? ORDER BY id', (run_id,))]

    def timing_summary(self, run_id: int) -> dict[str, int]:
        rows = self.db.execute(
            'SELECT phase, SUM(duration_ms) AS ms FROM timing_events WHERE run_id=? GROUP BY phase',
            (run_id,)).fetchall()
        return {r['phase']: int(r['ms'] or 0) for r in rows}

    def increment_counter(self, run_id: int, name: str, delta: int = 1) -> None:
        with self.db:
            self.db.execute(
                '''INSERT INTO run_counters(run_id, name, value) VALUES(?,?,?)
                   ON CONFLICT(run_id, name) DO UPDATE SET value=value+excluded.value''',
                (run_id, name, int(delta)))

    def get_counters(self, run_id: int) -> dict[str, int]:
        return {r['name']: int(r['value']) for r in self.db.execute(
            'SELECT name, value FROM run_counters WHERE run_id=? ORDER BY name', (run_id,))}

    def run_events(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM run_events WHERE run_id=? ORDER BY id', (run_id,))]

    # ------------------------------------------------------------------ 汇总（只读口径）
    def campaign_summary(self, campaign_id: int) -> dict[str, Any]:
        products = [dict(r) for r in self.db.execute(
            '''SELECT p.*, v.title_full, v.display_price_cents, v.display_price_label,
                      v.latest_evidence_id
               FROM products p LEFT JOIN v_product_latest v ON v.product_id=p.id
               WHERE EXISTS (SELECT 1 FROM product_observations o
                             WHERE o.product_id=p.id AND o.campaign_id=?)
                  OR EXISTS (SELECT 1 FROM product_sku_coverage c
                             WHERE c.product_id=p.id AND c.campaign_id=?)
               ORDER BY p.id''', (campaign_id, campaign_id))]
        scans = [dict(r) for r in self.db.execute(
            'SELECT * FROM list_scans WHERE campaign_id=? ORDER BY id', (campaign_id,))]
        runs = [dict(r) for r in self.db.execute(
            'SELECT * FROM runs WHERE campaign_id=? ORDER BY id', (campaign_id,))]
        obs = self.db.execute(
            '''SELECT COUNT(*) AS n,
                      SUM(CASE WHEN price_valid=1 THEN 1 ELSE 0 END) AS valid_n
               FROM sku_observations WHERE campaign_id=?''', (campaign_id,)).fetchone()
        by_result = {r['price_result']: int(r['n']) for r in self.db.execute(
            '''SELECT price_result, COUNT(*) AS n FROM sku_observations
               WHERE campaign_id=? GROUP BY price_result ORDER BY price_result''', (campaign_id,))}
        coverage_rows = [dict(r) for r in self.db.execute(
            'SELECT * FROM product_sku_coverage WHERE campaign_id=?', (campaign_id,))]
        l2_counts: dict[str, int] = {}
        for row in coverage_rows:
            key = row['l2_status']
            l2_counts[key] = l2_counts.get(key, 0) + 1
        identity_counts: dict[str, int] = {}
        for p in products:
            key = p['identity_status']
            identity_counts[key] = identity_counts.get(key, 0) + 1
        ev = self.db.execute(
            '''SELECT kind, COUNT(*) AS n FROM raw_evidence WHERE campaign_id=? GROUP BY kind
               ORDER BY kind''', (campaign_id,)).fetchall()
        evidence_counts = {r['kind']: int(r['n']) for r in ev}
        shots = self.db.execute(
            "SELECT COUNT(*) AS n FROM raw_evidence WHERE campaign_id=? AND file_path<>''",
            (campaign_id,)).fetchone()
        valid_prices = self.query_valid_prices(campaign_id)
        # 按商品聚合有效报价（仅 valid、仅 verified），不把样本区间当全量区间
        by_product: dict[int, list[int]] = {}
        for v in valid_prices:
            by_product.setdefault(int(v['product_id']), []).append(int(v['price_cents']))
        price_ranges = []
        for pid, cents in sorted(by_product.items()):
            p = next((x for x in products if x['id'] == pid), None)
            price_ranges.append({
                'product_id': pid, 'item_id': p['item_id'] if p else '',
                'valid_n': len(cents), 'min_cents': min(cents), 'max_cents': max(cents),
                'sample_only': True,
            })
        counters = {}
        for r in runs:
            counters[str(r['id'])] = self.get_counters(r['id'])
            counters[str(r['id'])]['_wall_ms'] = r['wall_ms']
            counters[str(r['id'])]['_timing_ms'] = sum(self.timing_summary(r['id']).values())
        return {
            'schema_version': self.schema_version(),
            'campaign_id': campaign_id,
            'runs': runs,
            'scans': scans,
            'identity_counts': identity_counts,
            'product_count': len(products),
            'sku_observations_total': int(obs['n'] or 0),
            'sku_valid_total': int(obs['valid_n'] or 0),
            'sku_by_result': by_result,
            'l2_status_counts': l2_counts,
            'coverage': coverage_rows,
            'valid_price_products': price_ranges,
            'evidence_counts': evidence_counts,
            'screenshot_count': int(shots['n'] or 0),
            'verification_queue': self.verification_queue_summary(campaign_id=campaign_id),
            'counters': counters,
        }

    # ------------------------------------------------------------------ 进度快照与只读交接导出
    @staticmethod
    def _note_kv(notes: str, key: str) -> str:
        m = re.search(rf'(?:^|[;；\s]){re.escape(key)}=([^;；\s]+)', str(notes or ''))
        return m.group(1).strip() if m else ''

    def progress_snapshot(self, *, campaign_id: int | None = None) -> dict[str, Any]:
        """只读进度快照：区分已确认完整有效、已确认缺项、待核验、失败、冲突与最新断点。"""
        where = ['1=1']
        args: list[Any] = []
        if campaign_id is not None:
            where.append('o.campaign_id=?')
            args.append(int(campaign_id))
        cond = ' AND '.join(where)
        latest_rows = [dict(r) for r in self.db.execute(
            f'''SELECT p.id AS product_id, p.item_id, p.identity_status, p.seller_id,
                       o.id AS observation_id, o.title_full, o.display_price_cents,
                       o.display_price_label, o.display_price_status, o.sales_raw, o.notes
                FROM product_observations o
                JOIN products p ON p.id = o.product_id
                WHERE {cond}
                  AND o.id = (SELECT MAX(o2.id) FROM product_observations o2
                              WHERE o2.product_id = o.product_id
                                AND (? IS NULL OR o2.campaign_id = ?))
                ORDER BY p.id''',
            args + [campaign_id, campaign_id])]
        verified_complete = 0
        verified_missing_fields = 0
        conditional_price_count = 0
        for r in latest_rows:
            if r['identity_status'] != 'verified' or not (r.get('item_id') or '').strip():
                continue
            p_status = (r.get('display_price_status') or self._note_kv(r.get('notes', ''), 'price_status'))
            if p_status == 'conditional':
                conditional_price_count += 1
            has_title = bool((r.get('title_full') or '').strip())
            has_price = r.get('display_price_cents') is not None and p_status in ('ok', 'conditional', 'zero', '')
            if r.get('display_price_cents') is None:
                has_price = False
            has_sales = bool((r.get('sales_raw') or '').strip())
            if has_title and has_price and has_sales:
                verified_complete += 1
            else:
                verified_missing_fields += 1
        vq = self.verification_queue_summary(campaign_id=campaign_id)
        scan_sql = 'SELECT * FROM list_scans' + (' WHERE campaign_id=?' if campaign_id is not None else '') + ' ORDER BY id DESC LIMIT 1'
        scan_row = self.db.execute(scan_sql, ([int(campaign_id)] if campaign_id is not None else [])).fetchone()
        latest_scan = None
        if scan_row:
            s = dict(scan_row)
            try:
                anchor = json.loads(s.get('anchor_json') or '{}')
            except Exception:
                anchor = {}
            latest_scan = {
                'scan_id': int(s['id']), 'campaign_id': int(s['campaign_id']),
                'shop_id': int(s['shop_id']), 'status': s['status'],
                'screens': int(s['screens'] or 0), 'cards_unique': int(s['cards_unique'] or 0),
                'unrecognized': int(s['unrecognized'] or 0), 'end_marker': bool(s['end_marker']),
                'stop_reason': s.get('stop_reason', ''), 'anchor': anchor,
            }
        return {
            'verified_distinct_products': verified_complete + verified_missing_fields,
            'verified_complete_valid': verified_complete,
            'verified_missing_fields': verified_missing_fields,
            'conditional_price_products': conditional_price_count,
            'verification_queue': vq,
            'latest_scan': latest_scan,
        }

    def export_handoff_rows(self, *, campaign_id: int | None = None,
                            verified_only: bool = True) -> list[dict[str, Any]]:
        """只读扁平交接行（含结构化价格语义、条件价标记、销量口径与证据哈希）。"""
        where = ['1=1']
        args: list[Any] = []
        if campaign_id is not None:
            where.append('o.campaign_id=?')
            args.append(int(campaign_id))
        if verified_only:
            where.append("p.identity_status='verified' AND p.item_id IS NOT NULL AND p.item_id<>''")
        sql = f'''
            SELECT o.id AS observation_id, o.campaign_id, o.run_id, o.observed_at,
                   o.observation_kind, o.identity_status, o.brand_state,
                   o.title_full, o.title_source, o.display_price_cents, o.display_price_label,
                   o.display_price_status, o.display_price_reason, o.price_conditions_json,
                   o.prices_json, o.discounts_json, o.sales_raw, o.sales_scope,
                   o.fields_unknown_json, o.evidence_id, o.notes,
                   p.id AS product_id, p.item_id, p.seller_id AS product_seller_id,
                   s.slot AS shop_slot, s.name AS shop_name, s.shop_id, s.seller_id AS shop_seller_id,
                   e.sha256 AS evidence_sha256, e.kind AS evidence_kind,
                   e.payload_json AS evidence_payload_json
            FROM product_observations o
            JOIN products p ON p.id = o.product_id
            JOIN shops s ON s.id = p.shop_id
            LEFT JOIN raw_evidence e ON e.id = o.evidence_id
            WHERE {' AND '.join(where)}
            ORDER BY o.observed_at, o.id
        '''
        out: list[dict[str, Any]] = []
        for r in self.db.execute(sql, args):
            row = dict(r)
            notes = str(row.get('notes') or '')
            p_status = str(row.get('display_price_status') or '') or self._note_kv(notes, 'price_status')
            p_reason = str(row.get('display_price_reason') or '') or self._note_kv(notes, 'price_reason')
            s_scope = str(row.get('sales_scope') or '') or self._note_kv(notes, 'sales_scope')
            try:
                prices = json.loads(row.get('prices_json') or '[]')
            except Exception:
                prices = []
            try:
                discounts = json.loads(row.get('discounts_json') or '[]')
            except Exception:
                discounts = []
            try:
                stored_conditions = json.loads(row.get('price_conditions_json') or '[]')
            except Exception:
                stored_conditions = []
            conditions: list[str] = []
            if p_status == 'conditional':
                disp_label = str(row.get('display_price_label') or '').strip()
                if disp_label and disp_label not in conditions:
                    conditions.append(disp_label)
            for c in prices:
                if isinstance(c, dict) and c.get('conditional'):
                    lab = str(c.get('label') or '').strip()
                    if lab and lab not in conditions:
                        conditions.append(lab)
            for item in stored_conditions:
                text = str(item or '').strip()
                if text and text not in conditions:
                    conditions.append(text)
            for d in discounts:
                text = str(d or '').strip()
                if text and text not in conditions:
                    conditions.append(text)
            ev_sha = str(row.get('evidence_sha256') or '').strip()
            if not ev_sha and row.get('evidence_payload_json'):
                ev_sha = util.sha256_text(str(row['evidence_payload_json']))
            try:
                unknowns = json.loads(row.get('fields_unknown_json') or '[]')
            except Exception:
                unknowns = []
            cents = row.get('display_price_cents')
            yuan = None if cents is None else round(int(cents) / 100.0, 2)
            out.append({
                'observation_id': int(row['observation_id']),
                'product_id': int(row['product_id']),
                'item_id': row.get('item_id') or '',
                'shop_slot': int(row['shop_slot']),
                'shop_name': row.get('shop_name') or '',
                'shop_id': row.get('shop_id') or '',
                'seller_id': row.get('product_seller_id') or row.get('shop_seller_id') or '',
                'campaign_id': int(row['campaign_id']),
                'run_id': int(row['run_id']),
                'observed_at': row.get('observed_at') or '',
                'identity_status': row.get('identity_status') or '',
                'brand_state': row.get('brand_state') or '',
                'title_full': row.get('title_full') or '',
                'title_source': row.get('title_source') or '',
                'display_price_cents': cents,
                'display_price_yuan': yuan,
                'display_price_label': row.get('display_price_label') or '',
                'display_price_status': p_status or ('unknown' if cents is None else 'ok'),
                'display_price_reason': p_reason,
                'is_conditional_price': bool(p_status == 'conditional'),
                'display_price_not_transaction_price': True,
                'price_conditions': conditions,
                'prices': prices,
                'discounts': discounts,
                'sales_raw': row.get('sales_raw') or '',
                'sales_scope': s_scope,
                'fields_unknown': unknowns,
                'evidence_id': row.get('evidence_id'),
                'evidence_kind': row.get('evidence_kind') or '',
                'evidence_sha256': ev_sha,
                'notes': notes,
            })
        return out