# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Configuration (SPEC §3.7).

The host keeps `~/.config/sha/config.toml`; the agent container reads the same file mounted at
`/config/config.toml`. Paths inside the container are fixed (/data, /config) and the service
addresses come from the Quadlet units, so the TOML only holds what a person chooses.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HOME_CONFIG = Path(os.environ.get("SHA_CONFIG", Path.home() / ".config" / "sha" / "config.toml"))
HOME_DATA = Path(os.environ.get("SHA_DATA", Path.home() / ".local" / "share" / "sha"))

DEFAULT_TOML = """\
# sha configuration (SPEC §3.7). Edit, then `sha restart`.

[gateway]
url = "{gateway_url}"
pin = "{pin}"
app = "{app_url}"          # where pairing links open the sha app

[household]
name = "{name}"
timezone = "{timezone}"
language = "{language}"   # the browser's language (Accept-Language); `sha install` after a change

[models]
dir = "{models_dir}"
device = "{device}"   # or "cpu" ("gpu"): the model runs from RAM, slower; `sha install`, then `sha restart`
model = "{model}"   # the model the household starts on and `sha models download` gets; Settings → Model changes it

{settings}"""


@dataclass(frozen=True)
class Setting:
    """One choice a person makes in config.toml: its one default, written once (SPEC §3.7)."""

    section: str
    key: str  # in the TOML
    default: bool | int | float
    note: str
    field: str  # on Config
    scale: float = 1  # TOML unit → Config unit (hours → seconds)


SETTINGS = (
    Setting(
        "agent", "max_model_calls_per_task", 40, "the step limit: stops a model stuck in a loop", "max_model_calls"
    ),
    Setting("agent", "history_sync_days", 30, "the most a device may cache or re-sync", "history_sync_days"),
    Setting("agent", "push_preview", False, "true: notifications show the first line of the reply", "push_preview"),
    Setting(
        "update", "auto", True, "release installs: match the gateway's release, installing it when idle", "update_auto"
    ),
)


def _toml(value: bool | int | float) -> str:
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def settings_toml(chosen: dict[str, bool | int | float] | None = None) -> str:
    """The settings sections of a new config.toml, from SETTINGS; `chosen` ("section.key") replaces defaults."""
    chosen = chosen or {}
    out = []
    for section in dict.fromkeys(s.section for s in SETTINGS):
        out.append(f"[{section}]")
        out += [
            f"{s.key} = {_toml(chosen.get(f'{s.section}.{s.key}', s.default))}  # {s.note}"
            for s in SETTINGS
            if s.section == section
        ]
        out.append("")
    return "\n".join(out)


def _default(name: str):
    """A Config field's default when a setting gives it: SETTINGS is the only place it's written."""
    s = next(s for s in SETTINGS if s.field == name)
    return type(s.default)(s.default * s.scale) if not isinstance(s.default, bool) else s.default


LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[A-Z]{2})?$")


def language_tag(value: str) -> str:
    """'en_GB.UTF-8' or 'en-GB' → 'en-GB'; anything else → 'en-GB'."""
    tag = str(value).split(".", 1)[0].split("@", 1)[0].replace("_", "-")
    parts = tag.split("-")
    tag = parts[0].lower() + (f"-{parts[1].upper()}" if len(parts) > 1 else "")
    return tag if LANGUAGE.match(tag) else "en-GB"


