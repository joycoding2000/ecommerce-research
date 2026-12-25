"""拟人化节奏与随机微抖动：所有真机交互（点击/滑动/返回/打开店铺/停留）经过这里。

目的：避免固定间隔、固定坐标、固定滑动时长和机械连续操作触发淘宝风控。
- 所有时长带随机抖动；点击坐标有 ±5px 抖动；滑动轨迹端点/时长有随机抖动。
- 通过环境变量 ECOM_HUMAN_SCALE 调整节奏倍率（默认 1.0；设为 0 可关闭等待，仅测试用）。
"""
from __future__ import annotations

import os
import random
import time


def scale() -> float:
    try:
        return max(0.0, float(os.environ.get('ECOM_HUMAN_SCALE', '1.0')))
    except ValueError:
        return 1.0


def pause(lo: float, hi: float) -> None:
    """在 [lo, hi] 秒内随机停顿（按倍率缩放）。"""
    s = scale()
    if s <= 0:
        return
    a, b = (lo, hi) if hi >= lo else (hi, lo)
    time.sleep(random.uniform(a, b) * s)


def jitter(x: float, y: float, radius: int = 5) -> tuple[int, int]:
    r = max(0, int(radius))
    return int(round(x)) + random.randint(-r, r), int(round(y)) + random.randint(-r, r)


def swipe_params(x1: int, y1: int, x2: int, y2: int, duration: int,
                 jitter_radius: int = 6) -> tuple[int, int, int, int, int]:
    """给滑动起点/终点/时长加微小随机抖动，避免每次手势像素级一致。"""
    jx = random.randint(-jitter_radius, jitter_radius)
    jy1 = random.randint(-12, 12)
    jy2 = random.randint(-12, 12)
    d = max(120, int(int(duration) * random.uniform(0.85, 1.3)))
    return int(x1) + jx, int(y1) + jy1, int(x2) + jx, int(y2) + jy2, d


def micro_break_if_due(visited: int) -> bool:
    """每访问几件后以一定概率短暂停顿（模拟真人看一会儿再继续），返回是否停顿。"""
    if visited <= 0:
        return False
    if random.random() < 0.18:
        pause(8, 20)
        return True
    return False
