"""
MOPS 完整財報匯入測試
=====================

以 tests/fixtures/mops/ 內「真實 MOPS t164sb01 回應（Big5 原始位元組，僅保留
匯入器用到的會計項目列）」驗證解析、單位、正負號、期間 context、冪等 upsert、
CLI 與 DCF 參數推導；不連網、不連 DB、不需 API key。
"""

import dataclasses
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src.services import mops_statements as mops
from src.services.financial_calculator import FinancialStatements
from src.services.valuation_models import company_dcf_base, derive_dcf_parameters

FIXTURES = Path(__file__).parent / "fixtures" / "mops"


def _fixture_html(name: str) -> str:
    return mops.decode_mops_html((FIXTURES / name).read_bytes())


@pytest.fixture(scope="module")
def tsmc():
    return mops.parse_statement(_fixture_html("t164sb01_2330_2026Q3.html"), "2330", 115, 3)


@pytest.fixture(scope="module")
def hon_hai():
    return mops.parse_statement(_fixture_html("t164sb01_2317_2026Q3.html"), "2317", 2026, 3)


# ---------------------------------------------------------------------------
# 解析：台積電 2026Q3（數值與 MOPS t164sb03/04/05 頁面一致，千元）
# ---------------------------------------------------------------------------

def test_tsmc_income_statement_is_year_to_date(tsmc):
    v = tsmc.values
    assert v["revenue"] == Decimal("3898726974")  # 115/01/01–115/09/30，不是單季 1,494,243,284
    assert v["cost_of_revenue"] == Decimal("1294742208")
    assert v["gross_profit"] == v["revenue"] - v["cost_of_revenue"] == Decimal("2603984766")
    assert v["operating_expenses"] == Decimal("309424177")
    assert v["operating_income"] == Decimal("2302013957")
    assert v["pretax_income"] == Decimal("2461268543")
    assert v["tax_expense"] == Decimal("418345489")
    assert v["net_income"] == Decimal("2042923054")
    assert v["eps"] == Decimal("78.75")
    assert v["eps_diluted"] == Decimal("78.75")
    assert v["interest_income"] == Decimal("93726246")
    assert v["interest_expense"] == Decimal("8961826")
    assert tsmc.warnings == []


def test_tsmc_balance_sheet_and_debt(tsmc):
    v = tsmc.values
    assert v["total_assets"] == Decimal("10052887514")
    assert v["current_assets"] + v["non_current_assets"] == v["total_assets"]
    assert v["total_liabilities"] == Decimal("3009660084")
    assert v["shareholders_equity"] == Decimal("7043227430")  # 權益總計（含非控制權益）
    assert v["cash_and_equivalents"] == Decimal("3621893991")
    assert v["inventory"] == Decimal("427753380")
    assert v["ppe_net"] == Decimal("4526488375")
    assert v["accounts_receivable"] == Decimal("475311759") + Decimal("8245215")
    assert v["accounts_payable"] == Decimal("120614011") + Decimal("2015852")
    assert v["retained_earnings"] == Decimal("6633144580")
    # 一年或一營業週期內到期長期負債（2320，含一年內到期應付公司債）；無短期借款
    assert v["short_term_debt"] == Decimal("213198411")
    # 應付公司債（2530）+ 長期借款（2540）：台積電負債主要是公司債
    assert v["long_term_debt"] == Decimal("770315125") + Decimal("48065708")


def test_tsmc_cash_flow_capex_and_da(tsmc):
    v = tsmc.values
    assert v["operating_cash_flow"] == Decimal("2402116725")
    assert v["investing_cash_flow"] == Decimal("-1116449910")
    assert v["financing_cash_flow"] == Decimal("-464874066")
    assert v["capex"] == Decimal("1289970777")  # B02700 取得不動產、廠房及設備，存為正值流出
    assert v["depreciation_amortization"] == Decimal("577300259") + Decimal("6891921")
    assert v["free_cash_flow"] == v["operating_cash_flow"] - v["capex"] == Decimal("1112145948")
    assert v["ebitda"] == v["operating_income"] + v["depreciation_amortization"]
    assert v["dividends_paid"] == Decimal("440853207")