def host_language() -> str:
    """The computer's own language, for the browser (SPEC §3.4): its LANG, else en-GB."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "")
        if value and value not in ("C", "POSIX") and not value.startswith(("C.", "POSIX.")):
            return language_tag(value)
    return "en-GB"


# Presets no release ships any more, to the one a saved choice (`[models] model`, model.json) now means.
RENAMED = {
    old: "bonsai-2.5-27b-ptq1"  # Qwen3.6 35B, Qwen3.8 27B, Qwen3.5 4B, then Bonsai 2 9B removed
    for old in (
        "qwen3.6-35b-12gb",
        "qwen3.6-35b",
        "qwen3.6-35b-8gb",
        "qwen3.8-27b",
        "qwen3.5-4b",
        "bonsai-2-9b-ptq1",
    )
}


def renamed(name: str) -> str:
    """The preset a saved name means now: a `<name>-128k` copy, from when each preset had two contexts, is its own
    preset (SPEC §3.2.43); a preset no release ships, the one in RENAMED."""
    base = name.removesuffix("-128k")
    return RENAMED.get(base, base)


DEVICES = ("gpu", "cpu")


def _device(value: object) -> str:
    """Where the model runs (SPEC §3.2); anything else is a mistake to say, not to guess."""
    if value not in DEVICES:
        raise ValueError(f'[models] device is "gpu" or "cpu", not {value!r}')
    return str(value)


@dataclass(frozen=True)
class Config:
    gateway_url: str
    gateway_pin: str
    household_name: str = "Home"
    timezone: str = "Europe/London"
    language: str = "en-GB"  # the browser's language, a BCP 47 tag (SPEC §3.4)
    models_dir: Path = Path.home() / "sha-models"
    models_device: str = "gpu"  # "gpu" or "cpu" (SPEC §3.2)
    max_model_calls: int = _default("max_model_calls")
    source_url: str = "https://github.com/axxlabs/sha-local-llm"  # named in `help` (AGPL §13, SPEC §10.1)
    app_url: str = "https://app.sha.axxlabs.ai"  # where pairing links open the app (SPEC §6.4)
    device_url: str = ""  # the gateway's device endpoint, for the pairing link; derived from gateway_url if empty
    history_sync_days: int = _default("history_sync_days")
    push_preview: bool = _default("push_preview")
    update_auto: bool = _default("update_auto")
    # Service addresses (inside the containers' networks; overridable for development and tests).
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("SHA_DATA_DIR", "/data")))
    llm_url: str = field(default_factory=lambda: os.environ.get("SHA_LLM_URL", "http://sha-llm:8081/v1"))
    llm_upstream_url: str = field(  # the second model server, upstream llama.cpp (SPEC §3.2)
        default_factory=lambda: os.environ.get("SHA_LLM_UPSTREAM_URL", "http://sha-llm-upstream:8081/v1")
    )
    llm_model: str = field(default_factory=lambda: os.environ.get("SHA_LLM_MODEL", "bonsai-2.5-27b-ptq1"))
    browser_url: str = field(default_factory=lambda: os.environ.get("SHA_BROWSER_URL", "http://sha-browser:8930"))
    data_key_file: Path = field(default_factory=lambda: Path(os.environ.get("SHA_DATA_KEY_FILE", "/run/sha/data-key")))
    context_tokens: int = field(default_factory=lambda: int(os.environ.get("SHA_CONTEXT_TOKENS", "131072")))

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or Path(os.environ.get("SHA_CONFIG_FILE", "/config/config.toml"))
        raw = tomllib.loads(path.read_text())
        gw, hh, models = raw.get("gateway", {}), raw.get("household", {}), raw.get("models", {})
        agent = raw.get("agent", {})
        chosen = {}
        if "model" in models:  # else the default (SHA_LLM_MODEL in the environment, or the field's own)
            chosen["llm_model"] = renamed(str(models["model"]))
        for setting in SETTINGS:  # every choice from its section, with its one default
            value = raw.get(setting.section, {}).get(setting.key, setting.default)
            if isinstance(setting.default, bool):
                chosen[setting.field] = bool(value)
            else:
                chosen[setting.field] = type(setting.default)(value) * setting.scale
        d = {f: cls.__dataclass_fields__[f].default for f in ("household_name", "timezone", "source_url", "app_url")}
        return cls(
            gateway_url=os.environ.get("SHA_GATEWAY_URL", gw["url"]),
            gateway_pin=gw["pin"],
            household_name=hh.get("name", d["household_name"]),
            timezone=hh.get("timezone", d["timezone"]),
            language=language_tag(hh.get("language") or host_language()),
            # In the agent's container the folder is mounted at SHA_MODELS_DIR (SPEC §3.6).
            models_dir=Path(os.environ.get("SHA_MODELS_DIR") or models.get("dir", "~/sha-models")).expanduser(),
            models_device=_device(models.get("device", "gpu")),
            source_url=str(agent.get("source_url", d["source_url"])),
            app_url=str(gw.get("app", d["app_url"])),
            device_url=str(gw.get("device_url", "")),
            **chosen,
        )

    @property
    def gateway_device_url(self) -> str:
        """The URL devices connect to. For a unix-socket gateway (development), the local TCP endpoint."""
        if self.device_url:
            return self.device_url
        if self.gateway_url.startswith("unix:"):
            return "ws://127.0.0.1:8700/v1/device"
        return self.gateway_url.rsplit("/v1/", 1)[0] + "/v1/device"
