"""Optional proactive policy, bounded trigger queue and passive local inbox."""

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from skynet_agent.runtime import proactive_sources as sources

POLL_S = 5
COOLDOWN_S = 300
INBOX_TTL_S = 3600
DISMISS_S = 7 * 86400
MAX_RULES = 16
PRIORITIES = {"low": 0, "normal": 1, "high": 2}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}")
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,55}\.service")
LOG = logging.getLogger(__name__)


class Permission(StrEnum):
    OBSERVE = "observe"
    SUGGEST = "suggest"
    APPROVE = "approve"
    PREAUTHORIZED = "preauthorized"


def _object(value: object, keys: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict) or (keys is not None and value.keys() - keys):
        raise ValueError("invalid proactive object or unknown field")
    return value


def _rules(value: object, pattern: re.Pattern[str] = NAME) -> dict[str, Any]:
    rules = _object(value)
    if len(rules) > MAX_RULES or any(not pattern.fullmatch(key) for key in rules):
        raise ValueError("too many proactive rules or invalid source identifier")
    return rules


def _permission(value: object, *, logs: bool = False) -> Permission | None:
    if value is None or value is False:
        return None
    if not isinstance(value, str):
        raise ValueError("expected a proactive permission")
    permission = Permission(value)
    if not logs and permission in {Permission.APPROVE, Permission.PREAUTHORIZED}:
        raise ValueError("action permissions require an explicitly scoped service log")
    return permission


@dataclass(frozen=True, slots=True)
class ServiceRule:
    permission: Permission
    log: Path | None


@dataclass(frozen=True, slots=True)
class Profile:
    enabled: bool = False
    quiet: bool = False
    desktop: bool = False
    excluded: frozenset[str] = frozenset()
    tasks: Permission | None = None
    resource: Permission | None = None
    services: dict[str, ServiceRule] = field(default_factory=dict)
    apps: dict[tuple[str, str], Permission] = field(default_factory=dict)
    reminders: dict[str, tuple[int, Permission]] = field(default_factory=dict)

    @classmethod
    def parse(cls, value: object) -> Profile:
        config = _object(
            value,
            {
                "enabled",
                "quiet",
                "desktop",
                "exclude_apps",
                "tasks",
                "resource_pressure",
                "services",
                "apps",
                "reminders",
            },
        )
        for name in ("enabled", "quiet", "desktop"):
            if type(config.get(name, False)) is not bool:
                raise ValueError("enabled, quiet and desktop must be booleans")
        if not config.get("enabled"):
            return cls()
        excluded = config.get("exclude_apps", [])
        if (
            not isinstance(excluded, list)
            or len(excluded) > MAX_RULES
            or any(not isinstance(app, str) or not NAME.fullmatch(app) for app in excluded)
        ):
            raise ValueError("invalid application exclusions")
        services = {}
        for unit, raw in _rules(config.get("services", {}), UNIT).items():
            rule = _object(raw, {"permission", "log"})
            log = rule.get("log")
            if log is not None and (
                not isinstance(log, str)
                or len(log) > 1024
                or "\x00" in log
                or not Path(log).is_absolute()
                or ".." in Path(log).parts
            ):
                raise ValueError("expected an absolute service log path")
            permission = _permission(rule.get("permission"), logs=log is not None)
            if permission is not None:
                services[unit] = ServiceRule(permission, Path(log) if log is not None else None)
        apps = {}
        for app, raw in _rules(config.get("apps", {})).items():
            for kind, value in _object(raw, {"error", "changed"}).items():
                permission = _permission(value)
                if permission is not None:
                    apps[app, kind] = permission
        reminders = {}
        for name, raw in _rules(config.get("reminders", {})).items():
            rule = _object(raw, {"at", "permission"})
            at = rule.get("at")
            if type(at) is not int or not 0 < at < 2**40:
                raise ValueError("reminder at must be a Unix timestamp in seconds")
            permission = _permission(rule.get("permission"))
            if permission is not None:
                reminders[name] = (at, permission)
        return cls(
            True,
            config.get("quiet", False),
            config.get("desktop", False),
            frozenset(app.casefold() for app in excluded),
            _permission(config.get("tasks")),
            _permission(config.get("resource_pressure")),
            services,
            apps,
            reminders,
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    source: str
    permission: Permission
    message: str
    priority: str = "low"
    log: Path | None = None
    occurrence: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.source}:{self.occurrence or ''}"


