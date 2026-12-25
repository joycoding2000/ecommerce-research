"""本地 Windows OCR（Windows.Media.Ocr）桥接。

- 只在本机运行：截图仅写入临时文件并在识别后立即删除，不上传、不保存、不写日志。
- 通过常驻 PowerShell 进程避免每次识别都重新初始化 WinRT（约 0.1–0.4 秒/张）。
- 非 Windows 或缺少 PowerShell 时明确报错，不静默改用第三方在线 OCR。
"""
from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

BASE = Path(__file__).resolve().parent
WORKER_PS1 = BASE / 'tools' / 'ocr_worker.ps1'


def compact(s: str) -> str:
    """去掉 OCR 在中文/数字之间插入的空格。"""
    return re.sub(r'[\s\u3000]+', '', s or '')


@dataclass
class OcrLine:
    text: str
    x: int
    y: int
    w: int
    h: int
    words: list[dict] = field(default_factory=list)

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2

    def center(self) -> tuple[int, int]:
        return (self.cx, self.cy)

    def compact(self) -> str:
        return compact(self.text)


@dataclass
class OcrResult:
    width: int
    height: int
    lines: list[OcrLine] = field(default_factory=list)
    lang: str = ''
    # 仅供本地像素辅助判定（选中高亮/灰显/数量），绝不写入数据库或证据
    image_png: bytes = field(default=b'', repr=False, compare=False)

    def signature(self) -> str:
        return '\x1f'.join(f'{ln.compact()}@{ln.x},{ln.y}' for ln in sorted(self.lines, key=lambda n: (n.y, n.x)))


class OcrWorker:
    """常驻 PowerShell + Windows.Media.Ocr 识别进程。"""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @staticmethod
    def available() -> bool:
        return os.name == 'nt' and WORKER_PS1.is_file()

    def _start(self) -> None:
        if not self.available():
            raise ValueError('本地 OCR 仅在 Windows 且存在 tools/ocr_worker.ps1 时可用。')
        self._proc = subprocess.Popen(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(WORKER_PS1)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0,
        )

    def recognize_file(self, path: str) -> OcrResult:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            try:
                self._proc.stdin.write((os.path.abspath(path) + '\n').encode('utf-8'))
                self._proc.stdin.flush()
                raw = self._proc.stdout.readline()
            except OSError as exc:
                self._kill()
                raise ValueError('本地 OCR 进程写入失败') from exc
            if not raw:
                self._kill()
                raise ValueError('本地 OCR 进程异常退出')
            try:
                data = json.loads(raw.decode('utf-8', 'replace'))
            except json.JSONDecodeError as exc:
                self._kill()
                raise ValueError('本地 OCR 返回无法解析') from exc
            if 'error' in data:
                raise ValueError('本地 OCR 失败：' + str(data.get('error'))[:120])
            lines = []
            for item in data.get('lines') or []:
                lines.append(OcrLine(
                    text=str(item.get('text') or ''),
                    x=int(item.get('x') or 0), y=int(item.get('y') or 0),
                    w=int(item.get('w') or 0), h=int(item.get('h') or 0),
                    words=list(item.get('words') or []),
                ))
            return OcrResult(width=int(data.get('width') or 0), height=int(data.get('height') or 0),
                             lines=lines, lang=str(data.get('lang') or ''))

    def recognize_png(self, png: bytes) -> OcrResult:
        if not png or not png.startswith(b'\x89PNG'):
            raise ValueError('截图数据不是 PNG，无法本地 OCR')
        fd, path = tempfile.mkstemp(suffix='.png', prefix='ecom_ocr_')
        os.close(fd)
        try:
            with open(path, 'wb') as fh:
                fh.write(png)
            return self.recognize_file(path)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._kill()


_WORKER: OcrWorker | None = None
STATS: dict[str, float] = {'recognize_calls': 0, 'recognize_ms': 0.0}


def stats_snapshot() -> dict[str, float]:
    return dict(STATS)


def worker() -> OcrWorker:
    global _WORKER
    if _WORKER is None:
        _WORKER = OcrWorker()
        atexit.register(_WORKER.close)
    return _WORKER


def recognize_png(png: bytes) -> OcrResult:
    t0 = time.monotonic()
    STATS['recognize_calls'] = STATS.get('recognize_calls', 0) + 1
    try:
        return worker().recognize_png(png)
    finally:
        STATS['recognize_ms'] = STATS.get('recognize_ms', 0.0) + (time.monotonic() - t0) * 1000.0


def recognize_file(path: str) -> OcrResult:
    t0 = time.monotonic()
    STATS['recognize_calls'] = STATS.get('recognize_calls', 0) + 1
    try:
        return worker().recognize_file(path)
    finally:
        STATS['recognize_ms'] = STATS.get('recognize_ms', 0.0) + (time.monotonic() - t0) * 1000.0


def lines_from_dicts(items: list[dict]) -> list[OcrLine]:
    """供测试/回放构造 OCR 行。"""
    return [OcrLine(text=str(i.get('text', '')), x=int(i.get('x', 0)), y=int(i.get('y', 0)),
                    w=int(i.get('w', 0)), h=int(i.get('h', 0)), words=list(i.get('words') or []))
            for i in items]
