from pathlib import Path

from yourcontext.config import load_config
from yourcontext.vault import init_vault


def test_init_vault_creates_expected_layout_and_git(tmp_path: Path) -> None:
    vault = tmp_path / "private-vault"
    paths = init_vault(vault, use_git=True, raw_mode="hardlink")

    assert (vault / ".git").is_dir()
    assert paths.raw_assets_dir.is_dir()
    for sub in (
        "anthropic-chats",
        "anthropic-projects",
        "anthropic-memories",
        "claude-code",
        "documents",
        "artifacts",
    ):
        assert (paths.archive_dir / sub).is_dir()
    for sub in ("manual", "projects", "topics", "entities"):
        assert (paths.context_dir / sub).is_dir()
    assert paths.exports_dir.is_dir()
    assert paths.review_dir.is_dir()
    assert paths.aliases_path.is_file()
    assert paths.resolutions_path.is_file()
    assert paths.manifest_db_path.is_file()
    assert paths.state_db_path.is_file()
    assert load_config(paths.config_path).raw_mode == "hardlink"

    gitignore = (vault / ".gitignore").read_text(encoding="utf-8")
    assert ".yourcontext/" in gitignore
    assert "00_raw/assets/" in gitignore


def test_init_vault_is_idempotent_and_preserves_human_files(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    paths = init_vault(vault, use_git=False)
    paths.aliases_path.write_text("entities:\n  Alpha: [alpha]\n", encoding="utf-8")
    paths.resolutions_path.write_text("conflicts: {}\nrejected_claims: []\n", encoding="utf-8")
    paths.config_path.write_text(
        paths.config_path.read_text(encoding="utf-8").replace("16384", "32768"),
        encoding="utf-8",
    )

    init_vault(vault, use_git=False, raw_mode="copy")

    assert "Alpha" in paths.aliases_path.read_text(encoding="utf-8")
    assert "rejected_claims" in paths.resolutions_path.read_text(encoding="utf-8")
    assert load_config(paths.config_path).llm.max_context_tokens == 32768
