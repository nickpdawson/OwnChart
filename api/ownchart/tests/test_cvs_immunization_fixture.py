"""Synthetic CVS-layout vaccination PDF (Avery Walker) and demo-bundle immunizations.

Pins the fixture that J12 import work (#38 dedup, the CVS parser) tests against:
layout, text layer, CVX resolution, and which doses overlap the demo FHIR bundle.
All data is synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import re
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import fitz  # type: ignore[import-untyped]
import pytest

from ownchart.ingest.cvx import lookup_cvx, lookup_vaccine_name, resolve_vaccine_group

TESTS_DIR = Path(__file__).resolve().parent
FIXTURE_DIR = TESTS_DIR / "fixtures"
PDF_PATH = FIXTURE_DIR / "avery_walker_cvs_vaccination_history.pdf"
GENERATOR_PATH = FIXTURE_DIR / "generate_cvs_fixture.py"
REPO_ROOT = TESTS_DIR.parents[2]
BUNDLE_PATH = REPO_ROOT / "infra" / "demo_data" / "sample_patient.json"

CVX_SYSTEM = "http://hl7.org/fhir/sid/cvx"
PATIENT_REF = "Patient/patient-avery-walker-demo"
IMMUNIZATION_ORIGIN = "http://terminology.hl7.org/CodeSystem/immunization-origin"
R4_IMMUNIZATION_STATUS = {"completed", "entered-in-error", "not-done"}
SOURCES = {"CVS Pharmacy", "Registry"}

# Independent of the generator: what the committed PDF must contain.
EXPECTED_ROWS = [
    ("COVID-19", "10/14/2025", "CVS Pharmacy"),
    ("Influenza / Flu", "09/09/2025", "Registry"),
    ("COVID-19", "10/02/2024", "CVS Pharmacy"),
    ("Influenza / Flu", "09/04/2024", "Registry"),
    ("Tdap / Tetanus-Diphtheria-Pertussis", "09/18/2023", "Registry"),
    ("Shingrix / Zoster", "03/07/2023", "CVS Pharmacy"),
    ("Shingrix / Zoster", "11/03/2022", "CVS Pharmacy"),
    ("COVID-19", "11/15/2021", "Registry"),
    ("COVID-19", "04/09/2021", "Registry"),
    ("COVID-19", "03/19/2021", "Registry"),
    ("Hepatitis A", "05/22/2018", "Registry"),
]
EXPECTED_GROUPS = {
    "COVID-19": ("213", "COVID-19"),
    "Influenza / Flu": ("88", "Influenza"),
    "Tdap / Tetanus-Diphtheria-Pertussis": ("115", "Tdap"),
    "Shingrix / Zoster": ("187", "Zoster"),
    "Hepatitis A": ("85", "HepA"),
}
# (vaccine group, date) present in both the PDF and the demo bundle: #38 must merge these.
EXPECTED_OVERLAP = {
    ("COVID-19", date(2021, 3, 19)),
    ("COVID-19", date(2021, 4, 9)),
    ("COVID-19", date(2021, 11, 15)),
    ("COVID-19", date(2024, 10, 2)),
    ("Influenza", date(2024, 9, 4)),
    ("Influenza", date(2025, 9, 9)),
    ("Tdap", date(2023, 9, 18)),
    ("Zoster", date(2022, 11, 3)),
    ("Zoster", date(2023, 3, 7)),
}
# Only in the PDF: #38 must add these, not merge them.
EXPECTED_PDF_ONLY = {
    ("COVID-19", date(2025, 10, 14), "CVS Pharmacy"),
    ("HepA", date(2018, 5, 22), "Registry"),
}

FORBIDDEN_COLUMN_TERMS = re.compile(r"\b(lot|cvx|dose|ndc|manufacturer|mfr|expiration)\b", re.I)

Row = tuple[str, str, str]
Table = tuple[list[str], list[Row]]
Resource = dict[str, Any]


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_cvs_fixture", GENERATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parse_table(doc: fitz.Document) -> Table:
    """Rebuild the Vaccine/Date/Source table from word positions on page 1.

    Columns are found from the header words' x positions, so this works on any
    PDF with the same layout, not just this generator's coordinates.
    """
    words = doc[0].get_text("words")
    lines: dict[int, list[tuple[float, str]]] = {}
    for x0, y0, _x1, _y1, text, *_ in words:
        lines.setdefault(round(y0), []).append((x0, text))
    ordered = [sorted(v) for _, v in sorted(lines.items())]

    header_idx = next(
        i for i, ws in enumerate(ordered) if [w for _, w in ws] == ["Vaccine", "Date", "Source"]
    )
    header = ordered[header_idx]
    col_x = [x for x, _ in header]

    rows: list[Row] = []
    for ws in ordered[header_idx + 1:]:
        cells = ["", "", ""]
        for x, w in ws:
            col = max(i for i, cx in enumerate(col_x) if x >= cx - 1) if x >= col_x[0] - 1 else 0
            cells[col] = f"{cells[col]} {w}".strip()
        if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", cells[1]):
            continue  # footer and other non-row text
        rows.append((cells[0], cells[1], cells[2]))
    return [w for _, w in header], rows


def _resources(bundle: Resource, resource_type: str) -> list[Resource]:
    resources = (e["resource"] for e in bundle["entry"])
    return [r for r in resources if r["resourceType"] == resource_type]


def _mdy(value: str) -> date:
    return datetime.strptime(value, "%m/%d/%Y").date()


@pytest.fixture(scope="module")
def pdf() -> Iterator[fitz.Document]:
    doc = fitz.open(PDF_PATH)
    yield doc
    doc.close()


@pytest.fixture(scope="module")
def table(pdf: fitz.Document) -> Table:
    return _parse_table(pdf)


@pytest.fixture(scope="module")
def bundle() -> Resource:
    data: Resource = json.loads(BUNDLE_PATH.read_text())
    return data


@pytest.fixture(scope="module")
def immunizations(bundle: Resource) -> list[Resource]:
    return _resources(bundle, "Immunization")


# --- PDF fixture -----------------------------------------------------------


def test_fixture_is_a_single_page_pdf(pdf: fitz.Document) -> None:
    assert PDF_PATH.read_bytes().startswith(b"%PDF-")
    assert pdf.page_count == 1
    assert not pdf.is_encrypted
    assert pdf.metadata["title"] == "Vaccination History"


def test_text_layer_has_heading_and_patient(pdf: fitz.Document) -> None:
    text = pdf[0].get_text()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines[0] == "Vaccination History"
    assert "Patient: Avery Walker" in lines
    assert "Date of birth: 04/18/1972" in lines


def test_table_header_is_vaccine_date_source(table: Table) -> None:
    header, _ = table
    assert header == ["Vaccine", "Date", "Source"]


def test_table_rows_match_expected(table: Table) -> None:
    _, rows = table
    assert rows == EXPECTED_ROWS


def test_both_sources_present_and_nothing_else(table: Table) -> None:
    _, rows = table
    sources = Counter(source for _, _, source in rows)
    assert set(sources) == SOURCES
    assert sources["CVS Pharmacy"] >= 1 and sources["Registry"] >= 1


def test_no_lot_cvx_or_dose_columns(pdf: fitz.Document, table: Table) -> None:
    text = pdf[0].get_text()
    assert not FORBIDDEN_COLUMN_TERMS.search(text)
    _, rows = table
    for vaccine, _, _ in rows:
        # No bare CVX-like numbers or dose ordinals hiding in the vaccine cell.
        assert not re.search(r"\b\d{2,3}\b", vaccine.replace("COVID-19", "COVID"))
        assert not re.search(r"\b(1st|2nd|3rd|\d+th|#\d)\b", vaccine, re.I)


def test_rows_are_newest_first_and_dates_plausible(table: Table) -> None:
    _, rows = table
    dates = [_mdy(d) for _, d, _ in rows]
    assert dates == sorted(dates, reverse=True)
    dob = date(1972, 4, 18)
    assert all(dob < d <= date(2026, 12, 6) for d in dates)


def test_every_fixture_label_resolves_via_cvx(table: Table) -> None:
    _, rows = table
    for vaccine, _, _ in rows:
        record = lookup_vaccine_name(vaccine)
        assert record is not None, vaccine
        code, group = EXPECTED_GROUPS[vaccine]
        assert record.code == code
        assert record.vaccine_group == group
        assert resolve_vaccine_group(vaccine) == group


def test_parser_rejects_a_layout_with_extra_columns() -> None:
    doc = fitz.open()
    page = doc.new_page()
    for x, title in zip((54, 200, 300, 400), ("Vaccine", "Date", "Source", "Lot"), strict=True):
        page.insert_text((x, 150), title)
    with pytest.raises(StopIteration):
        _parse_table(doc)
    doc.close()


def test_parser_skips_non_row_text() -> None:
    doc = fitz.open()
    page = doc.new_page()
    for x, title in zip((54, 330, 440), ("Vaccine", "Date", "Source"), strict=True):
        page.insert_text((x, 150), title)
    page.insert_text((54, 180), "Footer text without a date")
    header, rows = _parse_table(doc)
    assert header == ["Vaccine", "Date", "Source"]
    assert rows == []
    doc.close()


# --- Generator ---------------------------------------------------------------


def test_pdf_bytes_carry_no_local_paths_or_ids() -> None:
    raw = PDF_PATH.read_bytes()
    for needle in (b"/Users/", b"/home/", b"C:\\", b"<x:xmpmeta", b"/Author ("):
        assert needle not in raw, needle
    assert re.search(rb"/ID\s*\[", raw) is None


def test_generator_rows_match_committed_pdf(table: Table) -> None:
    generator = _load_generator()
    assert list(generator.ROWS) == table[1]
    assert generator.FIXTURE_PATH == PDF_PATH


def test_generator_is_deterministic() -> None:
    generator = _load_generator()
    assert generator.build_pdf_bytes() == generator.build_pdf_bytes()


def test_generator_reproduces_committed_text_layer(pdf: fitz.Document) -> None:
    generator = _load_generator()
    rebuilt = fitz.open(stream=generator.build_pdf_bytes(), filetype="pdf")
    try:
        assert rebuilt.page_count == 1
        assert rebuilt[0].get_text() == pdf[0].get_text()
        assert _parse_table(rebuilt) == _parse_table(pdf)
    finally:
        rebuilt.close()


def test_generator_writes_to_given_path(tmp_path: Path) -> None:
    generator = _load_generator()
    out = tmp_path / "out.pdf"
    assert generator.main(["generate_cvs_fixture.py", str(out)]) == 0
    assert out.read_bytes() == generator.build_pdf_bytes()


# --- Demo bundle immunizations ---------------------------------------------------


def test_bundle_has_one_synthetic_patient(bundle: Resource) -> None:
    patients = _resources(bundle, "Patient")
    assert len(patients) == 1
    patient = patients[0]
    assert f"Patient/{patient['id']}" == PATIENT_REF
    assert patient["name"][0]["family"] == "Walker"
    assert patient["name"][0]["given"][0] == "Avery"
    assert patient["birthDate"] == "1972-04-18"
    assert "synthetic" in patient["meta"]["source"].lower()


def test_bundle_resource_ids_are_unique(bundle: Resource) -> None:
    ids = Counter((e["resource"]["resourceType"], e["resource"]["id"]) for e in bundle["entry"])
    assert [k for k, n in ids.items() if n > 1] == []


def test_bundle_immunizations_are_valid_r4(immunizations: list[Resource]) -> None:
    assert len(immunizations) == 14
    for imm in immunizations:
        assert imm["status"] in R4_IMMUNIZATION_STATUS
        assert imm["patient"] == {"reference": PATIENT_REF}
        assert isinstance(imm["primarySource"], bool)
        # R4: reportOrigin is only meaningful for secondary reports.
        if "reportOrigin" in imm:
            assert imm["primarySource"] is False
            assert isinstance(imm["reportOrigin"], dict)
        occurred = datetime.fromisoformat(imm["occurrenceDateTime"])
        assert occurred.tzinfo is not None
        codings = imm["vaccineCode"]["coding"]
        assert codings and all(c["system"] == CVX_SYSTEM for c in codings)
        assert isinstance(imm["vaccineCode"]["text"], str) and imm["vaccineCode"]["text"]


def test_bundle_cvx_codes_are_in_the_snapshot(immunizations: list[Resource]) -> None:
    for imm in immunizations:
        for coding in imm["vaccineCode"]["coding"]:
            record = lookup_cvx(coding["code"])
            # Inactive codes (e.g. 208, the 2021 formulation) are valid history.
            assert record is not None, coding["code"]
            assert record.code == coding["code"]


def test_new_bundle_doses_are_present(immunizations: list[Resource]) -> None:
    by_id = {imm["id"]: imm for imm in immunizations}
    expected = {
        "imm-zoster-1": ("187", "2022-11-03"),
        "imm-zoster-2": ("187", "2023-03-07"),
        "imm-covid-2024": ("309", "2024-10-02"),
    }
    for imm_id, (code, day) in expected.items():
        imm = by_id[imm_id]
        coding = imm["vaccineCode"]["coding"][0]
        assert coding["code"] == code
        record = lookup_cvx(code)
        assert record is not None, code
        assert coding["display"] == record.short_name
        assert imm["primarySource"] is False
        assert {"system": IMMUNIZATION_ORIGIN, "code": "record", "display": "Written Record"} in (
            imm["reportOrigin"]["coding"]
        )
        assert imm["occurrenceDateTime"].startswith(day)
        assert imm["status"] == "completed"


def _bundle_group_dates(immunizations: list[Resource]) -> set[tuple[str, date]]:
    out: set[tuple[str, date]] = set()
    for imm in immunizations:
        record = lookup_cvx(imm["vaccineCode"]["coding"][0]["code"])
        assert record is not None
        out.add((record.vaccine_group, datetime.fromisoformat(imm["occurrenceDateTime"]).date()))
    return out


def test_fixture_overlaps_bundle_on_group_and_date(
    table: Table, immunizations: list[Resource],
) -> None:
    _, rows = table
    pdf_keys = {(resolve_vaccine_group(v), _mdy(d)) for v, d, _ in rows}
    overlap = pdf_keys & _bundle_group_dates(immunizations)
    assert overlap == EXPECTED_OVERLAP
    assert len(overlap) >= 2


def test_fixture_has_pdf_only_doses_from_each_source(
    table: Table, immunizations: list[Resource],
) -> None:
    _, rows = table
    bundle_keys = _bundle_group_dates(immunizations)
    pdf_only = {
        (resolve_vaccine_group(v), _mdy(d), s)
        for v, d, s in rows
        if (resolve_vaccine_group(v), _mdy(d)) not in bundle_keys
    }
    assert pdf_only == EXPECTED_PDF_ONLY
    assert {s for _, _, s in pdf_only} == SOURCES


def test_bundle_immunizations_survive_connector_extraction(immunizations: list[Resource]) -> None:
    """The demo seed and live sync label and date Immunizations with these helpers."""
    from ownchart.routes.connectors import _FHIR_TO_CLAIM, _date_for_with_fallback, _label_for

    assert _FHIR_TO_CLAIM["Immunization"]
    for imm in immunizations:
        label = _label_for(imm)
        assert label == imm["vaccineCode"]["text"]
        when, precision, _provenance = _date_for_with_fallback(imm, {})
        assert when is not None and precision
        assert when.date() == datetime.fromisoformat(imm["occurrenceDateTime"]).date()


# --- PHI and secrets (negative) ----------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\b\d{3}[-.)\s]\d{3}[-.\s]\d{4}\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_SECRET = re.compile(
    r"sk-ant-|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|glpat-|xox[abp]-|-----BEGIN"
)


@pytest.fixture(scope="module", params=["pdf", "bundle"])
def corpus(request: pytest.FixtureRequest, pdf: fitz.Document) -> str:
    if request.param == "pdf":
        text: str = pdf[0].get_text()
        return text + json.dumps(pdf.metadata)
    return BUNDLE_PATH.read_text()


def test_no_real_contact_details(corpus: str) -> None:
    assert set(_EMAIL.findall(corpus)) <= {"demo@ownchart.me"}
    assert _PHONE.findall(corpus) == []
    assert _SSN.findall(corpus) == []


def test_no_secrets(corpus: str) -> None:
    assert _SECRET.search(corpus) is None


def test_pdf_names_only_the_synthetic_patient(pdf: fitz.Document) -> None:
    text = pdf[0].get_text()
    patient_lines = [line for line in text.splitlines() if line.startswith("Patient:")]
    assert patient_lines == ["Patient: Avery Walker"]
    assert "not a real person" in text


def test_bundle_phone_is_reserved_fiction_range(bundle: Resource) -> None:
    patient = _resources(bundle, "Patient")[0]
    phones = [t["value"] for t in patient.get("telecom", []) if t["system"] == "phone"]
    assert all(re.fullmatch(r"555-01\d\d", p) for p in phones)
