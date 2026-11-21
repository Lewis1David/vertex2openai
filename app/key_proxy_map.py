"""按 Project ID / Key 前缀绑定出口代理（可选，热加载）。

映射文件：``$STATE_DIR/key_proxies.json``（默认 ``/app/data/key_proxies.json``，
与 web_state.json 并列，已经随数据目录挂载进容器，不需要改 compose）。

格式：:

    {
      "744532129062": "http://mihomo:7901",
      "545346211806": "http://mihomo:7904",
      "AQ.Ab8V": "http://mihomo:7905"
    }

键可以是 Project ID（推荐：稳定、与列表顺序无关），也可以是 Key 的前缀（≥6 位）。
值必须是完整的代理 URL。文件不存在、解析失败或未命中时返回 None，
调用方回落到 EXPRESS_KEY_PROXIES / 代理池。

每次取用都会 stat 一次 mtime，改完文件无需重启，下一次上游调用即生效。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Optional

_STATE_DIR = os.environ.get("STATE_DIR", ".") or "."
_PATH = os.path.join(_STATE_DIR, "key_proxies.json")

_lock = threading.Lock()
_cache = {"mtime": None, "entries": {}}


def _load() -> dict:
    """按 mtime 缓存地读取映射文件；任何异常都退化为空映射。"""
    try:
        stat = os.stat(_PATH)
    except OSError:
        return {}
    with _lock:
        if _cache["mtime"] == stat.st_mtime:
            return _cache["entries"]
        entries = {}
        try:
            with open(_PATH, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    key = str(k).strip()
                    if not key or key.startswith("#"):
                        continue
                    entries[key] = str(v).strip() if v is not None else ""
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ [出口映射] 读取 {_PATH} 失败：{exc}")
            entries = {}
        _cache.update(mtime=stat.st_mtime, entries=entries)
        print(f"🔀 [出口映射] 已加载 {len(entries)} 条映射（{_PATH}）")
        return entries


def proxy_for(record: dict) -> Optional[str]:
    """按 Project ID 或 Key 前缀查映射；未命中返回 None。"""
    entries = _load()
    if not entries or not isinstance(record, dict):
        return None

    project_id = str(record.get("project_id") or "").strip()
    if project_id and project_id in entries:
        return entries[project_id] or None

    key = str(record.get("key") or "").strip()
    if key:
        for prefix, proxy in entries.items():
            if len(prefix) >= 6 and key.startswith(prefix):
                return proxy or None
    return None
