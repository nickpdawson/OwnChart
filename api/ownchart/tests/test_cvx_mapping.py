"""Synthetic labels only; CDC expectations pinned independently of lookup logic."""

import json
from collections.abc import Sequence
from dataclasses import FrozenInstanceError, replace
from importlib.resources import files
from typing import Any, cast

import pytest

from ownchart.ingest.cvx import (
    VaccineRecord,
    _name_index,
    lookup_cvx,
    lookup_vaccine_name,
    normalize_vaccine_name,
    resolve_vaccine_group,
)

SNAPSHOT = json.loads(files("ownchart.ingest").joinpath("data/cvx_codes.json").read_text())
ROWS = SNAPSHOT["vaccines"]


def _record(code: str) -> VaccineRecord:
    record = lookup_cvx(code)
    assert record is not None, code
    return record


def _named(label: str) -> VaccineRecord:
    record = lookup_vaccine_name(label)
    assert record is not None, label
    return record


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row["code"])
def test_every_record_and_alias_round_trips(row: dict[str, Any]) -> None:
    record = lookup_cvx(row["code"])
    assert record is not None
    assert record.short_name == row["short_name"]
    assert record.full_name == row["full_name"]
    assert record.vaccine_group == row["vaccine_group"]
    assert record.unspecified == row["unspecified"]
    for name in [row["short_name"], row["full_name"], *row["aliases"]]:
        if name in row.get("excluded_names", []):
            assert _named(name).code == {"20": "107", "138": "139"}[row["code"]]
            continue
        if name == _record("221").full_name:
            assert lookup_vaccine_name(name) is None
            continue
        assert lookup_vaccine_name(name) == record
        assert lookup_vaccine_name(f"  {name.upper()} ®  ") == record
        assert resolve_vaccine_group(name) == record.vaccine_group


@pytest.mark.parametrize(("label", "code", "unspecified"), [
    ("COVID-19", "213", True), ("COVID 19", "213", True),
    ("COVID19", "213", True), ("Influenza / Flu", "88", True),
    ("Influenza", "88", True), ("Flu", "88", True),
    ("Tdap / Tetanus-Diphtheria-Pertussis", "115", False),
    ("Tetanus-Diphtheria-Pertussis", "115", False), ("Tdap", "115", False),
    ("Shingrix / Zoster", "187", False), ("Shingrix", "187", False),
    ("Zoster", "188", True), ("Shingles", "188", True),
    ("Pneumococcal", "109", True), ("PCV20", "216", False),
    ("PCV15", "215", False), ("PPSV23", "33", False),
    ("PCV13", "133", False), ("PCV21", "327", False),
    ("RSV", "314", True), ("Arexvy", "303", False),
    ("Abrysvo", "305", False), ("mRESVIA", "326", False),
    ("HepA", "85", True), ("HepB", "45", True),
    ("Hepatitis A", "85", True), ("Hepatitis B", "45", True),
    ("MMR", "03", False), ("Varicella", "21", False),
    ("HPV", "137", True), ("Gardasil 9", "165", False),
    ("Meningococcal ACWY", "108", True), ("Meningococcal B", "164", True),
    ("Polio", "89", True), ("IPV", "10", False),
    ("Hib", "17", True), ("Rotavirus", "122", True),
    ("DTaP", "107", True), ("Penbraya", "316", False),
    ("Td (adult)", "139", True), ("Td", "139", True), ("Tetanus", "112", True),
    ("Twinrix", "104", False), ("Hep A / Hep B", "104", False), ("MMRV", "94", False),
])
def test_printed_labels_and_formulation_precision(
    label: str, code: str, unspecified: bool
) -> None:
    record = lookup_vaccine_name(label)
    assert record is not None
    assert record.code == code
    assert record.unspecified is unspecified


@pytest.mark.parametrize("label", [
    "shingrix®", "SHINGRIX™", "  Shingrix \t\n", "Shingrix (TM)", "Shingrix TM",
    "Ｓｈｉｎｇｒｉｘ", "Shingrix / Zoster", "shingrix—zoster", "SHINGRIX (ZOSTER)",
])
def test_trademark_unicode_whitespace_and_punctuation(label: str) -> None:
    assert _named(label).code == "187"


@pytest.mark.parametrize("label", [
    None, "", " ", "™ ®", "???", "unknown", "999", "207", "COVID-19 booster",
    "MenABCWY", "Meningococcal ABCWY", "Moderna", "Pfizer", "Spikevax", "Comirnaty",
    "Gardasil", "Meningococcal",
    "Hepatitis", "COVID-19 / Flu", "Flu / RSV", "Tdap / Td",
    "no flu vaccine", "declined Shingrix", "Influenza positive", "Flu 2025",
    "RSV antibody", "Beyfortus", "Synagis", "PCV99", "PCV20 / PCV15 / PPSV23",
    "Prevnar", "Shingrix 999mg", "Tetanus Diptheria Pertussis", "not COVID-19",
    "Moderna COVID-19", "COVID-19 vaccine administered", "fluα", 207, False, [], {},
])
def test_unknown_ambiguous_and_non_vaccine_inputs_fail_closed(label: Any) -> None:
    assert lookup_vaccine_name(label) is None
    if label != "207":
        assert resolve_vaccine_group(label) is None


