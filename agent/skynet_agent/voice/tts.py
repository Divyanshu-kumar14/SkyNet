"""Optional local text-to-speech output, disabled by default.

The initial voice phase ships push-to-talk ASR and text input only. TTS is
kept separate and intentionally disabled:

- No Piper dependency is added. The maintained Piper engine is GPL-3.0 and
  every voice model carries its own license/terms that must be evaluated
  separately from the MIT core. Shipping or installing it without that review
  would silently change the project's dependency and licensing posture.
- The disabled implementation still satisfies the ``SpeechOutput`` contract
  and never claims audio was produced.
- Controllers treat an active ``SpeechOutput`` as an uplink-mute condition so
  captured audio cannot be transcribed (and therefore cannot self-trigger a
  command) while the agent is speaking. This is mute-uplink-during-TTS, not a
  full-duplex acoustic echo-cancellation claim.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .capture import VoiceError

TTS_LICENSING_NOTE = (
    "TTS is optional and disabled; Piper is GPL-3.0 and each voice has "
    "separate license terms not reviewed or bundled here. Uplink is muted "
    "while TTS is active instead of claiming full-duplex echo cancellation."
)


class SpeechOutputError(VoiceError):
    """Raised when speech output fails."""


@runtime_checkable
class SpeechOutput(Protocol):
    """Minimal speech output abstraction for optional local TTS."""

    @property
    def active(self) -> bool: ...

    def speak(self, text: str, *, timeout_s: float | None = None) -> bool: ...

    def cancel(self) -> None: ...


class DisabledSpeechOutput:
    """Null speech output used while licensed TTS is not enabled.

    Limitation: no audio is synthesized. ``speak()`` returns ``False`` and
    ``active`` stays ``False``; this does not claim a working Piper backend.
    """

    backend = "disabled"
    reason = "tts_disabled_no_licensed_backend"
    licensing_note = TTS_LICENSING_NOTE

    def __init__(self) -> None:
        self._cancelled = 0
        self.last_reason = self.reason

    @property
    def active(self) -> bool:
        return False

    @property
    def cancelled_count(self) -> int:
        return self._cancelled

    def speak(self, text: str, *, timeout_s: float | None = None) -> bool:
        if not isinstance(text, str):
            raise SpeechOutputError("TTS text must be a string")
        if timeout_s is not None and (
            isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0
        ):
            raise SpeechOutputError("TTS timeout must be positive")
        self.last_reason = self.reason
        return False

    def cancel(self) -> None:
        self._cancelled += 1


NullSpeechOutput = DisabledSpeechOutput


def uplink_muted(speech_output: SpeechOutput | None) -> bool:
    """Return True while speech output is active (fail closed on error)."""

    if speech_output is None:
        return False
    try:
        return bool(speech_output.active)
    except Exception:
        return True
