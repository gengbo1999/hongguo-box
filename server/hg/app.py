#!/usr/bin/env python3
"""短剧盒子服务端。

一个进程同时干四件事:
1. 索引 + 目录: SQLite 里存全量剧集, 标签云/标签翻页/最新/随机/搜索/详情全在这里算,
   数据来自内置老索引 + 站点定时爬取(查询部分见 catalog.py)
2. 上游代理: /resolve 把客户端的签名请求转给常驻 unidbg 签名进程
3. 只做 API: 不代理媒体字节, 播放地址发给客户端自己拉
4. 健康检查: /healthz

只用标准库, 方便在 alpine 里跑。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
import subprocess
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import catalog
import douyin
import upstream
try:  # 容器内是扁平布局（/app/*.py），本地是包布局（server/hg/）
    from . import v5
except ImportError:  # pragma: no cover
    import v5

DB_PATH = os.environ.get("HG_DB", "/data/hongguo.db")
SEED_INDEX = os.environ.get("HG_SEED_INDEX", "/data/index.bin.z")
SITE = os.environ.get("HG_SITE", "https://hongguoduanju.com").rstrip("/")
ADMIN_TOKEN = os.environ.get("HG_ADMIN_TOKEN", "")
REFRESH_SEC = int(os.environ.get("HG_REFRESH_SEC", "0"))
CATEGORIES = [("real-drama", "真人剧"), ("comic-drama", "漫剧"),
              ("ai-drama", "AI剧"), ("comic", "漫画")]
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")

# ---------------------------------------------------------------- 日志
# 统一走 log(): 一行一个事件 + 本地时间戳 + 级别, kubectl logs 直接能读。
# 之前全是裸 print, 没有时间也分不出正常/异常；访问日志又被 log_message
# 直接 pass 掉, 所以"常态下什么都没打"。
try:  # 容器内扁平布局 / 本地包布局都能导入
    from .logutil import log, LOG_LEVEL
except ImportError:  # pragma: no cover
    from logutil import log, LOG_LEVEL


# 探针每几秒打一次 /healthz, 正常时不刷屏；非 2xx 一律照打。
ACCESS_QUIET_PATHS = ("/healthz", "/")
STAT_SEC = int(os.environ.get("HG_STAT_SEC", "300"))


class _Stats:
    """滚动窗口统计，定时打一行摘要；没请求时也能看出进程还活着。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.t0 = time.time()
        self.req = 0
        self.ok = 0
        self.bad = 0
        self.srv = 0
        self.nbytes = 0
        self.ms = 0.0
        self.slow = 0
        self.errors = {}

    def hit(self, code, nbytes, dt):
        with self.lock:
            self.req += 1
            self.nbytes += nbytes
            self.ms += dt * 1000
            if code < 400:
                self.ok += 1
            elif code < 500:
                self.bad += 1
            else:
                self.srv += 1
            if dt > 1.5:
                self.slow += 1

    def err(self, key):
        with self.lock:
            self.errors[key] = self.errors.get(key, 0) + 1

    def snapshot(self):
        with self.lock:
            d = {"sec": max(1, int(time.time() - self.t0)), "req": self.req,
                 "ok": self.ok, "bad": self.bad, "srv": self.srv,
                 "nbytes": self.nbytes,
                 "avg": (self.ms / self.req) if self.req else 0.0,
                 "slow": self.slow, "errors": dict(self.errors)}
            self.reset()
            return d


STAT = _Stats()


def _stat_loop():
    while True:
        time.sleep(STAT_SEC)
        s = STAT.snapshot()
        if s["req"] == 0 and not s["errors"]:
            log(f"[stat] 近 {s['sec']}s 无请求，进程存活，库存 {count_series()} 条")
            continue
        extra = ""
        if s["errors"]:
            extra = " 错误=" + " ".join(
                f"{k}×{v}" for k, v in sorted(s["errors"].items()))
        log(f"[stat] 近 {s['sec']}s 请求 {s['req']}（2xx {s['ok']} / 4xx {s['bad']}"
            f" / 5xx {s['srv']}） 平均 {s['avg']:.0f}ms 慢于 1.5s {s['slow']}"
            f" 下行 {s['nbytes'] / 1024:.0f}KB{extra}")


# RLock: /healthz 会在持锁区间里再调 conn(), 可重入才不会自锁
_db_lock = threading.RLock()
_local = threading.local()
_schema_ready = False


# ---------------------------------------------------------------- 数据库

def _new_conn():
    """建一条连接；schema 只在第一条上跑一次。"""
    global _schema_ready
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    with _db_lock:
        if not _schema_ready:
            c.execute("PRAGMA journal_mode=WAL")
            catalog.ensure_schema(c)
            _schema_ready = True
    # 写冲突时最多等 5s，不要立刻抛 "database is locked"
    c.execute("PRAGMA busy_timeout=5000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def conn():
    """每个线程一条连接。

    sqlite3 连接不是线程安全的。以前所有 handler 共用一个带
    check_same_thread=False 的全局连接，并发一高就抛
    `InterfaceError: bad parameter or other API misuse`（/api/search 里
    的 catalog.work_of 最容易中）。改成线程本地连接：WAL 下多读一写，
    写由 _db_lock + busy_timeout 兜住。
    """
    c = getattr(_local, "conn", None)
    if c is None:
        c = _new_conn()
        _local.conn = c
    return c


def db_meta(k, default=None):
    c = conn()
    c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    row = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def db_set_meta(k, v):
    c = conn()
    c.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
              (k, str(v)))
    c.commit()


# 取流结果落盘缓存。进程内 _JS_CACHE 只活 5 分钟且随 pod 重启清空，
# 冷启动一次 js_video_model 要 6-7 秒，而客户端 /resolve 超时 8 秒 ——
# 正好卡在边缘，于是同一集会出现「刚才能播、现在播不了」。落盘后
# 重启后的第一次取流也是毫秒级。
VM_TTL = 1500


def _vm_cache_get(vid):
    row = conn().execute("SELECT payload, updated FROM vm_cache WHERE vid=?",
                         (str(vid),)).fetchone()
    if not row or int(time.time()) - int(row["updated"] or 0) > VM_TTL:
        return None
    try:
        return json.loads(row["payload"])
    except ValueError:
        return None


def _vm_cache_put(vid, payload):
    try:
        with _db_lock:
            c = conn()
            c.execute(
                """INSERT INTO vm_cache(vid,payload,updated) VALUES(?,?,?)
                   ON CONFLICT(vid) DO UPDATE SET payload=excluded.payload,
                     updated=excluded.updated""",
                (str(vid), json.dumps(payload, ensure_ascii=False), int(time.time())))
            c.commit()
    except Exception as e:  # noqa: BLE001 缓存写失败不影响取流
        log(f"[cache] 写失败 {e!r}")


upstream.set_cache_hooks(_vm_cache_get, _vm_cache_put)


# 取流现场记录: 「客户端又只有 360p」这种报障, 服务端必须能看出是
# 上游空体 / 只给低档, 还是客户端压根没打到这里。只留最近 400 条。
_track_events = deque(maxlen=400)
_track_lock = threading.Lock()
_track_stats = {"n": 0, "ok": 0, "low": 0, "fail": 0}
_LOW_DEFS = {"360p", "480p"}


def record_track(handler, vid, ok, defs, best, diag, ms, err=None):
    ua = (handler.headers.get("User-Agent") or "")[:160]
    ev = {
        "t": int(time.time()),
        "vid": str(vid),
        "ok": bool(ok),
        "best": best,
        "defs": list(defs),
        "ms": int(ms),
        "err": err,
        # 只留诊断笔数, 免得把上游原始报错整段回出去
        "notes": (diag or {}).get("notes"),
        "ua": ua,
        "ip": handler.client_address[0] if handler.client_address else "",
    }
    with _track_lock:
        _track_events.append(ev)
        _track_stats["n"] += 1
        if ok:
            _track_stats["ok"] += 1
        if not ok:
            _track_stats["fail"] += 1
        if best in _LOW_DEFS:
            _track_stats["low"] += 1
    # 成功的常规请求已经在 [http] 里有一行, 这里只报异常/低档/慢请求,
    # 免得同一个 vid 一次请求打两行。
    slow = ev["ms"] > 2500
    if ok and best not in _LOW_DEFS and not slow:
        return
    src = (diag or {}).get("path") or "-"
    lvl = "I" if ok and not slow else "W"
    log(f"[tracks] vid={ev['vid']} best={best or '-'} 档位{len(defs)} "
        f"src={src} 耗时{ev['ms']}ms ip={ev['ip']} ua={ua[:32]!r}"
        + (f" err={err}" if err else "")
        + (f" notes={ev['notes']}" if ev["notes"] else ""), lvl)


