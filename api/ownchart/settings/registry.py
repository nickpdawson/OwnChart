"""Settings registry loader + effective-value resolution.

The registry describes every configurable option. Values live in
the user_settings table. `effective(...)` resolves a key through the
precedence stack defined in docs/09 §99:

  1. Hard product default (None — falls through to registry default)
  2. Instance config file (V1: not implemented; admin locks live here later)
  3. Admin policy / lock (V1: not implemented)
  4. User setting
  5. Person/record setting (V1: not implemented)
  6. Source/dossier override (V1: not implemented)
  7. Runtime override (n/a here)

V1 collapses to: registry default → user_settings row.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.user import User
from ..models.user_setting import UserSetting


class SettingsError(RuntimeError):
    pass


class Setting(BaseModel):
    key: str
    label: str
    description: str
    section: str
    scope: str
    storage: str
    type: str
    default: Any
    choices: list[Any] = Field(default_factory=list)
    ui_writable: bool = True
    file_writable: bool = False
    roles_allowed: list[str] = Field(default_factory=lambda: ["owner", "admin", "member"])
    requires_restart: bool = False
    phi_sensitive: bool = False
    admin_lockable: bool = False


class _Registry:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._by_key: dict[str, Setting] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            raise SettingsError(f"Settings registry not found: {self.path}")
        with self.path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        for entry in raw.get("settings", []):
            try:
                setting = Setting.model_validate(entry)
            except Exception as e:  # noqa: BLE001
                raise SettingsError(
                    f"Invalid settings registry entry {entry.get('key')!r}: {e}"
                ) from e
            if setting.key in self._by_key:
                raise SettingsError(f"Duplicate settings key: {setting.key}")
            _check_enum_choices(setting)
            self._by_key[setting.key] = setting

    def get(self, key: str) -> Setting:
        if key not in self._by_key:
            raise SettingsError(f"Unknown settings key: {key}")
        return self._by_key[key]

    def all(self) -> list[Setting]:
        return list(self._by_key.values())


def _check_enum_choices(setting: Setting) -> None:
    """Refuse to load an enum whose choices are not all strings.

    YAML 1.1 reads an unquoted off/on/yes/no as a boolean. An unquoted
    `off` in `ai.privacy_mode` became False, so the egress gate's
    `== "off"` check never matched and Off sent data anyway
    (ownchart#113). Failing at load turns that into a startup error.
    """
    if setting.type != "enum":
        return
    bad = [c for c in setting.choices if not isinstance(c, str)]
    if bad or not setting.choices:
        raise SettingsError(
            f"Settings registry enum {setting.key!r} has non-string choices "
            f"{bad!r}; quote YAML keywords such as \"off\" in registry.yaml"
        )
    if not isinstance(setting.default, str) or setting.default not in setting.choices:
        raise SettingsError(
            f"Settings registry enum {setting.key!r} default "
            f"{setting.default!r} is not one of its choices"
        )


def _normalize_stored(setting: Setting, value: Any) -> Any:
    """Map a stored legacy boolean back to the enum string it meant.

    While registry.yaml listed an unquoted `off`, the registry accepted
    JSON false as that choice, so a row may hold it. Such rows read back
    as "off", the string the registry advertises now.
    """
    if setting.type == "enum" and value is False and "off" in setting.choices:
        return "off"
    return value


@lru_cache(maxsize=1)
def get_registry() -> _Registry:
    here = Path(__file__).resolve().parent / "registry.yaml"
    return _Registry(here)


def list_settings() -> list[Setting]:
    return get_registry().all()


def coerce_value(setting: Setting, value: Any) -> Any:
    """Validate and coerce an incoming value against the registry shape.

    Raises SettingsError on type/choice mismatch.
    """
    if value is None:
        if setting.type == "boolean":
            return False
        return setting.default
    t = setting.type
    if t == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in {"true", "false"}:
            return value.lower() == "true"
        raise SettingsError(f"{setting.key} expects boolean, got {value!r}")
    if t == "integer":
        try:
            return int(value)
        except (TypeError, ValueError) as e:
            raise SettingsError(f"{setting.key} expects integer, got {value!r}") from e
    if t == "string":
        return str(value)
    if t == "enum":
        if value not in setting.choices:
            raise SettingsError(
                f"{setting.key} must be one of {setting.choices}, got {value!r}"
            )
        return value
    raise SettingsError(f"{setting.key} has unsupported type: {t}")


async def effective(
    db: AsyncSession, user: User, key: str, *, fresh: bool = False,
) -> Any:
    """Return the effective value of one setting for a user.

    `fresh=True` re-reads the row even when this session already holds
    it. Sessions use expire_on_commit=False, so without it a long-lived
    session keeps the value it first loaded after another request has
    changed it.
    """
    setting = get_registry().get(key)
    stmt = (
        select(UserSetting)
        .where(UserSetting.user_id == user.id)
        .where(UserSetting.key == key)
    )
    if fresh:
        stmt = stmt.execution_options(populate_existing=True)
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        return setting.default
    return _normalize_stored(setting, row.value)


async def effective_all(
    db: AsyncSession,
    user: User,
    *,
    keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Return every setting's effective value for a user.

    `keys`, if given, restricts to that subset.
    """
    settings = (
        [get_registry().get(k) for k in keys]
        if keys is not None
        else list_settings()
    )
    overrides_q = select(UserSetting).where(UserSetting.user_id == user.id)
    if keys is not None:
        overrides_q = overrides_q.where(UserSetting.key.in_(list(keys)))
    overrides = {row.key: row.value for row in (await db.execute(overrides_q)).scalars().all()}
    return {
        s.key: _normalize_stored(s, overrides[s.key]) if s.key in overrides else s.default
        for s in settings
    }
