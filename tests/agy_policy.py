"""Shared fixtures for headless agy launch-gate tests with the policy turned on.

The policy ships off. These helpers write a temporary copy of the profile helper
with `AGY_POLICY_ACTIVE` and schema 7 turned on, and the saved-profile and
environment cases each gate must refuse. Every profile, home directory and
secret here is temporary and fake.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PROFILE_SOURCE = ROOT / "prompts/skills/review-setup/scripts"
FAKE_API_KEY = "fake-gemini-key-for-tests"
CURRENT_ACK = {"notice_version": 1, "accepted_at": "2026-01-01T00:00:00Z"}


def write_active_helper(directory: Path, *, notice_version: int = 1) -> Path:
    """Write review-profile.py, policy on, and its defaults into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    text = (PROFILE_SOURCE / "review-profile.py").read_text(encoding="utf-8")
    replacements = [
        ("\nAGY_POLICY_ACTIVE = False\n", "\nAGY_POLICY_ACTIVE = True\n"),
        ("\nSCHEMA_VERSION = 6\n", "\nSCHEMA_VERSION = 7\n"),
    ]
    if notice_version != 1:
        replacements.append(
            ("\nAGY_NOTICE_VERSION = 1  #", f"\nAGY_NOTICE_VERSION = {notice_version}  #")
        )
    for off, on in replacements:
        assert text.count(off) == 1, off
        text = text.replace(off, on)
    helper = directory / "review-profile.py"
    helper.write_text(text, encoding="utf-8")
    defaults = json.loads((PROFILE_SOURCE / "review-profile.defaults.json").read_text())
    defaults["schema_version"] = 7
    (directory / "review-profile.defaults.json").write_text(json.dumps(defaults))
    return helper


def with_policy(document: dict[str, Any], agy: dict[str, Any] | None) -> dict[str, Any]:
    """A schema 7 copy of `document` holding `agy`, or no answer when None."""
    result = {**json.loads(json.dumps(document)), "schema_version": 7}
    result.pop("agy", None)
    result.pop("min_reader_version", None)
    if agy is not None:
        result["agy"] = agy
        if agy["orchestration"] == "manual":
            result["min_reader_version"] = 7
    return result


def _user_settings(home: Path, text: str) -> None:
    path = home / ".gemini/antigravity-cli/settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _adc(home: Path, env: dict[str, str]) -> None:
    env["AGY_ADC_AUTH"] = "true"


def _nothing(home: Path, env: dict[str, str]) -> None:
    pass


def _conflict(home: Path, env: dict[str, str]) -> None:
    env["AGY_ADC_AUTH"] = "true"
    env["GEMINI_API_KEY"] = FAKE_API_KEY
    _user_settings(home, '{"modelProvider": "gemini"}')


def _ambiguous_provider(home: Path, env: dict[str, str]) -> None:
    env["GEMINI_API_KEY"] = FAKE_API_KEY
    _user_settings(home, '{"modelProvider": "gemini", "ModelProvider": "gemini"}')


def _ambiguous_adc(home: Path, env: dict[str, str]) -> None:
    env["AGY_ADC_AUTH"] = "1"


Setup = Callable[[Path, dict[str, str]], None]

# (case id, saved agy policy or None for unanswered, launch-context setup, helper
# notice version). Each must leave the fake agy unstarted.
BLOCKED_CASES: list[tuple[str, dict[str, Any] | None, Setup, int]] = [
    ("unanswered", None, _adc, 1),
    ("manual", {"plan": "adc", "orchestration": "manual"}, _adc, 1),
    ("consumer-manual", {"plan": "consumer", "orchestration": "manual"}, _nothing, 1),
    (
        "consumer-ack-outdated",
        {"plan": "consumer", "orchestration": "automated", "risk_ack": CURRENT_ACK},
        _nothing,
        2,
    ),
    ("route-conflict", {"plan": "adc", "orchestration": "automated"}, _conflict, 1),
    (
        "ambiguous-provider",
        {"plan": "api-key", "orchestration": "automated"},
        _ambiguous_provider,
        1,
    ),
    ("ambiguous-adc", {"plan": "adc", "orchestration": "automated"}, _ambiguous_adc, 1),
    ("route-mismatch", {"plan": "api-key", "orchestration": "automated"}, _adc, 1),
]
BLOCKED_IDS = [case[0] for case in BLOCKED_CASES]
ALLOWED_POLICY: dict[str, Any] = {"plan": "adc", "orchestration": "automated"}


def allow(home: Path, env: dict[str, str]) -> None:
    """The launch context ALLOWED_POLICY accepts."""
    _adc(home, env)


def launch_context(home: Path, env: dict[str, str]) -> dict[str, str]:
    """An environment with a fresh home and no inherited sign-in selectors."""
    home.mkdir(parents=True, exist_ok=True)
    result = {**env, "HOME": str(home)}
    for name in ("AGY_ADC_AUTH", "GEMINI_API_KEY", "XDG_CONFIG_HOME"):
        result.pop(name, None)
    return result
