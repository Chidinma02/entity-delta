"""Entity resolution: map domains, Android packages and names onto one company id.

The pure helpers (normalize_*, build_identifiers) have no DB dependency and are unit tested.
`resolve_company` takes any psycopg async connection using dict_row.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

# fmt: off
# Common two-label public suffixes. Not the full PSL; good enough for registrable-domain grouping.
TWO_LEVEL_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.jp", "co.nz",
    "co.in", "com.br", "com.cn", "com.mx", "co.za", "com.sg", "com.tr", "co.kr", "com.hk",
    # PSL "private" section: shared hosting where each subdomain has a different owner,
    # e.g. alice.github.io and bob.github.io are not the same company.
    "github.io", "gitlab.io", "codeberg.page", "netlify.app", "vercel.app", "pages.dev",
    "herokuapp.com", "web.app", "firebaseapp.com", "appspot.com", "blogspot.com",
    "sourceforge.io", "readthedocs.io", "wordpress.com", "substack.com", "carrd.co",
}
# Code hosts: a URL there is a repo page, not the owner's identity, so it is not used as a website.
CODE_HOSTS = {"github.com", "gitlab.com", "codeberg.org", "bitbucket.org", "sourceforge.net", "sr.ht"}
# Reverse-DNS package roots we trust to map back to a domain.
PACKAGE_TLDS = {
    "com", "org", "net", "io", "co", "de", "fr", "uk", "ru", "cn", "jp", "in", "me", "app",
    "dev", "ai", "tv", "us", "ca", "au", "nl", "se", "ch", "es", "it", "br", "eu", "info", "xyz",
}
# Package namespaces that identify a hosting platform, not a company.
HOSTING_NAMESPACES = {"github", "gitlab", "sourceforge", "blogspot", "herokuapp", "bitbucket", "codeberg"}
# fmt: on
_NAME_SUFFIXES = re.compile(r"\b(inc|llc|ltd|limited|corp|corporation|gmbh|co|plc|sa|ag|bv)\b\.?")


def normalize_domain(value: str) -> str:
    """'https://www.Blog.Spotify.com:443/x' -> 'spotify.com'."""
    v = value.strip().lower()
    if not v:
        raise ValueError("empty domain")
    if "://" not in v:
        v = "//" + v
    host = (urlsplit(v).hostname or "").rstrip(".")
    if not host:
        raise ValueError(f"no host in {value!r}")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    labels = host.split(".")
    if labels[0] == "www" and len(labels) > 2:
        labels = labels[1:]
    if len(labels) < 2:
        return ".".join(labels)
    if len(labels) >= 3 and ".".join(labels[-2:]) in TWO_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def website_domain(url: str | None) -> str | None:
    """Domain to use for an app's declared website, or None if it identifies nobody (repo page, junk)."""
    if not url:
        return None
    try:
        d = normalize_domain(url)
    except ValueError:
        return None
    return None if d in CODE_HOSTS or "." not in d else d


def package_to_domain(package: str) -> str | None:
    """'com.spotify.music' -> 'spotify.com'. None if the namespace isn't a usable company domain."""
    parts = package.lower().split(".")
    if len(parts) < 2 or parts[0] not in PACKAGE_TLDS:
        return None
    if parts[1] in HOSTING_NAMESPACES or not re.fullmatch(r"[a-z0-9-]+", parts[1]):
        return None
    return f"{parts[1]}.{parts[0]}"


def normalize_name(name: str) -> str:
    n = _NAME_SUFFIXES.sub("", name.lower())
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def build_identifiers(
    *, domain: str | None = None, package: str | None = None, name: str | None = None
) -> list[tuple[str, str]]:
    """Ordered (kind, value) identifiers, strongest first. Duplicates removed."""
    out: list[tuple[str, str]] = []
    if domain:
        out.append(("domain", normalize_domain(domain)))
    if package:
        out.append(("android_package", package.strip()))
        derived = package_to_domain(package)
        # A guessed domain is weak evidence: never let it override/merge with an explicit one.
        if derived and not domain:
            out.append(("domain", derived))
    if name and normalize_name(name):
        out.append(("name", normalize_name(name)))
    return list(dict.fromkeys(out))


async def resolve_company(
    conn, *, domain: str | None = None, package: str | None = None, name: str | None = None
) -> int:
    """Return the company id for these identifiers, creating the company if unknown.

    Any identifier already known wins; the remaining identifiers are attached to that company,
    which is how a package name later gets linked to a crawled domain.
    """
    ids = build_identifiers(domain=domain, package=package, name=name)
    if not ids:
        raise ValueError("resolve_company needs at least one of domain/package/name")

    async with conn.transaction():
        company_id: int | None = None
        for kind, value in ids:
            cur = await conn.execute(
                "SELECT company_id FROM company_identifiers WHERE kind = %s AND value = %s",
                (kind, value),
            )
            row = await cur.fetchone()
            if row:
                company_id = row["company_id"]
                break

        if company_id is None:
            primary = next((v for k, v in ids if k == "domain"), None)
            canonical = name or primary or ids[0][1]
            cur = await conn.execute(
                """
                INSERT INTO companies (canonical_name, primary_domain)
                VALUES (%s, %s)
                ON CONFLICT (primary_domain) DO UPDATE SET canonical_name = companies.canonical_name
                RETURNING id
                """,
                (canonical, primary),
            )
            company_id = (await cur.fetchone())["id"]

        for kind, value in ids:
            await conn.execute(
                """
                INSERT INTO company_identifiers (company_id, kind, value)
                VALUES (%s, %s, %s)
                ON CONFLICT (kind, value) DO NOTHING
                """,
                (company_id, kind, value),
            )
    return company_id
