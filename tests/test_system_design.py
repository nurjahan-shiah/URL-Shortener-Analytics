"""Day 16: the system-design write-up exists and the README links to it."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_system_design_doc_exists():
    doc = REPO_ROOT / "docs" / "system-design.md"
    assert doc.is_file()
    text = doc.read_text()
    assert len(text) > 1000
    for section in (
        "Architecture",
        "Data model",
        "Measured performance",
        "What changes at 10x and 100x",
    ):
        assert section in text


def test_readme_links_to_system_design():
    readme = (REPO_ROOT / "README.md").read_text()
    assert "docs/system-design.md" in readme


def test_system_design_cites_measured_numbers():
    doc = (REPO_ROOT / "docs" / "system-design.md").read_text()
    assert "289 req/s" in doc
    assert "153 ms" in doc
