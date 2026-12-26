"""Metadata only. Does not authenticate files or check their hashes."""
import re


def _version(value):
    if type(value) is not str or len(value) > 17:
        return None
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", value):
        return None
    parts = tuple(map(int, value.split(".")))
    return parts if max(parts) <= 65535 else None


def candidate(current, release):
    """Return canonical asset URLs for a newer dev build, else None."""
    old = _version(current)
    if not old or type(release) is not dict:
        return None
    if release.get("draft") is not False or release.get("prerelease") is not True:
        return None
    tag = release.get("tag_name")
    if type(tag) is not str or len(tag) > 22 or not tag.startswith("v") or not tag.endswith("-dev"):
        return None
    version = tag[1:-4]
    new = _version(version)
    if not new or new <= old:
        return None
    assets = release.get("assets")
    if type(assets) is not list or len(assets) != 2:
        return None
    root = f"https://github.com/tjxhq592-ship-it/Fibro/releases/download/{tag}/"
    urls = {name: root + name for name in (f"Fibro-{version}-dev-windows-x64.zip", "SHA256SUMS")}
    remaining = set(urls)
    for item in assets:
        if type(item) is not dict:
            return None
        name = item.get("name")
        url = item.get("browser_download_url")
        if type(name) is not str or name not in remaining or type(url) is not str or url != urls[name]:
            return None
        remaining.remove(name)
    return urls
