"""Generate the synthetic CVS-layout vaccination history PDF for Avery Walker.

Every value here is invented. Avery Walker is the demo persona from
infra/demo_data/sample_patient.json; no row comes from a real record.

The layout follows the CVS "Vaccination History" download described in
DEVOPS.md J12: one page, a text layer, a Vaccine / Date / Source table where
Source is "CVS Pharmacy" or "Registry", and no lot numbers, CVX codes or dose
numbers.

Regenerate from the repo root:

    uv --directory api run --frozen python ownchart/tests/fixtures/generate_cvs_fixture.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import fitz  # type: ignore[import-untyped]

FIXTURE_PATH = Path(__file__).with_name("avery_walker_cvs_vaccination_history.pdf")

PATIENT_NAME = "Avery Walker"
# Matches Patient.birthDate in the demo bundle (1972-04-18).
PATIENT_DOB = "04/18/1972"
HEADING = "Vaccination History"
COLUMNS = ("Vaccine", "Date", "Source")
SOURCES = ("CVS Pharmacy", "Registry")

# Newest first, as the pharmacy download lists them. Dates are MM/DD/YYYY.
ROWS: tuple[tuple[str, str, str], ...] = (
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
)

FOOTER = (
    "Synthetic test fixture for OwnChart. Avery Walker is not a real person; "
    "all dates are invented."
)

# Fixed so the output does not depend on the clock.
_PDF_DATE = "D:20261206000000Z"
_COL_X = (54, 330, 440)
_FONT = "helv"
_BOLD = "hebo"


def build_pdf_bytes() -> bytes:
    """Return the fixture PDF as bytes. Same input, same output."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)  # US Letter

    page.insert_text((54, 72), HEADING, fontname=_BOLD, fontsize=18)
    page.insert_text((54, 100), f"Patient: {PATIENT_NAME}", fontname=_FONT, fontsize=10)
    page.insert_text((54, 114), f"Date of birth: {PATIENT_DOB}", fontname=_FONT, fontsize=10)

    y = 150
    for x, title in zip(_COL_X, COLUMNS, strict=True):
        page.insert_text((x, y), title, fontname=_BOLD, fontsize=10)
    page.draw_line((54, y + 6), (558, y + 6), width=0.75)

    for vaccine, date, source in ROWS:
        y += 22
        for x, value in zip(_COL_X, (vaccine, date, source), strict=True):
            page.insert_text((x, y), value, fontname=_FONT, fontsize=10)

    page.insert_text((54, 750), FOOTER, fontname=_FONT, fontsize=7)

    doc.set_metadata({
        "title": HEADING,
        "author": "",
        "subject": "",
        "keywords": "",
        "creator": "OwnChart synthetic fixture generator",
        "producer": "OwnChart synthetic fixture generator",
        "creationDate": _PDF_DATE,
        "modDate": _PDF_DATE,
    })
    data: bytes = doc.tobytes(garbage=4, deflate=True, no_new_id=True)
    doc.close()
    return data


def main(argv: list[str]) -> int:
    out = Path(argv[1]) if len(argv) > 1 else FIXTURE_PATH
    out.write_bytes(build_pdf_bytes())
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
