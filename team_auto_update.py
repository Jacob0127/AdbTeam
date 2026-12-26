"""Shared daily update schedule and minimal per-application state."""
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time as daytime, timedelta
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from team_config import (
    DEFAULT_UPDATE_COUNTDOWN, MAX_UPDATE_COUNTDOWN, MIN_UPDATE_COUNTDOWN,
    normalize_update_countdown,
)


LOG = logging.getLogger("adb-team.client.auto-update")
WINDOW_START_HOUR = 2
WINDOW_END_HOUR = 4
DEFAULT_COUNTDOWN_SECONDS = DEFAULT_UPDATE_COUNTDOWN
MIN_COUNTDOWN_SECONDS = MIN_UPDATE_COUNTDOWN
MAX_COUNTDOWN_SECONDS = MAX_UPDATE_COUNTDOWN
STATE_SCHEMA = 1
VALID_RESULTS = frozenset({
    "checking", "up_to_date", "new_version", "deferred", "check_failed",
    "update_failed", "installed",
})


def normalize_countdown(value):
    """Return a bounded countdown; bad input falls back to the 60 second default."""
    return normalize_update_countdown(value)


def _parse_day(value):
    text = str(value or "").strip()
    if len(text) != 10:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    # Reject dates so far away that a corrupt file could suppress updates for decades.
    if parsed.year < 2000 or parsed.year > 2100:
        return None
    return parsed


@dataclass(frozen=True)
class DailyUpdateState:
    checked_date: str = ""
    defer_until: str = ""
    last_result: str = ""
    last_version: str = ""

    def as_dict(self):
        return {
            "schema": STATE_SCHEMA,
            "checked_date": self.checked_date,
            "defer_until": self.defer_until,
            "last_result": self.last_result,
            "last_version": self.last_version,
        }

    def checked_day(self):
        return _parse_day(self.checked_date)

    def deferred_day(self):
        return _parse_day(self.defer_until)


def _state_from_mapping(raw):
    if not isinstance(raw, dict) or raw.get("schema") != STATE_SCHEMA:
        return DailyUpdateState()
    checked = _parse_day(raw.get("checked_date"))
    deferred = _parse_day(raw.get("defer_until"))
    result = str(raw.get("last_result") or "").strip()
    if result not in VALID_RESULTS:
        result = ""
    version = str(raw.get("last_version") or "").strip()
    if len(version) > 32 or any(ch not in "0123456789vV." for ch in version):
        version = ""
    return DailyUpdateState(
        checked.isoformat() if checked else "",
        deferred.isoformat() if deferred else "",
        result, version,
    )