def test_tsmc_row_metadata(tsmc):
    row = tsmc.to_row()
    assert row["company_id"] == "2330"
    assert row["year_quarter"] == "2026Q3"  # 民國 115 年 → 2026
    assert row["statement_type"] == "IS"
    assert row["report_type"] == "quarterly"
    assert str(row["report_date"]) == "2026-09-30"
    assert row["data_source"] == "mops_t164sb01_ixbrl"
    assert row["is_audited"] is False
    assert set(mops.STATEMENT_COLUMNS) <= set(row)


def test_hon_hai_short_term_borrowings_and_negative_ocf(hon_hai):
    v = hon_hai.values
    # 短期借款 2100 + 應付短期票券 2110 + 一年內到期長期負債 2320
    assert v["short_term_debt"] == Decimal("946246434") + Decimal("105682317") + Decimal("32137452")
    assert v["long_term_debt"] == Decimal("319921822") + Decimal("69755489")
    assert v["operating_cash_flow"] == Decimal("-125723025")
    assert v["capex"] == Decimal("161725656")
    assert v["free_cash_flow"] == Decimal("-125723025") - Decimal("161725656")
    assert v["depreciation_amortization"] == Decimal("80572354") + Decimal("2842841")
    assert v["eps"] == Decimal("13.35") and v["eps_diluted"] == Decimal("13.21")
    assert hon_hai.warnings == []


def test_wrong_period_context_is_rejected():
    # 第 3 季的頁面沒有第 2 季的 context，必填欄位缺漏時應明確失敗而不是寫入空值
    with pytest.raises(mops.MopsFormatError, match="required items missing"):
        mops.parse_statement(_fixture_html("t164sb01_2330_2026Q3.html"), "2330", 2026, 2)


# ---------------------------------------------------------------------------
# 期間與單位
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("year, expected", [(115, 2026), (2026, 2026), (99, 2010)])
def test_normalize_year_handles_roc(year, expected):
    assert mops.normalize_year(year) == expected


@pytest.mark.parametrize("quarter, instant, ytd", [
    (1, "AsOf20260331", "From20260101To20260331"),
    (2, "AsOf20260630", "From20260101To20260630"),
    (3, "AsOf20260930", "From20260101To20260930"),
    (4, "AsOf20261231", "From20260101To20261231"),
])
def test_contexts(quarter, instant, ytd):
    assert mops.instant_context(2026, quarter) == instant
    assert mops.ytd_context(2026, quarter) == ytd


def test_quarter_four_is_annual_and_audited():
    p = mops.ParsedStatement("2330", 2025, 4, {})
    row = p.to_row()
    assert row["report_type"] == "annual" and row["is_audited"] is True
    assert row["year_quarter"] == "2025Q4"


def test_fact_sign_and_scale():
    neg = mops._parse_fact('name="x" contextRef="c" sign="-" scale="3" unitRef="TWD"', "1,234")
    assert neg.value == Decimal("-1234")
    ntd = mops._parse_fact('name="x" contextRef="c" scale="0" unitRef="TWD"', "5,000")
    assert ntd.value == Decimal("5")  # 元 → 千元
    eps = mops._parse_fact('name="e" contextRef="c" scale="0" unitRef="EarningsPerShare"', "29.43")
    assert eps.value == Decimal("29.43")


def _synthetic_page(rows):
    cells = []
    for code, value in rows:
        ctx = "From20260101To20260930" if code[0] in "456789" else "AsOf20260930"
        cells.append(
            f'<tr><td style="text-align:center">{code}</td><td class="amt"><ix:nonFraction '
            f'name="x:{code}" contextRef="{ctx}" scale="3" unitRef="TWD">{value}</ix:nonFraction></td></tr>'
        )
    return "<html><table>" + "".join(cells) + "</table></html>"


def test_gross_profit_forced_to_satisfy_db_check():
    page = _synthetic_page([
        ("4000", "100"), ("5000", "60"), ("5900", "41"), ("8200", "10"),
        ("11XX", "50"), ("15XX", "50"), ("1XXX", "100"),
    ])
    p = mops.parse_statement(page, "9999", 2026, 3)
    assert p.values["gross_profit"] == Decimal("40")
    assert any("fs_gross_profit_check" in w for w in p.warnings)
    assert p.to_row()["data_quality_score"] < Decimal("1")
    # 缺現金流量表 → capex/D&A/FCF/EBITDA 為 None（寫入 NULL），不捏造
    assert p.values["capex"] is None and p.values["free_cash_flow"] is None
    assert p.values["ebitda"] is None