@dataclass(slots=True)
class Notice:
    id: str
    kind: str
    source: str
    message: str
    priority: str
    created_at: float
    capability: str | None = None
    log_summary: dict[str, int] | None = None
    delivery: str = "inbox"


def default_profile_path() -> Path:
    root = os.environ.get("XDG_CONFIG_HOME")
    base = Path(root) if root and Path(root).is_absolute() else Path.home() / ".config"
    return base / "skynet" / "proactive.json"


class Proactive:
    """Own proactive state independently of model, desktop and execution queues."""

    def __init__(
        self,
        profile: Path,
        feedback: Path,
        *,
        paused: Callable[[], bool],
        busy: Callable[[], bool],
    ) -> None:
        self._profile_path = profile
        self._feedback_path = feedback
        self._paused = paused
        self._busy = busy
        self._condition = threading.Condition()
        self._worker: threading.Thread | None = None
        self._closed = False
        self.profile = Profile()
        self._activated_at = 0.0
        self._queue: deque[tuple[Profile, Candidate]] = deque()
        self._inbox: dict[str, tuple[Candidate, Notice]] = {}
        self._cooldown: dict[str, float] = {}
        self._recent: deque[float] = deque()
        self._last_popup = float("-inf")
        self._delivery_lock = threading.Lock()
        self._feedback: dict[str, int] = {}
        self._app_events: dict[tuple[str, str], dict[str, float]] = {}
        self._errors: dict[str, deque[float]] = {}
        self._metrics: Counter[str] = Counter()

    def reload(self) -> None:
        with self._delivery_lock:
            self._reload_locked()

    def start(self) -> None:
        with self._delivery_lock, self._condition:
            if self._closed and self._worker is not None:
                raise RuntimeError("previous proactive worker has not quiesced")
            self._closed = False
        self.reload()

    def _reload_locked(self) -> None:
        try:
            try:
                config = _object(sources.read_local_json(self._profile_path, 32_768))
            except FileNotFoundError:
                config = {}
            try:
                preferences = _object(
                    sources.read_local_json(self._desktop_preferences, 1024), {"enabled", "desktop"}
                )
            except FileNotFoundError:
                preferences = {}
            profile = Profile.parse({**config, **preferences})
            feedback: dict[str, int] = {}
            if profile.enabled:
                try:
                    feedback = {
                        key: expiry
                        for key, expiry in _object(
                            sources.read_local_json(self._feedback_path, 32_768)
                        ).items()
                        if re.fullmatch(r"[0-9a-f]{64}", key)
                        and type(expiry) is int
                        and time.time() < expiry <= time.time() + DISMISS_S
                    }
                except FileNotFoundError:
                    pass
        except OSError, ValueError, RecursionError:
            self._activate(Profile(), {})
            raise ValueError(
                "proactive disabled because its profile or feedback is invalid"
            ) from None
        self._activate(profile, feedback)

    def _activate(self, profile: Profile, feedback: dict[str, int]) -> None:
        with self._condition:
            if self._closed:
                return
            self._feedback = feedback
            if self.profile == profile:
                return
            self.profile = profile
            self._activated_at = time.time()
            self._queue.clear()
            self._inbox.clear()
            self._app_events.clear()
            self._errors.clear()
            if profile.enabled and self._worker is None:
                self._worker = threading.Thread(
                    target=self._run, name="skynet-proactive", daemon=True
                )
                self._worker.start()
            self._condition.notify_all()

    def close(self) -> None:
        with self._delivery_lock, self._condition:
            self._closed = True
            self.profile = Profile()
            self._queue.clear()
            self._inbox.clear()
            worker = self._worker
            self._condition.notify_all()
        if worker is not None:
            worker.join(timeout=1.5)

    def _post_locked(self, profile: Profile, candidate: Candidate) -> None:
        if profile is not self.profile or self._closed or self._paused():
            return
        if len(self._queue) >= 64:
            self._metrics["queue_dropped"] += 1
            return
        self._queue.append((profile, candidate))
        self._condition.notify()

    def task_completed(self, policy: Profile, task_id: str) -> None:
        if policy.tasks is not None:
            with self._condition:
                self._post_locked(
                    policy,
                    Candidate(
                        "task_completed",
                        task_id,
                        policy.tasks,
                        f"Background task {task_id} completed.",
                    ),
                )

    def app_event(self, app: str, kind: str, event_id: str) -> None:
        with self._condition:
            profile = self.profile
            permission = profile.apps.get((app, kind))
            if permission is None or app.casefold() in profile.excluded or self._paused():
                raise ValueError("application event is not authorized")
            now = time.monotonic()
            events = self._app_events.setdefault((app, kind), {})
            while events and now - next(iter(events.values())) >= COOLDOWN_S:
                del events[next(iter(events))]
            if event_id in events:
                self._metrics["duplicate_events"] += 1
                return
            if len(events) >= 64:
                self._metrics["app_events_limited"] += 1
                return
            events[event_id] = now
            if kind == "error":
                errors = self._errors.setdefault(app, deque(maxlen=3))
                errors.append(now)
                if len(errors) < 3 or now - errors[0] > 60:
                    return
                errors.clear()
                message = f"{app} reported repeated errors. Review its local diagnostics."
                priority = "normal"
            else:
                message = f"{app} reported a change to its monitored workflow."
                priority = "low"
            self._post_locked(profile, Candidate(f"app_{kind}", app, permission, message, priority))

    def _run(self) -> None:
        prior: Profile | None = None
        failed: set[str] = set()
        pressure = 0
        reminders: dict[str, tuple[int, Permission]] = {}
        next_probe = 0.0
        while True:
            with self._condition:
                if self._closed or not self.profile.enabled:
                    self._worker = None
                    return
                profile = self.profile
                now, wall = time.monotonic(), time.time()
                if profile is not prior:
                    prior = profile
                    failed.clear()
                    pressure = 0
                    reminders = {
                        name: rule
                        for name, rule in profile.reminders.items()
                        if rule[0] >= self._activated_at
                    }
                    next_probe = now

                for name, (at, permission) in list(reminders.items()):
                    if at <= wall:
                        del reminders[name]
                        if wall - at <= COOLDOWN_S:
                            self._post_locked(
                                profile,
                                Candidate(
                                    "reminder",
                                    name,
                                    permission,
                                    f"Workflow reminder for {name}.",
                                    occurrence=at,
                                ),
                            )

                probe = bool(profile.services or profile.resource) and now >= next_probe
                if probe:
                    next_probe = now + POLL_S
                item = None
                if self._queue:
                    item = max(self._queue, key=lambda queued: PRIORITIES[queued[1].priority])
                    self._queue.remove(item)
                if not probe and item is None:
                    deadlines = [next_probe - now] if profile.services or profile.resource else []
                    if reminders:
                        deadlines.append(min(60.0, min(at for at, _ in reminders.values()) - wall))
                    self._condition.wait(min(deadlines) if deadlines else None)
                    continue

            if item is not None:
                self._decide(*item)
            if not probe:
                continue
            with self._delivery_lock:
                if self._paused() or profile is not self.profile:
                    failed.clear()
                    pressure = 0
                    continue
                states = sources.failed_units(tuple(profile.services)) if profile.services else {}
                available = sources.available_memory() if profile.resource is not None else None
            for unit, is_failed in states.items():
                if not is_failed:
                    failed.discard(unit)
                elif unit not in failed:
                    failed.add(unit)
                    rule = profile.services[unit]
                    message = f"Development service {unit} reported a failure."
                    if rule.permission == Permission.APPROVE:
                        message += " Inspect its configured log from the proactive inbox."
                    self._decide(
                        profile,
                        Candidate(
                            "service_failure", unit, rule.permission, message, "high", rule.log
                        ),
                    )
            if profile.resource is not None:
                if available is None:
                    pressure = 2 if pressure == 2 else 0
                elif available >= 0.15 or (available >= 0.10 and pressure < 2):
                    pressure = 0
                elif available < 0.10 and pressure < 2:
                    pressure += 1
                    if pressure == 2:
                        self._decide(
                            profile,
                            Candidate(
                                "resource_pressure",
                                "memory",
                                profile.resource,
                                "Available memory is low. Consider pausing builds or "
                                "closing unused tabs after saving your work.",
                                "normal",
                            ),
                        )

    def _prune(self, now: float, wall: float) -> None:
        while self._recent and now - self._recent[0] >= 60:
            self._recent.popleft()
        self._cooldown = {key: until for key, until in self._cooldown.items() if now < until}
        self._inbox = {
            key: entry
            for key, entry in self._inbox.items()
            if wall < entry[1].created_at + INBOX_TTL_S
        }

    @staticmethod
    def _fingerprint(candidate: Candidate) -> str:
        return hashlib.sha256(candidate.key.encode()).hexdigest()

    def _decide(self, profile: Profile, candidate: Candidate) -> None:
        now, wall = time.monotonic(), time.time()
        with self._condition:
            if profile is not self.profile or self._closed or self._paused():
                return
            self._metrics["candidates"] += 1
            if candidate.permission == Permission.OBSERVE:
                self._metrics["observed_only"] += 1
                return
            self._prune(now, wall)
            if self._feedback.get(self._fingerprint(candidate), 0) > wall:
                self._metrics["dismissed_suppressed"] += 1
                return
            if candidate.key in self._cooldown:
                self._metrics["cooldown_suppressed"] += 1
                return
            if len(self._recent) >= 5:
                self._metrics["rate_limited"] += 1
                return
            self._recent.append(now)
            self._cooldown[candidate.key] = now + COOLDOWN_S
            notice = Notice(
                uuid.uuid4().hex,
                candidate.kind,
                candidate.source,
                candidate.message,
                candidate.priority,
                wall,
                "inspect_log" if candidate.permission == Permission.APPROVE else None,
            )
            for old_id, (previous, _) in self._inbox.items():
                if previous.key == candidate.key:
                    del self._inbox[old_id]
                    break
            if len(self._inbox) >= 48:
                del self._inbox[next(iter(self._inbox))]
            self._inbox[notice.id] = (candidate, notice)
            self._metrics["inbox_notices"] += 1

        auto = candidate.permission == Permission.PREAUTHORIZED and candidate.log is not None
        popup = (
            profile.desktop
            and not profile.quiet
            and candidate.priority == "high"
            and now - self._last_popup >= 60
            and not self._busy()
            and not self._paused()
        )
        if not (auto or popup):
            return
        with self._delivery_lock:
            with self._condition:
                if (
                    profile is not self.profile
                    or self._closed
                    or self._paused()
                    or notice.id not in self._inbox
                ):
                    return
            if auto and candidate.log is not None:
                try:
                    summary = sources.inspect_log(candidate.log)
                except OSError, ValueError:
                    with self._condition:
                        self._metrics["inspection_unavailable"] += 1
                else:
                    with self._condition:
                        notice.log_summary = summary
                        self._metrics["preauthorized_inspections"] += 1
            if popup and not self._busy() and not self._paused() and sources.focused_app() == "":
                self._last_popup = now
                delivered = sources.notify_desktop(candidate.message)
                with self._condition:
                    self._metrics["popup_attempts"] += 1
                    if delivered:
                        notice.delivery = "desktop_and_inbox"
                        self._metrics["desktop_notices"] += 1

    def _save_feedback(self, feedback: dict[str, int]) -> None:
        self._feedback_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._feedback_path.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(json.dumps(feedback).encode())
                file.flush()
                os.fsync(file.fileno())
                os.replace(temporary, self._feedback_path)
            finally:
                temporary.unlink(missing_ok=True)

    def _apply_feedback(self, notice_id: str) -> dict[str, Any]:
        with self._delivery_lock:
            with self._condition:
                candidate, _ = self._find_notice(notice_id)
                now = time.time()
                feedback = {key: until for key, until in self._feedback.items() if until > now}
                key = self._fingerprint(candidate)
                feedback[key] = int(now + DISMISS_S)
                if len(feedback) > 256:
                    del feedback[min(feedback, key=feedback.__getitem__)]
            self._save_feedback(feedback)
            with self._condition:
                self._feedback = feedback
                self._inbox.pop(notice_id, None)
                self._metrics["dismissed"] += 1
            return {"dismissed": notice_id}

    def _find_notice(self, notice_id: str) -> tuple[Candidate, Notice]:
        self._prune(time.monotonic(), time.time())
        item = self._inbox.get(notice_id)
        if item is None:
            raise ValueError("proactive notice is unavailable")
        return item

    def _inspect(self, notice_id: str) -> dict[str, Any]:
        with self._delivery_lock:
            with self._condition:
                candidate, notice = self._find_notice(notice_id)
                rule = self.profile.services.get(candidate.source)
                if (
                    self._paused()
                    or notice.capability != "inspect_log"
                    or rule is None
                    or rule.permission != Permission.APPROVE
                    or rule.log is None
                    or rule.log != candidate.log
                ):
                    raise ValueError("log inspection is not authorized")
            summary = sources.inspect_log(rule.log)
            with self._condition:
                notice.capability = None
                notice.log_summary = summary
                self._metrics["approved_inspections"] += 1
            return {"id": notice_id, "log_summary": summary}

    @property
    def _desktop_preferences(self) -> Path:
        return self._feedback_path.with_name("proactive-desktop.json")

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("operation")
        if operation == "desktop_settings" and payload.keys() == {
            "operation",
            "enabled",
            "desktop",
        }:
            enabled, desktop = payload["enabled"], payload["desktop"]
            if type(enabled) is not bool or type(desktop) is not bool:
                raise ValueError("proactive preferences must be booleans")
            with self._delivery_lock:
                sources.write_local_json(
                    self._desktop_preferences, {"enabled": enabled, "desktop": desktop}
                )
                self._reload_locked()
            return {"enabled": self.profile.enabled, "desktop": self.profile.desktop}
        if operation == "reload" and payload.keys() == {"operation"}:
            self.reload()
            return {"enabled": self.profile.enabled}
        if operation == "inbox" and payload.keys() == {"operation"}:
            with self._condition:
                self._prune(time.monotonic(), time.time())
                return {
                    "enabled": self.profile.enabled,
                    "quiet": self.profile.quiet,
                    "notices": [asdict(notice) for _, notice in reversed(self._inbox.values())],
                    "metrics": dict(self._metrics),
                }
        if operation in ("dismiss", "inspect") and payload.keys() == {"operation", "id"}:
            notice_id = payload["id"]
            if isinstance(notice_id, str) and re.fullmatch(r"[0-9a-f]{32}", notice_id):
                if operation == "dismiss":
                    return self._apply_feedback(notice_id)
                return self._inspect(notice_id)
        if operation == "event" and payload.keys() == {"operation", "app", "kind", "event_id"}:
            app, kind, event_id = payload["app"], payload["kind"], payload["event_id"]
            if (
                isinstance(app, str)
                and NAME.fullmatch(app)
                and kind in ("error", "changed")
                and isinstance(event_id, str)
                and NAME.fullmatch(event_id)
            ):
                self.app_event(app, kind, event_id)
                return {"accepted": True}
        raise ValueError("invalid proactive request")
