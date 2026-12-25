"""CI ignores CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) in pip-audit because it
only affects PIL.ImageMath and OwnChart never uses that module. This test keeps
that claim true: any import of, or reference to, ImageMath in application code
fails the suite. Remove it together with the ignore (ownchart#110).
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = PACKAGE_ROOT / "tests"


def _imagemath_uses(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any("ImageMath" in alias.name.split(".") for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module_parts = (node.module or "").split(".")
            if "ImageMath" in module_parts or any(
                alias.name == "ImageMath" for alias in node.names
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id == "ImageMath":
            lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "ImageMath":
            lines.append(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "PIL.ImageMath" in node.value
        ):
            # Catches importlib.import_module("PIL.ImageMath").
            lines.append(node.lineno)
    return lines


def test_no_pil_imagemath_in_app_code() -> None:
    offenders: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        if TESTS_DIR in path.parents:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno in _imagemath_uses(tree):
            offenders.append(f"{path.relative_to(PACKAGE_ROOT)}:{lineno}")
    assert not offenders, (
        f"PIL.ImageMath is banned while CI ignores CVE-2026-137940 (ownchart#110): {offenders}"
    )


def test_detector_flags_imagemath() -> None:
    samples = [
        "from PIL import ImageMath",
        "import PIL.ImageMath",
        "from PIL.ImageMath import lambda_eval",
        "import PIL\nPIL.ImageMath.lambda_eval('a', a=1)",
        "import importlib\nimportlib.import_module('PIL.ImageMath')",
    ]
    for src in samples:
        assert _imagemath_uses(ast.parse(src)), src
    assert not _imagemath_uses(ast.parse("from PIL import Image, ImageOps"))
