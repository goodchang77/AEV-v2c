"""
DCF 修正回歸測試
================

1. 季報 Q1–Q3 為年初至今累計：DCF 基期營收需年化（4/n），並揭露。
2. 預測年數 = 成長率清單長度；投影、折現、終值折現一致。
3. 單位：財報金額為千元、流通股數為股；每股價值需先換算為元。
   缺股數時每股價值為 None（不以預設股數代替）。
4. REST /analysis/dcf：有財報時以 derive_dcf_parameters 推導，顯式請求值優先。
5. 模型稽核：折現率 ≤ 永續成長率防呆、敏感性分析不得改動模型參數、
   虧損年度不產生負稅額、蒙地卡羅折現率下限高於永續成長率。

全部以假財報 monkeypatch 服務層，不需 DB / 網路 / API key。
"""

import dataclasses
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.api.endpoints.analysis import calculate_dcf_valuation
from src.mcp_server.server import MCPServer
from src.mcp_server.tools import DCFValuationInput
from src.schemas.requests import DCFValuationRequest
from src.services.data_service import CompanyDataService, FinancialDataService
from src.services.financial_calculator import STATEMENT_AMOUNT_UNIT_TWD
from src.services.monte_carlo import MonteCarloDCF
from src.services.valuation_models import (
    DCF_AMOUNT_UNIT,
    MAX_FORECAST_YEARS,
    DCFParameters,
    DCFValuationModel,
    company_dcf_base,
    resolve_shares_outstanding,
)

Z = Decimal("0")
TSMC_SHARES = 25_930_372_299


def _tsmc_2026q3(sample, **overrides):
    """台積電量級 2026Q3 年初至今累計財報（千元）；無 EBITDA / D&A / capex / 負債明細"""
    base = dict(
        revenue=Decimal("3898726974"),
        cost_of_revenue=Decimal("1294742208"),
        gross_profit=Decimal("3898726974") - Decimal("1294742208"),
        operating_income=Decimal("2302013957"),
        pretax_income=Decimal("2461268543"),
        tax_expense=Decimal("418345489"),
        net_income=Decimal("2042923054"),
        total_assets=Decimal("10052887514"),
        total_liabilities=Decimal("3009660084"),
        shareholders_equity=Decimal("7043227430"),
        ebitda=Z, capex=Z, cash_and_equivalents=Z, short_term_debt=Z, long_term_debt=Z,
        depreciation_amortization=None,
        year_quarter="2026Q3",
        report_type="quarterly",
    )
    base.update(overrides)
    return dataclasses.replace(sample, **base)


def _patch_company(monkeypatch, statements, shares=TSMC_SHARES):
    async def fake_latest(self, company_id):
        return statements

    async def fake_info(self, company_id):
        return {"company_id": company_id, "outstanding_shares": shares}

    monkeypatch.setattr(FinancialDataService, "get_latest_financial_statements", fake_latest)
    monkeypatch.setattr(CompanyDataService, "get_company_basic_info", fake_info)


def _params(**kw):
    data = dict(
        revenue_growth_rates=[0.10] * 5, ebitda_margin=0.30, depreciation_rate=0.05,
        tax_rate=0.20, capex_rate=0.05, discount_rate=0.10, terminal_growth_rate=0.03,
    )
    data.update(kw)
    return DCFParameters(**data)


# ---------------------------------------------------------------------------
# 1 & 3. 基期輸入：年化、單位、淨負債、股數
# ---------------------------------------------------------------------------

def test_base_revenue_is_annualised_and_converted_to_ntd(sample_financial_statements):
    s = _tsmc_2026q3(sample_financial_statements)
    base = company_dcf_base(s, TSMC_SHARES)
    assert STATEMENT_AMOUNT_UNIT_TWD == 1000
    assert base.annualization_factor == pytest.approx(4 / 3)
    assert base.statement_revenue == pytest.approx(3_898_726_974 * 1000)
    assert base.base_revenue == pytest.approx(3_898_726_974 * 4 / 3 * 1000)
    assert "year-to-date" in base.base_revenue_source and "1.3333" in base.base_revenue_source
    assert base.shares_outstanding == TSMC_SHARES
    assert base.net_debt == 0.0 and base.net_debt_source.startswith("default")