def upsert_many(rows):
    """rows: (sid,title,cover,intro,eps,tags,vids,created)"""
    now = int(time.time())
    with _db_lock:
        c = conn()
        _upsert_rows(c, rows, now)
        c.commit()


def _upsert_rows(c, rows, now):
    c.executemany(
        """INSERT INTO series(sid,title,cover,intro,eps,tags,vids,created,updated)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(sid) DO UPDATE SET
             title=excluded.title,
             cover=CASE WHEN excluded.cover<>'' THEN excluded.cover ELSE series.cover END,
             intro=CASE WHEN excluded.intro<>'' THEN excluded.intro ELSE series.intro END,
             eps=CASE WHEN excluded.eps>0 THEN excluded.eps ELSE series.eps END,
             tags=CASE WHEN excluded.tags<>'' THEN excluded.tags ELSE series.tags END,
             vids=CASE WHEN excluded.vids<>'' THEN excluded.vids ELSE series.vids END,
             created=CASE WHEN excluded.created>0 THEN excluded.created ELSE series.created END,
             updated=excluded.updated""",
        [(r[0], r[1], r[2] or "", r[3] or "", r[4] or 0, r[5] or "", r[6] or "",
          r[7] or 0, now) for r in rows if r[0] and r[1]],
    )


def count_series():
    return conn().execute("SELECT COUNT(*) n FROM series").fetchone()["n"]


def rebuild_catalog_index():
    """标签倒排按需重建。用独立连接: 重建是长写事务, 别和请求线程共用一个连接。"""
    c = sqlite3.connect(DB_PATH, timeout=60)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        catalog.ensure_schema(c)
        return catalog.ensure_tag_index(c)
    finally:
        c.close()


# ------------------------------------------------------- 老索引导入(一次性)

def load_legacy_index(path):
    """解析客户端老版本的 index.bin.z, 产出 (sid,title,cover,eps,tags,created)。"""
    with open(path, "rb") as f:
        raw = f.read()
    if len(raw) < 8:
        raise ValueError("索引文件太短")
    size = struct.unpack_from("<Q", raw, 0)[0]
    # 体是 raw deflate(没有 zlib/gzip 头), 必须用 -15 解
    body = zlib.decompressobj(-15).decompress(raw[8:])
    if len(body) != size:
        raise ValueError(f"解压长度不符: {len(body)} != {size}")
    if body[:4] != b"DJIX":
        raise ValueError(f"magic 不对: {body[:4]!r}")
    off = 4
    version, count, tag_count = struct.unpack_from("<III", body, off)
    off += 12
    tags = []
    for _ in range(tag_count):
        n = struct.unpack_from("<H", body, off)[0]
        off += 2
        tags.append(body[off:off + n].decode("utf-8", "replace"))
        off += n
    off = (off + 7) & ~7
    title_off = struct.unpack_from(f"<{count + 1}I", body, off)
    off += 4 * (count + 1)
    blob_len = title_off[count]
    blob = body[off:off + blob_len]
    off += blob_len
    ids = struct.unpack_from(f"<{count}Q", body, off)
    off += 8 * count
    covers = body[off:off + 16 * count]
    off += 16 * count
    eps = struct.unpack_from(f"<{count}H", body, off)
    off += 2 * count
    tag_counts = body[off:off + count]
    off += count
    total_refs = sum(tag_counts)
    tag_refs = struct.unpack_from(f"<{total_refs}H", body, off) if total_refs else ()
    off += 2 * total_refs
    created = ()
    if version >= 2 and off + 4 * count <= len(body):
        created = struct.unpack_from(f"<{count}I", body, off)

    ref = 0
    for i in range(count):
        start, end = title_off[i], title_off[i + 1]
        title = blob[start:end].decode("utf-8", "replace")
        my = tag_counts[i]
        names = [tags[t] for t in tag_refs[ref:ref + my] if t < len(tags)]
        ref += my
        cov = covers[i * 16:(i + 1) * 16].hex()
        yield (str(ids[i]), title, cov, eps[i], ",".join(names),
               created[i] if i < len(created) else 0)


def seed_from_legacy():
    # 只有真的导入过才跳过。"none" 表示上次启动时种子还不存在,
    # 之后种子补进 PVC 时必须重新尝试, 否则空库会被一个 none 永久钉住。
    seeded = db_meta("seeded")
    if seeded and seeded != "none":
        return
    if not os.path.exists(SEED_INDEX):
        log(f"[seed] 没有内置索引 {SEED_INDEX}, 跳过")
        if not seeded:
            db_set_meta("seeded", "none")
        return
    t0 = time.time()
    batch = []
    n = 0
    for sid, title, cov, ep, tags, created in load_legacy_index(SEED_INDEX):
        batch.append((sid, title, cov, "", ep, tags, "", created))
        n += 1
        if len(batch) >= 5000:
            upsert_many(batch)
            batch.clear()
    if batch:
        upsert_many(batch)
    db_set_meta("seeded", f"{n}@{int(time.time())}")
    log(f"[seed] 载入 {n} 条, 用时 {time.time() - t0:.1f}s")


# ------------------------------------------------------------- 站点抓取

