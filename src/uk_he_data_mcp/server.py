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


@mcp.tool()
def b3_outcomes(
    ukprn: int,
    indicator: str | None = None,
    subject: str | None = None,
    split_type: str | None = None,
    split_value: str | None = None,
    mode: str = "Full-time",
    level: str = "FirstDegree",
) -> dict | str:
    """Student outcomes (OfS B3 indicators) for one provider.

    Three indicators, each a percentage of students:
      - Continuation: still in higher education (or qualified) about a year
        after starting.
      - Completion: qualified or still studying four years after starting.
      - Progression: in managerial/professional employment or further study
        15 months after graduating.

    Each row carries the OfS benchmark (expected value given the provider's
    student and course mix), the regulatory minimum threshold the OfS
    enforces (condition B3), and the number of students behind the figure.
    Quote outcomes against the benchmark, not just the raw percentage. Years
    are pooled windows (e.g. "2019-2022") — the latest available per
    indicator is returned.

    Args:
        ukprn: Provider id from search_providers.
        indicator: Optional filter — "Continuation", "Completion" or
            "Progression" (partial match). Omit for all three.
        subject: Optional subject filter by CAH name ("Law") or code
            ("CAH16-01"). Omit for whole-provider figures.
        split_type: Optional demographic split instead of subject — e.g.
            "Sex", "Ethnicity", "AgeOnCommencement", "Disability",
            "DeprivationQuintile". Use with or without split_value.
        split_value: Optional value within the split, e.g. "Female",
            "Mature". Partial match.
        mode: "Full-time" (default), "Part-time" or "Apprenticeship".
        level: "FirstDegree" (default), "AllUndergraduates",
            "OtherUndergraduate", "PostgraduateTaughtMasters",
            "PostgraduateResearch", "PGCE" and others.

    A NULL value with a supp_reason (e.g. "[low]") means the OfS suppressed
    that figure, usually for small numbers — report the suppression, don't
    estimate. This dataset has no application volumes, entry grades or
    satisfaction scores (NSS tools cover satisfaction).
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    try:
        conditions = [
            "b.UKPRN = ?",
            "b.POPULATION_TYPE LIKE 'TaughtOrRegistered%'",
            "b.MODE = ?",
            "b.LEVEL = ?",
        ]
        params: list = [str(ukprn), mode, level]
        if subject:
            conditions.append("b.SPLIT_IND_TYPE = 'SubjectOfStudy'")
            conditions.append("(c.cah_name ILIKE '%' || ? || '%' OR b.SPLIT_IND ILIKE '%' || ? || '%')")
            params += [subject, subject]
        elif split_type:
            conditions.append("b.SPLIT_IND_TYPE ILIKE ?")
            params.append(split_type)
            if split_value:
                conditions.append("b.SPLIT_IND ILIKE '%' || ? || '%'")
                params.append(split_value)
        else:
            conditions.append("b.SPLIT_IND_TYPE = 'Overall'")
        if indicator:
            conditions.append("b.INDICATOR_NAME ILIKE '%' || ? || '%'")
            params.append(indicator)

        result = con.execute(
            f"""
            SELECT
                p.provider_name AS provider,
                b.INDICATOR_NAME AS indicator,
                b.YEAR AS years,
                CASE WHEN b.SPLIT_IND_TYPE IN ('Overall', 'SubjectOfStudy')
                     THEN coalesce(c.cah_name, nullif(b.SPLIT_IND, 'Overall indicator'))
                     ELSE b.SPLIT_IND_TYPE || ': ' || b.SPLIT_IND
                END AS split,
                b.INDICATOR_VALUE AS value_pct,
                b.BENCHMARK_VALUE AS benchmark_pct,
                b.DIFFERENCE AS difference,
                b.NUMERIC_THRESHOLD AS ofs_minimum_threshold_pct,
                b.DENOMINATOR AS students,
                b.SUPP_REASON AS supp_reason,
                b.data_release
            FROM b3 b
            LEFT JOIN provider p ON b.UKPRN = p.ukprn
            LEFT JOIN cah c ON b.SPLIT_IND = c.cah_code
            WHERE {" AND ".join(conditions)}
            ORDER BY indicator, split NULLS FIRST, years DESC
            LIMIT {ROW_LIMIT}
            """,
            params,
        )
        rows = _rows(result)
    finally:
        con.close()
    if not rows:
        return (
            "No B3 rows for that combination. Either the provider has no "
            "published data on this cut, or the mode/level names don't match "
            "— they are exact values like 'Full-time' and 'FirstDegree'."
        )
    response: dict = {
        "filters_applied": {"mode": mode, "level": level},
        "results": rows,
    }
    if len(rows) == ROW_LIMIT:
        response["note"] = (
            f"Truncated at {ROW_LIMIT} rows — narrow with indicator, subject "
            "or split filters."
        )
    return response


@mcp.tool()
def leo_earnings(
    ukprn: int,
    subject: str | None = None,
    years_after: int | None = None,
    tax_year: str | None = None,
    characteristic_type: str = "All graduates",
    characteristic_value: str | None = None,
) -> dict | str:
    """Graduate earnings (DfE Longitudinal Education Outcomes) for one provider.

    Returns lower-quartile, median and upper-quartile annualised earnings at
    1, 3 and 5 years after graduation, by CAH2 subject, with the UK-wide
    figure on the same cut for context. Always quote the median with its
    quartiles — the spread is usually the story — and say how many graduates
    the figure is based on.

    Args:
        ukprn: Provider id from search_providers.
        subject: Optional CAH2 subject name filter, e.g. "Law", "Computing"
            (partial match). Omit for all subjects.
        years_after: 1, 3 or 5 (years after graduation). Omit for all three.
        tax_year: e.g. "2022/2023". Omit for the latest available.
        characteristic_type: "All graduates" (default), or a split:
            "sex", "ethnicity", "POLAR4", "prior_attainment_code".
        characteristic_value: Value within the split, e.g. "F", "M".

    Honest limits, worth repeating to the user: these are pre-tax earnings of
    UK graduates in sustained employment whose records matched tax data —
    the self-employed abroad, or those out of work, aren't in the medians.
    Earnings reflect where graduates live and work (London weighting is
    real), and nothing here is causal: a subject's high earnings may be who
    it admits, not what it teaches. No figures on application volumes,
    satisfaction or dropout — other tools cover the latter two.
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    try:
        try:
            if tax_year is None:
                tax_year = con.sql("SELECT max(tax_year) FROM leo").fetchone()[0]
        except duckdb.CatalogException:
            return (
                "The earnings data hasn't been built yet — run "
                "`uvx uk-he-data-mcp build leo` (one-off, ~850 MB download)."
            )
        conditions = [
            "l.UKPRN = ?",
            "l.tax_year = ?",
            "l.characteristic_type = ?",
        ]
        params: list = [str(ukprn), tax_year, characteristic_type]
        if characteristic_value:
            conditions.append("l.characteristic_value ILIKE ?")
            params.append(characteristic_value)
        if subject:
            conditions.append("l.cah2_subject_name ILIKE '%' || ? || '%'")
            params.append(subject)
        else:
            conditions.append("l.cah2_subject_name = 'Total'")
        if years_after:
            conditions.append("l.years_after_graduation = ?")
            params.append(years_after)

        result = con.execute(
            f"""
            SELECT
                l.provider_name AS provider,
                l.tax_year,
                l.cah2_subject_name AS subject,
                l.years_after_graduation,
                l.earnings_lq,
                l.earnings_median,
                l.earnings_uq,
                l.grads_earnings_include AS graduates_in_figure,
                l.supp_reason,
                l.characteristic_value,
                (
                    SELECT s.earnings_median FROM leo s
                    WHERE s.UKPRN = 'Total'
                      AND s.provider_type = l.provider_type
                      AND s.provider_country_name = 'Total'
                      AND s.provider_region_name = 'Total'
                      AND s.tax_year = l.tax_year
                      AND s.cah2_subject_name = l.cah2_subject_name
                      AND s.years_after_graduation = l.years_after_graduation
                      AND s.characteristic_type = l.characteristic_type
                      AND s.characteristic_value = l.characteristic_value
                ) AS uk_median
            FROM leo l
            WHERE {" AND ".join(conditions)}
            ORDER BY subject, years_after_graduation
            LIMIT {ROW_LIMIT}
            """,
            params,
        )
        rows = _rows(result)
    finally:
        con.close()
    if not rows:
        return (
            "No LEO rows for that combination. Small cohorts are suppressed, "
            "and subject cuts use CAH2 names — try search terms like 'Law' or "
            "'Computing', or omit the subject for whole-provider figures."
        )
    response: dict = {
        "filters_applied": {
            "tax_year": tax_year,
            "characteristic_type": characteristic_type,
        },
        "results": rows,
    }
    if len(rows) == ROW_LIMIT:
        response["note"] = (
            f"Truncated at {ROW_LIMIT} rows — narrow with subject or "
            "years_after."
        )
    return response


