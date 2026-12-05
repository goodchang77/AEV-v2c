"""
季報 YTD 年化測試
=================

台灣季報損益／現金流量為年初至今累計（'2026Q3' = Q1–Q3），資產負債為時點值。
flow / stock 比率（ROE、ROA、ROIC、周轉率、現金流量對資產負債比率、
Altman X3/X5）需將 flow 乘以 4/n；利潤率等 flow / flow 比率不得改變。
"""

import dataclasses
from contextlib import asynccontextmanager

import pytest

from src.services import data_service as ds
from src.services.data_service import FinancialDataService
from src.services.financial_calculator import FinancialCalculator, ytd_annualization_factor
from src.services.risk_assessment import RiskAssessmentEngine


@pytest.mark.parametrize(
    "report_type, year_quarter, expected",
    [
        ("quarterly", "2026Q1", 4.0),
        ("quarterly", "2026Q2", 2.0),
        ("quarterly", "2026Q3", 4.0 / 3),
        ("quarterly", "2026q3", 4.0 / 3),
        ("quarterly", "2026Q4", 1.0),
        ("annual", "2026Q4", 1.0),
        ("annual", "2026Q2", 1.0),
        ("quarterly", "2026", 1.0),
        (None, "2026Q1", 1.0),
        ("quarterly", None, 1.0),
    ],
)
def test_annualization_factor(report_type, year_quarter, expected):
    assert ytd_annualization_factor(report_type, year_quarter) == pytest.approx(expected)


FLOW_OVER_STOCK = [
    "roa", "roe", "roic",
    "receivables_turnover", "inventory_turnover",
    "total_asset_turnover", "fixed_asset_turnover",
    "operating_cash_ratio", "cash_flow_to_debt_ratio", "free_cash_flow_yield",
]
SCALE_INVARIANT = [
    "gross_margin", "operating_margin", "net_margin", "ebitda_margin",
    "interest_coverage_ratio",
    "debt_to_asset_ratio", "debt_to_equity_ratio", "equity_ratio",
    "long_term_debt_to_equity", "current_ratio", "quick_ratio", "cash_ratio",
]


def _ratios(statements, report_type, year_quarter):
    stmts = dataclasses.replace(statements, report_type=report_type, year_quarter=year_quarter)
    return FinancialCalculator().calculate_all_ratios(stmts)


def test_q3_flow_over_stock_ratios_are_annualized(sample_financial_statements):
    base = FinancialCalculator().calculate_all_ratios(sample_financial_statements)
    q3 = _ratios(sample_financial_statements, "quarterly", "2026Q3")

    assert base.annualization_factor == 1.0
    assert q3.annualization_factor == pytest.approx(4 / 3)
    for name in FLOW_OVER_STOCK:
        assert getattr(q3, name) == pytest.approx(getattr(base, name) * 4 / 3, abs=2e-4), name
    # 天數 = 365 / 年化周轉率
    assert q3.days_sales_outstanding == pytest.approx(base.days_sales_outstanding * 3 / 4, rel=1e-3)
    assert q3.days_inventory_outstanding == pytest.approx(base.days_inventory_outstanding * 3 / 4, rel=1e-3)


def test_q1_roe_is_four_times_ytd(sample_financial_statements):
    q1 = _ratios(sample_financial_statements, "quarterly", "2026Q1")
    expected = 4 * float(sample_financial_statements.net_income) / float(
        sample_financial_statements.shareholders_equity
    )
    assert q1.roe == pytest.approx(expected, abs=1e-4)


def test_margins_and_stock_ratios_unchanged(sample_financial_statements):
    base = FinancialCalculator().calculate_all_ratios(sample_financial_statements)
    for period in ("2026Q1", "2026Q2", "2026Q3"):
        r = _ratios(sample_financial_statements, "quarterly", period)
        for name in SCALE_INVARIANT:
            assert getattr(r, name) == getattr(base, name), (period, name)


@pytest.mark.parametrize("report_type, year_quarter", [("quarterly", "2026Q4"), ("annual", "2025Q4")])
def test_q4_and_annual_unchanged(sample_financial_statements, report_type, year_quarter):
    base = FinancialCalculator().calculate_all_ratios(sample_financial_statements)
    r = _ratios(sample_financial_statements, report_type, year_quarter)
    assert dataclasses.asdict(r) == dataclasses.asdict(base)


# ---------------------------------------------------------------------------
# data_service：calculation_method 記錄是否年化
# ---------------------------------------------------------------------------

class _FakeResult:
    def scalar_one_or_none(self):
        return None


class _FakeSession:
    def __init__(self):
        self.added = []

    async def execute(self, stmt):
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "report_type, year_quarter, method, k",
    [
        ("quarterly", "2026Q3", "ytd_annualized_4/3", 4 / 3),
        ("quarterly", "2026Q1", "ytd_annualized_4/1", 4.0),
        ("annual", "2025Q4", "standard", 1.0),
    ],
)
async def test_stored_ratio_records_calculation_method(
    monkeypatch, sample_financial_statements, report_type, year_quarter, method, k
):
    stmts = dataclasses.replace(
        sample_financial_statements, report_type=report_type, year_quarter=year_quarter
    )
    session = _FakeSession()

    async def fake_latest(self, company_id):
        return stmts

    @asynccontextmanager
    async def fake_session():
        yield session

    monkeypatch.setattr(FinancialDataService, "get_latest_financial_statements", fake_latest)
    monkeypatch.setattr(ds, "get_async_session", fake_session)

    assert await FinancialDataService().calculate_and_store_ratios("2330") is True
    row = session.added[0]
    assert row.calculation_method == method
    expected_roe = k * float(stmts.net_income) / float(stmts.shareholders_equity)
    assert row.roe == pytest.approx(expected_roe, abs=1e-4)


# ---------------------------------------------------------------------------
# risk_assessment：Altman X3 / X5
# ---------------------------------------------------------------------------

def _row(report_type, year_quarter):
    return {
        "report_type": report_type,
        "year_quarter": year_quarter,
        "total_assets": 1000.0,
        "total_liabilities": 400.0,
        "current_assets": 500.0,
        "current_liabilities": 200.0,
        "retained_earnings": 300.0,
        "operating_income": 50.0,   # Q1 單季
        "revenue": 200.0,           # Q1 單季
        "shareholders_equity": 600.0,
    }


def test_altman_q1_flows_are_annualized(monkeypatch):
    engine = RiskAssessmentEngine()
    monkeypatch.setattr(engine, "_get_latest_financials", lambda cid: _row("quarterly", "2026Q1"))
    out = engine.assess_financial_distress("2330")
    c = out["components"]
    assert out["annualization_factor"] == 4.0
    assert c["X3_ebit_ratio"] == pytest.approx(0.2)        # 50*4/1000
    assert c["X5_asset_turnover"] == pytest.approx(0.8)    # 200*4/1000
    assert c["X1_working_capital_ratio"] == pytest.approx(0.3)
    assert c["X4_market_to_book_leverage"] == pytest.approx(1.5)


def test_altman_annual_unchanged(monkeypatch):
    engine = RiskAssessmentEngine()
    monkeypatch.setattr(engine, "_get_latest_financials", lambda cid: _row("annual", "2025Q4"))
    out = engine.assess_financial_distress("2330")
    assert out["annualization_factor"] == 1.0
    assert out["components"]["X3_ebit_ratio"] == pytest.approx(0.05)
    assert out["components"]["X5_asset_turnover"] == pytest.approx(0.2)
