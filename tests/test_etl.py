import duckdb

from uk_he_data_mcp.etl import NSS_KEEP_COLUMNS, find_nss_fulldata_url, load_nss_csv

HEADER = ",".join(NSS_KEEP_COLUMNS)
PROVIDER_ROW = (
    "Registered,10000001,Test University,All modes,First degree,CAH2,CAH16-01,"
    'Law,"Q14: How often does feedback help?",431.0,498.7,"",77.8,70.2,7.6,'
    "0.0,0.4,99.6,444,86.4"
)
# Sector rows carry the string 'UK' where every other row has a numeric id —
# this is the exact shape that broke the first load.
SECTOR_ROW = (
    'Registered,UK,UK,All modes,First degree,All subjects,NA,NA,'
    '"Q14: How often does feedback help?",361169.0,504163.0,"",93.6,,,'
    "0,1,0,361953,71.8"
)


def test_load_keeps_sector_rows_out_of_provider_table(tmp_path):
    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(f"{HEADER}\n{PROVIDER_ROW}\n{SECTOR_ROW}\n")
    con = duckdb.connect()

    load_nss_csv(con, csv_path, 2026)

    assert con.sql("SELECT count(*) FROM nss").fetchone()[0] == 2
    providers = con.sql("SELECT ukprn FROM provider").fetchall()
    assert providers == [("10000001",)]
    sector = con.sql("SELECT POSITIVITY_MEASURE FROM nss WHERE UKPRN='UK'").fetchone()
    assert sector[0] == 93.6


def test_fulldata_url_fallback_is_a_fulldata_zip():
    url = find_nss_fulldata_url()
    assert url.endswith("_fulldata.zip")
