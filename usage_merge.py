#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
用量累计的纯逻辑（不依赖任何三方库，方便单测与复用）
========================================================

背景：Render 免费实例没有持久盘，网关（wb2api）的 /panel/api/usage 计数
活在进程内存里，每次重部署/重启都从 0 重新数。

做法：
  * 「已结束的若干轮部署」的合计记为 frozen，存在云数据库（BaaS）里，
    由云端签到助手（Node）负责读写 —— 它本来就有云数据库依赖；
  * 网关当前的原始计数记为 raw；
  * 展示值 = frozen + raw。

本模块只放两件事：把两组计数相加（merge_totals），以及判定「是不是重启了」
（advance）。两边（Python 代理 / Node 助手）用同一套口径：

    raw.requests < last.requests  →  网关重启过，把 last 结算进 frozen，再把 last 换成 raw
    raw.requests >= last.requests →  没重启，只把 last 换成 raw

这样无论重启多少次，frozen 单调不减，展示值不会跳水。
"""

from __future__ import annotations


def _num(v) -> float:
    """把任意值安全转成数字；转不了就当 0。"""
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0


def numeric_keys(raw: dict) -> list:
    """只对数值字段做累计（字符串、布尔、数组原样保留）。"""
    if not isinstance(raw, dict):
        return []
    return [k for k, v in raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]


def merge_totals(frozen: dict, raw: dict) -> dict:
    """返回 frozen + raw（逐字段相加），raw 里的非数值字段保持原样。

    raw 为空的字段不凭空造出来；frozen 里有但 raw 里没有的字段直接抄过来，
    保证「接口这轮没返回的字段」也不会在展示时丢历史。
    """
    out = dict(raw or {})
    for k, v in (frozen or {}).items():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue
        if k in out and isinstance(out[k], (int, float)) and not isinstance(out[k], bool):
            s = out[k] + v
            # 整数就还整数，别把 requests 显示成 12.0
            out[k] = int(s) if float(s).is_integer() else s
        elif k not in out:
            out[k] = v
    return out


def advance(frozen: dict, last: dict, raw: dict) -> tuple:
    """推进一轮观测，返回 (frozen, last)。

    frozen: 已冻结的累计值（重启前那些轮次的总和）
    last:   上一次观测到的原始计数
    raw:    这一次观测到的原始计数
    """
    frozen = dict(frozen or {})
    last = dict(last or {})
    raw = dict(raw or {}) if isinstance(raw, dict) else {}

    restarted = _num(raw.get("requests")) < _num(last.get("requests"))
    if restarted:
        for k in numeric_keys(last):
            frozen[k] = _num(frozen.get(k)) + _num(last.get(k))
    return frozen, raw


def display_totals(frozen: dict, raw: dict) -> dict:
    """展示用合计（frozen + 当前 raw）。"""
    return merge_totals(frozen, raw)


if __name__ == "__main__":
    # 自测：连续两轮 + 一次重启
    f, l = {}, {}
    for raw in ({"requests": 10, "total_tokens": 100}, {"requests": 25, "total_tokens": 250}):
        f, l = advance(f, l, raw)
        print("run1", display_totals(f, raw))
    # 重启：raw 从 0 开始
    f, l = advance(f, l, {"requests": 3, "total_tokens": 30})
    print("after restart frozen=", f, "display=", display_totals(f, {"requests": 3, "total_tokens": 30}))
