"""原始证据保存：只追加、白名单、自包含区域截图。

- 结构化证据写入 raw_evidence.payload_json；解析失败原文仍保留。
- 区域截图仅保存必要小图（标题/SKU 选中规格与主价/缺货/规格异常/OCR 冲突），
  以独立文件落盘，不保存整屏截图，不保存账号/凭据/收货信息。
"""
from __future__ import annotations

import json
import re
import struct
import uuid
import zlib
from pathlib import Path
from typing import Any

from . import util

SENSITIVE_KEY_RE = re.compile(
    r'(?:password|passwd|pwd|cookie|token|credential|secret|session|account|username|'
    r'phone|mobile|tel|address|receiver|order_?id|buyer|nick|nickname|openid|unionid|'
    r'idcard|id_card|email|alipay|payment|card_?no)', re.I)
# 白名单键含 "tel" 子串（whi-tel-ist），不可被敏感键正则误删；Intent 白名单是身份/标题/价格原始证据。
SAFE_PAYLOAD_KEYS = frozenset({'intent_whitelist'})
MAX_LIST_ITEMS = 200
MAX_STRING_LEN = 4000


def png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('不是有效的 PNG 数据')
    if data[12:16] != b'IHDR':
        raise ValueError('PNG 缺少 IHDR')
    w, h = struct.unpack('>II', data[16:24])
    return int(w), int(h)


def make_region_png(width: int = 64, height: int = 32, rgb: tuple[int, int, int] = (245, 245, 245)) -> bytes:
    """生成最小有效 PNG（供离线夹具/区域占位，不用于真机截图）。"""
    w, h = max(1, int(width)), max(1, int(height))
    raw = b''.join(b'\x00' + bytes(rgb) * w for _ in range(h))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack('>I', len(payload)) + tag + payload + struct.pack(
            '>I', zlib.crc32(tag + payload) & 0xffffffff)

    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
            + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


def sanitize_payload(value: Any, *, depth: int = 0) -> tuple[Any, bool]:
    """递归剔除敏感键并限制数组/字符串长度；返回 (清洗后值, 是否截断)。"""
    truncated = False
    if depth > 8:
        return None, True
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            k = str(key)
            if SENSITIVE_KEY_RE.search(k) and k.strip().lower() not in SAFE_PAYLOAD_KEYS:
                # 敏感键按白名单剔除（不是数组/字符串截断，不置 truncated）
                continue
            clean, cut = sanitize_payload(val, depth=depth + 1)
            truncated = truncated or cut
            out[k] = clean
        return out, truncated
    if isinstance(value, (list, tuple)):
        items = list(value)
        if len(items) > MAX_LIST_ITEMS:
            items = items[:MAX_LIST_ITEMS]
            truncated = True
        res = []
        for item in items:
            clean, cut = sanitize_payload(item, depth=depth + 1)
            truncated = truncated or cut
            res.append(clean)
        return res, truncated
    if isinstance(value, str):
        if len(value) > MAX_STRING_LEN:
            return value[:MAX_STRING_LEN], True
        return value, False
    if isinstance(value, (int, float, bool)) or value is None:
        return value, False
    return str(value)[:MAX_STRING_LEN], len(str(value)) > MAX_STRING_LEN


class EvidenceStore:
    """证据写入入口。所有错误向上抛出，禁止静默丢证据。"""

    def __init__(self, store, evidence_dir: str | Path):
        self.store = store
        self.evidence_dir = Path(evidence_dir)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def record_json(self, kind: str, payload: dict[str, Any], *, source: str,
                    campaign_id: int | None, run_id: int | None, shop_id: int | None,
                    product_id: int | None = None, note: str = '',
                    collected_at: str | None = None, truncated: bool = False) -> int:
        clean, cut = sanitize_payload(payload or {})
        canonical_bytes = json.dumps(clean, ensure_ascii=False, sort_keys=True).encode('utf-8')
        digest = util.sha256_bytes(canonical_bytes)
        return self.store.insert_evidence(
            kind=kind, source=source, campaign_id=campaign_id, run_id=run_id,
            shop_id=shop_id, product_id=product_id, payload=clean,
            collected_at=collected_at or util.now_iso(), truncated=bool(truncated or cut),
            note=note, file_path='', sha256=digest, byte_size=len(canonical_bytes),
            width=None, height=None,
        )

    def record_region_screenshot(self, kind: str, png: bytes, *, region: dict[str, Any],
                                 source: str, campaign_id: int | None, run_id: int | None,
                                 shop_id: int | None, product_id: int | None = None,
                                 note: str = '', collected_at: str | None = None,
                                 payload: dict[str, Any] | None = None) -> int:
        """保存必要区域裁剪截图（PNG 文件 + 元数据行），拒绝整屏尺寸。"""
        if not png or not png.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('区域截图不是有效 PNG')
        width, height = png_size(png)
        if width >= 1000 and height >= 2000:
            raise ValueError('拒绝保存整屏截图，只允许必要区域裁剪')
        digest = util.sha256_bytes(png)
        rel = Path('campaign_%s' % (campaign_id if campaign_id is not None else 'none')) / (
            'run_%s' % (run_id if run_id is not None else 'none')) / (
            '%s_%s_%s.png' % (kind[:40], digest[:10], uuid.uuid4().hex[:8]))
        full = self.evidence_dir / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        with open(full, 'xb') as fh:  # 只新建，不覆盖既有证据
            fh.write(png)
        meta = dict(payload or {})
        meta.update({
            'screenshot_kind': kind,
            'region': region,
            'width': width,
            'height': height,
            'sha256': digest,
            'bytes': len(png),
        })
        clean, cut = sanitize_payload(meta)
        try:
            return self.store.insert_evidence(
                kind=kind, source=source, campaign_id=campaign_id, run_id=run_id,
                shop_id=shop_id, product_id=product_id, payload=clean,
                collected_at=collected_at or util.now_iso(), truncated=cut,
                note=note, file_path=rel.as_posix(), sha256=digest,
                byte_size=len(png), width=width, height=height,
            )
        except Exception:
            # 数据库写入失败向上传播；清理刚写入的孤立截图文件，避免留下无主证据
            try:
                full.unlink()
            except OSError:
                pass
            raise

    def verify_file(self, row) -> bool:
        path = row['file_path']
        if not path:
            return True
        full = self.evidence_dir / path
        if not full.is_file():
            return False
        data = full.read_bytes()
        return util.sha256_bytes(data) == row['sha256'] and len(data) == row['byte_size']
