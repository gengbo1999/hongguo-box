#!/usr/bin/env python3
"""统一日志器：一行一个事件，带本地时间戳和级别。

原来各模块都是裸 print(..., flush=True)：没有时间戳，分不出正常和异常，
kubectl logs 里也很难和上游报错拼时间线。这里集中成一个函数，
用 HG_LOG_LEVEL 控制级别（debug/info/warn/error，默认 info）。

单独成模块是为了让 catalog.py 这类被 app 引用的底层模块也能用，
又不会和 app.py 形成循环 import（容器里是扁平 /app/*.py，本地是包）。
"""
import os
import time

LOG_LEVEL = (os.environ.get("HG_LOG_LEVEL") or "info").strip().lower()
_LVL = {"debug": 10, "info": 20, "warn": 30, "error": 40}.get(LOG_LEVEL, 20)


def enabled(level="I"):
    return {"D": 10, "I": 20, "W": 30, "E": 40}.get(level, 20) >= _LVL


def log(msg, level="I"):
    if not enabled(level):
        return
    now = time.time()
    ts = time.strftime("%m-%d %H:%M:%S", time.localtime(now))
    print(f"{ts}.{int(now * 1000) % 1000:03d} [{level}] {msg}", flush=True)