def http_text(url, timeout=20, data=None, headers=None):
    h = {"User-Agent": UA, "Accept": "text/html,application/json,*/*",
         "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def router_json(html):
    """从 SSR HTML 里抠出 _ROUTER_DATA 的 JSON(大括号配对, 跳过字符串)。"""
    i = html.find("_ROUTER_DATA")
    if i < 0:
        return None
    i = html.find("{", i)
    if i < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    start = i
    while i < len(html):
        c = html[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except ValueError:
                    return None
        i += 1
    return None


def _s(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    return ""


def _i(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def series_row(d):
    tags = d.get("tags")
    tag_names = [_s(t) for t in tags] if isinstance(tags, list) else []
    return (
        _s(d.get("series_id")),
        _s(d.get("series_name")) or _s(d.get("series_title")),
        catalog.cover_hash(_s(d.get("series_cover"))),
        _s(d.get("series_intro")),
        _i(d.get("episode_cnt")),
        ",".join([t for t in tag_names if t]),
        "",
        0,
    )


# 站内搜索接口固定 10 条/页, 这里只取第一页补进全库结果; 缓存 5 分钟,
# 避免用户每敲一个字都把请求打到站方。
_WEB_SEARCH_TTL = 300
_web_search_cache = {}
_web_search_lock = threading.Lock()


def search_row(vd):
    """站内搜索的 video_data -> series 行(和 series_row 同形)。"""
    tags = []
    cats = vd.get("category_list")
    if isinstance(cats, list):
        tags = [_s(x.get("name")) for x in cats
                if isinstance(x, dict) and _s(x.get("name"))]
    return (
        _s(vd.get("series_id")),
        _s(vd.get("series_title")),
        catalog.cover_hash(_s(vd.get("series_cover"))),
        _s(vd.get("series_intro")),
        _i(vd.get("episode_cnt")),
        ",".join(tags),
        "",
        _i(vd.get("create_time")),
    )


def search_json(row):
    """search_row 的 8 元组 -> 列表条目（series_json 只认 7 列）。"""
    return catalog.series_json(row[:6] + (row[7],))


def web_search(q, timeout=5):
    """调站方 /api/search/result/，返回 (rows, total)。失败时返回空, 不影响本地搜索。"""
    key = (q or "").strip()[:30]
    if not key:
        return [], 0
    now = time.time()
    with _web_search_lock:
        hit = _web_search_cache.get(key)
        if hit and now - hit[0] < _WEB_SEARCH_TTL:
            return hit[1], hit[2]
    url = f"{SITE}/api/search/result/?query={urllib.parse.quote(key)}"
    rows, total = [], 0
    try:
        raw = http_text(url, timeout=timeout, headers={
            "Referer": SITE + "/", "X-Xs-From-Web": "1"})
        j = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        log(f"[search] 站内搜索失败 {e!r}")
    else:
        total = _i(j.get("totalCount"))
        for item in (j.get("searchList") or []):
            if not isinstance(item, dict) or _i(item.get("doc_type")) != 23:
                continue
            vd = item.get("video_data")
            if not isinstance(vd, dict) or _i(vd.get("series_status")) != 1:
                continue
            row = search_row(vd)
            if row[0] and row[1]:
                rows.append(row)
    with _web_search_lock:
        _web_search_cache[key] = (now, rows, total)
    return rows, total


def crawl_category(slug, max_pages=8, budget=None):
    """按分类抓列表。返回新增/更新条数。"""
    total = 0
    dead = 0
    for page in range(1, max_pages + 1):
        url = f"{SITE}/category/{slug}" + (f"?page={page}" if page > 1 else "")
        try:
            j = router_json(http_text(url))
        except urllib.error.HTTPError as e:
            # 翻到分类末页站方回 404，是最常见的正常结束，别当故障刷日志。
            if e.code == 404:
                log(f"[crawl] {slug} 到第 {page} 页为止（404，共 {total} 条）", "D")
                break
            log(f"[crawl] {slug} p{page} 失败 {e!r}", "W")
            dead += 1
            if dead >= 2:
                break
            continue
        except Exception as e:  # noqa: BLE001
            log(f"[crawl] {slug} p{page} 失败 {e!r}", "W")
            dead += 1
            if dead >= 2:
                break
            continue
        if not j:
            dead += 1
            if dead >= 2:
                break
            continue
        ld = j.get("loaderData") or {}
        rows = []
        for v in ld.values():
            rec = v.get("recommendList") if isinstance(v, dict) else None
            if isinstance(rec, list) and rec:
                rows = [series_row(x) for x in rec if isinstance(x, dict)]
                break
        if not rows:
            break
        upsert_many(rows)
        total += len(rows)
        if budget and time.time() > budget:
            break
    return total


def crawl_home():
    try:
        j = router_json(http_text(SITE + "/"))
    except Exception as e:  # noqa: BLE001
        log(f"[crawl] 首页失败 {e!r}")
        return 0
    if not j:
        return 0
    page = (j.get("loaderData") or {}).get("page") or {}
    rows = []
    secs = page.get("homeSections") if isinstance(page, dict) else None
    for sec in (secs or []):
        for it in (sec.get("video_list") or []) if isinstance(sec, dict) else []:
            if isinstance(it, dict):
                rows.append(series_row(it))
    if rows:
        upsert_many(rows)
    return len(rows)


def refresh(budget_sec=120):
    t0 = time.time()
    budget = t0 + budget_sec
    n = crawl_home()
    for slug, _ in CATEGORIES:
        if time.time() > budget:
            break
        n += crawl_category(slug, max_pages=10, budget=budget)
    db_set_meta("refreshed", int(time.time()))
    db_set_meta("refresh_rows", n)
    log(f"[crawl] 本轮 {n} 条, 用时 {time.time() - t0:.1f}s, 库存 {count_series()}")
    try:
        rebuild_catalog_index()
    except Exception as e:  # noqa: BLE001
        log(f"[catalog] 标签倒排重建失败 {e!r}")
    try:
        rp = recheck_pending()
        if rp["promoted"] or rp["matched"]:
            rebuild_catalog_index()
    except Exception as e:  # noqa: BLE001
        log(f"[pending] 重判失败 {e!r}")
    return n


def recheck_pending(limit=2000):
    """把 dy_pending 里那些已经能判定归属的行处理掉。

    - 红果已经能按标题对上 -> 说明是同一部剧，直接丢弃（不再进池）
    - 红果最新入库时间已经越过这条的 created 仍对不上 -> 确认独有，转正入 series(source='dy')
    - 其余（比红果最新入库还新）-> 继续留观，只更新 checked

    由 refresh() 每轮末尾调用，所以 pending 与红果索引同步，不需要人工重跑。
    """
    c = conn()
    cutoff = int(c.execute("SELECT MAX(created) FROM series WHERE source='hg'").fetchone()[0] or 0)
    rows = c.execute("SELECT sid,title,real_name,eps,created,first_seen FROM dy_pending "
                     "ORDER BY created ASC LIMIT ?", (limit,)).fetchall()
    if not rows:
        return {"matched": 0, "promoted": 0, "stay": 0}

    existing = {catalog.norm_title(t) for (t,) in
                c.execute("SELECT title FROM series WHERE source='hg'") if t}
    now = int(time.time())
    matched, promoted, stay, promote_rows = [], [], [], []
    for r in rows:
        keys = {catalog.norm_title(r["title"]), catalog.norm_title(r["real_name"])}
        keys.discard("")
        if keys & existing:
            matched.append(r["sid"])
        elif int(r["created"] or 0) <= cutoff:
            # dy_pending.sid 由 ingest_douyin.py 写入时已带 "dy:" 前缀，
            # 这里再拼一次就会出现 dy:dy:...（详情页 404）。
            sid = str(r["sid"] or "")
            if not sid.startswith("dy:"):
                sid = "dy:" + sid
            promote_rows.append((sid, (r["title"] or "").strip(), "",
                                 "", "[]", "[]", int(r["eps"] or 0), int(r["created"] or 0),
                                 now, "dy"))
            promoted.append(r["sid"])
        else:
            stay.append(r["sid"])

    with c:
        if promote_rows:
            c.executemany(
                """INSERT INTO series(sid,title,cover,intro,tags,vids,eps,created,updated,source)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(sid) DO NOTHING""", promote_rows)
        gone = matched + promoted
        for i in range(0, len(gone), 500):
            chunk = gone[i:i + 500]
            c.execute("DELETE FROM dy_pending WHERE sid IN (%s)" % ",".join("?" * len(chunk)), chunk)
        if stay:
            for i in range(0, len(stay), 500):
                chunk = stay[i:i + 500]
                c.execute("UPDATE dy_pending SET checked=? WHERE sid IN (%s)"
                          % ",".join("?" * len(chunk)), [now] + chunk)
    if promoted:
        log(f"[pending] 转正 {len(promoted)} 条（红果已越过其 created 仍无此剧）")
    if matched:
        log(f"[pending] 丢弃 {len(matched)} 条（红果已收录同名剧）")
    return {"matched": len(matched), "promoted": len(promoted), "stay": len(stay)}


def refresh_loop():
    while True:
        time.sleep(REFRESH_SEC)
        try:
            refresh()
        except Exception as e:  # noqa: BLE001
            log(f"[crawl] 异常 {e!r}")


def _numeric_vids(vids):
    """只保留上游认的数字视频 id（v1_... 之类是站方 token，取流接口不认）。"""
    return [v for v in vids if isinstance(v, str) and re.fullmatch(r"[0-9]{8,24}", v)]


def fetch_detail(sid):
    """拉一部剧的元数据 + 每集数字 vid。

    站方详情页的 `vid_list` 从 2026-11 起换成了 `v1_...` 不透明 token，
    上游 `multi_video_model` 对它们只回空 data，表现为整部剧掉到公网 360p。
    这里优先用 `multi_video_detail` 按 series_id 换回数字 vid；站点详情只
    负责元数据与兜底（它仍能给 360p 公网源）。
    """
    sid = _s(sid)
    sd = None
    site_err = None
    try:
        j = router_json(http_text(f"{SITE}/detail?series_id={urllib.parse.quote(sid)}"))
        ld = (j or {}).get("loaderData") or {}
        dp = ld.get("detail_page") or {}
        sd = dp.get("seriesDetail") if isinstance(dp, dict) else None
        if not isinstance(sd, dict):
            sd = None
    except Exception as e:  # 红果对未知 sid 会回 500，别让它把请求线程打崩
        site_err = e
    site_vids = [_s(v) for v in ((sd or {}).get("vid_list") or []) if _s(v)]
    vids = _numeric_vids(site_vids)
    vd = {}
    up_err = None
    if not vids:
        try:
            fetched, vd = upstream.series_episodes(sid)
            vids = _numeric_vids(fetched)
        except Exception as e:  # noqa: BLE001 - 上游失败仍可用站点 token 回 360p
            up_err = e
    if site_err or up_err:
        # 下架剧是常态（站方 404 / 上游 101001），不是故障：并成一行 WARN。
        # 其它异常才把两边原文都带上，方便真的排障。
        text = f"{site_err or ''} {up_err or ''}"
        if "101001" in text or "404" in text or "Not Found" in text:
            log(f"[detail] {sid!r} 已下架或站方已删（404/101001），跳过", "W")
        else:
            log(f"[detail] {sid!r} 拉取失败 site={site_err!r} up={up_err!r}", "W")
    row = series_row(sd) if sd else None
    if row is None and isinstance(vd, dict) and vd:
        meta = dict(vd)
        meta["series_id"] = _s(vd.get("series_id")) or sid
        cats = vd.get("category_schema")
        if isinstance(cats, str):
            try:
                cats = json.loads(cats)
            except ValueError:
                cats = []
        meta["tags"] = [_s(x.get("name")) for x in cats if isinstance(x, dict)] if isinstance(cats, list) else []
        row = series_row(meta)
    if row is None:
        return None, []
    if not vids:
        vids = site_vids
    if vids:
        upsert_many([(row[0], row[1], row[2], row[3], row[4] or len(vids),
                      row[5], ",".join(vids), row[7])])
    return row, vids


# ---------------------------------------------------------------- HTTP

def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _clamp_int(values, default, lo, hi):
    try:
        v = int((values or [""])[0])
    except (TypeError, ValueError):
        v = default
    return max(lo, min(v, hi))


def _page(qs, default_limit=catalog.DEFAULT_LIMIT):
    return (_clamp_int(qs.get("offset"), 0, 0, 10 ** 9),
            _clamp_int(qs.get("limit"), default_limit, 1, catalog.MAX_LIMIT))


# ---------------------------------------------------------------- 档位过滤
#
# 红果的每一档都是 cenc-aes-ctr 加密（stsd=encv），同时下发 spade_a：
# 客户端会先整段下载，用 spade_a 派生 AES-128 内容密钥、按 senc 的 base_iv
# 逐样本 CTR 解密、再去掉 CENC 盒，交给 AVPlayer 的是明文 MP4。
# 所以「encrypt=true」本身不是丢弃理由 —— 2026-11-09 曾按它过滤，把 5 档
# 全剔光，服务端对每一集都回 encrypted，客户端只能退回只有 360p 的公网
# 明文源。真正播不了的是「加密但没给 spade_a」的档位，只有那种才该丢。

def _decryptable_track(t):
    """parse_tracks 产出的档位：加密档必须带 spadeA 才能在本机解密。"""
    return not t.get("encrypted") or bool(t.get("spadeA"))


def _decryptable_raw(item):
    """上游原始 video_list 条目：同上，看 encrypt_info.spade_a。"""
    enc = item.get("encrypt_info") if isinstance(item, dict) else None
    if not isinstance(enc, dict) or not enc.get("encrypt"):
        return True
    return bool(enc.get("spade_a"))


# ---------------------------------------------------------------- 抖音路由

def _dy_vid(vid):
    """这个 vid 是不是抖音剧集(已缓存过)。"""
    row = conn().execute("SELECT 1 FROM dy_ep WHERE vid=? LIMIT 1", (vid,)).fetchone()
    return bool(row)


def _dy_sid_of(vid):
    row = conn().execute("SELECT sid FROM dy_ep WHERE vid=? LIMIT 1", (vid,)).fetchone()
    return row["sid"] if row else ""


def _dy_url_rank(url):
    """抖音 CDN 链接可用性排序：weba 域免 Referer，-web 域必须带 Referer。"""
    url = url or ""
    host = url.split("/")[2] if "//" in url else ""
    if "weba" in host:
        return 0
    if host == "www.douyin.com":
        return 9
    return 1


def _dy_probe_size(url, timeout=6):
    """Range 拉 mp4 头部解析 tkhd，返回真实 (w, h)；失败返回 (0, 0)。

    抖音 `video.play` 是"默认清晰度"，和 `video.bit_rate` 的档位不一定对应，
    顶层 width/height 又是竖屏最大尺寸，直接拿来标档位会虚标（实测 play 是
    720x1280 却被标成 1080p）。这里实测一次，按真实分辨率入档。
    """
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ("AppleCoreMedia/1.0 (iPhone; U; CPU OS 18_0 like Mac OS X)"),
            "Range": "bytes=0-600000",
            "Accept-Encoding": "identity",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            buf = r.read(600000)
    except Exception:
        return 0, 0
    best = (0, 0)
    i = buf.find(b"tkhd")
    while i != -1:
        box = i - 4  # tkhd 前 4 字节是 box size
        if box >= 0 and box + 92 <= len(buf):
            w, h = struct.unpack(">II", buf[box + 84:box + 92])
            w, h = w >> 16, h >> 16
            if 0 < w <= 8192 and 0 < h <= 8192 and w * h > best[0] * best[1]:
                best = (w, h)
        i = buf.find(b"tkhd", i + 4)
    return best


def _dy_plays(video, probe=True):
    """把一个抖音 video 对象摊平成 [{url,h,w,br,gear}]，按分辨率降序去重。

    注意抖音同一档位会给多条 CDN 链接：`*-weba.douyinvod.com` **不带 Referer 也能拉**
    （AVPlayer 直连靠这种），`*-web.douyinvod.com` 必须带 Referer，`www.douyin.com`
    是个 302 跳板。所以这里按 (分辨率, host 优先级) 排，weba 永远排在前面。
    """
    out, seen = [], set()
    w0, h0 = int(video.get("width") or 0), int(video.get("height") or 0)
    short0 = min(w0, h0)

    def rank(url):
        host = url.split("/")[2] if "//" in url else ""
        if "weba" in host:
            return 0
        if host == "www.douyin.com":
            return 9  # 302 跳板，别用
        return 1

    def add(url, w, h, br, gear, fallback=True):
        if not url or url in seen or rank(url) >= 9:
            return
        seen.add(url)
        # fallback=False 用于未探测的 play 档：宁可留 0（播放时补探），
        # 也不能拿顶层 width/height 冒充分辨率（那正是之前 720p 被标成 1080p 的原因）
        ww = int(w or (w0 if fallback else 0))
        hh = int(h or (h0 if fallback else 0))
        out.append({"url": url, "w": ww, "h": hh,
                    "short": min(ww, hh) if ww and hh else 0,
                    "br": int(br or 0), "gear": gear or "", "rank": rank(url)})

    # `play`/`play_h264` 是默认清晰度，档位标签必须实测（见 _dy_probe_size）；
    # 探不到尺寸时才在完全没有 bit_rate 档位的情况下按顶层尺寸兜底。
    gears = video.get("bit_rate") or []
    probed = (0, 0)
    for key, gear_name in (("play", "default"), ("play_h264", "h264")):
        for u in video.get(key) or []:
            if probe and not probed[0]:
                pw, ph = _dy_probe_size(u)
                if pw and ph:
                    probed = (pw, ph)
            add(u, probed[0], probed[1], 0, gear_name, fallback=bool(probe))
    for b in gears:
        for u in b.get("urls") or []:
            add(u, b.get("w") or w0, b.get("h") or h0, b.get("bit_rate"),
                b.get("gear"))
    # -web 域不带 Referer 会 403（AVPlayer 不发 Referer）：只要有 weba 就只留 weba
    if any(t["rank"] == 0 for t in out):
        out = [t for t in out if t["rank"] == 0]
    out.sort(key=lambda t: (-(t["short"] or 0), t["rank"]))
    return out


def _dy_track_list(ep):
    """douyin 剧集 -> 和 upstream 同形的档位列表。"""
    v = ep.get("video") or {}
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    out, seen = [], set()

    def add(url, hh, br, gear):
        if not url or url in seen:
            return
        seen.add(url)
        out.append({"definition": f"{hh}p" if hh else (gear or ""),
                    "width": w, "height": int(hh or 0), "size": 0,
                    "codec": "h264", "url": url,
                    "bit_rate": int(br or 0), "gear": gear or ""})

    for u in v.get("play") or []:
        add(u, h, 0, "default")
    for b in v.get("bit_rate") or []:
        for u in b.get("urls") or []:
            add(u, b.get("h") or 0, b.get("bit_rate") or 0, b.get("gear") or "")
    out.sort(key=lambda t: -(t["height"] or 0))
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hongguo/1.0"

    def log_message(self, fmt, *args):  # 访问日志统一走 _access()
        pass

    def log_error(self, fmt, *args):
        log("[http] 连接异常 " + (fmt % args), "W")

    def finish(self):
        # 连接线程结束时把它那条 sqlite 连接关掉。不关的话短连接（探针、curl）
        # 每条都留一个句柄，靠 GC 回收不可靠，实测 60 条短连接后 /proc/1/fd
        # 里还挂着 37 个 .db 句柄，跑久了会顶到 ulimit。
        c = getattr(_local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
            _local.conn = None
        super().finish()

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = jdump(body)
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._access(code, len(body))

    def _access(self, code, nbytes):
        """一条一行访问日志。健康检查成功时不打，失败照打。"""
        t0 = getattr(self, "_t0", None)
        if t0 is None:  # 极端情况下还没进 do_*，退化成不计时长
            t0 = time.time()
        dt = time.time() - t0
        STAT.hit(code, nbytes, dt)
        path = self.path or "/"
        base = urllib.parse.urlparse(path).path.rstrip("/") or "/"
        if code >= 400:
            STAT.err(f"{code} {base}")
        if code < 400 and base in ACCESS_QUIET_PATHS:
            return
        short = path if len(path) <= 96 else path[:93] + "..."
        ua = (self.headers.get("User-Agent") or "-")[:32]
        lvl = "I" if code < 400 else ("W" if code < 500 else "E")
        log(f"[http] {self.command} {short} {code} {dt * 1000:.0f}ms "
            f"{nbytes / 1024:.1f}KB ua={ua!r}"
            + (f" 备注={self._note}" if getattr(self, "_note", "") else ""), lvl)

    def _json_body(self):
        n = int(self.headers.get("content-length") or 0)
        if n <= 0 or n > 4 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except ValueError:
            return {}

    # -------------------------------------------------------- GET
    def do_GET(self):
        self._t0 = time.time()
        self._note = ""
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        p = u.path.rstrip("/") or "/"

        if p == "/api/diag/tracks":
            lim = _clamp_int(qs.get("limit"), 50, 1, 400)
            with _track_lock:
                items = list(_track_events)[-lim:][::-1]
                stats = dict(_track_stats)
            return self._send(200, {"ok": True, "stats": stats, "items": items})

        if p in ("/healthz", "/"):
            # 多个探针/客户端会同时打这里, 全局只有一个 _conn, 不加锁会撞出
            # sqlite3.InterfaceError: bad parameter or other API misuse
            with _db_lock:
                body = {
                    "ok": True, "service": "hongguo-box", "version": "1.0.0",
                    "series": count_series(), "tags": catalog.tag_count(conn()),
                    "seeded": db_meta("seeded"), "refreshed": db_meta("refreshed"),
                    "catalog_index_at": db_meta("tag_index_at"),
                }
            body["signer"] = upstream.signer_available()
            # 取流的关键是 metasec: 旧 signer( unidbg/JS ) 对 7.4.3.32 上游
            # 一律 200+0, 看 metasec 状态才知道 /api/tracks 会不会掉 360p。
            try:
                body["metasec"] = upstream.metasec_status()
            except Exception as e:  # noqa: BLE001 - 诊断接口不能因此 500
                body["metasec"] = {"error": repr(e)[:120]}
            return self._send(200, body)

        if p == "/api/nav":
            return self._send(200, {"ok": True, "categories": [
                {"slug": s, "name": n} for s, n in CATEGORIES]})

        if p == "/api/search":
            q = (qs.get("q") or [""])[0].strip()
            off, lim = _page(qs, default_limit=30)
            r = catalog.search(conn(), q, offset=off, limit=lim)
            if q and off == 0:
                web_rows, web_total = web_search(q)  # noqa: F841 (total 不再采用)
                if web_rows:
                    # 先落库，后续同一关键词就能直接走本地；详情调用会补齐 vids。
                    # 落库失败只影响下次的命中率，不能把这次搜索整个搞挂。
                    try:
                        upsert_many(web_rows)
                    except sqlite3.Error as e:  # noqa: BLE001
                        log(f"[search] 落库失败 {e!r}")
                    items, ids = [], set()
                    # 站方结果按相关度排过序，先放进来；本地命中再去重合并。
                    web_items = []
                    for x in web_rows:
                        it = search_json(x)
                        # 站方结果可能正是某个多来源作品的成员行，归一到作品 id，
                        # 否则同一部剧会以两个 id 各出现一次。
                        wid = catalog.work_of(conn(), it["id"])
                        if wid:
                            it["id"] = wid
                        web_items.append(it)
                    for it in web_items + r["items"]:
                        if it["id"] not in ids:
                            ids.add(it["id"])
                            items.append(it)
                    # 精确标题 > 前缀 > 包含，同级按更新时间倒序。
                    def _rank(it):
                        t = it.get("title") or ""
                        if t == q:
                            return 0
                        if t.startswith(q):
                            return 1
                        return 2 if q in t else 3
                    items.sort(key=lambda it: (_rank(it), -(it.get("created") or 0)))
                    r["items"] = items[:lim]
                    # 站方 totalCount 远大于我们真正存下的量，不能拿来当「全库命中」；
                    # 只信本地计数与本次实际能给出的条数，避免「命中几千、只显示几十」。
                    r["total"] = max(r["total"], len(items))
                    r["next"] = off + len(r["items"])
            return self._send(200, {"ok": True, **r})

        if p == "/api/detail":
            sid = (qs.get("sid") or [""])[0].strip()
            if not sid:
                return self._send(400, {"ok": False, "error": "missing_sid"})
            # sid 既可能是作品 id(wid)，也可能是某个来源的 id。以作品为单位
            # 返回：series.id=wid，series.sources=全部来源；剧集则取用户点开
            # 的那个来源（换源时客户端传成员 sid），缺省取优先级最高的红果。
            wid = catalog.work_of(conn(), sid)
            if not wid:
                if douyin.is_dy(sid):
                    return self._douyin_detail(sid)
                row, vids = self._hg_episodes(sid)
                if not row:
                    return self._send(404, {"ok": False, "error": "not_found"})
                series = catalog.series_json(row)
                series["eps"] = series["eps"] or len(vids)
                return self._send(200, {"ok": True, "series": series,
                                        "episodes": [{"index": i + 1, "vid": v}
                                                     for i, v in enumerate(vids)]})
            c = conn()
            wrow = c.execute(
                "SELECT wid,title,cover,intro,eps,tags,created,nsrc"
                " FROM work WHERE wid=?", (wid,)).fetchone()
            sources = catalog.sources_of(c, [wid]).get(wid) or []
            if not wrow or not sources:
                return self._send(404, {"ok": False, "error": "not_found"})
            target = next((x for x in sources if x["sid"] == sid), sources[0])
            series = catalog.work_json(wrow, sources)
            # 徽标/来源名按用户当前点开的来源显示，而不是永远显示红果
            series["source"] = target["source"]
            if target["source"] == "dy":
                try:
                    _row, eps = self._douyin_load(target["sid"])
                except Exception as e:
                    return self._send(502, {"ok": False, "error": "douyin_detail",
                                            "detail": str(e)[:200]})
                if not eps:
                    return self._send(404, {"ok": False, "error": "no_episodes"})
                series["eps"] = series["eps"] or len(eps)
                return self._send(200, {
                    "ok": True, "series": series,
                    "episodes": [{"index": e["ep"], "vid": e["vid"]} for e in eps]})
            row, vids = self._hg_episodes(target["sid"])
            if not row:
                return self._send(404, {"ok": False, "error": "not_found"})
            series["eps"] = series["eps"] or len(vids)
            return self._send(200, {"ok": True, "series": series,
                                    "episodes": [{"index": i + 1, "vid": v}
                                                 for i, v in enumerate(vids)]})

        if p == "/api/tracks":
            vid = (qs.get("vid") or [""])[0].strip()
            if not re.fullmatch(r"[0-9]{8,24}", vid or ""):
                return self._send(400, {"ok": False, "error": "bad_vid"})
            if douyin.is_dy((qs.get("sid") or [""])[0].strip()) or _dy_vid(vid):
                return self._douyin_tracks(vid)
            # 客户端探路用: 明确只要抖音档位时, 未缓存就立刻返回, 不去打红果上游
            if (qs.get("dy") or [""])[0] == "1":
                return self._send(200, {"ok": False, "error": "not_dy",
                                        "tracks": []})
            t0 = time.time()
            try:
                tracks, diag = upstream.resolve_tracks(vid)
            except upstream.UpstreamError as e:
                record_track(self, vid, False, [], None, None,
                             (time.time() - t0) * 1000, err=e.code)
                return self._send(502, {"ok": False, "error": e.code, "detail": e.detail})
            # 只有「加密且没给 spade_a」的档位才真的解不了；红果正常下发的
            # cenc-aes-ctr 档都带 spade_a，客户端会自己解密（见 _decryptable_track）。
            clear = [t for t in tracks if _decryptable_track(t)]
            if tracks and not clear:
                diag.setdefault("notes", []).append("encrypted: no spade_a key")
                record_track(self, vid, False,
                             [t.get("definition") for t in tracks], None, diag,
                             (time.time() - t0) * 1000, err="encrypted")
                return self._send(200, {"ok": False, "error": "encrypted",
                                        "best": None, "tracks": [], "diag": diag})
            tracks = clear
            best = upstream.pick_best(tracks)
            self._note = (f"vid={vid} {len(tracks)}档 "
                          f"best={(best or {}).get('definition') or '-'} "
                          f"src={(diag or {}).get('path') or '-'}")
            record_track(self, vid, bool(best),
                         [t.get("definition") for t in tracks],
                         (best or {}).get("definition"), diag,
                         (time.time() - t0) * 1000)
            return self._send(200, {"ok": bool(best), "best": best,
                                    "tracks": tracks, "diag": diag})

        # ---- 客户端直连: 服务端只签名/解析，HTTP 请求由 App 用自己的网络发
        # 上游按出口 IP 段拦截机房流量（同一签名在家宽/手机网络能拿到数据），
        # 所以把「签名」和「发送」拆开：App 用 /api/playback/sign 拿签名请求，
        # 自己 POST 给上游，再把原始响应 body 交给 /api/playback/parse 解析成档位。
        if p == "/api/playback/sign":
            vid = (qs.get("vid") or [""])[0].strip()
            if not re.fullmatch(r"[0-9]{8,24}", vid or ""):
                return self._send(400, {"ok": False, "error": "bad_vid"})
            try:
                req = v5.signed_request(vid)
            except v5.V5Error as e:
                return self._send(502, {"ok": False, "error": e.code,
                                        "detail": (e.detail or "")[:200]})
            return self._send(200, {"ok": True, **req})

        # ---- 目录层: 客户端原本读内置 index.bin.z, 现在全部走这里
        if p == "/api/tags":
            lim = _clamp_int(qs.get("limit"), catalog.TAG_BUCKETS_MAX,
                             1, catalog.TAG_BUCKETS_MAX)
            items = catalog.tag_buckets(conn(), lim)
            return self._send(200, {"ok": True, "count": len(items), "items": items})

        if p == "/api/tag":
            tag = (qs.get("tag") or [""])[0].strip()
            if not tag:
                return self._send(400, {"ok": False, "error": "tag_required"})
            off, lim = _page(qs)
            r = catalog.tag_page(conn(), tag, offset=off, limit=lim)
            return self._send(200, {"ok": True, **r})

        if p == "/api/newest":
            off, lim = _page(qs)
            r = catalog.newest(conn(), offset=off, limit=lim)
            return self._send(200, {"ok": True, **r})

        if p == "/api/random":
            lim = _clamp_int(qs.get("limit"), 20, 1, catalog.MAX_LIMIT)
            skip = [x for x in (qs.get("exclude") or [""])[0].split(",") if x]
            return self._send(200, {"ok": True,
                                    "items": catalog.random_series(conn(), lim, skip)})

        if p == "/api/series":
            ids = [x for x in (qs.get("ids") or [""])[0].split(",") if x.strip()]
            if not ids:
                return self._send(400, {"ok": False, "error": "ids_required"})
            if len(ids) > 200:
                return self._send(400, {"ok": False, "error": "too_many_ids"})
            return self._send(200, {"ok": True, "items": catalog.by_ids(conn(), ids)})

        return self._send(404, {"ok": False, "error": "not_found"})

    # ------------------------------------------------ 抖音(第二路上游)

    def _hg_episodes(self, sid):
        """红果单来源的剧集列表；vids 为空时现拉一次站方详情。"""
        sql = ("SELECT sid,title,cover,intro,eps,tags,created,vids"
               " FROM series WHERE sid=?")
        row = conn().execute(sql, (sid,)).fetchone()
        vids = [v for v in (row[7] or "").split(",") if v] if row else []
        # 老缓存可能是站方的 v1_ token：上游取流接口不认，必须换回数字 vid。
        stale = bool(vids) and not all(re.fullmatch(r"[0-9]{8,24}", v) for v in vids)
        if not vids or stale:
            d, fetched = fetch_detail(sid)
            if d:
                # fetch_detail 会 upsert（包括已有行但 vids 为空的情况），
                # 这里必须重新查，否则 row[7] 的空串会把刚拿到的 vids 覆盖掉。
                row = conn().execute(sql, (sid,)).fetchone()
                vids = ([v for v in (row[7] or "").split(",") if v]
                        if row else fetched)
        return row, vids

    def _douyin_fetch_eps(self, sid):
        """拉整部剧集并写 dy_ep 缓存, 返回缓存行。"""
        eps = douyin.episodes(sid)
        now = int(time.time())
        # 这里不探分辨率（每集一条 0.6MB Range，100 集要 60MB）：
        # play 兜底档的宽高留到真正播放该集时在 _douyin_tracks 里补探。
        plays = [_dy_plays(e.get("video") or {}, probe=False) for e in eps]
        rows = [(e["vid"], sid, e["ep"],
                 (e.get("video") or {}).get("duration_ms") or 0,
                 (e.get("video") or {}).get("width") or 0,
                 (e.get("video") or {}).get("height") or 0,
                 (e.get("video") or {}).get("cover") or "",
                 json.dumps(plays[i], ensure_ascii=False),
                 now) for i, e in enumerate(eps)]
        with _db_lock:
            c = conn()
            c.executemany(
                """INSERT INTO dy_ep(vid,sid,ep,duration_ms,width,height,cover,plays,updated)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(vid) DO UPDATE SET ep=excluded.ep,
                     duration_ms=excluded.duration_ms, width=excluded.width,
                     height=excluded.height, cover=excluded.cover,
                     plays=excluded.plays, updated=excluded.updated""", rows)
            c.commit()
            return [dict(r) for r in c.execute(
                "SELECT vid,ep,duration_ms,width,height,cover,plays FROM dy_ep"
                " WHERE sid=? ORDER BY ep", (sid,))]

    def _douyin_load(self, sid):
        """拉抖音详情并写库；返回 (series_row, episodes)。空列表表示剧下架。"""
        d = douyin.detail(sid)
        pub = "dy:" + d["sid"]
        now = int(time.time())
        title = d["name"] or d["real_name"]
        with _db_lock:
            c = conn()
            c.execute(
                """INSERT INTO series(sid,title,cover,intro,eps,tags,vids,created,updated,source,norm)
                   VALUES(?,?,?,?,?,?,?,?,?,'dy',?)
                   ON CONFLICT(sid) DO UPDATE SET title=excluded.title,
                     cover=excluded.cover, intro=excluded.intro, eps=excluded.eps,
                     tags=excluded.tags, created=excluded.created,
                     updated=excluded.updated, source='dy', norm=excluded.norm""",
                (pub, title, d["cover"], d["desc"], d["eps"], ",".join(d["tags"]),
                 "", d["created"], now, catalog.norm_title(title)))
            c.commit()
            eps = [dict(r) for r in c.execute(
                "SELECT vid,ep FROM dy_ep WHERE sid=? ORDER BY ep", (pub,))]
        if not eps:
            try:
                eps = self._douyin_fetch_eps(pub)
            except Exception as e:
                raise RuntimeError(str(e)[:200])
        row = conn().execute(
            "SELECT sid,title,cover,intro,eps,tags,created,source FROM series WHERE sid=?",
            (pub,)).fetchone()
        return row, eps

    def _douyin_detail(self, sid):
        """抖音独有作品（还没进 work 视图）的旧路径。"""
        try:
            row, eps = self._douyin_load(sid)
        except Exception as e:
            return self._send(502, {"ok": False, "error": "douyin_detail",
                                    "detail": str(e)[:200]})
        if not eps:
            # 剧下架/需要登录时抖音返回空列表：明确告诉客户端，别给空壳 200
            return self._send(404, {"ok": False, "error": "no_episodes"})
        return self._send(200, {"ok": True, "series": catalog.series_json(row),
                                "episodes": [{"index": e["ep"], "vid": e["vid"]}
                                             for e in eps]})

    def _douyin_tracks(self, vid):
        now = int(time.time())
        row = conn().execute(
            "SELECT sid,plays,width,height,updated FROM dy_ep WHERE vid=?", (vid,)).fetchone()
        sid = row["sid"] if row else ""
        if not sid:
            return self._send(404, {"ok": False, "error": "not_found"})
        try:
            cached = json.loads(row["plays"] or "[]") if row["plays"] else []
            # 脏数据只认两种：没有 weba 链接（带 -web 的会 403）、或带 rank≠0 的旧记录。
            # play 兜底档的 w/h 允许为 0 —— 那是留给播放时按集补探的，不算脏。
            fresh = bool(cached) \
                and any("weba" in (t.get("url") or "") for t in cached) \
                and all(int(t.get("rank") or 0) == 0 for t in cached)
            if fresh and now - (row["updated"] or 0) > 600:
                # 过期但还有可用缓存：先回旧档位，后台刷新，别让客户端等 15s
                threading.Thread(target=self._douyin_fetch_eps, args=(sid,),
                                 daemon=True).start()
                eps = [{"vid": vid, "width": row["width"], "height": row["height"],
                        "plays": row["plays"]}]
            elif fresh:
                eps = [{"vid": vid, "width": row["width"], "height": row["height"],
                        "plays": row["plays"]}]
            else:
                eps = self._douyin_fetch_eps(sid)
        except Exception as e:
            return self._send(502, {"ok": False, "error": "douyin_episodes",
                                    "detail": str(e)[:200]})
        ep = next((e for e in eps if e["vid"] == vid), None)
        if not ep:
            return self._send(404, {"ok": False, "error": "not_found"})
        plays = json.loads(ep["plays"] or "[]")
        # 缓存里 play 兜底档的宽高没探过（拉目录时不探，省流量）——只在真正播这一集时补探
        blind = [t for t in plays if int(t.get("short") or 0) <= 0][:4]
        if blind:
            with ThreadPoolExecutor(max_workers=4) as pool:
                dims = list(pool.map(lambda t: _dy_probe_size(t.get("url") or ""), blind))
            for t, (pw, ph) in zip(blind, dims):
                if pw and ph:
                    t["w"], t["h"] = pw, ph
                    t["short"] = min(pw, ph)
        plays.sort(key=lambda t: (-(int(t.get("short") or 0)),
                                  int(t.get("rank") or 0)))
        tracks, seen = [], set()
        for t in plays:
            url = t.get("url") or ""
            if not url or url in seen:
                continue
            seen.add(url)
            short = int(t.get("short") or min(int(t.get("w") or 0),
                                              int(t.get("h") or 0)))
            tracks.append({"definition": (f"{short}p" if short else "default"),
                           "url": url,
                           "width": int(t.get("w") or 0),
                           "height": int(t.get("h") or 0),
                           "size": 0,
                           "bit_rate": int(t.get("br") or 0),
                           "codec": "h264"})
        # 同一档位只留一条：优先 weba(免 Referer)，其次码率高
        best = {}
        for t in tracks:
            cur = best.get(t["definition"])
            if cur is None or _dy_url_rank(t["url"]) < _dy_url_rank(cur["url"]) or (
                    _dy_url_rank(t["url"]) == _dy_url_rank(cur["url"])
                    and (t["bit_rate"] or 0) > (cur["bit_rate"] or 0)):
                best[t["definition"]] = t
        order = {"1080p": 0, "720p": 1, "576p": 2, "540p": 3, "480p": 4,
                 "360p": 5, "default": 9}
        tracks = sorted(best.values(), key=lambda t: order.get(t["definition"], 6))
        best = tracks[0] if tracks else None
        return self._send(200, {"ok": bool(best), "best": best, "tracks": tracks,
                                "diag": {"path": "douyin", "notes": []}})

    # ------------------------------------------------------- POST
    def do_POST(self):
        self._t0 = time.time()
        self._note = ""
        u = urllib.parse.urlparse(self.path)
        p = u.path.rstrip("/")
        body = self._json_body()

        if p == "/resolve":
            return self._resolve(body)

        if p == "/api/playback/parse":
            if not isinstance(body, dict):
                return self._send(400, {"ok": False, "error": "bad_body"})
            vid = str(body.get("vid") or "")
            raw = body.get("raw")
            if not isinstance(raw, dict):
                return self._send(400, {"ok": False, "error": "bad_raw"})
            tracks = upstream.parse_tracks(raw)
            clear = [t for t in tracks if _decryptable_track(t)]
            best = upstream.pick_best(clear)
            if tracks and not clear:
                return self._send(200, {"ok": False, "error": "encrypted",
                                        "best": None, "tracks": []})
            return self._send(200, {"ok": bool(best), "best": best,
                                    "tracks": clear,
                                    "diag": {"notes": [f"client-fetch vid={vid} n={len(clear)}"]}})

        if p == "/api/refresh":
            if ADMIN_TOKEN and body.get("token") != ADMIN_TOKEN:
                return self._send(403, {"ok": False, "error": "forbidden"})
            n = refresh(int(body.get("budget") or 120))
            return self._send(200, {"ok": True, "rows": n, "series": count_series()})

        return self._send(404, {"ok": False, "error": "not_found"})

    # ---------------------------------------------------- 上游代理
    @staticmethod
    def _wanted_vids(payload):
        """尽力从上游请求体/查询串里取出本次查询的 vid。"""
        ids = []
        if not isinstance(payload, dict):
            return ids
        for key in ("video_id", "vid"):
            v = payload.get(key)
            if isinstance(v, (str, int)) and str(v):
                ids.append(str(v))
        m = payload.get("mixed_video_id_map")
        if isinstance(m, dict):
            for lst in m.values():
                if isinstance(lst, list):
                    ids.extend(str(x) for x in lst if x)
        return ids

    @staticmethod
    def _as_video_model(v):
        """video_model 可能是 dict, 也可能是 JSON 字符串; 统一成 dict。"""
        if isinstance(v, dict):
            return v
        if isinstance(v, str) and v.lstrip().startswith("{"):
            try:
                d = json.loads(v)
            except ValueError:
                return None
            return d if isinstance(d, dict) else None
        return None

    def _find_video_model(self, obj, prefer, depth=0):
        if depth > 3 or not isinstance(obj, dict):
            return None
        hit = self._as_video_model(obj.get("video_model"))
        if hit is not None:
            return hit
        children = {k: v for k, v in obj.items() if isinstance(v, dict)}
        for vid in prefer:  # 先按请求里点名的 vid 找
            if vid in children:
                hit = self._find_video_model(children[vid], prefer, depth + 1)
                if hit is not None:
                    return hit
        for v in children.values():
            hit = self._find_video_model(v, prefer, depth + 1)
            if hit is not None:
                return hit
        return None

    def _normalize_video_model(self, got, payload=None):
        """把上游埋在 `data.<vid>.video_model` 里的内容提到顶层。

        客户端 RemoteResolver.parseTracks 只认顶层 video_model(dict) 或
        video_list(list); 而上游 multi_video_model 把它们编码成 JSON 字符串
        塞在 `data.<vid>.video_model` 里, 导致网关路径解析不到任何档位。
        这里只做加法: 原有字段一律不动, 额外补 video_model / video_list。
        """
        if not isinstance(got, dict):
            return got
        if isinstance(got.get("video_model"), dict) or isinstance(got.get("video_list"), list):
            return got  # 已经是客户端能吃的形状
        model = self._find_video_model(got, self._wanted_vids(payload))
        if model is None:
            return got
        out = dict(got)
        vl = model.get("video_list")
        vl = vl if isinstance(vl, list) else []
        # 同 /api/tracks：加密但带 spade_a 的档位客户端能解，不能剔。
        clear = [x for x in vl if _decryptable_raw(x)]
        base = dict(model)
        base["video_list"] = clear
        out["video_model"] = base
        out["video_list"] = clear
        if vl and not clear:
            out["drm_blocked"] = True
        return out

    def _resolve(self, body):
        """兼容客户端 RemoteResolver: 客户端给 host/path/method/body, 服务端签名后转发。"""
        host = str(body.get("host") or "").strip().rstrip("/")
        path = str(body.get("path") or "").strip()
        want = (host, path)
        allow = os.environ.get("HG_ALLOW_HOSTS", "api5-normal-sinfonlineb.fqnovel.com,"
                                                  "api5-normal-sinfonlinec.fqnovel.com,"
                                                  "api5-normal-sinfonlinea.fqnovel.com")
        allowed = {h.strip() for h in allow.split(",") if h.strip()}
        u = urllib.parse.urlparse(host)
        if u.scheme not in ("http", "https") or u.hostname not in allowed:
            return self._send(403, {"ok": False, "error": "host_not_allowed", "got": want})
        if not path.startswith("/"):
            return self._send(400, {"ok": False, "error": "bad_path"})

        query = body.get("query") if isinstance(body.get("query"), dict) else {}
        payload = body.get("body")

        # 取流接口优先走 7.4.3.32 MetaSec（红果 APK 7.4.3.32 的 field13 签名 +
        # 已注册身份）；上游 11-17 起旧的 JS/unidbg 签名一律 200+0。其余接口保持原样。
        if path.startswith(("/novel/player/multi_video_model/",
                            "/novel/player/video_model/")):
            vids = self._wanted_vids(payload)
            if vids:
                try:
                    got = upstream.video_model_best(vids[0])
                    got = self._normalize_video_model(got, payload)
                    if got.get("drm_blocked"):
                        return self._send(200, {"ok": False, "error": "encrypted",
                                                "detail": "该集为加密片源，无法播放",
                                                "data": got})
                    return self._send(200, {"ok": True, "data": got})
                except upstream.UpstreamError as e:
                    return self._send(502, {"ok": False, "error": e.code,
                                            "detail": e.detail})
        method = str(body.get("method") or "POST").upper()
        try:
            if method == "GET":
                url = upstream.build_url(host, path, query)
                req = urllib.request.Request(url, headers={
                    "user-agent": upstream.current_device()["user_agent"],
                    "accept": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read()
            else:
                got = upstream.post(path, payload if payload is not None else {},
                                    extra_query=dict(query), host=host)
                got = self._normalize_video_model(got, payload)
                return self._send(200, {"ok": True, "data": got})
        except upstream.UpstreamError as e:
            return self._send(502, {"ok": False, "error": e.code, "detail": e.detail})
        except Exception as e:  # noqa: BLE001
            return self._send(502, {"ok": False, "error": "upstream_failed",
                                    "detail": repr(e)[:200]})

        if not raw:
            return self._send(502, {"ok": False, "error": "upstream_empty"})
        try:
            got = self._normalize_video_model(json.loads(raw.decode()), query)
            return self._send(200, {"ok": True, "data": got})
        except ValueError:
            return self._send(502, {"ok": False, "error": "upstream_bad_json"})

    # 媒体不经过服务端: 客户端拿 /api/tracks 给的地址自己拉流并解密。


def warm_identity():
    """启动时先把设备身份注册好，再开始接客。

    pod 重启后的第一次取流要是现注册，冷启动单集能到 6-7s —— 正好撞上
    客户端 6s 超时，那一集就掉回公网 360p。注册只要一次，后面几十天复用。
    """
    # 镜像里脚本在 /app/sign/js（HG_JS_VIDEO 同目录），本地仓库里在
    # server/sign/js，一律以 upstream 的解析结果为准。
    script = upstream.JS_REGISTER
    if not os.path.isfile(script):
        log(f"[warm] 跳过：{script} 不存在")
        return
    t0 = time.time()
    try:
        p = subprocess.run([upstream._node_bin(), script],
                           capture_output=True, timeout=60, check=False)
    except Exception as e:  # noqa: BLE001 预热失败不影响服务，取流时还会再注册
        log(f"[warm] 设备注册失败 {e!r}")
        return
    out = (p.stdout or b"").decode("utf-8", "replace").strip()
    err = (p.stderr or b"").decode("utf-8", "replace").strip()
    log(f"[warm] 设备身份 {out or err} {time.time() - t0:.1f}s")


def warm_metasec():
    """把 7.4.3.32 签名链在启动时就点着。

    要预热三样: field13 镜像(材料缓存, 首次还要从 APK 拉 5.4MB)、设备身份、
    SDI token。都在这里做完, pod 重启后的第一次 /api/tracks 就只剩一次 HTTP,
    不会因为冷启动顶穿客户端 8s 超时掉 360p。
    """
    try:
        _ms = upstream._metasec_module()
    except ImportError:
        log("[warm] metasec 模块缺失, /api/tracks 将回退旧签名")
        return
    if not _ms.available():
        log(f"[warm] metasec 跳过: 没有签名器 {_ms._BIN}")
        return
    t0 = time.time()
    try:
        _ms._ensure_materials()
        ident = _ms.identity()
        device = _ms._device_profile(ident)
        _ms.token(device)
    except Exception as e:  # noqa: BLE001 预热失败不影响服务, 取流时会再试
        log(f"[warm] metasec 失败 {e!r}")
        return
    log(f"[warm] metasec 就绪 device={ident.get('device_id')} "
        f"耗时{time.time() - t0:.1f}s")


def main():
    conn()
    if os.environ.get("HG_SEED", "1") != "0":
        try:
            seed_from_legacy()
        except Exception as e:  # noqa: BLE001
            log(f"[seed] 失败 {e!r}")
    try:
        rebuild_catalog_index()
    except Exception as e:  # noqa: BLE001
        log(f"[catalog] 标签倒排重建失败 {e!r}")
    # PORT 可能是空串(环境里显式给了空值), int("") 会直接把进程带走, 兜回默认端口
    try:
        port = int((os.environ.get("PORT") or "").strip() or "8787")
    except ValueError:
        port = 8787
    threading.Thread(target=warm_identity, daemon=True).start()
    threading.Thread(target=warm_metasec, daemon=True).start()
    threading.Thread(target=_stat_loop, daemon=True).start()
    if REFRESH_SEC > 0:
        threading.Thread(target=refresh_loop, daemon=True).start()
        log(f"[crawl] 每 {REFRESH_SEC}s 刷新一次")
    class Server(ThreadingHTTPServer):
        # 默认 listen backlog 只有 5。k8s 探针 + 客户端并发打进来时会直接丢连接
        # (实测 64 并发丢 15 条, 表现为 connection reset), 抬高一点。
        request_queue_size = 128
        daemon_threads = True

    srv = Server(("0.0.0.0", port), Handler)
    log(f"[http] 监听 :{port}，库存 {count_series()} 条，"
        f"日志级别 {LOG_LEVEL}，统计窗口 {STAT_SEC}s，"
        f"{'每 ' + str(REFRESH_SEC) + 's 刷一次' if REFRESH_SEC else '定时刷新关闭'}")
    srv.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "seed":
        conn()
        seed_from_legacy()
        rebuild_catalog_index()
        print("seeded", count_series(), "tags", catalog.tag_count(conn()))
    elif len(sys.argv) > 1 and sys.argv[1] == "refresh":
        conn()
        refresh()
    elif len(sys.argv) > 1 and sys.argv[1] == "pending":
        conn()
        print(recheck_pending())
    else:
        main()