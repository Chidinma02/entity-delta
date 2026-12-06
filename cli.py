"""EntityDelta CLI.  `python cli.py --help`"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import typer

app = typer.Typer(help="EntityDelta: multi-source company intelligence + change detection.", no_args_is_help=True)


@app.command("init-db")
def init_db_cmd() -> None:
    """Create/upgrade the schema (db/schema.sql)."""
    from db.connection import init_db, open_pool

    async def run():
        async with open_pool() as pool:
            await init_db(pool)

    asyncio.run(run())
    typer.echo("schema applied")


@app.command()
def crawl(
    domains: Path = typer.Option(Path("data/domains.txt"), exists=True, help="One domain per line"),
    concurrency: int = typer.Option(20, min=1, max=200),
    every: float = typer.Option(
        0, min=0, help="Keep running: re-crawl every N minutes (0 = crawl once). Stop with Ctrl+C."
    ),
) -> None:
    """Crawl domains, detect web technologies, record changes."""
    while True:
        try:
            _crawl_once(domains, concurrency)
        except Exception as e:  # one bad run (e.g. DB restart) must not kill a long-running crawler
            if not every:
                raise
            typer.echo(f"crawl failed: {type(e).__name__}: {e}", err=True)
        if not every:
            return
        typer.echo(f"next crawl in {every:g} min (Ctrl+C to stop)")
        try:
            time.sleep(every * 60)
        except KeyboardInterrupt:
            typer.echo("stopped")
            return


def _crawl_once(domains: Path, concurrency: int) -> None:
    from db.connection import open_pool
    from ingest.web_crawler import crawl_all, read_domains

    async def run():
        async with open_pool() as pool:
            return await crawl_all(pool, read_domains(domains), concurrency)  # re-read: edits apply next run

    started = datetime.now()
    results = asyncio.run(run())
    ok = sum(r["ok"] for r in results)
    typer.echo(
        f"[{started:%H:%M:%S}] {ok}/{len(results)} fetched | +{sum(r['added'] for r in results)} "
        f"-{sum(r['removed'] for r in results)} technology changes"
    )
    for r in results:
        if not r["ok"]:
            typer.echo(f"  failed {r['domain']}: {r['error']}", err=True)


@app.command("scan-apks")
def scan_apks(apk_dir: Path = typer.Argument(Path("data/apks"), exists=True, file_okay=False)) -> None:
    """Statically scan every *.apk in a directory (nothing is executed)."""
    from db.connection import open_pool
    from ingest.apk_scanner import ApkError, load_signatures, persist_scan, scan_apk

    sigs = load_signatures()

    async def run():
        async with open_pool() as pool:
            for apk in sorted(apk_dir.glob("*.apk")):
                meta_path = apk.with_suffix(".meta.json")
                meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
                try:
                    scan = await asyncio.to_thread(scan_apk, apk, sigs)
                    r = await persist_scan(pool, scan, meta)
                    typer.echo(f"{r['package']}: {r['sdks']} SDKs, +{r['added']} -{r['removed']}")
                except ApkError as e:
                    typer.echo(f"skip {apk.name}: {e}", err=True)

    asyncio.run(run())


@app.command("export-changes")
def export_changes(
    hours: float = typer.Option(1.0, help="Window length ending now (ignored if --since given)"),
    since: datetime | None = typer.Option(None, help="ISO timestamp"),
    source: str | None = typer.Option(None, help="web | mobile"),
    out: Path = typer.Option(None, help="Output .jsonl (default: stdout)"),
) -> None:
    """Write change events as an NDJSON update file."""
    from db.connection import open_pool
    from db.diff_engine import fetch_changes, to_jsonl

    start = since or datetime.now(UTC) - timedelta(hours=hours)
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)

    async def run():
        async with open_pool() as pool, pool.connection() as conn:
            return await fetch_changes(conn, start, source=source, limit=1_000_000)

    rows = asyncio.run(run())
    text = "".join(to_jsonl(rows))
    if out:
        out.write_text(text)
        typer.echo(f"{len(rows)} changes -> {out}", err=True)
    else:
        typer.echo(text, nl=False)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    """Run the HTTP API."""
    import uvicorn

    uvicorn.run("api.main:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
