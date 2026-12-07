"""Offline CVX lookups for imported vaccination history.

Only whole, explicitly indexed names match; no substring or fuzzy matching.
Group-only names use CDC unspecified codes where available. ``MMR`` and
``Tdap`` already identify CVX concepts, but do not identify a manufacturer.
Bare brands spanning formulations (e.g. Moderna) return None. RSV labels are
interpreted as vaccines in this vaccination-history API, never as antibodies.

``vaccine_group`` is an OwnChart candidate-group key for #38, not sufficient
proof of a duplicate: dates and source evidence must also agree. Combination
vaccines have separate keys. A missing result means unsupported/ambiguous,
not that no vaccination occurred. This curated snapshot is not all of CVX.

Deployment: the supported source-tree/Docker layout includes data/cvx_codes.json.
The existing Hatch wheel configuration excludes data/ through .gitignore; a
standalone wheel needs a package-data inclusion rule before it can use this module.
"""

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class VaccineRecord:
    """CDC names plus curated aliases and an OwnChart matching group."""

    code: str
    short_name: str
    full_name: str
    vaccine_group: str
    unspecified: bool
    aliases: tuple[str, ...]
    cdc_status: str
    cdc_updated: str
    excluded_names: tuple[str, ...] = ()


def normalize_vaccine_name(value: str | None) -> str:
    """Normalize case, spacing, punctuation and trademark marks, not meaning.

    Decimal points within numbers are retained so doses cannot collapse.
    ASCII TM is removed only as a standalone trailing trademark token.
    Unrecognized Unicode letters remain letters, rather than being dropped.
    """
    if not isinstance(value, str):
        return ""
    # Remove symbols before NFKC can expand the trademark symbol to 'TM'.
    value = unicodedata.normalize("NFKC", value.replace("™", "").replace("®", ""))
    value = re.sub(r"\s*\(\s*tm\s*\)\s*$|\s+tm\s*$", "", value, flags=re.IGNORECASE)
    value = value.casefold()
    chars = []
    for i, char in enumerate(value):
        decimal = (
            char == "." and i > 0 and i + 1 < len(value)
            and value[i - 1].isascii() and value[i - 1].isdigit()
            and value[i + 1].isascii() and value[i + 1].isdigit()
        )
        chars.append(char if char.isalnum() or decimal else " ")
    return " ".join("".join(chars).split())


def _name_index(records: tuple[VaccineRecord, ...]) -> Mapping[str, VaccineRecord | None]:
    """Fail closed for normalized aliases shared by different codes."""
    index: dict[str, VaccineRecord | None] = {}
    for record in records:
        for name in (record.short_name, record.full_name, *record.aliases):
            if name in record.excluded_names:
                continue
            key = normalize_vaccine_name(name)
            if key:
                if key in index and index[key] != record:
                    index[key] = None
                else:
                    index[key] = record
    return MappingProxyType(index)


@lru_cache(maxsize=1)
def _indexes() -> tuple[Mapping[str, VaccineRecord], Mapping[str, VaccineRecord | None]]:
    data = json.loads(files("ownchart.ingest").joinpath("data/cvx_codes.json").read_text())
    records = tuple(
        VaccineRecord(**{
            **row,
            "aliases": tuple(row["aliases"]),
            "excluded_names": tuple(row.get("excluded_names", ())),
        }) for row in data["vaccines"]
    )
    by_code = {record.code: record for record in records}
    if len(by_code) != len(records):
        raise ValueError("Duplicate codes in CVX snapshot")
    return MappingProxyType(by_code), _name_index(records)


def lookup_cvx(code: str | None) -> VaccineRecord | None:
    """Look up a canonical CDC code string (e.g. '03', '207'), exactly.

    No integer coercion, zero-padding, whitespace trimming or URI parsing.
    Invalid and unrepresented codes return None.
    """
    if not isinstance(code, str):
        return None
    return _indexes()[0].get(code)


def lookup_vaccine_name(name: str | None) -> VaccineRecord | None:
    """Return the unique whole-label match, or None for unknown/ambiguous text."""
    key = normalize_vaccine_name(name)
    return _indexes()[1].get(key) if key else None


def resolve_vaccine_group(value: str | None) -> str | None:
    """Resolve an exact CVX code or supported name to its matching group."""
    record = lookup_cvx(value) or lookup_vaccine_name(value)
    return record.vaccine_group if record else None