@pytest.mark.parametrize("report_type, period", [("quarterly", "2025Q4"), ("annual", "2025Q4")])
def test_full_year_revenue_is_not_annualised(sample_financial_statements, report_type, period):
    s = _tsmc_2026q3(sample_financial_statements, report_type=report_type, year_quarter=period)
    base = company_dcf_base(s)
    assert base.annualization_factor == 1.0
    assert base.base_revenue == pytest.approx(3_898_726_974 * 1000)


def test_net_debt_derived_from_statement(sample_financial_statements):
    s = _tsmc_2026q3(
        sample_financial_statements,
        short_term_debt=Decimal("100"), long_term_debt=Decimal("900"), cash_and_equivalents=Decimal("2500"),
    )
    base = company_dcf_base(s)
    assert base.net_debt == pytest.approx((100 + 900 - 2500) * 1000)  # 淨現金 → 負值
    assert base.net_debt_source.startswith("derived")


@pytest.mark.parametrize("value", [None, 0, -5, "n/a"])
def test_missing_shares_are_not_replaced_by_a_default(value):
    shares, reason = resolve_shares_outstanding(value)
    assert shares is None
    assert "unavailable" in reason


def test_model_returns_null_per_share_without_shares():
    result = DCFValuationModel(_params()).calculate_enterprise_value(1e12, 0, None)
    assert result.fair_value_per_share is None
    assert result.per_share_unavailable_reason
    assert result.equity_value > 0


# ---------------------------------------------------------------------------
# 2. 預測年數 = 成長率清單長度
# ---------------------------------------------------------------------------

def test_forecast_horizon_follows_growth_rates():
    params = _params(revenue_growth_rates=[0.10] * 7)
    assert params.forecast_years == 7
    result = DCFValuationModel(params).calculate_enterprise_value(1e12, 0, 1_000_000)
    details = result.calculation_details
    assert len(details["projected_fcf"]) == 7 == len(details["pv_fcf"]) == details["forecast_years"]
    assert result.terminal_value == pytest.approx(details["terminal_value_undiscounted"] / 1.10 ** 7)


def test_default_horizon_without_growth_rates_is_unchanged():
    assert DCFParameters().forecast_years == 5


def test_horizon_bounds():
    with pytest.raises(ValueError):
        DCFParameters(revenue_growth_rates=[0.05] * (MAX_FORECAST_YEARS + 1))


def test_rest_request_rejects_contradictory_forecast_years():
    with pytest.raises(ValidationError):
        DCFValuationRequest(company_id="2330", forecast_years=5, revenue_growth_rates=[0.1] * 7)
    # 未顯式給 forecast_years 時以清單為準
    DCFValuationRequest(company_id="2330", revenue_growth_rates=[0.1] * 7)


# ---------------------------------------------------------------------------
# 5. 模型稽核
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("g", [0.10, 0.12])
def test_discount_rate_must_exceed_terminal_growth(g):
    with pytest.raises(ValueError):
        DCFValuationModel(_params(terminal_growth_rate=g)).calculate_enterprise_value(1e12, 0, 1)
    with pytest.raises(ValidationError):
        DCFValuationRequest(company_id="2330", discount_rate=0.08, terminal_growth_rate=0.08)


def test_sensitivity_does_not_mutate_model_parameters():
    params = _params()
    snapshot = dataclasses.asdict(params)
    model = DCFValuationModel(params)
    sens = model.perform_sensitivity_analysis(1e12, 0, 1_000_000)
    assert dataclasses.asdict(model.params) == snapshot
    # 每個維度的基準情境變動應為 0
    assert sens["折現率敏感性"]["10.0%"] == pytest.approx(0.0)
    assert sens["終值成長率敏感性"]["3.0%"] == pytest.approx(0.0)
    assert sens["EBITDA邊際率敏感性"]["30.0%"] == pytest.approx(0.0)


