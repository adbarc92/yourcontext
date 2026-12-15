from pathlib import Path

from yourcontext.db import ManifestDB
from yourcontext.reports import write_triage_reports
from yourcontext.triage import run_triage
from yourcontext.vault import init_vault


def test_triage_reports_full_vs_zero_leak_redacted(tmp_path: Path) -> None:
    canaries = [
        "CANARY_SECRET_DIR_991",
        "CANARY_PRIVATE_FILENAME_772",
        "CANARY_CUSTOM_EXT_XYZ999",
        "CANARY_BODY_CONTENT_553",
        "CANARY_CORRUPT_NAME_884",
    ]
    src = tmp_path / "inputs" / canaries[0]
    src.mkdir(parents=True)
    (src / f"{canaries[1]}.md").write_text(canaries[3], encoding="utf-8")
    (src / f"file.{canaries[2]}").write_bytes(b"12345")
    (src / f"{canaries[4]}.zip").write_bytes(b"not-a-valid-zip")

    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    summary = run_triage([tmp_path / "inputs"], vault)

    db = ManifestDB(paths.manifest_db_path)
    try:
        full_path, safe_path = write_triage_reports(db, vault, summary)
    finally:
        db.close()

    full_text = full_path.read_text(encoding="utf-8")
    safe_text = safe_path.read_text(encoding="utf-8")

    # Full local report has local paths and breakdown tables
    assert canaries[1] in full_text
    assert "## Breakdown by Adapter Bucket" in full_text
    assert "## Top Largest Files" in full_text

    # Redacted share-safe report MUST NEVER contain any canary string, path, or filename
    assert "## Aggregate Totals" in safe_text
    assert "## Breakdown by Adapter Bucket" in safe_text
    assert "## Breakdown by Extension" in safe_text
    assert "## Size Distribution" in safe_text
    assert "safe to share" in safe_text.lower()
    assert "(other)" in safe_text
    for canary in canaries:
        assert canary not in safe_text, f"Leak detected in safe report: {canary}"
        assert canary.lower() not in safe_text.lower()
