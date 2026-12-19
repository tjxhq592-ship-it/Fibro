"""Build an isolated Windows development ZIP; never publish from this script."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"


def release_info(root: Path = ROOT) -> tuple[str, str]:
    source = (root / "app/__init__.py").read_text(encoding="utf-8")
    versions = re.findall(r'^__version__ = "([^"]+)"$', source, re.M)
    if len(versions) != 1 or not re.fullmatch(VERSION_RE, versions[0]):
        raise ValueError("Invalid app version")
    version = versions[0]
    if any(int(part) > 65535 for part in version.split(".")):
        raise ValueError("Windows PE version component exceeds 65535")
    installer = (root / "installer.iss").read_text(encoding="utf-8-sig")
    if re.findall(r'^#define AppVersion "([^"]+)"$', installer, re.M) != [version]:
        raise ValueError("Installer version mismatch")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    entries = list(re.finditer(r"^## \[(" + VERSION_RE + r")\].*$", changelog, re.M))
    keys = [tuple(map(int, match.group(1).split("."))) for match in entries]
    if not entries or entries[0].group(1) != version or keys != sorted(set(keys), reverse=True):
        raise ValueError("CHANGELOG versions must be unique, descending and match source")
    end = entries[1].start() if len(entries) > 1 else len(changelog)
    notes = changelog[entries[0].end():end].strip()
    if not notes:
        raise ValueError("CHANGELOG notes missing")
    return version, notes


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Run the isolated development build only on Windows GitHub Actions")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if sha != os.environ.get("GITHUB_SHA") or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Unexpected source SHA")
    version, notes = release_info()
    output = ROOT / "release-output"
    output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="fibro-dev-") as temp:
        work = Path(temp)
        resource = work / "version.txt"
        four = tuple(map(int, version.split("."))) + (0,)
        resource.write_text(
            "VSVersionInfo(ffi=FixedFileInfo(filevers=" + repr(four)
            + ", prodvers=" + repr(four)
            + ", mask=0x3f, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0,0)), kids=["
            + "StringFileInfo([StringTable('040904b0', [StringStruct('FileDescription','Fibro'), "
            + f"StringStruct('FileVersion',{version!r}), StringStruct('ProductName','Fibro'), "
            + f"StringStruct('ProductVersion',{version!r})])]), VarFileInfo([VarStruct('Translation',[1033,1200])])])",
            encoding="utf-8",
        )
        dist = work / "dist"
        subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--onedir", "--windowed", "--clean", "--noconfirm",
             "--name", "Fibro", "--icon", str(ROOT / "assets/icons/fibro.ico"),
             "--add-data", str(ROOT / "assets/icons/fibro.ico") + ";assets/icons",
             "--hidden-import", "pypdf", "--version-file", str(resource),
             "--distpath", str(dist), "--workpath", str(work / "build"),
             "--specpath", str(work), str(ROOT / "main.py")],
            cwd=ROOT, check=True, timeout=1200,
        )
        app = dist / "Fibro"
        exe = app / "Fibro.exe"
        if not exe.is_file() or not (app / "_internal").is_dir():
            raise RuntimeError("Incomplete one-directory build")
        from PyInstaller.utils.win32.versioninfo import read_version_info_from_executable
        info = read_version_info_from_executable(str(exe))
        if info is None or (info.ffi.productVersionMS >> 16, info.ffi.productVersionMS & 0xffff,
                            info.ffi.productVersionLS >> 16, info.ffi.productVersionLS & 0xffff) != four:
            raise RuntimeError("PE product version mismatch")
        if (app / "config").exists():
            raise RuntimeError("Unexpected configuration in distribution")
        # Smoke test a separate copy; never ship generated configuration.
        smoke = work / "smoke"
        shutil.copytree(app, smoke)
        fixture = work / "fixture"
        fixture.mkdir()
        for name in ("Local", "Roaming"):
            (fixture / name).mkdir()
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", HOME=str(fixture),
                   USERPROFILE=str(fixture), LOCALAPPDATA=str(fixture / "Local"),
                   APPDATA=str(fixture / "Roaming"))
        proc = subprocess.Popen([str(smoke / "Fibro.exe"), str(fixture)], cwd=smoke, env=env)
        try:
            try:
                result = proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                result = None
            if result is not None:
                raise RuntimeError(f"Fibro exited during startup smoke test: {result}")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
        if not (smoke / "config").is_dir() or (smoke / "config/error.log").exists():
            raise RuntimeError("Startup config missing or exception log created")
        # A surviving process and clean config are only a startup smoke test,
        # not proof of full interactive Windows GUI functionality.
        archive = output / f"Fibro-{version}-dev-windows-x64.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    z.write(path, path.relative_to(dist).as_posix())
        with zipfile.ZipFile(archive) as z:
            if z.testzip() is not None or "Fibro/Fibro.exe" not in z.namelist():
                raise RuntimeError("Invalid ZIP")
    (output / "SHA256SUMS").write_text(f"{digest(archive)}  {archive.name}" + "\n", encoding="utf-8", newline="\n")
    (output / "VERSION").write_text(version, encoding="utf-8")
    (output / "COMMIT").write_text(sha, encoding="utf-8")
    (output / "RELEASE_NOTES.md").write_text(
        f"Development prerelease (not Microsoft Store)\n\nVersion: {version}\nCommit: {sha}\n\n{notes}\n\n"
        "Extract the entire ZIP and run Fibro/Fibro.exe. Keep the previous working version; "
        "do not replace it or migrate production data automatically.\n",
        encoding="utf-8",
    )
    print(f"Verified package: {archive.name}, SHA256: {digest(archive)}, source: {sha}")


if __name__ == "__main__":
    main()
