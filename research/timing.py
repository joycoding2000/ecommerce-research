"""互斥叶阶段计时与操作计数。

- 只允许 LEAF_PHASES；嵌套调用不重复计时（父阶段/装饰器嵌套不会叠加）。
- runner 用同一单调时钟计算墙钟，校验 Σ叶阶段 ≤ 墙钟。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable

from . import util
from .store import LEAF_PHASES, Store


class NullTiming:
    def phase(self, name: str, note: str = ''):
        @contextmanager
        def cm():
            yield
        return cm()

    def counter(self, name: str, delta: int = 1) -> None:
        return None


class TimingRecorder:
    def __init__(self, store: Store, run_id: int, *, clock: Callable[[], float] = util.monotonic,
                 now_fn: Callable[[], str] = util.now_iso, unit_key: str = ''):
        self.store = store
        self.run_id = run_id
        self.clock = clock
        self.now_fn = now_fn
        self.unit_key = unit_key
        self._active = False

    @contextmanager
    def phase(self, name: str, note: str = ''):
        if name not in LEAF_PHASES:
            raise ValueError('只允许记录互斥叶阶段：' + str(name))
        if self._active:
            # 已在某个叶阶段内部：嵌套阶段/父阶段不重复计时
            yield
            return
        t0 = self.clock()
        self._active = True
        try:
            yield
        finally:
            elapsed_ms = max(0, int((self.clock() - t0) * 1000))
            self._active = False
            self.store.record_timing(
                self.run_id, name, elapsed_ms, started_at=self.now_fn(), note=note,
                unit_key=self.unit_key)

    def counter(self, name: str, delta: int = 1) -> None:
        self.store.increment_counter(self.run_id, name, delta)