def test_sensitivity_skips_invalid_discount_growth_pairs():
    model = DCFValuationModel(_params(discount_rate=0.06, terminal_growth_rate=0.03))
    sens = model.perform_sensitivity_analysis(1e12, 0, None)
    assert sens["終值成長率敏感性"]["5.0%"] is not None  # 6% > 5%
    model = DCFValuationModel(_params(discount_rate=0.05, terminal_growth_rate=0.03))
    sens = model.perform_sensitivity_analysis(1e12, 0, None)
    assert sens["終值成長率敏感性"]["5.0%"] is None  # 5% ≤ 5%
    assert sens["折現率敏感性"]["3.0%"] is None


def test_negative_ebit_is_not_taxed():
    params = _params(ebitda_margin=0.02, depreciation_rate=0.05, capex_rate=0.0,
                     working_capital_rate=0.0, revenue_growth_rates=[0.0] * 3)
    fcf = DCFValuationModel(params)._project_free_cash_flows(1000.0)
    # EBIT = -30，不應因 20% 稅率產生 +6 的稅盾；FCF = EBIT + D&A = -30 + 50
    assert fcf == pytest.approx([20.0, 20.0, 20.0])


def test_monte_carlo_discount_floor_above_terminal_growth():
    mc = MonteCarloDCF(base_revenue=1e11, shares_outstanding=1_000_000, discount_rate_mean=0.03,
                       discount_rate_std=0.0, terminal_growth_rate=0.03, seed=1)
    stats = mc.simulate(100)
    assert stats["min"] > 0  # 舊版 r = g 全部變成 0 元


@pytest.mark.asyncio
async def test_monte_carlo_endpoint_annualises_and_requires_shares(monkeypatch, sample_financial_statements):
    from src.api.endpoints import valuation as valuation_api

    captured = {}

    class FakeMC:
        def __init__(self, **kw):
            captured.update(kw)

        def simulate(self, n):
            return {"simulations": n}

    monkeypatch.setattr(valuation_api, "MonteCarloDCF", FakeMC)
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements))
    await valuation_api.monte_carlo_valuation(valuation_api.MonteCarloRequest(company_id="2330", simulations=100))
    assert captured["base_revenue"] == pytest.approx(3_898_726_974 * 4 / 3 * 1000)
    assert captured["shares_outstanding"] == TSMC_SHARES

    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements), shares=None)
    with pytest.raises(HTTPException) as exc:
        await valuation_api.monte_carlo_valuation(valuation_api.MonteCarloRequest(company_id="2330", simulations=100))
    assert exc.value.status_code == 422


# ---------------------------------------------------------------------------
# MCP perform_dcf_valuation
# ---------------------------------------------------------------------------

def _mcp_input(**kw):
    data = dict(company_id="2330", revenue_growth_rates=[0.10] * 5, terminal_growth_rate=0.03,
                discount_rate=0.10, perform_sensitivity_analysis=False)
    data.update(kw)
    return DCFValuationInput(**data)


@pytest.mark.asyncio
async def test_mcp_tsmc_scale_per_share_value_is_plausible(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements))
    out = await MCPServer(db_session=None, cache_enabled=False)._execute_dcf_valuation(_mcp_input())

    assert out["amount_unit"] == DCF_AMOUNT_UNIT == "TWD"
    assert out["shares_outstanding"] == TSMC_SHARES
    # 台積電量級：每股價值應為數百至數千元，而非差 1000 倍
    assert 100 < out["fair_value_per_share"] < 10_000
    assert out["enterprise_value"] > 1e13  # 元，兆元級
    a, src = out["assumptions"], out["assumption_sources"]
    assert a["base_revenue"] == pytest.approx(3_898_726_974 * 4 / 3 * 1000)
    assert a["annualization_factor"] == pytest.approx(4 / 3)
    assert "annualisation" in src["base_revenue"]
    assert src["shares_outstanding"].startswith("companies.outstanding_shares")
    assert out["statement_period"] == "2026Q3"


@pytest.mark.asyncio
async def test_mcp_horizon_follows_growth_rates(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements))
    server = MCPServer(db_session=None, cache_enabled=False)
    out = await server._execute_dcf_valuation(_mcp_input(revenue_growth_rates=[0.10] * 7))
    assert out["assumptions"]["forecast_years"] == 7
    assert len(out["calculation_details"]["projected_fcf"]) == 7