@pytest.mark.parametrize("code", [None, "", " ", "3", "003", "0207", " 207", "207 ",
    "207.0", "+207", "-207", "２０７", "CVX:207", "999", "998", "304", "315", "93",
    "http://hl7.org/fhir/sid/cvx|207", 207, True, [], {}])
def test_exact_code_contract(code: Any) -> None:
    assert lookup_cvx(code) is None


@pytest.mark.parametrize(("codes", "group"), [
    (["207", "208", "213", "300", "308", "313"], "COVID-19"),
    (["88", "140", "150", "197"], "Influenza"),
    (["33", "109", "133", "215", "216", "327"], "Pneumococcal"),
    (["121", "187", "188"], "Zoster"),
    (["303", "305", "314", "326"], "RSV vaccine"),
    (["08", "43", "44", "45", "189"], "HepB"),
    (["52", "83", "85"], "HepA"), (["62", "118", "137", "165"], "HPV"),
    (["02", "10", "89"], "Polio"),
])
def test_formulations_share_matching_group(codes: Sequence[str], group: str) -> None:
    assert {resolve_vaccine_group(code) for code in codes} == {group}


def test_groups_do_not_collapse_combinations_or_different_antigens() -> None:
    assert len({resolve_vaccine_group(c) for c in ["115", "107", "139", "112"]}) == 4
    assert len({resolve_vaccine_group(c) for c in ["85", "45", "104"]}) == 3
    assert len({resolve_vaccine_group(c) for c in ["03", "21", "94"]}) == 3
    assert len({resolve_vaccine_group(c) for c in ["108", "164", "316"]}) == 3
    assert len({resolve_vaccine_group(c) for c in ["120", "130", "110", "146"]}) == 4


def test_covid_original_formulations_are_not_swapped() -> None:
    moderna = _record("207")
    pfizer = _record("208")
    assert "100 mcg/0.5mL" in moderna.short_name
    assert "30 mcg/0.3 mL" in pfizer.short_name
    assert not moderna.unspecified and not pfizer.unspecified
    assert _named("COVID-19").code == "213"


def test_normalization_preserves_dose_decimals() -> None:
    assert normalize_vaccine_name("0.5 mL") != normalize_vaccine_name("0/5 mL")
    assert normalize_vaccine_name("0.5 mL") != normalize_vaccine_name("05 mL")
    name = _record("208").short_name
    assert lookup_vaccine_name(name.replace("0.3", "0.5")) is None


def test_collision_index_fails_closed_regardless_of_order() -> None:
    first = replace(_record("207"), aliases=("shared-label",))
    second = replace(_record("208"), aliases=("SHARED LABEL",))
    for records in [(first, second), (second, first), (first, second, first)]:
        assert _name_index(records)["shared label"] is None
    assert _name_index((first, first))["shared label"] == first


def test_records_are_immutable() -> None:
    record = _record("207")
    with pytest.raises(FrozenInstanceError):
        # Any-cast: the write is the point of the test, and mypy rejects it.
        cast(Any, record).code = "208"
    assert isinstance(record.aliases, tuple)


def test_snapshot_provenance_uniqueness_and_stable_order() -> None:
    assert SNAPSHOT["schema_version"] == 1
    provenance = SNAPSHOT["provenance"]
    assert provenance["download_url"].endswith("/CVX.txt")
    assert len(provenance["source_sha256"]) == 64
    codes = [row["code"] for row in ROWS]
    assert len(codes) == len(set(codes))
    assert codes == sorted(codes, key=int)
    for row in ROWS:
        assert row["short_name"] and row["full_name"] and row["vaccine_group"]
        assert row["unspecified"] == ("unspecified" in row["short_name"].lower())
        assert row["cdc_status"] and row["cdc_updated"]
    # CDC has one shared full name (221/312); curated aliases must stay unique.
    names: dict[str, set[str]] = {}
    for row in ROWS:
        for name in [row["short_name"], row["full_name"], *row["aliases"]]:
            if name in row.get("excluded_names", []):
                continue
            key = normalize_vaccine_name(name)
            names.setdefault(key, set()).add(row["code"])
    collisions = {key: codes for key, codes in names.items() if len(codes) > 1}
    assert collisions == {normalize_vaccine_name(_record("221").full_name): {"221", "312"}}
    assert lookup_vaccine_name(_record("221").full_name) is None
    for row in ROWS:
        for alias in row["aliases"]:
            assert names[normalize_vaccine_name(alias)] == {row["code"]}