# ---------------------------------------------------------------------------
# 擷取：錯誤分類、重試與退避
# ---------------------------------------------------------------------------

def test_not_found_page():
    with pytest.raises(mops.MopsNotFoundError):
        mops.classify_response(_fixture_html("t164sb01_not_found.html"))


def test_throttle_and_garbage_pages():
    with pytest.raises(mops.MopsThrottledError):
        mops.classify_response("<html>FOR SECURITY REASONS, THIS PAGE CAN NOT BE ACCESSED!</html>")
    with pytest.raises(mops.MopsFormatError):
        mops.classify_response("<html><body>maintenance</body></html>")


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, content=body)


def test_fetch_retries_with_backoff_then_succeeds():
    ok = (FIXTURES / "t164sb01_2330_2026Q3.html").read_bytes()
    client = _FakeClient([
        httpx.ConnectTimeout("timeout"),
        (503, b"busy"),
        (200, "<html>查詢過於頻繁</html>".encode("big5")),
        (200, ok),
    ])
    delays = []
    html = mops.fetch_ixbrl_html("2330", 115, 3, client=client, sleep=delays.append)
    assert "ix:nonFraction" in html
    assert delays == [3.0, 6.0, 12.0]
    url, params = client.calls[0]
    assert url == mops.MOPS_IXBRL_URL
    assert params == {"step": "1", "CO_ID": "2330", "SYEAR": "2026", "SSEASON": "3", "REPORT_ID": "C"}


def test_fetch_does_not_retry_not_found():
    client = _FakeClient([(200, (FIXTURES / "t164sb01_not_found.html").read_bytes())])
    delays = []
    with pytest.raises(mops.MopsNotFoundError):
        mops.fetch_ixbrl_html("2330", 2026, 4, client=client, sleep=delays.append)
    assert len(client.calls) == 1 and delays == []


def test_fetch_gives_up_after_max_attempts():
    client = _FakeClient([(502, b"")] * 3)
    with pytest.raises(mops.MopsError, match="after 3 attempts"):
        mops.fetch_ixbrl_html("2330", 2026, 3, client=client, max_attempts=3, sleep=lambda s: None)
    assert len(client.calls) == 3


# ---------------------------------------------------------------------------
# Upsert（假連線；冪等：先 UPDATE，無列才 INSERT）
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = -1
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.db.statements.append((sql, params))
        if sql.startswith("SELECT 1 FROM companies"):
            self._one = (1,) if params[0] in self.db.companies else None
        elif sql.startswith("UPDATE financial_statements"):
            key = (params["company_id"], params["year_quarter"], params["statement_type"])
            self.rowcount = 1 if key in self.db.rows else 0
            if key in self.db.rows:
                self.db.rows[key] = dict(params)
        elif sql.startswith("INSERT INTO financial_statements"):
            key = (params["company_id"], params["year_quarter"], params["statement_type"])
            assert key not in self.db.rows, "duplicate insert"
            self.db.rows[key] = dict(params)
            self.rowcount = 1

    def fetchone(self):
        return self._one


class _FakeConn:
    def __init__(self, companies=("2330",)):
        self.companies = set(companies)
        self.rows = {}
        self.statements = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_upsert_is_idempotent(tsmc):
    conn = _FakeConn()
    row = tsmc.to_row()
    assert mops.upsert_statement(conn, row) == "inserted"
    assert mops.upsert_statement(conn, row) == "updated"
    assert mops.upsert_statement(conn, row) == "updated"
    assert len(conn.rows) == 1
    stored = conn.rows[("2330", "2026Q3", "IS")]
    assert stored["capex"] == Decimal("1289970777")


def test_upsert_sql_placeholders_match_row(tsmc):
    import re

    row = tsmc.to_row()
    for sql in (mops._update_sql(), mops._insert_sql()):
        names = set(re.findall(r"%\((\w+)\)s", sql))
        assert names <= set(row), names - set(row)
    assert "statement_type" in mops._insert_sql()


