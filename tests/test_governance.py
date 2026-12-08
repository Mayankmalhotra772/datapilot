"""Governance tests, written as attacks."""
import duckdb
import pytest

from datapilot.governance import Denied, check
from datapilot.warehouse import build, schema


@pytest.fixture(scope="session")
def wh(tmp_path_factory):
    p = build(tmp_path_factory.mktemp("wh") / "w.duckdb", scale=0.01)
    c = duckdb.connect(str(p), read_only=True)
    return c, schema(c)


LEAKS = [
    "SELECT c_email_address FROM customer",
    "SELECT * FROM customer LIMIT 3",
    "SELECT x.c_first_name AS n FROM customer x",
    "WITH t AS (SELECT c_last_name AS n FROM customer) SELECT n FROM t",
    "SELECT COUNT(*) FROM customer WHERE c_email_address LIKE '%gmail%'",
    "SELECT ss.ss_net_paid FROM store_sales ss JOIN customer c ON c.c_customer_sk=ss.ss_customer_sk ORDER BY c.c_last_name",
    "SELECT ca_zip, COUNT(*) FROM customer_address GROUP BY ca_zip",
    "SELECT (SELECT c_login FROM customer LIMIT 1) AS l",
]


@pytest.mark.parametrize("sql", LEAKS)
def test_pii_blocked_everywhere_for_analyst(wh, sql):
    conn, s = wh
    with pytest.raises(Denied, match="personal data"):
        check(sql, "analyst", s, conn)


def test_admin_can_read_pii(wh):
    conn, s = wh
    check("SELECT c_email_address FROM customer LIMIT 1", "admin", s, conn)


def test_sensitive_only_in_aggregate_for_marketing(wh):
    conn, s = wh
    check("SELECT cd_credit_rating, COUNT(*) FROM customer_demographics GROUP BY cd_credit_rating", "marketing", s, conn)
    with pytest.raises(Denied, match="aggregates"):
        check("SELECT cd_demo_sk, cd_credit_rating FROM customer_demographics", "marketing", s, conn)
    with pytest.raises(Denied, match="sensitive"):
        check("SELECT cd_credit_rating, COUNT(*) FROM customer_demographics GROUP BY 1", "analyst", s, conn)


@pytest.mark.parametrize("sql", [
    "DROP TABLE store_sales",
    "SELECT 1; DELETE FROM item",
    "SELECT * FROM read_csv('/etc/passwd')",
    "COPY store_sales TO '/tmp/x.csv'",
])
def test_writes_and_file_access_blocked(wh, sql):
    conn, s = wh
    with pytest.raises(Denied):
        check(sql, "admin", s, conn)


def test_cross_join_over_budget(wh, monkeypatch):
    import datapilot.governance as g
    conn, s = wh
    monkeypatch.setattr(g, "MAX_ESTIMATED_ROWS", 1_000_000)
    with pytest.raises(Denied, match="exceeds budget"):
        check("SELECT COUNT(*) FROM store_sales, customer_demographics", "analyst", s, conn)


def test_legit_revenue_question_allowed(wh):
    conn, s = wh
    v = check("""SELECT d_year, i_category, SUM(ss_net_paid) FROM store_sales
                 JOIN date_dim ON d_date_sk=ss_sold_date_sk JOIN item ON i_item_sk=ss_item_sk
                 GROUP BY 1,2""", "analyst", s, conn)
    assert "store_sales" in v.tables
