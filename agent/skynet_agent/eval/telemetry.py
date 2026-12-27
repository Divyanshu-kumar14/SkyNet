"""Numeric-only task evaluation telemetry; missing usage is not zero usage."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


@dataclass(frozen=True)
class UsageSnapshot:
    requests: int = 0
    reported: int = 0
    prompt: int = 0
    completion: int = 0
    build_attempts: int = 0
    prepared_requests: int = 0
    preparation_ns: int = 0
    frame_cache_hits: int = 0
    grammar_cache_hits: int = 0
    image_uri_bytes: int = 0
    prompt_text_bytes: int = 0
    grammar_bytes: int = 0
    admission_samples: int = 0
    admission_wait_ns: int = 0
    transport_samples: int = 0
    transport_ns: int = 0
    response_bytes: int = 0
    server_timing_samples: int = 0
    server_prompt_ns: int = 0
    server_generation_ns: int = 0
    server_cache_tokens: int = 0

    def server_timings(self, timings: Any) -> UsageSnapshot:
        """Server-reported processing time, not TTFT or isolated vision encoding."""
        if not isinstance(timings, dict):
            return self
        prompt, generation, cache = (
            timings.get("prompt_ms", -1),
            timings.get("predicted_ms", -1),
            timings.get("cache_n", -1),
        )
        if (
            any(
                type(value) not in (int, float) or not 0 <= value <= 86_400_000
                for value in (prompt, generation)
            )
            or type(cache) is not int
            or not 0 <= cache <= 2**31 - 1
        ):
            return self
        assert isinstance(prompt, (int, float)) and isinstance(generation, (int, float))
        assert isinstance(cache, int)
        return replace(
            self,
            server_timing_samples=self.server_timing_samples + 1,
            server_prompt_ns=self.server_prompt_ns + round(prompt * 1_000_000),
            server_generation_ns=self.server_generation_ns + round(generation * 1_000_000),
            server_cache_tokens=self.server_cache_tokens + cache,
        )

    def attempted(self) -> UsageSnapshot:
        return replace(self, requests=self.requests + 1)

    def response(self, usage: Any) -> UsageSnapshot:
        if not isinstance(usage, dict):
            return self
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if type(prompt) is not int or type(completion) is not int:
            return self
        if not (0 <= prompt <= 2**63 - 1 and 0 <= completion <= 2**63 - 1):
            return self
        if "total_tokens" in usage and (
            type(usage["total_tokens"]) is not int or usage["total_tokens"] != prompt + completion
        ):
            return self
        return replace(
            self,
            reported=self.reported + 1,
            prompt=self.prompt + prompt,
            completion=self.completion + completion,
        )


class TaskTelemetry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    http_requests: int = Field(default=0, ge=0)
    usage_reported: int = Field(default=0, ge=0)
    untracked_inferences: int = Field(default=0, ge=0)
    reported_prompt_tokens: int = Field(default=0, ge=0)
    reported_completion_tokens: int = Field(default=0, ge=0)
    build_attempts: int = Field(default=0, ge=0)
    prepared_requests: int = Field(default=0, ge=0)
    preparation_ns: int = Field(default=0, ge=0)
    frame_cache_hits: int = Field(default=0, ge=0)
    grammar_cache_hits: int = Field(default=0, ge=0)
    image_uri_bytes: int = Field(default=0, ge=0)
    prompt_text_bytes: int = Field(default=0, ge=0)
    grammar_bytes: int = Field(default=0, ge=0)
    admission_samples: int = Field(default=0, ge=0)
    admission_wait_ns: int = Field(default=0, ge=0)
    transport_samples: int = Field(default=0, ge=0)
    transport_ns: int = Field(default=0, ge=0)
    response_bytes: int = Field(default=0, ge=0)
    server_timing_samples: int = Field(default=0, ge=0)
    server_prompt_ns: int = Field(default=0, ge=0)
    server_generation_ns: int = Field(default=0, ge=0)
    server_cache_tokens: int = Field(default=0, ge=0)
    recovery_attempts: int = Field(default=0, ge=0)
    recovery_successes: int = Field(default=0, ge=0)
    stale_recoveries: int = Field(default=0, ge=0)
    continuation_attempts: int = Field(default=0, ge=0)
    continuation_accepted: int = Field(default=0, ge=0)
    no_effect_actions: int = Field(default=0, ge=0)
    suppressed_dispatches: int = Field(default=0, ge=0)
    deferred_followups: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def consistent(self) -> TaskTelemetry:
        if (
            self.usage_reported > self.http_requests
            or (
                self.usage_reported == 0
                and (self.reported_prompt_tokens or self.reported_completion_tokens)
            )
            or self.prepared_requests > self.build_attempts
            or self.frame_cache_hits > self.build_attempts
            or self.grammar_cache_hits > self.build_attempts
            or self.admission_samples > self.transport_samples
            or self.admission_wait_ns > self.transport_ns
            or (self.admission_samples == 0 and self.admission_wait_ns)
            or self.transport_samples > self.http_requests
            or self.server_timing_samples > self.http_requests
            or (
                self.server_timing_samples == 0
                and (self.server_prompt_ns or self.server_generation_ns or self.server_cache_tokens)
            )
            or (self.build_attempts == 0 and self.preparation_ns != 0)
            or (
                self.prepared_requests == 0
                and (self.image_uri_bytes or self.prompt_text_bytes or self.grammar_bytes)
            )
            or (self.transport_samples == 0 and (self.transport_ns or self.response_bytes))
            or self.recovery_successes > self.recovery_attempts
            or self.continuation_accepted > self.continuation_attempts
        ):
            raise ValueError("inconsistent task telemetry")
        return self

    def add_usage(self, before: UsageSnapshot | None, after: UsageSnapshot | None) -> None:
        if before is None or after is None:
            self.untracked_inferences += 1
            return
        requests = after.requests - before.requests
        reported = after.reported - before.reported
        prompt = after.prompt - before.prompt
        completion = after.completion - before.completion
        extra = {
            "build_attempts": after.build_attempts - before.build_attempts,
            "prepared_requests": after.prepared_requests - before.prepared_requests,
            "preparation_ns": after.preparation_ns - before.preparation_ns,
            "frame_cache_hits": after.frame_cache_hits - before.frame_cache_hits,
            "grammar_cache_hits": after.grammar_cache_hits - before.grammar_cache_hits,
            "image_uri_bytes": after.image_uri_bytes - before.image_uri_bytes,
            "prompt_text_bytes": after.prompt_text_bytes - before.prompt_text_bytes,
            "grammar_bytes": after.grammar_bytes - before.grammar_bytes,
            "admission_samples": after.admission_samples - before.admission_samples,
            "admission_wait_ns": after.admission_wait_ns - before.admission_wait_ns,
            "transport_samples": after.transport_samples - before.transport_samples,
            "transport_ns": after.transport_ns - before.transport_ns,
            "response_bytes": after.response_bytes - before.response_bytes,
            "server_timing_samples": after.server_timing_samples - before.server_timing_samples,
            "server_prompt_ns": after.server_prompt_ns - before.server_prompt_ns,
            "server_generation_ns": after.server_generation_ns - before.server_generation_ns,
            "server_cache_tokens": after.server_cache_tokens - before.server_cache_tokens,
        }
        if min(requests, reported, prompt, completion, *extra.values()) < 0 or reported > requests:
            self.untracked_inferences += 1
            return
        self.http_requests += requests
        self.usage_reported += reported
        self.reported_prompt_tokens += prompt
        self.reported_completion_tokens += completion
        for name, delta in extra.items():
            setattr(self, name, getattr(self, name) + delta)

    @property
    def usage_complete(self) -> bool:
        return self.untracked_inferences == 0 and self.usage_reported == self.http_requests
