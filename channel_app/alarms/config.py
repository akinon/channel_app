"""Alarm configuration from environment variables.

``ALARM_STALE_FLOWS``
    JSON object ``{"<flow name>": <max silence in minutes>}``. Only these flows
    can raise ``stale`` / ``never_ran`` alarms. Default: none, because the
    template ships with every beat schedule commented out.
``ALARM_REJECTED_WINDOW_MINUTES``
    Look-back window for ``rejected_rows`` alarms. Default 60.
``ALARM_REJECTED_THRESHOLD``
    Rejected rows in the window that raise a ``rejected_rows`` alarm. Default 1.
"""
import json
import os
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

STALE_FLOWS_ENV = "ALARM_STALE_FLOWS"
REJECTED_WINDOW_ENV = "ALARM_REJECTED_WINDOW_MINUTES"
REJECTED_THRESHOLD_ENV = "ALARM_REJECTED_THRESHOLD"


class AlarmConfigError(ValueError):
    """Raised for an invalid alarm env variable; names the variable."""


@dataclass(frozen=True)
class AlarmConfig:
    stale_flows: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    rejected_window_minutes: int = 60
    rejected_threshold: int = 1


def _positive_int(name: str, raw: str) -> int:
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise AlarmConfigError(f"{name} must be a positive integer, got {raw!r}")
    if value < 1:
        raise AlarmConfigError(f"{name} must be a positive integer, got {raw!r}")
    return value


def _stale_flows(raw: str) -> Mapping[str, int]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AlarmConfigError(
            f"{STALE_FLOWS_ENV} must be a JSON object like "
            f'{{"Insert Products": 120}}: {exc}'
        )
    if not isinstance(data, dict):
        raise AlarmConfigError(
            f"{STALE_FLOWS_ENV} must be a JSON object of flow name -> minutes"
        )
    flows = {}
    for name, minutes in data.items():
        if not isinstance(name, str) or not name.strip():
            raise AlarmConfigError(f"{STALE_FLOWS_ENV} has an empty flow name")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
            raise AlarmConfigError(
                f"{STALE_FLOWS_ENV}[{name!r}] must be a positive integer "
                f"(minutes), got {minutes!r}"
            )
        flows[name] = minutes
    return MappingProxyType(flows)


def load_alarm_config(environ: Optional[Mapping[str, str]] = None) -> AlarmConfig:
    env = os.environ if environ is None else environ
    kwargs = {}
    if env.get(STALE_FLOWS_ENV):
        kwargs["stale_flows"] = _stale_flows(env[STALE_FLOWS_ENV])
    if env.get(REJECTED_WINDOW_ENV):
        kwargs["rejected_window_minutes"] = _positive_int(
            REJECTED_WINDOW_ENV, env[REJECTED_WINDOW_ENV]
        )
    if env.get(REJECTED_THRESHOLD_ENV):
        kwargs["rejected_threshold"] = _positive_int(
            REJECTED_THRESHOLD_ENV, env[REJECTED_THRESHOLD_ENV]
        )
    return AlarmConfig(**kwargs)
