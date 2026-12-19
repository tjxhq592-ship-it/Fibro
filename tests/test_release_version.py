from pathlib import Path
import pytest
from scripts.dev_release import release_info


def test_current_version():
    version, notes = release_info()
    assert version and notes


@pytest.fixture
def release_root(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "installer.iss").write_text('#define AppVersion "1.2.3"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("# CHANGELOG\n\n## [1.2.3]\n- Fix\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("path,contents", [
    ("app/__init__.py", '__version__ = "01.2.3"\n'),
    ("installer.iss", '#define AppVersion "1.2.4"\n'),
    ("CHANGELOG.md", "## [1.2.2]\n- Old\n"),
    ("CHANGELOG.md", "## [1.2.3]\n- Fix\n## [1.2.3]\n- Duplicate\n"),
    ("CHANGELOG.md", "## [1.2.3]\n"),
])
def test_mismatch_is_rejected(release_root, path, contents):
    (release_root / path).write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError):
        release_info(release_root)


def test_valid_release(release_root):
    assert release_info(release_root) == ("1.2.3", "- Fix")