def test_upsert_requires_company(tsmc):
    conn = _FakeConn(companies=())
    with pytest.raises(mops.MopsError, match="not in the companies table"):
        mops.upsert_statement(conn, tsmc.to_row())


def test_import_statement_commits_and_rolls_back():
    html = _fixture_html("t164sb01_2330_2026Q3.html")
    conn = _FakeConn()
    parsed, action = mops.import_statement("2330", 115, 3, conn=conn, fetch=lambda *a: html)
    assert action == "inserted" and conn.commits == 1
    bad = _FakeConn(companies=())
    with pytest.raises(mops.MopsError):
        mops.import_statement("2330", 115, 3, conn=bad, fetch=lambda *a: html)
    assert bad.rollbacks == 1 and bad.commits == 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_dry_run(monkeypatch, capsys):
    from scripts import import_mops_statements as cli

    html = _fixture_html("t164sb01_2330_2026Q3.html")
    seen = []

    def fake_fetch(company_id, year, quarter):
        seen.append((company_id, year, quarter))
        return html

    monkeypatch.setattr(mops, "fetch_ixbrl_html", fake_fetch)
    assert cli.main(["--company", "2330", "--year", "115", "--quarter", "3", "--dry-run"]) == 0
    assert seen == [("2330", 2026, 3)]
    out = capsys.readouterr()
    assert '"capex": "1289970777"' in out.out
    assert "dry-run" in out.err


def test_cli_requires_database_url(monkeypatch):
    from scripts import import_mops_statements as cli

    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["--company", "2330", "--year", "2026", "--quarter", "3"]) == 2


def test_libpq_url():
    from scripts import import_mops_statements as cli

    assert cli._libpq_url("postgresql+asyncpg://u:p@h:1/db") == "postgresql://u:p@h:1/db"
    assert cli._libpq_url("postgresql://u:p@h:1/db") == "postgresql://u:p@h:1/db"


# ---------------------------------------------------------------------------
# 下游：DCF 由匯入列推導 capex / D&A / 淨負債
# ---------------------------------------------------------------------------

def _as_loaded_statements(row):
    """模擬 FinancialDataService.get_latest_financial_statements 的載入（NULL → 0）"""
    names = {f.name for f in dataclasses.fields(FinancialStatements)}
    kwargs = {n: (row.get(n) if row.get(n) is not None else Decimal("0")) for n in names if n in row}
    kwargs["depreciation_amortization"] = row.get("depreciation_amortization")
    for n in names - set(kwargs):
        kwargs.setdefault(n, None)
    return FinancialStatements(**kwargs)


def test_dcf_parameters_derived_from_imported_row(tsmc):
    row = tsmc.to_row()
    statements = _as_loaded_statements(row)
    values, sources = derive_dcf_parameters(statements)
    revenue = 3898726974
    assert values["capex_rate"] == pytest.approx(1289970777 / revenue)  # ≈ 33%，不再是預設 4%
    assert values["depreciation_rate"] == pytest.approx((577300259 + 6891921) / revenue)
    assert values["ebitda_margin"] == pytest.approx((2302013957 + 577300259 + 6891921) / revenue)
    assert sources["capex_rate"] == "derived: |capex| / revenue"
    assert sources["ebitda_margin"] == "derived: ebitda / revenue"

    base = company_dcf_base(statements, 25_930_372_299)
    assert base.net_debt == pytest.approx((213198411 + 818380833 - 3621893991) * 1000)
    assert base.net_debt_source.startswith("derived:")
    assert "may overstate" not in base.net_debt_source
    assert base.annualization_factor == pytest.approx(4 / 3)


def test_combined_row_is_visible_to_is_readers(tsmc):
    # risk_assessment / financial_service 以 statement_type='IS' 查詢；合併列必須是 'IS'
    # 且滿足 fs_gross_profit_check
    row = tsmc.to_row()
    assert row["statement_type"] == "IS"
    assert row["gross_profit"] == row["revenue"] - row["cost_of_revenue"]
    assert SimpleNamespace(**row).capex > 0
