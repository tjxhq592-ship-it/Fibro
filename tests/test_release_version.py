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

from scripts.check_version_transition import check_transition


@pytest.mark.parametrize("previous,current,paths", [
    ("1.6.0", "1.6.1", ["app/gui/main_window.py"]),
    ("1.6.0", "1.7.0", ["app/gui/main_window.py"]),
    ("1.6.0", "1.6.0", ["README.md"]),
])
def test_valid_transition(previous, current, paths):
    check_transition(previous, current, paths)


@pytest.mark.parametrize("previous,current,paths", [
    ("1.6.0", "1.6.0", ["app/gui/main_window.py"]),
    ("1.6.0", "1.5.9", ["README.md"]),
    ("1.6.0", "1.6.2", ["main.py"]),
])
def test_invalid_transition(previous, current, paths):
    with pytest.raises(ValueError):
        check_transition(previous, current, paths)



def test_git_transition_decodes_utf8(monkeypatch, capsys):
    from scripts import check_version_transition as transition

    base = "a" * 40
    source = '# 日本語のコメント\n__version__ = "1.6.0"\n'.encode("utf-8")
    changed = "docs/日本語.md\0".encode("utf-8")
    expected = [
        (["git", "show", f"{base}:app/__init__.py"], source),
        (["git", "diff", "--name-only", "-z", base, "HEAD"], changed),
    ]
    calls = []

    def check_output(command, *, cwd, text, encoding):
        assert cwd == transition.ROOT
        assert text is True
        assert encoding == "utf-8"
        expected_command, output = expected[len(calls)]
        assert command == expected_command
        calls.append(command)
        return output.decode(encoding)

    def check_paths(previous, current, paths):
        assert paths == ["docs/日本語.md", ""]
        check_transition(previous, current, paths)

    monkeypatch.setattr(transition.subprocess, "check_output", check_output)
    monkeypatch.setattr(transition, "release_info", lambda: ("1.6.0", "notes"))
    monkeypatch.setattr(transition, "check_transition", check_paths)
    transition.main(base)
    assert len(calls) == 2
    assert "Verified version transition: 1.6.0 -> 1.6.0" in capsys.readouterr().out
