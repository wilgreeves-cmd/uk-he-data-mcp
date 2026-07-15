"""Build the local DuckDB database from public open-data endpoints.

Sources so far:
  NSS (National Student Survey) — Office for Students, published under the
  Open Government Licence v3.0. The full-data CSV is linked from
  https://www.officeforstudents.org.uk/data-and-analysis/national-student-survey-data/download-the-nss-data/
  and hosted on the OfS Azure blob store.

The full-data file is ~2 GB unzipped; we keep only the columns the server
queries (headline positivity, benchmark, response counts) and drop the
44 confidence-interval columns, which brings the database to a laptop-friendly
size. Nothing is altered — rows are kept at every published cut.
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path

import duckdb
import httpx

from .paths import DB_PATH, ensure_data_dir

NSS_DOWNLOAD_PAGE = (
    "https://www.officeforstudents.org.uk/data-and-analysis/"
    "national-student-survey-data/download-the-nss-data/"
)
# Fallback if the page layout changes; points at the NSS 2026 release.
NSS_FULLDATA_URL_FALLBACK = (
    "https://blobofsproduks.blob.core.windows.net/files/NSS/"
    "2026-2CGo4z2AxMO1/NSS2026_fulldata.zip"
)

NSS_KEEP_COLUMNS = [
    "POPULATION",
    "UKPRN",
    "PROVIDER_NAME",
    "MODE_OF_STUDY",
    "LEVEL_OF_STUDY",
    "SUBJECT_LEVEL",
    "CAH_CODE",
    "CAH_NAME",
    "QUESTION_NUMBER",
    "NUMBER_RESPONSES",
    "NUMBER_POPULATION",
    "SUPPRESSION_REASON",
    "POSITIVITY_MEASURE",
    "BENCHMARK",
    "DIFFERENCE",
    "MATERIALLY_BELOW_BENCH",
    "INLINE_WITH_BENCH",
    "MATERIALLY_ABOVE_BENCH",
    "PUB_RESPONSE_HEADCOUNT",
    "PUB_RESPRATE",
]


def find_nss_fulldata_url() -> str:
    """Locate the current full-data zip on the OfS download page."""
    try:
        page = httpx.get(NSS_DOWNLOAD_PAGE, timeout=30, follow_redirects=True).text
        match = re.search(r'https://[^"\s]+NSS\d+_fulldata\.zip', page)
        if match:
            return match.group(0)
    except httpx.HTTPError:
        pass
    return NSS_FULLDATA_URL_FALLBACK


def download(url: str, dest: Path) -> Path:
    """Stream a file to disk with a simple progress line."""
    with httpx.stream("GET", url, timeout=None, follow_redirects=True) as response:
        response.raise_for_status()
        total = int(response.headers.get("content-length", 0))
        done = 0
        with open(dest, "wb") as fh:
            for chunk in response.iter_bytes(chunk_size=1 << 20):
                fh.write(chunk)
                done += len(chunk)
                if total:
                    print(
                        f"\r  {dest.name}: {done / 1e6:.0f} / {total / 1e6:.0f} MB",
                        end="",
                        file=sys.stderr,
                    )
        print(file=sys.stderr)
    return dest


def load_nss_csv(
    con: duckdb.DuckDBPyConnection, csv_path: Path, year: str | int
) -> None:
    """Load a full-data NSS CSV into the `nss` and `provider` tables."""
    cols = ", ".join(NSS_KEEP_COLUMNS)
    # UKPRN must be read as text: sector-wide aggregate rows use 'UK' in place
    # of a numeric provider id, and we keep them (they are the UK average).
    con.execute(f"""
        CREATE OR REPLACE TABLE nss AS
        SELECT {cols}, {year} AS survey_year
        FROM read_csv(?, header=true, types={{'UKPRN': 'VARCHAR'}})
    """, [str(csv_path)])

    con.execute("""
        CREATE OR REPLACE TABLE provider AS
        SELECT DISTINCT UKPRN AS ukprn, PROVIDER_NAME AS provider_name
        FROM nss
        WHERE UKPRN != 'UK'
        ORDER BY provider_name
    """)


def build_nss(con: duckdb.DuckDBPyConnection, workdir: Path) -> None:
    url = find_nss_fulldata_url()
    year_match = re.search(r"NSS(\d{4})_fulldata", url)
    year = year_match.group(1) if year_match else "unknown"
    print(f"NSS release {year}: {url}", file=sys.stderr)

    zip_path = workdir / "nss_fulldata.zip"
    csv_path = workdir / f"NSS{year}_fulldata.csv"
    if not csv_path.exists():
        download(url, zip_path)
        print("  extracting…", file=sys.stderr)
        with zipfile.ZipFile(zip_path) as zf:
            csv_name = zf.namelist()[0]
            zf.extract(csv_name, workdir)
        csv_path = workdir / csv_name

    print("  loading into DuckDB…", file=sys.stderr)
    load_nss_csv(con, csv_path, year)

    zip_path.unlink(missing_ok=True)
    csv_path.unlink(missing_ok=True)

    n_rows = con.sql("SELECT count(*) FROM nss").fetchone()[0]
    n_providers = con.sql("SELECT count(*) FROM provider").fetchone()[0]
    print(f"  nss: {n_rows:,} rows across {n_providers} providers", file=sys.stderr)


def build(sources: list[str] | None = None) -> None:
    """Build (or rebuild) the local database. `sources=None` builds everything."""
    workdir = ensure_data_dir()
    con = duckdb.connect(str(DB_PATH))
    try:
        if sources is None or "nss" in sources:
            build_nss(con, workdir)
    finally:
        con.close()
    print(f"Database ready at {DB_PATH}", file=sys.stderr)
