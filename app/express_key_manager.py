import random
import threading
from typing import Dict, List
import config as app_config
from runtime_state import app_state


class ExpressKeyManager:
    """管理 Agent Platform Express Mode API Key，支持轮询或随机生成单次请求的完整重试序列。

    多账号支持：每个 Key 是一条记录（Key + 它自己的 GCP Project ID），
    列表持久化在 web_state.json，控制台可随时增删改（热生效，无需重启）。
    """

    def __init__(self):
        self.round_robin_index: int = 0
        # 正在被某次上游调用占用的 Key（原始 Key → 占用计数）。
        # 同一把 Key 可能被定向实测强制并发占用，因此用计数而不是布尔值。
        self._in_use_counts: Dict[str, int] = {}
        self._in_use_lock = threading.Lock()

    @staticmethod
    def _normalize_key(key: str) -> str:
        return str(key or "").strip()

    def is_busy(self, key: str) -> bool:
        """该 Key 当前是否被请求占用。空 Key 不参与占用跟踪。"""
        clean = self._normalize_key(key)
        if not clean:
            return False
        with self._in_use_lock:
            return self._in_use_counts.get(clean, 0) > 0

    def try_acquire(self, key: str, *, force: bool = False) -> bool:
        """尝试占用一把空闲 Key；失败表示它正在被其它请求使用。

        ``force=True`` 仅用于用户在控制台明确指定的单 Key 定向实测：
        它允许与占用中的请求并发，但仍会通知普通轮询跳过这把 Key。
        """
        clean = self._normalize_key(key)
        if not clean:
            return True
        with self._in_use_lock:
            current = self._in_use_counts.get(clean, 0)
            if current > 0 and not force:
                return False
            self._in_use_counts[clean] = current + 1
            return True

    def release(self, key: str) -> None:
        """释放一次占用。重复释放不会把计数减成负数。"""
        clean = self._normalize_key(key)
        if not clean:
            return
        with self._in_use_lock:
            current = self._in_use_counts.get(clean, 0)
            if current <= 1:
                self._in_use_counts.pop(clean, None)
            else:
                self._in_use_counts[clean] = current - 1

    def busy_snapshot(self) -> Dict[str, int]:
        """返回当前占用计数快照（仅供诊断/测试，不暴露到日志）。"""
        with self._in_use_lock:
            return dict(self._in_use_counts)

    def get_records(self) -> List[dict]:
        """当前启用的 Key 记录（保留控制台列表中的原始序号 index，以便告警日志精准对应 #1/#2）。"""
        all_records = app_state.get_express_keys()
        return [
            dict(r, index=idx)
            for idx, r in enumerate(all_records)
            if r.get("enabled", True)
        ]

    def get_total_keys(self) -> int:
        return len(self.get_records())

    def get_ordered_express_records(self) -> List[dict]:
        """为单次请求生成完整的 Key 轮换序列（重试时按此序列依次切换不同 Key）。"""
        records = self.get_records()
        if not records:
            return []
        if app_state.get_setting("roundrobin", app_config.ROUNDROBIN):
            with self._in_use_lock:
                start = self.round_robin_index % len(records)
                self.round_robin_index = (start + 1) % len(records)
            return records[start:] + records[:start]
        shuffled = list(records)
        random.shuffle(shuffled)
        return shuffled

    def refresh_keys(self):
        self.round_robin_index = 0
        print(f"🔄 [密钥刷新] 当前共 {self.get_total_keys()} 个可用 Express API Key。")
