"""Video settings the admin can change while the app runs, and their persistent store.

Precedence: built-in defaults, then THEATER_* environment variables (the "defaults" the
admin can return to), then overrides saved in <data_dir>/settings.json.

Nothing from the environment or the API reaches ffmpeg unparsed: integers, the fixed
preset names and canonical "<n>k" bitrates only. (A lowercase "m" in -maxrate/-bufsize can
mean milli to ffmpeg, which silently drops the VBV cap; "<n>k" avoids that whole class.)
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .config import Settings
from .sources import SourceError

log = logging.getLogger(__name__)

VERSION = 1
BITRATE_RE = re.compile(r"^[0-9]{1,5}[kKmM]$")
LENIENT_BITRATE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([kKmM])$")
PRESETS_ALL = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
    "placebo",
)
PRESETS = PRESETS_ALL[:6]  # slower presets cannot keep up in real time
DOWNLOAD_HEIGHTS = (360, 480, 720, 1080, 1440, 2160)
BITRATE_MIN_K, BITRATE_MAX_K = 200, 20000
BUILTIN_MAXRATE, BUILTIN_BUFSIZE, BUILTIN_PRESET = "3500k", "7000k", "veryfast"


class SettingsError(SourceError):
    """A value the admin sent is not acceptable (a 400, never a bare 500)."""


class SettingsUnavailable(OSError):
    """The store cannot save. str() is a fixed, path-free message safe to show."""


@dataclass(frozen=True)
class Field:
    kind: str  # "int" | "choice" | "bitrate"
    label: str
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[Any, ...] | None = None
    even: bool = False


FIELDS: dict[str, Field] = {
    "width": Field("int", "Width", 160, 3840, even=True),
    "height": Field("int", "Height", 90, 2160, even=True),
    "preset": Field("choice", "Preset", choices=PRESETS),
    "crf": Field("int", "Quality (CRF)", 14, 35),
    "maxrate": Field("bitrate", "Max Bitrate", BITRATE_MIN_K, BITRATE_MAX_K),
    "bufsize": Field("bitrate", "Buffer Size", BITRATE_MIN_K, BITRATE_MAX_K),
    "max_download_height": Field("choice", "Download Height", choices=DOWNLOAD_HEIGHTS),
}
EDITABLE = tuple(FIELDS)
PAIR = ("maxrate", "bufsize")


def kbit(text: str) -> int:
    """Kilobits of a canonical "<n>k" bitrate."""
    return int(text[:-1])


def parse_value(key: str, value: Any) -> Any:
    """Validate one value and return it in canonical form, or raise SettingsError."""
    field = FIELDS.get(key)
    if field is None:
        raise SettingsError(f"unknown setting {key!r}")
    label = field.label
    if field.kind == "int":
        if type(value) is not int:
            raise SettingsError(f"{label} must be a whole number")
        if not field.minimum <= value <= field.maximum:
            raise SettingsError(f"{label} must be between {field.minimum} and {field.maximum}")
        if field.even and value % 2:
            raise SettingsError(f"{label} must be an even number")
        return value
    if field.kind == "choice":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, str))
            or value not in field.choices
        ):
            options = ", ".join(str(c) for c in field.choices)
            raise SettingsError(f"{label} must be one of: {options}")
        return value
    # bitrate
    if not isinstance(value, str):
        raise SettingsError(f"{label} must be text such as 3500k or 4M")
    text = value.strip()
    if not BITRATE_RE.match(text):
        raise SettingsError(f"{label} must look like 3500k or 4M (whole numbers)")
    k = int(text[:-1]) * (1000 if text[-1] in "mM" else 1)
    if not field.minimum <= k <= field.maximum:
        raise SettingsError(f"{label} must be between {field.minimum}k and {field.maximum}k")
    return f"{k}k"


def cross_field_failures(values: dict[str, Any], overridden: set[str]) -> list[tuple[str, str]]:
    """Failing key pairs of the one cross-field rule (bufsize >= maxrate) that include at
    least one overridden key. `values` holds canonical values for all editable keys."""
    maxrate, bufsize = values["maxrate"], values["bufsize"]
    if kbit(bufsize) < kbit(maxrate) and overridden & set(PAIR):
        return [PAIR]
    return []


def _conflict_message(values: dict[str, Any]) -> str:
    return (
        f"Buffer Size ({values['bufsize']}) must be at least Max Bitrate "
        f"({values['maxrate']}); set both"
    )


def parse_default(key: str, raw: Any) -> Any:
    """Lenient parser for values that came from the environment (never raises)."""
    if key == "preset":
        if raw in PRESETS_ALL:
            return raw
        log.warning("THEATER_PRESET=%r is not an x264 preset; using %s", raw, BUILTIN_PRESET)
        return BUILTIN_PRESET
    if key in PAIR:
        fallback = BUILTIN_MAXRATE if key == "maxrate" else BUILTIN_BUFSIZE
        text = str(raw).strip()
        k = None
        match = LENIENT_BITRATE_RE.match(text)
        if match:
            number, unit = match.groups()
            k = round(float(number) * (1000 if unit in "mM" else 1))
            if unit == "m" and k:
                log.warning(
                    "THEATER_%s=%s: ffmpeg treated a lowercase m as no cap; it now means %dk",
                    key.upper(),
                    text,
                    k,
                )
        elif text.isdigit():
            k = round(int(text) / 1000)  # bare integer: bits per second
        if not k:
            log.warning("THEATER_%s=%r is not usable; using %s", key.upper(), raw, fallback)
            return fallback
        return f"{k}k"
    return raw


class _State:
    __slots__ = ("stored", "active", "inactive")

    def __init__(self, stored: dict, active: dict, inactive: dict):
        self.stored = stored  # exactly what the file holds
        self.active = active  # validated subset that is applied
        self.inactive = inactive  # stored entries being ignored: key -> {value, reason}


class SettingsStore:
    """Editable video settings: environment defaults plus admin overrides in a JSON file.

    `path=None` keeps everything in memory (tests, `Player(settings)` without a store).
    Readers never take the update lock, so a save in progress cannot stall the event loop.
    """

    def __init__(self, base: Settings, path: Path | None):
        self.path = path
        self._lock = threading.Lock()
        self._base_settings = base
        self._base = {k: parse_default(k, getattr(base, k)) for k in EDITABLE}
        self._read_only = False
        self.writable = True
        self.unwritable_reason: str | None = None
        stored: dict = {}
        if path is not None:
            self._remove_stale_temp_files()
            stored = self._load()
            self._probe_writable()
        self._state = self._make_state(stored)

    # ---- reading (lock free)

    def overlay(self, settings: Settings) -> Settings:
        """`settings` with the editable keys replaced by the current effective values."""
        return replace(settings, **self.effective_values())

    def effective_values(self) -> dict[str, Any]:
        return {**self._base, **self._state.active}

    @property
    def defaults(self) -> dict[str, Any]:
        return dict(self._base)

    @property
    def overrides(self) -> dict[str, Any]:
        return dict(self._state.active)

    def _default_in_range(self) -> dict[str, bool]:
        result = {}
        for key, value in self._base.items():
            try:
                parse_value(key, value)
                result[key] = True
            except SettingsError:
                result[key] = False
        if kbit(self._base["bufsize"]) < kbit(self._base["maxrate"]):
            result["maxrate"] = result["bufsize"] = False
        return result

    def describe(self) -> dict[str, Any]:
        state = self._state
        in_range = self._default_in_range()
        fields = {}
        for key, f in FIELDS.items():
            fields[key] = {
                "type": f.kind,
                "min": f.minimum,
                "max": f.maximum,
                "choices": list(f.choices) if f.choices else None,
                "label": f.label,
                "default_in_range": in_range[key],
            }
        if self._read_only:
            writable, reason = False, "settings file could not be read"
        else:
            writable, reason = self.writable, self.unwritable_reason
        return {
            "values": {**self._base, **state.active},
            "defaults": dict(self._base),
            "writable": writable,
            "unwritable_reason": reason,
            "overridden": [k for k in EDITABLE if k in state.active],
            "inactive": {k: dict(v) for k, v in state.inactive.items()},
            "fields": fields,
        }

    # ---- computing what applies

    def _make_state(self, stored: dict) -> _State:
        active: dict[str, Any] = {}
        inactive: dict[str, dict] = {}
        for key, value in stored.items():
            if key not in FIELDS:
                inactive[key] = {"value": value, "reason": "unknown key"}
                log.warning("Ignoring unknown saved setting %r", key)
                continue
            try:
                active[key] = parse_value(key, value)
            except SettingsError as exc:
                inactive[key] = {"value": value, "reason": str(exc)}
                log.warning("Ignoring saved setting %s=%r: %s", key, value, exc)
        merged = {**self._base, **active}
        if cross_field_failures(merged, set(active)):
            for key in PAIR:
                if key in active:
                    inactive[key] = {
                        "value": stored[key],
                        "reason": "conflicts with bufsize"
                        if key == "maxrate"
                        else "conflicts with maxrate",
                    }
                    del active[key]
            log.warning("Ignoring saved bitrate settings: %s", _conflict_message(merged))
        return _State(stored, active, inactive)

    # ---- loading and files

    def _remove_stale_temp_files(self) -> None:
        try:
            for leftover in self.path.parent.glob("settings.json.*.tmp"):
                with contextlib.suppress(OSError):
                    leftover.unlink()
        except OSError:
            pass

    def _load(self) -> dict:
        try:
            text = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return {}
        except OSError as exc:
            log.warning("Cannot read %s (%s): settings are read-only this session", self.path, exc)
            self._read_only = True
            return {}
        except UnicodeDecodeError:
            return self._garbage("not text")
        try:
            data = json.loads(text)
            json.dumps(data, allow_nan=False)  # NaN/Infinity could break the API's JSON
        except ValueError:
            return self._garbage("not valid JSON")
        if not isinstance(data, dict):
            return self._garbage("not a JSON object")
        version = data.get("version")
        if type(version) is not int or version < 1:
            return self._garbage("missing or unknown version")
        if version > VERSION:
            log.warning(
                "%s was written by a newer version (%s): settings are read-only", self.path, version
            )
            self._read_only = True
            return {}
        values = data.get("values")
        if not isinstance(values, dict):
            return self._garbage("no values object")
        return dict(values)

    def _garbage(self, why: str) -> dict:
        bad = self.path.with_name(self.path.name + ".bad")
        log.warning("%s is unusable (%s); moving it to %s", self.path, why, bad)
        try:
            os.replace(self.path, bad)
        except OSError as exc:
            log.warning("Could not move it away: %s", exc)
        return {}

    def _probe_writable(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(
                prefix="settings.json.", suffix=".tmp", dir=self.path.parent
            )
            os.close(fd)
            os.unlink(name)
        except OSError as exc:
            self.writable = False
            self.unwritable_reason = f"Cannot save settings: {exc.strerror or 'not writable'}"
            log.warning("Data directory %s is not writable: %s", self.path.parent, exc)

    def _write(self, stored: dict) -> None:
        if self.path is None:
            return
        if self._read_only:
            raise SettingsUnavailable("settings file could not be read")
        if not self.writable:
            raise SettingsUnavailable(self.unwritable_reason or "Cannot save settings")
        payload = json.dumps({"version": VERSION, "values": stored}, indent=2, allow_nan=False)
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="settings.json.", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 4:
                        raise
                    time.sleep(0.05)
            tmp = None
        except OSError as exc:
            log.warning("Saving %s failed: %s", self.path, exc)
            raise SettingsUnavailable(
                f"Cannot save settings: {exc.strerror or 'write failed'}"
            ) from exc
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
        if os.name == "posix":
            try:
                dir_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass

    # ---- changing

    def update(self, changes: Any) -> None:
        """Validate and save `changes` (key -> value, None removes an override), all or nothing."""
        if not isinstance(changes, dict) or not changes:
            raise SettingsError("changes must be a non-empty object")
        if not all(isinstance(k, str) for k in changes):
            raise SettingsError("setting names must be text")
        with self._lock:
            state = self._state
            stored = dict(state.stored)
            touched = False
            for key, value in changes.items():
                if value is None:
                    if key in stored:
                        del stored[key]
                        touched = True
                    elif key not in FIELDS:
                        raise SettingsError(f"unknown setting {key!r}")
                    continue
                stored[key] = parse_value(key, value)
                touched = True
            if not touched:
                return
            if any(k in PAIR for k in changes):
                valid = {}
                for key, value in stored.items():
                    with contextlib.suppress(SettingsError):
                        valid[key] = parse_value(key, value)
                merged = {**self._base, **valid}
                if cross_field_failures(merged, set(valid)):
                    raise SettingsError(_conflict_message(merged))
            self._write(stored)
            self._state = self._make_state(stored)

    def reset(self) -> None:
        with self._lock:
            self._write({})
            self._state = self._make_state({})
