import pytest

from db.resolver import build_identifiers, normalize_domain, normalize_name, package_to_domain, website_domain


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://www.Spotify.com/en/", "spotify.com"),
        ("blog.spotify.com", "spotify.com"),
        ("HTTP://shop.example.co.uk:8080/x?y=1", "example.co.uk"),
        ("example.com.", "example.com"),
        ("www.example.com", "example.com"),
        ("bücher.de", "xn--bcher-kva.de"),
    ],
)
def test_normalize_domain(raw, expected):
    assert normalize_domain(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "https://"])
def test_normalize_domain_rejects_empty(bad):
    with pytest.raises(ValueError):
        normalize_domain(bad)


@pytest.mark.parametrize(
    "pkg,expected",
    [
        ("com.spotify.music", "spotify.com"),
        ("org.mozilla.firefox", "mozilla.org"),
        ("io.github.someuser.app", None),  # hosting namespace, not a company
        ("me.zhanghai.android.files", "zhanghai.me"),
        ("single", None),
        ("zz.unknown.app", None),  # unknown TLD root
    ],
)
def test_package_to_domain(pkg, expected):
    assert package_to_domain(pkg) == expected


def test_normalize_name():
    assert normalize_name("Acme, Inc.") == "acme"
    assert normalize_name("  ACME   Corp ") == "acme"


def test_build_identifiers_links_package_and_domain():
    ids = build_identifiers(domain="https://www.spotify.com", package="com.spotify.music", name="Spotify AB")
    assert ids == [
        ("domain", "spotify.com"),  # explicit domain; derived duplicate is removed
        ("android_package", "com.spotify.music"),
        ("name", "spotify ab"),
    ]


def test_build_identifiers_package_only_derives_domain():
    assert build_identifiers(package="org.mozilla.firefox") == [
        ("android_package", "org.mozilla.firefox"),
        ("domain", "mozilla.org"),
    ]


def test_build_identifiers_empty():
    assert build_identifiers() == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://ashutoshgngwr.github.io/10-bitClockWidget", "ashutoshgngwr.github.io"),
        ("https://libre-tube.github.io", "libre-tube.github.io"),
        ("niccokunzmann.gitlab.io/12345/", "niccokunzmann.gitlab.io"),
        ("my-app.vercel.app", "my-app.vercel.app"),
        ("github.io", "github.io"),
    ],
)
def test_shared_hosting_subdomains_are_separate_owners(raw, expected):
    assert normalize_domain(raw) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/0x56dev/0x56erify", None),  # repo page: says nothing about the owner
        ("https://gitlab.com/x/y", None),
        ("https://www.videolan.org/vlc/download-android.html", "videolan.org"),
        ("https://kdeconnect.kde.org/", "kde.org"),
        (None, None),
        ("", None),
        ("not a url", None),
    ],
)
def test_website_domain(url, expected):
    assert website_domain(url) == expected
