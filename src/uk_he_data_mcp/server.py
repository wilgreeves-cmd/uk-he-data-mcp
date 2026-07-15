"""MCP server exposing UK higher-education open data.

Design notes:
  - Few tools, richly described. Each tool says what the underlying data can
    and cannot answer, so the model can decline honestly instead of guessing.
  - All queries run read-only against a local DuckDB built by `etl.py`.
"""

from __future__ import annotations

import duckdb
from mcp.server.fastmcp import FastMCP

from .paths import DB_PATH

mcp = FastMCP("uk-he-data")

NO_DB_MESSAGE = (
    "The local database has not been built yet. "
    "Run `uvx uk-he-data-mcp build` in a terminal (one-off, downloads ~330 MB "
    "of open data from the Office for Students), then try again."
)

SUPPRESSED_MESSAGE = (
    "No published NSS rows for that combination. Results are suppressed below "
    "10 respondents, so narrow subject cuts at small providers often have no "
    "data — that is an answer in itself, not an error."
)

ROW_LIMIT = 200

# Common shorthand for providers whose official names nobody types.
PROVIDER_ALIASES = {
    "ucl": "University College London",
    "lse": "London School of Economics",
    "kcl": "King's College London",
    "kings": "King's College London",
    "king's": "King's College London",
    "soas": "SOAS",
    "uwe": "University of the West of England",
    "mmu": "Manchester Metropolitan",
    "manchester met": "Manchester Metropolitan",
    "qmul": "Queen Mary University of London",
    "queen mary": "Queen Mary University of London",
    "uea": "University of East Anglia",
    "ntu": "Nottingham Trent",
    "ljmu": "Liverpool John Moores",
    "dmu": "De Montfort",
    "rhul": "Royal Holloway",
    "gsm": "Goldsmiths",
    "lsbu": "London South Bank",
    "uclan": "University of Central Lancashire",
    "aru": "Anglia Ruskin",
    "oxford brookes": "Oxford Brookes",
    "imperial": "Imperial College",
}


def _normalise_query(query: str) -> str:
    """Map shorthand to official names and strip noise words.

    "UCL" → "University College London"; "Sheffield Uni" → "Sheffield".
    """
    q = query.strip().lower()
    if q in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[q]
    for prefix in ("the ",):
        if q.startswith(prefix):
            q = q[len(prefix):]
    for suffix in (" university", " uni"):
        if q.endswith(suffix):
            q = q[: -len(suffix)]
    return q


def _connect() -> duckdb.DuckDBPyConnection | None:
    if not DB_PATH.exists():
        return None
    return duckdb.connect(str(DB_PATH), read_only=True)