SQL_BLOCKED_KEYWORDS = (
    "attach", "copy", "export", "install", "load", "read_csv", "read_json",
    "read_parquet", "read_text", "read_blob", "glob", "getenv", "pragma",
)


@mcp.tool()
def run_sql(query: str) -> dict | str:
    """Run a read-only SQL query against the database, for questions the
    fixed tools don't cover.

    DuckDB syntax. Tables: `nss` (survey results), `b3` (student outcomes),
    `leo` (graduate earnings), `provider` (UKPRN → name), `cah` (subject
    code → name). Read the data://dictionary resource for grains and
    conventions before writing SQL — the suppression and benchmark rules
    apply here too, and it is on you to honour them in what you report.

    One SELECT (or WITH…SELECT) statement per call; results cap at 100 rows.
    The connection is read-only and file/extension functions are blocked, so
    this can inspect the database and nothing else.
    """
    con = _connect()
    if con is None:
        return NO_DB_MESSAGE
    stripped = query.strip().rstrip(";").strip()
    if ";" in stripped:
        return "One statement per call — remove the extra semicolons."
    first_word = stripped.split(None, 1)[0].lower() if stripped else ""
    if first_word not in ("select", "with", "describe", "show"):
        return "Read-only: start with SELECT, WITH, DESCRIBE or SHOW."
    lowered = stripped.lower()
    for keyword in SQL_BLOCKED_KEYWORDS:
        if keyword in lowered:
            return f"Blocked keyword {keyword!r} — this tool only reads the uk-he-data tables."
    try:
        result = con.execute(stripped)
        columns = [d[0] for d in result.description]
        fetched = result.fetchmany(101)
    except duckdb.Error as exc:
        return f"SQL error: {exc}"
    finally:
        con.close()
    rows = [dict(zip(columns, row)) for row in fetched[:100]]
    response: dict = {"row_count": len(rows), "results": rows}
    if len(fetched) > 100:
        response["note"] = "Truncated at 100 rows — aggregate or filter further."
    return response