@pytest.mark.asyncio
async def test_mcp_per_share_null_without_shares(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements), shares=None)
    out = await MCPServer(db_session=None, cache_enabled=False)._execute_dcf_valuation(
        _mcp_input(perform_sensitivity_analysis=True)
    )
    assert out["fair_value_per_share"] is None
    assert out["shares_outstanding"] is None
    assert "outstanding_shares" in out["per_share_unavailable_reason"]
    assert out["sensitivity_analysis"]["折現率敏感性"]["10.0%"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# REST /analysis/dcf
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rest_dcf_uses_statements_and_shares(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements))
    resp = await calculate_dcf_valuation(DCFValuationRequest(
        company_id="2330", revenue_growth_rates=[0.10] * 5, sensitivity_analysis=False,
    ))
    data = resp.data
    v, a, src = data["valuation"], data["assumptions"], data["assumption_sources"]
    assert data["amount_unit"] == "TWD" and data["statement_period"] == "2026Q3"
    assert a["ebitda_margin"] == pytest.approx(2_302_013_957 / 3_898_726_974)
    assert src["ebitda_margin"].startswith("derived")
    assert a["tax_rate"] == pytest.approx(418_345_489 / 2_461_268_543)
    assert src["capex_rate"] == "default"
    assert v["calculation_details"]["base_revenue"] == pytest.approx(3_898_726_974 * 4 / 3 * 1000)
    assert v["shares_outstanding"] == TSMC_SHARES
    assert 100 < v["fair_value_per_share"] < 10_000


@pytest.mark.asyncio
async def test_rest_dcf_explicit_values_take_priority(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements))
    resp = await calculate_dcf_valuation(DCFValuationRequest(
        company_id="2330", revenue_growth_rates=[0.10] * 5, ebitda_margin=0.40,
        base_revenue=Decimal("5000000000000"), net_debt=Decimal("-1000000000000"),
        sensitivity_analysis=False,
    ))
    a, src = resp.data["assumptions"], resp.data["assumption_sources"]
    assert a["ebitda_margin"] == 0.40 and src["ebitda_margin"] == "input"
    assert src["tax_rate"].startswith("derived")  # 未顯式給 → 由財報推導
    assert a["base_revenue"] == 5e12 and src["base_revenue"] == "input"
    assert a["net_debt"] == -1e12 and src["net_debt"] == "input"
    v = resp.data["valuation"]
    assert v["equity_value"] == pytest.approx(v["enterprise_value"] + 1e12)


@pytest.mark.asyncio
async def test_rest_dcf_fully_explicit_request_is_stateless(monkeypatch):
    async def boom(self, company_id):
        raise AssertionError("DB should not be queried")

    monkeypatch.setattr(FinancialDataService, "get_latest_financial_statements", boom)
    monkeypatch.setattr(CompanyDataService, "get_company_basic_info", boom)
    resp = await calculate_dcf_valuation(DCFValuationRequest(
        company_id="2330", base_revenue=Decimal("1000000000"), shares_outstanding=1_000_000,
        net_debt=Decimal("0"), ebitda_margin=0.2, tax_rate=0.2, capex_rate=0.05,
        sensitivity_analysis=True,
    ))
    assert resp.data["valuation"]["fair_value_per_share"] > 0
    assert resp.data["statement_period"] is None


@pytest.mark.asyncio
async def test_rest_dcf_without_shares_returns_null_per_share(monkeypatch, sample_financial_statements):
    _patch_company(monkeypatch, _tsmc_2026q3(sample_financial_statements), shares=None)
    resp = await calculate_dcf_valuation(DCFValuationRequest(company_id="2330", sensitivity_analysis=False))
    v = resp.data["valuation"]
    assert v["fair_value_per_share"] is None
    assert v["per_share_unavailable_reason"]
    assert resp.data["assumption_sources"]["shares_outstanding"].startswith("unavailable")


@pytest.mark.asyncio
async def test_rest_dcf_404_without_statements_or_revenue(monkeypatch):
    _patch_company(monkeypatch, None)
    with pytest.raises(HTTPException) as exc:
        await calculate_dcf_valuation(DCFValuationRequest(company_id="2330"))
    assert exc.value.status_code == 404