def _rows(result) -> list[dict]:
    columns = [d[0] for d in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def _nss_filters(
    subject: str | None,
    question: str | None,
    subject_level: str,
    population: str,
    mode_of_study: str,
    level_of_study: str,
) -> tuple[list[str], list]:
    """Shared WHERE clause for the NSS tools (everything except the provider)."""
    conditions = ["n.POPULATION = ?", "n.MODE_OF_STUDY = ?", "n.LEVEL_OF_STUDY = ?"]
    params: list = [population, mode_of_study, level_of_study]
    if subject:
        conditions.append("n.CAH_NAME ILIKE '%' || ? || '%'")
        params.append(subject)
        conditions.append("n.SUBJECT_LEVEL = ?")
        params.append(subject_level)
    else:
        conditions.append("n.SUBJECT_LEVEL = 'All subjects'")
    if question:
        conditions.append("n.QUESTION_NUMBER ILIKE '%' || ? || '%'")
        params.append(question)
    return conditions, params


NSS_SELECT = """
    SELECT
        n.PROVIDER_NAME AS provider,
        n.survey_year,
        n.CAH_NAME AS subject,
        n.QUESTION_NUMBER AS question,
        n.POSITIVITY_MEASURE AS positivity_pct,
        n.BENCHMARK AS benchmark_pct,
        n.DIFFERENCE AS difference,
        CASE
            WHEN n.MATERIALLY_ABOVE_BENCH = 1 THEN 'above benchmark'
            WHEN n.MATERIALLY_BELOW_BENCH = 1 THEN 'below benchmark'
            ELSE 'in line with benchmark'
        END AS vs_benchmark,
        (
            SELECT s.POSITIVITY_MEASURE FROM nss s
            WHERE s.UKPRN = 'UK'
              AND s.POPULATION = n.POPULATION
              AND s.MODE_OF_STUDY = n.MODE_OF_STUDY
              AND s.LEVEL_OF_STUDY = n.LEVEL_OF_STUDY
              AND s.SUBJECT_LEVEL = n.SUBJECT_LEVEL
              AND coalesce(s.CAH_NAME, '') = coalesce(n.CAH_NAME, '')
              AND s.QUESTION_NUMBER = n.QUESTION_NUMBER
        ) AS sector_avg_pct,
        n.NUMBER_RESPONSES AS responses
    FROM nss n
"""


@mcp.tool()
def search_providers(query: str) -> list[dict] | str:
    """Find UK higher-education providers by name, nickname or fragment.

    Returns each match with its UKPRN, the key that every other tool uses to
    identify a provider. Use this first when the user names a university
    loosely — "UCL", "Sheffield Uni" and "Manchester Met" all resolve.
    Universities rank above colleges when a fragment matches both.

    Covers the ~450 providers that appear in the National Student Survey.
    It cannot tell you about providers with no published NSS results (very
    small or new providers are often suppressed).
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    try:
        result = con.execute(
            """
            SELECT ukprn, provider_name
            FROM provider
            WHERE provider_name ILIKE '%' || ? || '%'
            ORDER BY
                CASE WHEN provider_name ILIKE '%universit%' THEN 0 ELSE 1 END,
                length(provider_name),
                provider_name
            LIMIT 25
            """,
            [_normalise_query(query)],
        )
        matches = _rows(result)
    finally:
        con.close()
    if not matches:
        return (
            f"No provider matching {query!r}. Try a shorter fragment of the "
            "official name — e.g. 'Sheffield' rather than 'Sheffield Uni'."
        )
    return matches


@mcp.tool()
def nss_scores(
    ukprn: int,
    subject: str | None = None,
    question: str | None = None,
    subject_level: str = "CAH2",
    population: str = "Registered",
    mode_of_study: str = "All modes",
    level_of_study: str = "First degree",
) -> dict | str:
    """National Student Survey results for one provider.

    Returns positivity scores (the % of students answering positively) per
    question and theme, with two comparators: the OfS benchmark (the score a
    provider with this mix of students and subjects would be expected to get,
    including whether the provider is materially above or below it) and the
    UK sector average on the same cut. A score without its benchmark is
    misleading; always quote both.

    Args:
        ukprn: Provider id from search_providers.
        subject: Optional CAH subject name filter, e.g. "Law", "Nursing"
            (matches partially). Omit for provider-level results.
        question: Optional filter on question/theme text, e.g. "feedback",
            "Theme 3", "Q14". Omit for everything.
        subject_level: Granularity of the subject cut when `subject` is given:
            "CAH1" (broadest, ~23 groups), "CAH2" (default, ~35 groups) or
            "CAH3" (finest, ~100+). Without this the same subject would appear
            once per level.
        population: "Registered" (default; the OfS headline convention) or
            "Taught".
        mode_of_study: "All modes" (default), "Full-time", "Part-time" or
            "Apprenticeship".
        level_of_study: "First degree" (default), "Other undergraduate",
            "Undergraduate with postgraduate component" or
            "All undergraduates".

    This is survey data about the student experience. It cannot tell you
    application volumes, offer rates, entry requirements or fees — none of
    that is in the NSS. Say so rather than inferring it from satisfaction.
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    try:
        conditions, params = _nss_filters(
            subject, question, subject_level, population, mode_of_study, level_of_study
        )
        # UKPRN is stored as text (sector rows use 'UK'), so bind as a string.
        conditions.insert(0, "n.UKPRN = ?")
        params.insert(0, str(ukprn))
        result = con.execute(
            f"""
            {NSS_SELECT}
            WHERE {" AND ".join(conditions)}
            ORDER BY subject NULLS FIRST, question
            LIMIT {ROW_LIMIT}
            """,
            params,
        )
        rows = _rows(result)
    finally:
        con.close()
    if not rows:
        return SUPPRESSED_MESSAGE
    response: dict = {
        "filters_applied": {
            "population": population,
            "mode_of_study": mode_of_study,
            "level_of_study": level_of_study,
        },
        "results": rows,
    }
    if len(rows) == ROW_LIMIT:
        response["note"] = (
            f"Truncated at {ROW_LIMIT} rows — narrow with the subject or "
            "question filters to see everything."
        )
    return response


@mcp.tool()
def compare_providers(
    ukprns: list[int],
    subject: str | None = None,
    question: str | None = "Theme",
    subject_level: str = "CAH2",
    population: str = "Registered",
    mode_of_study: str = "All modes",
    level_of_study: str = "First degree",
) -> dict | str:
    """Compare NSS results across two or more providers, side by side.

    Returns one entry per question/theme, each holding every provider's
    positivity score, its OfS benchmark and its position against it, plus the
    UK sector average for context. Because each provider is judged against
    its own benchmark, this comparison is fairer than ranking raw scores —
    say which providers beat their benchmark, not just who scored highest.

    Args:
        ukprns: Two or more provider ids from search_providers.
        subject: Optional CAH subject name filter, e.g. "Computing". Omit to
            compare at whole-provider level.
        question: Filter on question/theme text. Defaults to "Theme" (the
            seven headline themes), which keeps the comparison readable.
            Pass None (or a specific question) to widen or narrow it.
        subject_level, population, mode_of_study, level_of_study: As in
            nss_scores.

    A provider missing from a row has suppressed data on that cut (under 10
    respondents) — report the gap, don't fill it.
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    if len(ukprns) < 2:
        return "Pass at least two UKPRNs — for a single provider use nss_scores."
    try:
        conditions, params = _nss_filters(
            subject, question, subject_level, population, mode_of_study, level_of_study
        )
        placeholders = ", ".join("?" for _ in ukprns)
        conditions.insert(0, f"n.UKPRN IN ({placeholders})")
        params = [str(u) for u in ukprns] + params
        result = con.execute(
            f"""
            {NSS_SELECT}
            WHERE {" AND ".join(conditions)}
            ORDER BY subject NULLS FIRST, question, provider
            LIMIT {ROW_LIMIT * len(ukprns)}
            """,
            params,
        )
        rows = _rows(result)
    finally:
        con.close()
    if not rows:
        return SUPPRESSED_MESSAGE

    grouped: dict[tuple, dict] = {}
    for row in rows:
        key = (row["subject"], row["question"])
        entry = grouped.setdefault(
            key,
            {
                "subject": row["subject"],
                "question": row["question"],
                "sector_avg_pct": row["sector_avg_pct"],
                "providers": [],
            },
        )
        entry["providers"].append(
            {
                "provider": row["provider"],
                "positivity_pct": row["positivity_pct"],
                "benchmark_pct": row["benchmark_pct"],
                "vs_benchmark": row["vs_benchmark"],
                "responses": row["responses"],
            }
        )
    return {
        "filters_applied": {
            "population": population,
            "mode_of_study": mode_of_study,
            "level_of_study": level_of_study,
        },
        "comparison": list(grouped.values()),
    }


@mcp.resource("data://dictionary")
def data_dictionary() -> str:
    """What is in the database, at what grain, and what is deliberately absent."""
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    try:
        n_rows = con.sql("SELECT count(*) FROM nss").fetchone()[0]
        n_providers = con.sql("SELECT count(*) FROM provider").fetchone()[0]
        year = con.sql("SELECT max(survey_year) FROM nss").fetchone()[0]
    finally:
        con.close()
    return f"""\
# uk-he-data — data dictionary

## nss (National Student Survey {year}, Office for Students, OGL v3.0)
{n_rows:,} rows: one per provider × population × mode × level × subject-cut ×
question.
- positivity_pct: % of respondents answering positively.
- benchmark_pct: OfS-modelled expected score given the provider's student and
  subject mix. Compare scores to benchmarks, never raw score to raw score.
- Rows with UKPRN = 'UK' are the sector-wide aggregate (the UK average).
- Suppression: cuts with fewer than 10 respondents are not published.
- Themes (e.g. "Theme 3: Assessment and feedback") aggregate their questions.

## provider
UKPRN → official provider name, from NSS coverage ({n_providers} providers).

## Deliberately absent (open data does not publish it)
- Application and offer volumes (UCAS does not release bulk open data).
- Entry requirements, fees, league-table positions.
- Anything at campus or course-instance grain; NSS subject cuts use CAH codes.

## Roadmap
OfS B3 student outcomes (continuation/completion/progression), DfE LEO
graduate earnings, Discover Uni course catalogue.
"""


def run() -> None:
    mcp.run()
