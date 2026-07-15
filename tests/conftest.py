"""Fixture database: a handful of hand-written rows shaped like the real NSS
full-data extract, including the quirks that have actually bitten (sector
rows with UKPRN='UK', the same subject at three CAH levels)."""

import duckdb
import pytest

import uk_he_data_mcp.server as server

COLUMNS = (
    "POPULATION, UKPRN, PROVIDER_NAME, MODE_OF_STUDY, LEVEL_OF_STUDY, "
    "SUBJECT_LEVEL, CAH_CODE, CAH_NAME, QUESTION_NUMBER, NUMBER_RESPONSES, "
    "NUMBER_POPULATION, SUPPRESSION_REASON, POSITIVITY_MEASURE, BENCHMARK, "
    "DIFFERENCE, MATERIALLY_BELOW_BENCH, INLINE_WITH_BENCH, "
    "MATERIALLY_ABOVE_BENCH, PUB_RESPONSE_HEADCOUNT, PUB_RESPRATE, survey_year"
)

UNI = ("10000001", "The University of Testshire")
COLLEGE = ("10000002", "Testshire College")
UCL = ("10000003", "University College London")


def _row(
    ukprn,
    name,
    subject_level,
    cah_name,
    question,
    positivity,
    benchmark=80.0,
    above=0,
    below=0,
):
    return (
        "Registered", ukprn, name, "All modes", "First degree",
        subject_level, "CAH-X", cah_name, question, 100.0,
        120.0, "", positivity, benchmark,
        positivity - benchmark, below, 1 - above - below,
        above, 100, 83.0, 2026,
    )


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "test.duckdb"
    con = duckdb.connect(str(path))
    rows = [
        # Law published at all three CAH levels — nss_scores must return one.
        _row(*UNI, "CAH1", "Law and legal studies", "Theme 1: Teaching on my course", 92.0),
        _row(*UNI, "CAH2", "Law", "Theme 1: Teaching on my course", 91.0, above=1),
        _row(*UNI, "CAH3", "Law by area", "Theme 1: Teaching on my course", 90.0),
        # Provider-level cut.
        _row(*UNI, "All subjects", "NA", "Theme 1: Teaching on my course", 88.0),
        _row(*COLLEGE, "All subjects", "NA", "Theme 1: Teaching on my course", 75.0, below=1),
        _row(*UCL, "All subjects", "NA", "Theme 1: Teaching on my course", 86.0),
        _row(*UCL, "CAH2", "Law", "Theme 1: Teaching on my course", 85.0),
        # Sector aggregate rows (UKPRN is the string 'UK').
        _row("UK", "UK", "CAH2", "Law", "Theme 1: Teaching on my course", 84.5),
        _row("UK", "UK", "All subjects", "NA", "Theme 1: Teaching on my course", 82.0),
    ]
    placeholders = ", ".join("?" for _ in rows[0])
    columns_ddl = """
        POPULATION VARCHAR, UKPRN VARCHAR, PROVIDER_NAME VARCHAR,
        MODE_OF_STUDY VARCHAR, LEVEL_OF_STUDY VARCHAR, SUBJECT_LEVEL VARCHAR,
        CAH_CODE VARCHAR, CAH_NAME VARCHAR, QUESTION_NUMBER VARCHAR,
        NUMBER_RESPONSES DOUBLE, NUMBER_POPULATION DOUBLE,
        SUPPRESSION_REASON VARCHAR, POSITIVITY_MEASURE DOUBLE,
        BENCHMARK DOUBLE, DIFFERENCE DOUBLE, MATERIALLY_BELOW_BENCH INTEGER,
        INLINE_WITH_BENCH INTEGER, MATERIALLY_ABOVE_BENCH INTEGER,
        PUB_RESPONSE_HEADCOUNT INTEGER, PUB_RESPRATE DOUBLE,
        survey_year INTEGER
    """
    con.execute(f"CREATE TABLE nss ({columns_ddl})")
    con.executemany(f"INSERT INTO nss VALUES ({placeholders})", rows)
    con.execute("""
        CREATE TABLE provider AS
        SELECT DISTINCT UKPRN AS ukprn, PROVIDER_NAME AS provider_name
        FROM nss WHERE UKPRN != 'UK' ORDER BY provider_name
    """)
    con.execute("CREATE TABLE cah (cah_code VARCHAR, cah_name VARCHAR)")
    con.execute("INSERT INTO cah VALUES ('CAH16-01', 'Law')")

    b3_ddl = """
        UKPRN VARCHAR, POPULATION_TYPE VARCHAR, INDICATOR_NAME VARCHAR,
        MODE VARCHAR, LEVEL VARCHAR, SPLIT_IND_TYPE VARCHAR,
        SPLIT_IND VARCHAR, YEAR VARCHAR, SUPP_REASON VARCHAR,
        INDICATOR_VALUE DOUBLE, DENOMINATOR DOUBLE, RESPONSE_RATE DOUBLE,
        NUMERIC_THRESHOLD DOUBLE, BENCHMARK_VALUE DOUBLE, DIFFERENCE DOUBLE,
        BELOW_BENCH DOUBLE, ABOVE_BENCH DOUBLE, data_release VARCHAR
    """
    con.execute(f"CREATE TABLE b3 ({b3_ddl})")

    def b3_row(indicator, split_type, split_ind, value, supp=""):
        return (
            UNI[0], "TaughtOrRegistered_(TorR)", indicator, "Full-time",
            "FirstDegree", split_type, split_ind, "2019-2022", supp,
            value, 1000.0, None, 80.0, 90.0,
            None if value is None else value - 90.0,
            0.0, 100.0, "test-release",
        )

    b3_rows = [
        b3_row("Continuation", "Overall", "Overall indicator", 94.0),
        b3_row("Completion", "Overall", "Overall indicator", 92.0),
        b3_row("Progression", "Overall", "Overall indicator", 78.0),
        b3_row("Continuation", "SubjectOfStudy", "CAH16-01", 95.5),
        b3_row("Continuation", "SubjectOfStudy", "CAH02-01", None, supp="[low]"),
        b3_row("Continuation", "AgeOnCommencement", "Age31andOver", 85.0),
    ]
    ph = ", ".join("?" for _ in b3_rows[0])
    con.executemany(f"INSERT INTO b3 VALUES ({ph})", b3_rows)

    con.execute(f"CREATE TABLE leo ({LEO_DDL})")
    leo_rows = [
        leo_row(UNI[0], UNI[1], "HEI", "Law", 5, 39400.0),
        leo_row(UNI[0], UNI[1], "HEI", "Law", 1, 24100.0),
        leo_row(UNI[0], UNI[1], "HEI", "Total", 5, 38700.0),
        leo_row(UNI[0], UNI[1], "HEI", "Media studies", 5, None, supp="low"),
        leo_row(UNI[0], UNI[1], "HEI", "Law", 5, 31000.0, tax_year="2020/2021"),
        leo_row("Total", "Total", "HEI", "Law", 5, 32500.0, country="Total", region="Total"),
        leo_row("Total", "Total", "HEI", "Law", 5, 33900.0, country="England", region="London"),
        leo_row("Total", "Total", "FEC", "Law", 5, 28000.0, country="Total", region="Total"),
        leo_row("Total", "Total", "HEI", "Total", 5, 31800.0, country="Total", region="Total"),
    ]
    lph = ", ".join("?" for _ in leo_rows[0])
    con.executemany(f"INSERT INTO leo VALUES ({lph})", leo_rows)
    con.close()
    monkeypatch.setattr(server, "DB_PATH", path)
    return path


LEO_DDL = """
    tax_year VARCHAR, years_after_graduation INTEGER, UKPRN VARCHAR,
    provider_name VARCHAR, provider_type VARCHAR,
    provider_country_name VARCHAR, provider_region_name VARCHAR,
    cah2_code VARCHAR, cah2_subject_name VARCHAR, grads INTEGER,
    grads_earnings_include INTEGER, earnings_lq DOUBLE,
    earnings_median DOUBLE, earnings_uq DOUBLE, supp_reason VARCHAR,
    characteristic_type VARCHAR, characteristic_value VARCHAR,
    data_release VARCHAR
"""


def leo_row(ukprn, name, ptype, subject, yag, median, tax_year="2022/2023",
            country="England", region="West Midlands", supp=None):
    return (
        tax_year, yag, ukprn, name, ptype, country, region,
        "CAH16", subject, 100, 80,
        None if median is None else median - 5000.0,
        median,
        None if median is None else median + 8000.0,
        supp, "All graduates", "All graduates", "test-release",
    )
