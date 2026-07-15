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


def _connect() -> duckdb.DuckDBPyConnection | None:
    if not DB_PATH.exists():
        return None
    return duckdb.connect(str(DB_PATH), read_only=True)


def _rows(result) -> list[dict]:
    columns = [d[0] for d in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


@mcp.tool()
def search_providers(query: str) -> list[dict] | str:
    """Find UK higher-education providers by (partial) name.

    Returns each match with its UKPRN, the key that every other tool uses to
    identify a provider. Use this first when the user names a university
    loosely ("Sheffield", "UCL") to disambiguate — many cities have several
    providers.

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
            ORDER BY provider_name
            LIMIT 25
            """,
            [query],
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
    question and theme, alongside the OfS benchmark — the score a provider
    with this mix of students and subjects would be expected to get — and
    whether the provider is materially above or below it. A score without its
    benchmark is misleading; always quote both.

    Args:
        ukprn: Provider id from search_providers.
        subject: Optional CAH subject name filter, e.g. "Law", "Nursing"
            (matches partially). Omit for provider-level results.
        subject_level: Granularity of the subject cut when `subject` is given:
            "CAH1" (broadest, ~23 groups), "CAH2" (default, ~35 groups) or
            "CAH3" (finest, ~100+). Without this the same subject would appear
            once per level.
        question: Optional filter on question/theme text, e.g. "feedback",
            "Theme 3", "Q14". Omit for everything.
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
        conditions = [
            "UKPRN = ?",
            "POPULATION = ?",
            "MODE_OF_STUDY = ?",
            "LEVEL_OF_STUDY = ?",
        ]
        # UKPRN is stored as text (sector rows use 'UK'), so bind as a string.
        params: list = [str(ukprn), population, mode_of_study, level_of_study]
        if subject:
            conditions.append("CAH_NAME ILIKE '%' || ? || '%'")
            params.append(subject)
            conditions.append("SUBJECT_LEVEL = ?")
            params.append(subject_level)
        else:
            conditions.append("SUBJECT_LEVEL = 'All subjects'")
        if question:
            conditions.append("QUESTION_NUMBER ILIKE '%' || ? || '%'")
            params.append(question)

        result = con.execute(
            f"""
            SELECT
                PROVIDER_NAME AS provider,
                survey_year,
                CAH_NAME AS subject,
                QUESTION_NUMBER AS question,
                POSITIVITY_MEASURE AS positivity_pct,
                BENCHMARK AS benchmark_pct,
                DIFFERENCE AS difference,
                CASE
                    WHEN MATERIALLY_ABOVE_BENCH = 1 THEN 'above benchmark'
                    WHEN MATERIALLY_BELOW_BENCH = 1 THEN 'below benchmark'
                    ELSE 'in line with benchmark'
                END AS vs_benchmark,
                NUMBER_RESPONSES AS responses
            FROM nss
            WHERE {" AND ".join(conditions)}
            ORDER BY subject NULLS FIRST, question
            LIMIT 200
            """,
            params,
        )
        rows = _rows(result)
    finally:
        con.close()
    if not rows:
        return (
            "No published NSS rows for that combination. Results are "
            "suppressed below 10 respondents, so narrow subject cuts at "
            "small providers often have no data — that is an answer in "
            "itself, not an error."
        )
    return {"filters_applied": {
        "population": population,
        "mode_of_study": mode_of_study,
        "level_of_study": level_of_study,
    }, "results": rows}


@mcp.resource("data://dictionary")
def data_dictionary() -> str:
    """What is in the database, at what grain, and what is deliberately absent."""
    return """\
# uk-he-data — data dictionary

## nss (National Student Survey, Office for Students, OGL v3.0)
One row per provider × population × mode × level × subject-cut × question.
- positivity_pct: % of respondents answering positively.
- benchmark_pct: OfS-modelled expected score given the provider's student and
  subject mix. Compare scores to benchmarks, never raw score to raw score.
- Suppression: cuts with fewer than 10 respondents are not published.
- Themes (e.g. "Theme 3: Assessment and feedback") aggregate their questions.

## provider
UKPRN → official provider name, derived from NSS coverage (~450 providers).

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