class AutoUpdateStateStore:
    """Atomic one-file state for one application; malformed data is discarded."""

    def __init__(self, path):
        self.path = Path(path)
        self.state = self._read()

    def _read(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            if self.path.exists():
                LOG.warning("自动更新状态不可读，使用安全默认值 path=%s", self.path)
            return DailyUpdateState()
        state = _state_from_mapping(raw)
        if state.as_dict() != raw:
            LOG.warning("自动更新状态格式不兼容或损坏，丢弃无效字段 path=%s", self.path)
        return state

    def replace(self, state):
        if state == self.state:
            return
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(state.as_dict(), ensure_ascii=False, separators=(",", ":"))
            descriptor, temporary = tempfile.mkstemp(
                prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            # Keep the in-memory one-check/one-retry guarantee even if the disk
            # is temporarily unavailable; the next successful state change retries.
            self.state = state
            LOG.warning("自动更新状态写入失败，仅保留本次进程内状态：%s", exc)
            return
        self.state = state
        LOG.info("自动更新状态更新 path=%s result=%s checked=%s deferred=%s",
                 self.path, state.last_result, state.checked_date, state.defer_until)


def _local_midnight(day, now):
    tzinfo = now.tzinfo
    target = datetime.combine(day, daytime(WINDOW_START_HOUR))
    return target.replace(tzinfo=tzinfo) if tzinfo is not None else target


def is_window_time(now):
    return WINDOW_START_HOUR <= now.hour < WINDOW_END_HOUR


def automatic_check_due(now, state):
    """True only inside today's local window and when today's check is still eligible."""
    if not is_window_time(now):
        return False
    today = now.date()
    tomorrow = today + timedelta(days=1)
    checked = state.checked_day()
    if checked is not None and today <= checked <= tomorrow:
        return False
    deferred = state.deferred_day()
    if deferred is not None and today < deferred <= tomorrow:
        return False
    return True


def next_automatic_wake(now, state):
    """Compute exactly one future local 02:00 wake (or indicate an immediate catch-up)."""
    if automatic_check_due(now, state):
        return now
    today = now.date()
    tomorrow = today + timedelta(days=1)
    start_today = _local_midnight(today, now)
    end_today = start_today.replace(hour=WINDOW_END_HOUR)
    checked = state.checked_day()
    deferred = state.deferred_day()
    target = _local_midnight(tomorrow, now)
    if checked is None or checked < today:
        if deferred is None or deferred <= today:
            if now < start_today:
                target = start_today
            elif now < end_today:
                # This branch is defensive: a due window would already have returned.
                target = now
    elif today <= checked <= tomorrow:
        checked_next = _local_midnight(checked + timedelta(days=1), now)
        if checked_next > target:
            target = checked_next
    if deferred is not None and today < deferred <= tomorrow:
        deferred_target = _local_midnight(deferred, now)
        if deferred_target > target:
            target = deferred_target
    if target <= now:
        target = _local_midnight(now.date() + timedelta(days=2), now)
    return target


def wake_delay_milliseconds(now, state):
    seconds = max(0.0, (next_automatic_wake(now, state) - now).total_seconds())
    return max(0, int(round(seconds * 1000)))


class DailyUpdateScheduler(QObject):
    """One single-shot QTimer per process; no repeated intra-window polling."""
    due = pyqtSignal()

    def __init__(self, app, state_path, clock=None, timer_factory=None, parent=None):
        super().__init__(parent)
        self.app = app
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.store = AutoUpdateStateStore(state_path)
        self.timer = timer_factory(self) if timer_factory else QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.handle_timer)
        self.started = False
        self.last_wake_ms = None

    def start(self):
        if self.started:
            return
        self.started = True
        self.handle_timer()

    def stop(self):
        self.started = False
        self.timer.stop()

    def reschedule(self):
        if not self.started:
            return
        now = self.clock()
        milliseconds = wake_delay_milliseconds(now, self.store.state)
        self.last_wake_ms = milliseconds
        self.timer.start(milliseconds)

    def handle_timer(self):
        if not self.started:
            return
        now = self.clock()
        if automatic_check_due(now, self.store.state):
            previous = self.store.state
            self.store.replace(DailyUpdateState(
                checked_date=now.date().isoformat(),
                defer_until=previous.defer_until if previous.deferred_day() is not None and
                previous.deferred_day() > now.date() else "",
                last_result="checking",
                last_version=previous.last_version,
            ))
            LOG.info("进入每日自动更新窗口 app=%s date=%s", self.app, now.date().isoformat())
            self.reschedule()
            self.due.emit()
        else:
            self.reschedule()

    def record_result(self, result, version=""):
        now = self.clock()
        previous = self.store.state
        if result not in VALID_RESULTS:
            raise ValueError("unknown update result")
        checked = previous.checked_day()
        checked_date = (previous.checked_date if checked is not None and checked >= now.date()
                        else now.date().isoformat())
        deferred = previous.deferred_day()
        defer_until = previous.defer_until if deferred is not None and deferred >= now.date() else ""
        self.store.replace(DailyUpdateState(
            checked_date=checked_date,
            defer_until=defer_until,
            last_result=result,
            last_version=str(version or "")[:32],
        ))
        self.reschedule()

    def defer_until_tomorrow(self, result="deferred", version=""):
        now = self.clock()
        previous = self.store.state
        checked = previous.checked_day()
        checked_date = previous.checked_date if checked is not None and checked >= now.date() else now.date().isoformat()
        self.store.replace(DailyUpdateState(
            checked_date=checked_date,
            defer_until=(now.date() + timedelta(days=1)).isoformat(),
            last_result=result,
            last_version=str(version or "")[:32],
        ))
        self.reschedule()

    def record_installed(self, version):
        now = self.clock()
        self.store.replace(DailyUpdateState(
            checked_date=now.date().isoformat(),
            defer_until="",
            last_result="installed",
            last_version=str(version or "")[:32],
        ))
        self.reschedule()

    def mark_failed_and_defer(self, result, version=""):
        self.defer_until_tomorrow(result=result, version=version)
