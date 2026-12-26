"""Bounded, cancellable reconnect scheduling for unexpected client disconnects."""
import logging
import random
import time

from PyQt6.QtCore import QObject, QTimer, pyqtSignal


LOG = logging.getLogger("adb-team.client.reconnect")
DEFAULT_MAX_ATTEMPTS = 6
DEFAULT_BASE_SECONDS = 3.0
DEFAULT_MAX_SECONDS = 30.0
DEFAULT_JITTER = 0.15


class ReconnectPolicy:
    """One exponential series with a hard cap and light, bounded full-width jitter."""

    def __init__(self, base_seconds=DEFAULT_BASE_SECONDS,
                 max_seconds=DEFAULT_MAX_SECONDS,
                 max_attempts=DEFAULT_MAX_ATTEMPTS,
                 jitter=DEFAULT_JITTER, random_value=None):
        if base_seconds <= 0 or max_seconds < base_seconds:
            raise ValueError("重连退避配置无效")
        if not 1 <= int(max_attempts) <= 100 or not 0 <= jitter <= 1:
            raise ValueError("重连次数或抖动配置无效")
        self.base_seconds = float(base_seconds)
        self.max_seconds = float(max_seconds)
        self.max_attempts = int(max_attempts)
        self.jitter = float(jitter)
        self.random_value = random_value or random.random

    def delay(self, attempt):
        if attempt < 1:
            raise ValueError("重连尝试序号必须从 1 开始")
        raw = min(self.max_seconds, self.base_seconds * (2 ** (attempt - 1)))
        sample = min(1.0, max(0.0, float(self.random_value())))
        factor = 1.0 + self.jitter * (2.0 * sample - 1.0)
        return min(self.max_seconds, max(0.0, raw * factor))


class ReconnectScheduler(QObject):
    """Schedule any number of session retries with one single-shot QTimer."""

    retry_due = pyqtSignal(str, object, int)
    waiting = pyqtSignal(str, object, int, float, int)
    exhausted = pyqtSignal(str, str, int)

    def __init__(self, parent=None, policy=None, clock=None, timer_factory=None):
        super().__init__(parent)
        self.policy = policy or ReconnectPolicy()
        self.clock = clock or time.monotonic
        self.timer = timer_factory(self) if timer_factory else QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.handle_timer)
        self.entries = {}

    def begin(self, endpoint, lease):
        """Start one retry episode; duplicate loss notifications do not add timers/workers."""
        endpoint = str(endpoint or "")
        if not endpoint or not isinstance(lease, dict) or not lease.get("port") or not lease.get("resume"):
            return False
        existing = self.entries.get(endpoint)
        if existing is not None:
            existing["lease"] = dict(lease)
            return False
        entry = {
            "lease": dict(lease),
            "attempts": 0,
            "due": None,
        }
        self.entries[endpoint] = entry
        entry["due"] = self.clock() + self.policy.delay(1)
        self.waiting.emit(endpoint, dict(entry["lease"]), 1,
                          max(0.0, entry["due"] - self.clock()), self.policy.max_attempts)
        LOG.info("开始自动重连调度 endpoint=%s", endpoint)
        self._arm()
        return True

    def _seconds_until_next_due(self):
        now = self.clock()
        due_values = [entry["due"] for entry in self.entries.values()
                      if entry["due"] is not None]
        if not due_values:
            return None
        return max(0.0, min(due_values) - now)

    def _arm(self):
        remaining = self._seconds_until_next_due()
        if remaining is None:
            self.timer.stop()
            return
        # Ceiling avoids firing just before an injected clock reaches the due time.
        raw_milliseconds = remaining * 1000
        milliseconds = int(raw_milliseconds)
        if raw_milliseconds > milliseconds:
            milliseconds += 1
        if remaining > 0 and milliseconds <= 0:
            milliseconds = 1
        self.timer.start(milliseconds)

    def handle_timer(self):
        now = self.clock()
        due = [(endpoint, entry) for endpoint, entry in self.entries.items()
               if entry["due"] is not None and entry["due"] <= now]
        for endpoint, entry in sorted(due):
            if self.entries.get(endpoint) is not entry:
                continue
            entry["attempts"] += 1
            entry["due"] = None
            LOG.info("触发自动重连尝试 endpoint=%s attempt=%s/%s",
                     endpoint, entry["attempts"], self.policy.max_attempts)
            self.retry_due.emit(endpoint, dict(entry["lease"]), entry["attempts"])
        self._arm()

    def attempt_failed(self, endpoint, reason="连接失败", retryable=True):
        entry = self.entries.get(endpoint)
        if entry is None:
            return False
        attempts = entry["attempts"]
        if not retryable or attempts >= self.policy.max_attempts:
            self.entries.pop(endpoint, None)
            self.timer.stop()
            self._arm()
            LOG.info("停止自动重连 endpoint=%s attempts=%s retryable=%s",
                     endpoint, attempts, retryable)
            self.exhausted.emit(str(endpoint), str(reason or "连接失败"), attempts)
            return False
        next_attempt = attempts + 1
        delay = self.policy.delay(next_attempt)
        entry["due"] = self.clock() + delay
        LOG.info("安排下一次自动重连 endpoint=%s next=%s/%s delay=%.2fs reason=%s",
                 endpoint, next_attempt, self.policy.max_attempts, delay, reason)
        self.waiting.emit(endpoint, dict(entry["lease"]), next_attempt, delay,
                          self.policy.max_attempts)
        self._arm()
        return True

    def restored(self, endpoint):
        removed = self.entries.pop(str(endpoint or ""), None)
        self._arm()
        if removed is not None:
            LOG.info("自动重连成功并结束重试 endpoint=%s attempts=%s",
                     endpoint, removed["attempts"])
        return removed is not None

    def cancel(self, endpoint):
        removed = self.entries.pop(str(endpoint or ""), None)
        self._arm()
        if removed is not None:
            LOG.info("已取消自动重连 endpoint=%s", endpoint)
        return removed is not None

    def cancel_all(self):
        self.entries.clear()
        self.timer.stop()

    def status(self, endpoint):
        entry = self.entries.get(endpoint)
        if entry is None:
            return None
        return {
            "lease": dict(entry["lease"]),
            "attempts": entry["attempts"],
            "next_attempt": min(self.policy.max_attempts, entry["attempts"] + 1),
            "due": entry["due"],
            "max_attempts": self.policy.max_attempts,
        }
