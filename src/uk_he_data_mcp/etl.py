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


B3_DOWNLOAD_PAGE = (
    "https://www.officeforstudents.org.uk/data-and-analysis/"
    "student-outcomes-data-dashboard/get-the-data/"
)
B3_URL_FALLBACK = (
    "https://blobofsproduks.blob.core.windows.net/files/StudentOutcomesDashboard/"
    "2025/UpdateFeb2026/student_outcomes_allProviders.zip"
)


def find_b3_url() -> str:
    """Locate the current all-providers student-outcomes zip (first match on
    the page is the latest release)."""
    try:
        page = httpx.get(B3_DOWNLOAD_PAGE, timeout=30, follow_redirects=True).text
        match = re.search(r'https://[^"\s]+student_outcomes_allProviders\.zip', page)
        if match:
            return match.group(0)
    except httpx.HTTPError:
        pass
    return B3_URL_FALLBACK


def load_b3_csv(
    con: duckdb.DuckDBPyConnection, csv_path: Path, release: str
) -> None:
    """Load the OfS B3 student-outcomes CSV into the `b3` table.

    Numeric columns contain '[low]' suppression markers and thousands
    separators, so everything is read as text and cast defensively —
    suppressed values become NULL while SUPP_REASON keeps the reason.
    """
    con.execute("""
        CREATE OR REPLACE TABLE b3 AS
        SELECT
            UKPRN_of_registering_provider AS UKPRN,
            POPULATION_TYPE,
            INDICATOR_NAME,
            MODE,
            LEVEL,
            SPLIT_IND_TYPE,
            SPLIT_IND,
            YEAR,
            SUPP_REASON,
            TRY_CAST(INDICATOR_VALUE AS DOUBLE) AS INDICATOR_VALUE,
            TRY_CAST(replace(DENOMINATOR, ',', '') AS DOUBLE) AS DENOMINATOR,
            TRY_CAST(RESPONSE_RATE AS DOUBLE) AS RESPONSE_RATE,
            TRY_CAST(NUMERIC_THRESHOLD AS DOUBLE) AS NUMERIC_THRESHOLD,
            TRY_CAST(BENCHMARK_VALUE AS DOUBLE) AS BENCHMARK_VALUE,
            TRY_CAST(DIFFERENCE AS DOUBLE) AS DIFFERENCE,
            TRY_CAST(BELOW_BENCH AS DOUBLE) AS BELOW_BENCH,
            TRY_CAST(ABOVE_BENCH AS DOUBLE) AS ABOVE_BENCH,
            ? AS data_release
        FROM read_csv(?, header=true, all_varchar=true)
    """, [release, str(csv_path)])


def build_b3(con: duckdb.DuckDBPyConnection, workdir: Path) -> None:
    url = find_b3_url()
    release_match = re.search(r"StudentOutcomesDashboard/([^/]+(?:/[^/]+)?)/[^/]+$", url)
    release = release_match.group(1) if release_match else "unknown"
    print(f"B3 student outcomes release {release}: {url}", file=sys.stderr)

    zip_path = workdir / "b3_outcomes.zip"
    download(url, zip_path)
    print("  extracting…", file=sys.stderr)
    with zipfile.ZipFile(zip_path) as zf:
        csv_name = next(n for n in zf.namelist() if n.endswith(".csv"))
        zf.extract(csv_name, workdir)
    csv_path = workdir / csv_name

    print("  loading into DuckDB…", file=sys.stderr)
    load_b3_csv(con, csv_path, release)

    zip_path.unlink(missing_ok=True)
    csv_path.unlink(missing_ok=True)

    n_rows = con.sql("SELECT count(*) FROM b3").fetchone()[0]
    print(f"  b3: {n_rows:,} rows", file=sys.stderr)


