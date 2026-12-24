"""Python policy mirror and typed decision helpers.

The daemon is authoritative; this module lets the Python agent predict and
explain decisions with the same fixed evaluation order and typed reasons.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Self, cast

from pydantic import ValidationError

from .action import ActionProposal
from .protocol import Op, SessionBudget, validate_action_value
from .redact import SecretDetector

type SessionMode = Literal["strict", "balanced", "permissive"]


class DecisionKind(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"
    ASK = "ask"


class AllowReason(StrEnum):
    DAEMON_LOCAL_NO_EFFECT = "daemon_local_no_effect"
    ROUTINE_ADAPTER_VERIFIED = "routine_adapter_verified"


class ConfirmReason(StrEnum):
    STRICT_MODE_REQUIRES_CONFIRMATION = "strict_mode_requires_confirmation"
    TRUSTED_EFFECT_NEEDS_APPROVAL = "trusted_effect_needs_approval"
    UNKNOWN_RAW_INPUT = "unknown_raw_input"
    UNVERIFIED_EFFECT = "unverified_effect"
    TARGET_NOT_ALLOWED = "target_not_allowed"


class AskReason(StrEnum):
    AMBIGUOUS_USER_INTENT = "ambiguous_user_intent"
    MODEL_UNSURE = "model_unsure"


class BudgetLimit(StrEnum):
    STEPS = "steps"
    SECONDS = "seconds"
    CLOUD_CALLS = "cloud_calls"
    ACTION_RATE = "action_rate"
    CONSECUTIVE_FAILURES = "consecutive_failures"
    TYPED_CHARS = "typed_chars"


class DenyReason(StrEnum):
    SCHEMA_INVALID = "schema_invalid"
    OP_NOT_ALLOWED = "op_not_allowed"
    ACTION_NOT_ALLOWED = "action_not_allowed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TYPED_CHARS_BUDGET_EXCEEDED = "typed_chars_budget_exceeded"
    SESSION_NOT_ACTIVE = "session_not_active"
    DEFAULT_DENY_RULE = "default_deny_rule"
    TERMINAL_COMMAND_DENIED = "terminal_command_denied"
    CREDENTIAL_EXPORT = "credential_export"
    DANGEROUS_COMMAND = "dangerous_command"
    EFFECT_DENIED = "effect_denied"
    UNKNOWN_ADAPTER = "unknown_adapter"
    EFFECT_LABEL_REJECTED = "effect_label_rejected"
    EXECUTABLE_NOT_ALLOWLISTED = "executable_not_allowlisted"
    COMMAND_NOT_ALLOWLISTED = "command_not_allowlisted"
    STALE_TARGET = "stale_target"
    TARGET_NOT_ALLOWED = "target_not_allowed"
    OUT_OF_RANGE = "out_of_range"


@dataclass(frozen=True)
class PolicyDecision:
    """A typed policy decision with a stable machine-readable reason."""

    kind: DecisionKind
    reason: str
    detail: str | None = None

    @classmethod
    def allow(cls, reason: AllowReason) -> Self:
        return cls(DecisionKind.ALLOW, reason.value)

    @classmethod
    def confirm(cls, reason: ConfirmReason) -> Self:
        return cls(DecisionKind.CONFIRM, reason.value)

    @classmethod
    def deny(cls, reason: DenyReason, detail: str | None = None) -> Self:
        return cls(DecisionKind.DENY, reason.value, detail)

    @classmethod
    def ask(cls, reason: AskReason) -> Self:
        return cls(DecisionKind.ASK, reason.value)

    @property
    def is_allow(self) -> bool:
        return self.kind is DecisionKind.ALLOW

    @property
    def is_confirm(self) -> bool:
        return self.kind is DecisionKind.CONFIRM

    @property
    def is_deny(self) -> bool:
        return self.kind is DecisionKind.DENY

    @property
    def is_ask(self) -> bool:
        return self.kind is DecisionKind.ASK

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"decision": self.kind.value, "reason": self.reason}
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


@dataclass
class BudgetSnapshot:
    max_steps: int = 40
    steps_used: int = 0
    max_seconds: int = 300
    elapsed_seconds: int = 0
    max_cloud_calls: int = 10
    cloud_calls_used: int = 0
    action_rate_per_s: int = 10
    actions_last_second: int = 0
    max_consecutive_failures: int = 3
    consecutive_failures: int = 0
    max_typed_chars_per_action: int = 4000

    @classmethod
    def from_budget(cls, budget: SessionBudget) -> Self:
        return cls(
            max_steps=budget.max_steps,
            max_seconds=budget.max_seconds,
            max_cloud_calls=budget.max_cloud_calls,
            action_rate_per_s=budget.action_rate_per_s,
            max_consecutive_failures=budget.max_consecutive_failures,
            max_typed_chars_per_action=budget.max_typed_chars_per_action,
        )

    def exhausted(self) -> BudgetLimit | None:
        if self.steps_used >= self.max_steps:
            return BudgetLimit.STEPS
        if self.elapsed_seconds >= self.max_seconds:
            return BudgetLimit.SECONDS
        if self.max_cloud_calls > 0 and self.cloud_calls_used >= self.max_cloud_calls:
            return BudgetLimit.CLOUD_CALLS
        if self.actions_last_second >= self.action_rate_per_s:
            return BudgetLimit.ACTION_RATE
        if self.consecutive_failures >= self.max_consecutive_failures:
            return BudgetLimit.CONSECUTIVE_FAILURES
        return None

    def has_capacity(self) -> bool:
        return self.exhausted() is None


@dataclass(frozen=True)
class ObservationState:
    target_kind: Literal["window", "monitor"]
    identity: str
    seq: int

    def is_fresh_for(self, proposal: ActionProposal) -> bool:
        target = proposal.target
        if target.observation_seq != self.seq:
            return False
        if target.kind != self.target_kind:
            return False
        identity = target.address if target.kind == "window" else target.connector
        return identity == self.identity


@dataclass(frozen=True)
class TrustedAdapter:
    effect: str
    is_routine: bool

    @classmethod
    def routine(cls, effect: str) -> Self:
        return cls(effect=effect, is_routine=True)

    @classmethod
    def consequential(cls, effect: str) -> Self:
        return cls(effect=effect, is_routine=False)


_CONFIRM_EFFECTS = frozenset(
    {
        "send",
        "delete",
        "purchase",
        "upload",
        "share",
        "permission",
        "package_install",
    }
)
_RAW_INPUT = frozenset({"move", "click", "scroll", "type", "key", "drag"})
_DAEMON_LOCAL = frozenset(
    {"wait", "overlay.point", "overlay.circle", "overlay.text", "overlay.clear", "stop"}
)
_DANGEROUS_TOOLS = frozenset(
    {
        "sudo",
        "su",
        "pkexec",
        "doas",
        "mkfs",
        "dd",
        "fdisk",
        "parted",
        "wipefs",
        "shred",
        "grub-install",
        "efibootmgr",
    }
)


@dataclass
class PolicyConfig:
    allowed_ops: frozenset[Op] = frozenset(
        {
            "session.start",
            "session.end",
            "session.rebind",
            "session.status",
            "context.get",
            "action.propose",
            "frame.get",
            "frame.release",
        }
    )
    allowed_actions: frozenset[str] | None = None
    trusted_adapters: dict[str, TrustedAdapter] = field(default_factory=dict)
    allowed_commands: set[str] = field(default_factory=set)
    allowed_executables: set[str] = field(default_factory=set)
    allowed_targets: set[str] | None = None
    confirm_effects: frozenset[str] = _CONFIRM_EFFECTS
    deny_effects: frozenset[str] = frozenset()

    def trust_adapter(self, name: str, adapter: TrustedAdapter) -> Self:
        self.trusted_adapters[name] = adapter
        return self

    def allow_command(self, command: str) -> Self:
        self.allowed_commands.add(command)
        return self

    def allow_executable(self, executable: str) -> Self:
        self.allowed_executables.add(executable)
        return self

    def allow_target(self, target: str) -> Self:
        if self.allowed_targets is None:
            self.allowed_targets = set()
        self.allowed_targets.add(target)
        return self


@dataclass
class PolicyContext:
    mode: SessionMode
    session_acting: bool
    budget: BudgetSnapshot
    observation: ObservationState | None = None


class PolicyEngine:
    """Stateless policy evaluation in the fixed contract order."""

    def __init__(self, config: PolicyConfig | None = None) -> None:
        self.config = config if config is not None else PolicyConfig()

    def evaluate_op(self, op: Op) -> PolicyDecision:
        if op in self.config.allowed_ops:
            return PolicyDecision.allow(AllowReason.DAEMON_LOCAL_NO_EFFECT)
        return PolicyDecision.deny(DenyReason.OP_NOT_ALLOWED)

    def evaluate_json(self, value: dict[str, Any], context: PolicyContext) -> PolicyDecision:
        try:
            proposal = validate_action_value(value)
        except Exception as exc:  # ProtocolError carries a typed wire code
            code = getattr(exc, "code", "schema_invalid")
            return PolicyDecision.deny(DenyReason.SCHEMA_INVALID, str(code))
        return self.evaluate_proposal(proposal, context)

    def evaluate_proposal(
        self,
        proposal: ActionProposal,
        context: PolicyContext,
    ) -> PolicyDecision:
        # 1. Schema valid?
        try:
            ActionProposal.model_validate(proposal.model_dump(by_alias=True, exclude_none=True))
        except ValidationError:
            return PolicyDecision.deny(DenyReason.SCHEMA_INVALID)

        action_name = proposal.action
        # 2. Action allowlist?
        if (
            self.config.allowed_actions is not None
            and action_name not in self.config.allowed_actions
        ):
            return PolicyDecision.deny(DenyReason.ACTION_NOT_ALLOWED)

        # 3. Budget available?
        limit = context.budget.exhausted()
        if limit is not None:
            return PolicyDecision.deny(DenyReason.BUDGET_EXHAUSTED, limit.value)
        typed_text = _typed_text(proposal)
        if typed_text is not None and len(typed_text) > context.budget.max_typed_chars_per_action:
            return PolicyDecision.deny(DenyReason.TYPED_CHARS_BUDGET_EXCEEDED)

        # 4. Session acting?
        if not context.session_acting:
            return PolicyDecision.deny(DenyReason.SESSION_NOT_ACTIVE)

        # 5. Deny rules.
        deny = self._deny_rule(proposal)
        if deny is not None:
            return deny

        verified_adapter: TrustedAdapter | None = None
        if action_name.startswith("adapter."):
            adapter_name = action_name.removeprefix("adapter.")
            adapter = self.config.trusted_adapters.get(adapter_name)
            if adapter is None:
                return PolicyDecision.deny(DenyReason.UNKNOWN_ADAPTER)
            if adapter.effect != proposal.effect:
                return PolicyDecision.deny(DenyReason.EFFECT_LABEL_REJECTED)
            if adapter.effect in self.config.deny_effects:
                return PolicyDecision.deny(DenyReason.EFFECT_DENIED, adapter.effect)
            param_deny = _validate_adapter_parameters(
                adapter_name,
                adapter.effect,
                proposal.parameters,
                self.config,
            )
            if param_deny is not None:
                return param_deny
            verified_adapter = adapter

        # 6. Target fresh? Stale non-daemon-local targets fail closed before confirm rules.
        if action_name not in _DAEMON_LOCAL:
            if context.observation is None or not context.observation.is_fresh_for(proposal):
                return PolicyDecision.deny(DenyReason.STALE_TARGET)

        # 7. Target allowed? Strict mode fails closed with Deny before confirm rules.
        if self.config.allowed_targets is not None:
            identity = _target_identity(proposal)
            if identity not in self.config.allowed_targets:
                if context.mode == "strict":
                    return PolicyDecision.deny(DenyReason.TARGET_NOT_ALLOWED)
                return PolicyDecision.confirm(ConfirmReason.TARGET_NOT_ALLOWED)

        # 8. Trusted effect needs approval?
        if verified_adapter is not None:
            if (
                not verified_adapter.is_routine
                or verified_adapter.effect in self.config.confirm_effects
            ):
                return PolicyDecision.confirm(ConfirmReason.TRUSTED_EFFECT_NEEDS_APPROVAL)
            if context.mode == "strict":
                return PolicyDecision.confirm(ConfirmReason.STRICT_MODE_REQUIRES_CONFIRMATION)

        # 9. Unknown raw input? Never automatically allowed.
        if action_name in _RAW_INPUT:
            return PolicyDecision.confirm(ConfirmReason.UNKNOWN_RAW_INPUT)

        if verified_adapter is None and action_name not in _DAEMON_LOCAL:
            return PolicyDecision.confirm(ConfirmReason.UNVERIFIED_EFFECT)

        # 10. Adapter-verified routine allow (or daemon-local no-effect).
        if verified_adapter is not None:
            if verified_adapter.is_routine:
                return PolicyDecision.allow(AllowReason.ROUTINE_ADAPTER_VERIFIED)
            return PolicyDecision.confirm(ConfirmReason.TRUSTED_EFFECT_NEEDS_APPROVAL)
        if action_name in _DAEMON_LOCAL:
            return PolicyDecision.allow(AllowReason.DAEMON_LOCAL_NO_EFFECT)
        return PolicyDecision.deny(DenyReason.DEFAULT_DENY_RULE, "no matching allow rule")

    def _deny_rule(self, proposal: ActionProposal) -> PolicyDecision | None:
        action = proposal.action
        if action == "terminal.command":
            return PolicyDecision.deny(DenyReason.TERMINAL_COMMAND_DENIED)
        if action == "type" and proposal.text is not None:
            if (
                _contains_credential(proposal.text)
                or SecretDetector().classify(proposal.text) == "deny"
            ):
                return PolicyDecision.deny(DenyReason.CREDENTIAL_EXPORT)
            if any(c in proposal.text for c in "\r\n\0\x85\u2028\u2029"):
                return PolicyDecision.deny(DenyReason.DEFAULT_DENY_RULE, "unsafe_raw_text")
        if action == "launch":
            command = proposal.command or ""
            if _is_dangerous_command(command):
                return PolicyDecision.deny(DenyReason.DANGEROUS_COMMAND)
            if command not in self.config.allowed_commands:
                return PolicyDecision.deny(DenyReason.COMMAND_NOT_ALLOWLISTED)
        if action == "run_program":
            executable = proposal.executable or ""
            if proposal.shell is not False:
                return PolicyDecision.deny(DenyReason.SCHEMA_INVALID)
            argv = proposal.argv or []
            if _is_dangerous_program(executable, argv):
                return PolicyDecision.deny(DenyReason.DANGEROUS_COMMAND)
            if executable not in self.config.allowed_executables:
                return PolicyDecision.deny(DenyReason.EXECUTABLE_NOT_ALLOWLISTED)
        return None


def _validate_adapter_parameters(
    adapter_name: str,
    effect: str,
    parameters: dict[str, Any] | None,
    config: PolicyConfig,
) -> PolicyDecision | None:
    if not isinstance(parameters, dict):
        return PolicyDecision.deny(
            DenyReason.DEFAULT_DENY_RULE,
            f"invalid_{adapter_name}_parameters",
        )

    def invalid(detail: str | None = None) -> PolicyDecision:
        return PolicyDecision.deny(
            DenyReason.DEFAULT_DENY_RULE,
            detail or f"invalid_{adapter_name}_parameters",
        )

    def require_str(key: str, max_len: int) -> str | None:
        val = parameters.get(key)
        if not isinstance(val, str) or not val or len(val) > max_len:
            return None
        if "\x00" in val or "\r" in val or "\n" in val:
            return None
        return val

    def only_keys(allowed: set[str]) -> bool:
        return set(parameters).issubset(allowed)

    if effect == "permission":
        if not only_keys({"scope", "subject", "action"}):
            return invalid("invalid_permission_parameters")
        scope = require_str("scope", 64)
        subject = require_str("subject", 128)
        action = require_str("action", 32)
        if scope not in {"app", "workspace", "clipboard", "mic", "camera", "notifications"}:
            return invalid("invalid_permission_parameters")
        if action not in {"grant", "revoke"}:
            return invalid("invalid_permission_parameters")
        if (
            subject is None
            or not _is_safe_identifier(subject)
            or subject.lower() in {"root", "sudoers", "wheel"}
        ):
            return invalid("invalid_permission_parameters")
        return None

    if effect == "package_install":
        if not only_keys({"manager", "operation", "package"}):
            return invalid("invalid_package_install_parameters")
        manager = require_str("manager", 32)
        operation = require_str("operation", 32)
        package = require_str("package", 128)
        if manager not in {"pacman", "flatpak"}:
            return invalid("invalid_package_install_parameters")
        if operation not in {"install", "remove"}:
            return invalid("invalid_package_install_parameters")
        if package is None or not _is_safe_package_name(package):
            return invalid("invalid_package_install_parameters")
        return None

    if effect == "delete":
        if not only_keys({"path", "mode"}):
            return invalid("invalid_delete_parameters")
        path = require_str("path", 512)
        if path is None:
            return invalid("invalid_delete_parameters")
        if "mode" in parameters and parameters["mode"] != "trash":
            return invalid("invalid_delete_mode")
        if _is_dangerous_delete_path(path):
            return invalid("mass_deletion_denied")
        return None

    if effect == "send":
        if not only_keys({"draft_id", "recipient"}):
            return invalid("invalid_send_parameters")
        if require_str("draft_id", 128) is None or require_str("recipient", 256) is None:
            return invalid("invalid_send_parameters")
        return None

    if effect == "launch":
        if not only_keys({"command", "workspace"}):
            return invalid("invalid_launch_parameters")
        command = require_str("command", 128)
        if command is None:
            return invalid("invalid_launch_parameters")
        if _is_dangerous_command(command):
            return PolicyDecision.deny(DenyReason.DANGEROUS_COMMAND)
        if command not in config.allowed_commands:
            return PolicyDecision.deny(DenyReason.COMMAND_NOT_ALLOWLISTED)
        if "workspace" in parameters:
            ws = parameters["workspace"]
            if isinstance(ws, bool) or not isinstance(ws, int) or ws < 1 or ws > 2**32 - 1:
                return invalid("invalid_launch_parameters")
        return None

    if effect == "workspace":
        if not only_keys({"workspace", "address", "class"}):
            return invalid("invalid_workspace_parameters")
        ws = parameters.get("workspace")
        if isinstance(ws, bool) or not isinstance(ws, int) or ws < 1 or ws > 2**32 - 1:
            return invalid("invalid_workspace_parameters")
        if "address" in parameters:
            addr = require_str("address", 64)
            if addr is None or not _is_safe_identifier(addr):
                return invalid("invalid_workspace_parameters")
        if "class" in parameters:
            cls_name = require_str("class", 128)
            if cls_name is None or not _is_safe_identifier(cls_name):
                return invalid("invalid_workspace_parameters")
        return None

    if effect == "focus":
        if not only_keys({"address", "class"}):
            return invalid("invalid_focus_parameters")
        has_addr = "address" in parameters
        has_cls = "class" in parameters
        if has_addr == has_cls:
            return invalid("invalid_focus_parameters")
        if has_addr:
            addr = require_str("address", 64)
            if addr is None or not _is_safe_identifier(addr):
                return invalid("invalid_focus_parameters")
        else:
            cls_name = require_str("class", 128)
            if cls_name is None or not _is_safe_identifier(cls_name):
                return invalid("invalid_focus_parameters")
        return None

    if effect == "media":
        if not only_keys({"kind", "action", "player", "percent", "delta", "sink"}):
            return invalid("invalid_media_parameters")
        kind = require_str("kind", 32)
        action = require_str("action", 32)
        if kind == "transport":
            if action not in {"play", "pause", "play_pause", "next", "previous", "stop"}:
                return invalid("invalid_media_parameters")
            if any(k in parameters for k in ("percent", "delta", "sink")):
                return invalid("invalid_media_parameters")
            if "player" in parameters:
                player = require_str("player", 128)
                if player is None or not _is_safe_identifier(player):
                    return invalid("invalid_media_parameters")
            return None
        if kind == "volume":
            if action not in {"set", "adjust", "mute", "unmute", "toggle_mute"}:
                return invalid("invalid_media_parameters")
            if "player" in parameters:
                return invalid("invalid_media_parameters")
            if action == "set":
                pct = parameters.get("percent")
                if isinstance(pct, bool) or not isinstance(pct, int) or pct < 0 or pct > 150:
                    return invalid("invalid_media_parameters")
            elif action == "adjust":
                delta = parameters.get("delta")
                if (
                    isinstance(delta, bool)
                    or not isinstance(delta, int)
                    or delta < -100
                    or delta > 100
                ):
                    return invalid("invalid_media_parameters")
            elif "percent" in parameters or "delta" in parameters:
                return invalid("invalid_media_parameters")
            if "sink" in parameters:
                sink = require_str("sink", 64)
                if sink not in {"@DEFAULT_AUDIO_SINK@", "@DEFAULT_SINK@"}:
                    return invalid("invalid_media_parameters")
            return None
        return invalid("invalid_media_parameters")

    return None


def _is_safe_identifier(value: str) -> bool:
    return bool(value) and all(ch.isalnum() or ch in "._-:" for ch in value)


def _is_safe_package_name(value: str) -> bool:
    if not value:
        return False
    first = value[0]
    if not (first.isascii() and (first.islower() or first.isdigit())):
        return False
    return all(ch.isascii() and (ch.islower() or ch.isdigit() or ch in ".+_-") for ch in value)


def _is_dangerous_delete_path(path: str) -> bool:
    trimmed = path.strip()
    collapsed = re.sub(r"/+", "/", trimmed)
    lowered = collapsed.lower()
    if (
        not collapsed
        or collapsed in {"/", ".", "..", "~"}
        or collapsed.startswith("~/")
        or lowered == "$home"
        or lowered.startswith("$home/")
        or lowered.startswith("${home}")
        or ".." in collapsed.split("/")
    ):
        return True
    parts = [part for part in collapsed.split("/") if part]
    if parts and parts[0] == "home":
        if len(parts) <= 2:
            return True
        if len(parts) == 3 and parts[2] in {"*", ".*", "."}:
            return True
    if parts and parts[0] == "root":
        if len(parts) == 1 or (len(parts) == 2 and parts[1] in {"*", ".*", "."}):
            return True
    return collapsed.rstrip("/") in {
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/dev",
        "/proc",
        "/sys",
        "/home",
        "/root",
    }


def _typed_text(proposal: ActionProposal) -> str | None:
    if proposal.action == "type":
        return proposal.text
    if proposal.action == "terminal.command":
        return proposal.utf8_command_with_enter
    return None


def _target_identity(proposal: ActionProposal) -> str:
    target = proposal.target
    if target.kind == "window":
        return target.address or ""
    return target.connector or ""


_SK_KEY_RE = re.compile(r"(?<![a-z0-9])sk-[a-z0-9_-]{6,}")


def _contains_credential(text: str) -> bool:
    normalized = text.lower()
    return (
        ("-----begin" in normalized and "private key" in normalized)
        or bool(_SK_KEY_RE.search(normalized))
        or "ghp_" in normalized
        or "bearer " in normalized
        or "password=" in normalized
        or "api_key=" in normalized
    )


def _is_dangerous_command(command: str) -> bool:
    normalized = command.strip().lower()
    first = normalized.split(maxsplit=1)[0] if normalized else ""
    basename = first.rstrip(";").rsplit("/", 1)[-1]
    if basename in _DANGEROUS_TOOLS:
        return True
    if (
        "rm -rf /" in normalized
        or "rm -fr /" in normalized
        or "rm -rf ~" in normalized
        or "rm -rf $home" in normalized
        or "chmod 777 /" in normalized
        or ("curl" in normalized and ("| sh" in normalized or "| bash" in normalized))
        or ("wget" in normalized and ("| sh" in normalized or "| bash" in normalized))
    ):
        return True
    return False


def _is_dangerous_program(executable: str, argv: list[str]) -> bool:
    basename = executable.rsplit("/", 1)[-1]
    if basename in _DANGEROUS_TOOLS:
        return True
    joined = " ".join(argv).lower()
    if basename == "rm":
        recursive = any(
            arg == "--recursive"
            or (arg.startswith("-") and not arg.startswith("--") and ("r" in arg or "R" in arg))
            for arg in argv
        )
        force = any(
            arg == "--force" or (arg.startswith("-") and not arg.startswith("--") and "f" in arg)
            for arg in argv
        )
        dangerous_target = any(
            not arg.startswith("-") and _is_dangerous_delete_path(arg) for arg in argv
        )
        if recursive and force and dangerous_target:
            return True
    if (
        basename in {"sh", "bash", "zsh"}
        and ("curl" in joined or "wget" in joined)
        and ("| sh" in joined or "| bash" in joined or "-c" in joined)
    ):
        return True
    return False


__all__ = [
    "AllowReason",
    "AskReason",
    "BudgetLimit",
    "BudgetSnapshot",
    "ConfirmReason",
    "DecisionKind",
    "DenyReason",
    "ObservationState",
    "PolicyConfig",
    "PolicyContext",
    "PolicyDecision",
    "PolicyEngine",
    "SessionMode",
    "TrustedAdapter",
]


def _cast_op(value: str) -> Op:
    return cast(Op, value)
