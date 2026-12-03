"""v5 取流（2026-12-03 起上游唯一可用的播放接口）。

背景：上游把播放门槛换成 `/novel/player/multi_video_model/player/v1` 的
「v5 Medusa/Helios」签名（协议 v04.10.03），老的 551 Argus/Ladon 与
8402 全量签名一律 HTTP 200 + 0 字节。更麻烦的是**同一个 iid+device_id
反复请求也会被静默拒绝**，必须换一套新注册的匿名身份才给数据
（实测同一 vid 连打 4 次：0 / 25KB / 25KB / 0）。

签名算法（SM3 + medusa 容器 + helios 载荷）在 Go 实现里，编译成单文件
静态二进制随镜像发布，这里只负责调用与解析：

    server/hg/bin/hgv5  （linux/amd64，由 cmd/hgv5 构建）

对外入口 `available()` / `video_model(vid)`，异常是 `V5Error`（带 code）。
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import threading

# 二进制位置：镜像里是 /app/bin/hgv5；本机开发按平台名找兄弟文件。
_HERE = os.path.dirname(os.path.abspath(__file__))
_LOCK = threading.Lock()


def _default_bin():
    env = os.environ.get("HG_V5_BIN")
    if env:
        return env
    plain = os.path.join(_HERE, "bin", "hgv5")
    if os.path.exists(plain):
        return plain
    tag = f"{platform.system().lower()}-{platform.machine().lower()}"
    tagged = os.path.join(_HERE, "bin", f"hgv5-{tag}")
    if os.path.exists(tagged):
        return tagged
    return plain


class V5Error(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def available():
    path = _default_bin()
    return os.path.isfile(path) and os.access(path, os.X_OK)


def video_model(vid, tries=4, timeout=90):
    """取一集的 video_model 原始响应（与 metasec.video_model 同形）。

    内部会换身份重试；全部落空时抛 V5Error("empty_body")。
    """
    path = _default_bin()
    if not available():
        raise V5Error("no_binary", path)
    args = [path, "v5", "-vid", str(vid), "-tries", str(int(tries))]
    try:
        with _LOCK:  # 子进程本身能并发，限流是为了别把注册接口打出风控
            proc = subprocess.run(
                args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise V5Error("timeout", str(timeout)) from e
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    line = out.splitlines()[-1] if out else ""
    try:
        payload = json.loads(line)
    except ValueError as e:
        raise V5Error("bad_output", (line or proc.stderr.decode("utf-8", "replace")[:200])) from e
    if not payload.get("ok"):
        raise V5Error("empty_body", json.dumps(payload, ensure_ascii=False)[:200])
    body = payload.get("body")
    if not isinstance(body, dict):
        raise V5Error("bad_body", type(body).__name__)
    return body

def signed_request(vid, timeout=60):
    """只签名不发送：返回 {url, headers, body, device_id, install_id}。

    给「服务端出口被上游按 IP 段拦截、客户端网络正常」的场景用：
    服务端把签好的请求交给 App，由 App 用自己的网络打上游。
    签名不绑定出口 IP，只绑定 device_id/iid 与时间戳。
    """
    path = _default_bin()
    if not available():
        raise V5Error("no_binary", path)
    args = [path, "v5", "-sign", "-vid", str(vid)]
    try:
        with _LOCK:
            proc = subprocess.run(
                args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise V5Error("timeout", str(timeout)) from e
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    line = out.splitlines()[-1] if out else ""
    try:
        payload = json.loads(line)
    except ValueError as e:
        raise V5Error("bad_output", (line or proc.stderr.decode("utf-8", "replace")[:200])) from e
    if not payload.get("ok"):
        raise V5Error(str(payload.get("error") or "sign_failed"),
                      json.dumps(payload, ensure_ascii=False)[:200])
    url = payload.get("url")
    headers = payload.get("headers")
    body = payload.get("body")
    if not isinstance(url, str) or not isinstance(headers, dict) or not isinstance(body, str):
        raise V5Error("bad_body", "signed_request 字段不全")
    return {
        "url": url,
        "headers": {str(k): str(v) for k, v in headers.items()},
        "body": body,
        "device_id": payload.get("device_id", ""),
        "install_id": payload.get("install_id", ""),
    }
