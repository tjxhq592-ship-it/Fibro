from scripts.dev_update_candidate import candidate


def fixture(version="1.10.0"):
    tag = f"v{version}-dev"
    root = f"https://github.com/tjxhq592-ship-it/Fibro/releases/download/{tag}/"
    return dict(tag_name=tag, draft=False, prerelease=True, assets=[
        dict(name=n, browser_download_url=root + n)
        for n in ("SHA256SUMS", f"Fibro-{version}-dev-windows-x64.zip")])


def test_versions():
    assert candidate("1.9.0", fixture())["SHA256SUMS"].endswith("/SHA256SUMS")
    assert candidate("0.0.0", fixture("65535.65535.65535"))
    for v in ("1.10.0", "1.11.0", None, 1, [], {}):
        assert candidate(v, fixture()) is None
    for v in ("01.2.3", "2.０.0", "-1.2.3", "1.0", "2.0.0\n", "2.65536.0", "9"*5000+".0.0"):
        assert candidate(v, fixture()) is None
        assert candidate("0.0.0", fixture(v)) is None


def test_fields():
    r = fixture()
    a, b = r["assets"]
    for key in r:
        assert candidate("0.0.0", {k:v for k,v in r.items() if k != key}) is None
    for key, values in {
        "tag_name": [None, [], "1.10.0-dev", "v1.10.0"],
        "draft": [0, True, None], "prerelease": [1, False, None],
        "assets": [None, {}, [a], [a,a], [a,b,b], [a,1], [a,{}], [a,dict(b,name=[])],
                   [b,dict(a,name="other")]],
    }.items():
        for value in values:
            assert candidate("0.0.0", dict(r, **{key:value})) is None


def test_urls():
    r = fixture()
    for item in r["assets"]:
        u = item["browser_download_url"]
        for bad in (None, [], u+"?", u+"#x", u+"\n", u+" ", u.replace("/", "\\"), u.replace("F","%46"),
                    u.replace("github.com","example.org"), u.replace("github", "a@github"),
                    u.replace(".com", ".com:443"), u.replace("Fibro","wrong"), u.replace("v1","v2")):
            item["browser_download_url"] = bad
            assert candidate("0.0.0", r) is None
        item["browser_download_url"] = u
