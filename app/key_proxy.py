"""按 Express Key 绑定固定出口代理（可选功能）。

两种配置方式，优先级从高到低：

1. ``$STATE_DIR/key_proxies.json`` —— 按 Project ID / Key 前缀匹配，改完即生效（推荐）
2. 环境变量 ``EXPRESS_KEY_PROXIES`` —— 逗号分隔，顺序与控制台 Key 列表一致

都没命中时回落到 ``proxy_pool.pick()``，也就是控制台「出站代理」里的设置。
"""

from typing import Optional

import config as app_config
import key_proxy_map


def proxy_for_index(index: int) -> Optional[str]:
    """按 Key 在控制台列表中的下标取绑定代理；没有配置则返回 None。"""
    entries = getattr(app_config, "EXPRESS_KEY_PROXIES_VAL", None) or []
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return None
    if idx < 0 or idx >= len(entries):
        return None
    return entries[idx] or None


def proxy_for_record(record: dict) -> Optional[str]:
    """按 Key 记录取绑定代理：映射文件 > 环境变量下标 > None。"""
    if not isinstance(record, dict):
        return None
    mapped = key_proxy_map.proxy_for(record)
    if mapped:
        return mapped
    return proxy_for_index(record.get("index", -1))