LEO_PUBLICATION_PAGE = (
    "https://explore-education-statistics.service.gov.uk/find-statistics/"
    "leo-graduate-outcomes-provider-level-data"
)
LEO_RELEASE_ID_FALLBACK = "a13c6267-1527-4761-bf8e-3566d8d26629"  # 2022/23
EES_FILES_API = (
    "https://content.explore-education-statistics.service.gov.uk/api/releases/{}/files"
)


def find_leo_release_id() -> str:
    """Locate the current LEO release id in the publication page payload."""
    try:
        page = httpx.get(LEO_PUBLICATION_PAGE, timeout=30, follow_redirects=True).text
        match = re.search(r'"releaseVersionId":"([0-9a-f-]{36})"', page)
        if match:
            return match.group(1)
    except httpx.HTTPError:
        pass
    return LEO_RELEASE_ID_FALLBACK


def load_leo_csv(
    con: duckdb.DuckDBPyConnection, csv_path: Path, release: str
) -> None:
    """Load the LEO provider-level CSV into the `leo` table.

    Earnings columns hold 'low'/'x' suppression markers, so they are cast
    defensively; the marker is kept in supp_reason. Rows with ukprn='Total'
    are the sector-wide aggregate.
    """
    con.execute("""
        CREATE OR REPLACE TABLE leo AS
        SELECT
            tax_year,
            TRY_CAST(YAG AS INTEGER) AS years_after_graduation,
            ukprn AS UKPRN,
            provider_name,
            provider_type,
            provider_country_name,
            provider_region_name,
            cah2_code,
            cah2_subject_name,
            TRY_CAST(grads AS INTEGER) AS grads,
            TRY_CAST(grads_earnings_include AS INTEGER) AS grads_earnings_include,
            TRY_CAST(earnings_LQ AS DOUBLE) AS earnings_lq,
            TRY_CAST(earnings_median AS DOUBLE) AS earnings_median,
            TRY_CAST(earnings_UQ AS DOUBLE) AS earnings_uq,
            CASE WHEN TRY_CAST(earnings_median AS DOUBLE) IS NULL
                 THEN nullif(earnings_median, '') END AS supp_reason,
            characteristic_type,
            characteristic_value,
            ? AS data_release
        FROM read_csv(?, header=true, all_varchar=true)
    """, [release, str(csv_path)])


def build_leo(con: duckdb.DuckDBPyConnection, workdir: Path) -> None:
    release_id = find_leo_release_id()
    url = EES_FILES_API.format(release_id)
    print(f"LEO release {release_id}: {url}", file=sys.stderr)

    zip_path = workdir / "leo_all_files.zip"
    download(url, zip_path)
    print("  extracting…", file=sys.stderr)
    with zipfile.ZipFile(zip_path) as zf:
        inner_name = next(
            n for n in zf.namelist() if n.endswith("underlying_data.zip")
        )
        zf.extract(inner_name, workdir)
    inner_path = workdir / inner_name
    with zipfile.ZipFile(inner_path) as zf:
        csv_name = next(
            n for n in zf.namelist() if n.startswith("provider_data")
        )
        zf.extract(csv_name, workdir)
    csv_path = workdir / csv_name

    print("  loading into DuckDB…", file=sys.stderr)
    load_leo_csv(con, csv_path, release_id)

    zip_path.unlink(missing_ok=True)
    inner_path.unlink(missing_ok=True)
    csv_path.unlink(missing_ok=True)

    n_rows = con.sql("SELECT count(*) FROM leo").fetchone()[0]
    print(f"  leo: {n_rows:,} rows", file=sys.stderr)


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

    # CAH code → subject name, used to translate B3's subject codes.
    con.execute("""
        CREATE OR REPLACE TABLE cah AS
        SELECT DISTINCT CAH_CODE AS cah_code, CAH_NAME AS cah_name
        FROM nss
        WHERE SUBJECT_LEVEL LIKE 'CAH%'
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
        if sources is None or "b3" in sources:
            build_b3(con, workdir)
        if sources is None or "leo" in sources:
            build_leo(con, workdir)
    finally:
        con.close()
    print(f"Database ready at {DB_PATH}", file=sys.stderr)
