import uk_he_data_mcp.server as server


class TestSearchProviders:
    def test_alias_resolves(self, db):
        matches = server.search_providers("UCL")
        assert matches[0]["provider_name"] == "University College London"

    def test_uni_suffix_stripped_and_university_ranked_first(self, db):
        matches = server.search_providers("Testshire Uni")
        names = [m["provider_name"] for m in matches]
        assert names[0] == "The University of Testshire"
        assert "Testshire College" in names

    def test_no_match_is_a_helpful_message(self, db):
        assert isinstance(server.search_providers("zzzz"), str)


class TestNssScores:
    def test_subject_query_returns_one_cah_level(self, db):
        r = server.nss_scores(10000001, subject="Law")
        assert len(r["results"]) == 1
        assert r["results"][0]["positivity_pct"] == 91.0

    def test_provider_level_uses_all_subjects_cut(self, db):
        r = server.nss_scores(10000001)
        assert len(r["results"]) == 1
        assert r["results"][0]["positivity_pct"] == 88.0

    def test_sector_average_attached(self, db):
        r = server.nss_scores(10000001, subject="Law")
        assert r["results"][0]["sector_avg_pct"] == 84.5
        r = server.nss_scores(10000001)
        assert r["results"][0]["sector_avg_pct"] == 82.0

    def test_benchmark_position_labelled(self, db):
        r = server.nss_scores(10000001, subject="Law")
        assert r["results"][0]["vs_benchmark"] == "above benchmark"

    def test_unknown_provider_gets_suppression_message(self, db):
        assert server.nss_scores(99999999) == server.SUPPRESSED_MESSAGE


class TestCompareProviders:
    def test_side_by_side_with_sector_context(self, db):
        r = server.compare_providers([10000001, 10000003], subject="Law")
        assert len(r["comparison"]) == 1
        entry = r["comparison"][0]
        assert entry["sector_avg_pct"] == 84.5
        providers = {p["provider"]: p["positivity_pct"] for p in entry["providers"]}
        assert providers == {
            "The University of Testshire": 91.0,
            "University College London": 85.0,
        }

    def test_single_ukprn_rejected(self, db):
        assert isinstance(server.compare_providers([10000001]), str)

    def test_missing_provider_left_absent_not_invented(self, db):
        r = server.compare_providers([10000001, 10000002], subject="Law")
        names = [p["provider"] for p in r["comparison"][0]["providers"]]
        assert names == ["The University of Testshire"]


class TestDataDictionary:
    def test_reflects_actual_database(self, db):
        text = server.data_dictionary()
        assert "National Student Survey 2026" in text
        assert "3 providers" in text


class TestB3Outcomes:
    def test_overall_returns_all_three_indicators(self, db):
        r = server.b3_outcomes(10000001)
        indicators = {x["indicator"]: x["value_pct"] for x in r["results"]}
        assert indicators == {
            "Continuation": 94.0,
            "Completion": 92.0,
            "Progression": 78.0,
        }
        assert all(x["ofs_minimum_threshold_pct"] == 80.0 for x in r["results"])

    def test_subject_filter_joins_cah_names(self, db):
        r = server.b3_outcomes(10000001, subject="Law")
        assert len(r["results"]) == 1
        assert r["results"][0]["split"] == "Law"
        assert r["results"][0]["value_pct"] == 95.5

    def test_suppressed_row_keeps_reason(self, db):
        r = server.b3_outcomes(10000001, subject="CAH02-01")
        row = r["results"][0]
        assert row["value_pct"] is None
        assert row["supp_reason"] == "[low]"

    def test_demographic_split(self, db):
        r = server.b3_outcomes(10000001, split_type="AgeOnCommencement")
        assert r["results"][0]["split"] == "AgeOnCommencement: Age31andOver"

    def test_unknown_provider_message(self, db):
        assert isinstance(server.b3_outcomes(99999999), str)


class TestLeoEarnings:
    def test_subject_earnings_with_uk_comparator(self, db):
        r = server.leo_earnings(10000001, subject="Law")
        by_yag = {x["years_after_graduation"]: x for x in r["results"]}
        assert by_yag[5]["earnings_median"] == 39400.0
        assert by_yag[5]["uk_median"] == 32500.0
        assert by_yag[5]["earnings_lq"] < by_yag[5]["earnings_uq"]

    def test_defaults_to_latest_tax_year(self, db):
        r = server.leo_earnings(10000001, subject="Law", years_after=5)
        assert len(r["results"]) == 1
        assert r["results"][0]["tax_year"] == "2022/2023"

    def test_provider_level_uses_total_subject(self, db):
        r = server.leo_earnings(10000001)
        assert len(r["results"]) == 1
        assert r["results"][0]["earnings_median"] == 38700.0
        assert r["results"][0]["uk_median"] == 31800.0

    def test_uk_comparator_matches_provider_type_and_all_uk_row(self, db):
        # The fixture has FEC and London HEI Total rows lying in wait;
        # the comparator must pick the all-UK HEI row only.
        r = server.leo_earnings(10000001, subject="Law", years_after=5)
        assert r["results"][0]["uk_median"] == 32500.0

    def test_suppressed_subject_keeps_reason(self, db):
        r = server.leo_earnings(10000001, subject="Media")
        row = r["results"][0]
        assert row["earnings_median"] is None
        assert row["supp_reason"] == "low"

    def test_unknown_provider_message(self, db):
        assert isinstance(server.leo_earnings(99999999), str)


class TestRunSql:
    def test_select_works_and_returns_rows(self, db):
        r = server.run_sql("SELECT provider_name FROM provider ORDER BY 1")
        assert r["row_count"] == 3
        assert r["results"][0]["provider_name"] == "Testshire College"

    def test_with_cte_allowed(self, db):
        r = server.run_sql(
            "WITH t AS (SELECT count(*) AS n FROM nss) SELECT n FROM t"
        )
        assert r["results"][0]["n"] == 9

    def test_writes_rejected(self, db):
        assert isinstance(server.run_sql("DELETE FROM nss"), str)
        assert isinstance(server.run_sql("UPDATE nss SET UKPRN='x'"), str)

    def test_file_functions_blocked(self, db):
        out = server.run_sql("SELECT * FROM read_csv('/etc/passwd')")
        assert isinstance(out, str) and "read_csv" in out

    def test_multiple_statements_rejected(self, db):
        assert isinstance(
            server.run_sql("SELECT 1; SELECT 2"), str
        )

    def test_sql_error_returned_as_message(self, db):
        out = server.run_sql("SELECT nonexistent_column FROM provider")
        assert isinstance(out, str) and out.startswith("SQL error")