@mcp.prompt()
def provider_health_check(provider: str) -> str:
    """Full open-data picture of one provider: satisfaction, outcomes, earnings."""
    return f"""Build a rounded, honest picture of {provider} from the uk-he-data tools:

1. search_providers("{provider}") — confirm the provider and note its UKPRN.
   If several match, ask me which one before continuing.
2. nss_scores(ukprn) — the seven NSS themes. Quote each score WITH its
   benchmark and the sector average; only call something strong or weak when
   it is materially above or below benchmark.
3. b3_outcomes(ukprn) — continuation, completion, progression vs benchmark
   and the OfS minimum threshold. Flag anything below the threshold clearly.
4. leo_earnings(ukprn) — median earnings at 1/3/5 years with quartiles, vs
   the UK figure. Say plainly that earnings are not causal and reflect
   subject mix and region.
5. Close with two or three sentences of overall reading: where this provider
   genuinely outperforms its benchmarks, where it lags, and what the data
   cannot tell us (applications, entry standards, teaching quality per se).
   Report any suppressed figures as suppressed, never estimated."""


@mcp.prompt()
def subject_shortlist(subject: str, providers: str) -> str:
    """Compare a shortlist of providers for one subject, benchmarks first."""
    return f"""I'm weighing up {providers} for {subject}. Using the uk-he-data tools:

1. search_providers for each name — confirm UKPRNs.
2. compare_providers([ukprns], subject="{subject}") — NSS themes side by side.
   Judge each against ITS OWN benchmark, not raw score vs raw score.
3. b3_outcomes(ukprn, subject="{subject}") for each — continuation and
   progression matter most for a course choice.
4. leo_earnings(ukprn, subject="{subject}") for each — medians with quartiles,
   vs the UK figure, with the non-causality caveat.
5. Summarise as a short table plus three sentences: who beats their
   benchmarks where, any suppressed data (say so), and remind me what open
   data can't settle — entry requirements, campus life, application odds."""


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
        try:
            b3_rows = con.sql("SELECT count(*) FROM b3").fetchone()[0]
            b3_release = con.sql("SELECT max(data_release) FROM b3").fetchone()[0]
            b3_section = f"""
## b3 (OfS student outcomes, release {b3_release}, OGL v3.0)
{b3_rows:,} rows: Continuation, Completion and Progression rates per provider
× mode × level × split (Overall, SubjectOfStudy by CAH code, and demographic
splits such as Sex, Ethnicity, AgeOnCommencement). Years are pooled windows.
NULL values with a supp_reason are OfS-suppressed, usually small numbers.
NUMERIC_THRESHOLD is the regulatory minimum the OfS enforces (condition B3).
"""
        except duckdb.CatalogException:
            b3_section = "\n## b3 — not built yet (`uvx uk-he-data-mcp build b3`)\n"
        try:
            leo_rows = con.sql("SELECT count(*) FROM leo").fetchone()[0]
            leo_year = con.sql("SELECT max(tax_year) FROM leo").fetchone()[0]
            leo_section = f"""
## leo (DfE Longitudinal Education Outcomes, latest tax year {leo_year}, OGL v3.0)
{leo_rows:,} rows: pre-tax annualised earnings (LQ/median/UQ) of matched UK
graduates in sustained employment, per provider × CAH2 subject × 1/3/5 years
after graduation × tax year × characteristic (All graduates, sex, ethnicity,
POLAR4, prior attainment). Rows with UKPRN = 'Total' are the UK aggregate.
Not causal, not cost-of-living adjusted, excludes unmatched/self-employed-only.
"""
        except duckdb.CatalogException:
            leo_section = "\n## leo — not built yet (`uvx uk-he-data-mcp build leo`)\n"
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

{b3_section}{leo_section}
## provider
UKPRN → official provider name, from NSS coverage ({n_providers} providers).

## cah
CAH subject code → subject name (joins B3 subject splits to readable names).

## Deliberately absent (open data does not publish it)
- Application and offer volumes (UCAS does not release bulk open data).
- Entry requirements, fees, league-table positions.
- Anything at campus or course-instance grain; subject cuts use CAH codes.

## Roadmap
DfE LEO graduate earnings, Discover Uni course catalogue.
"""


def run() -> None:
    mcp.run()
