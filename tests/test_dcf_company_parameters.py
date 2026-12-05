"""
DCF 公司別參數測試
==================

MCP perform_dcf_valuation 應由最新財報推導 EBITDA 利潤率、折舊率、稅率、
資本支出率，缺資料時才用 DCFParameters 預設值，並在輸出標明每個參數來源。
以假財報 monkeypatch FinancialDataService.get_latest_financial_statements，不需 DB。
"""

import dataclasses
from decimal import Decimal

import pytest

from src.mcp_server.server import MCPServer
from src.mcp_server.tools import DCFValuationInput
from src.services.data_service import CompanyDataService, FinancialDataService
from src.services.valuation_models import DCFParameters, derive_dcf_parameters

DEFAULTS = DCFParameters()


def _tsmc_like(sample, **overrides):
    """台積電量級假財報（千元）：EBITDA 利潤率約 70%"""
    base = dict(
        revenue=Decimal("2894308000"),
        operating_income=Decimal("1322053000"),
        ebitda=Decimal("2000000000"),
        depreciation_amortization=Decimal("677947000"),
        pretax_income=Decimal("1405000000"),
        tax_expense=Decimal("232000000"),
        capex=Decimal("-956000000"),
        year_quarter="2025Q4",
        report_type="annual",
    )
    base.update(overrides)
    return dataclasses.replace(sample, **base)


# ---------------------------------------------------------------------------
# derive_dcf_parameters（純函式）
# ---------------------------------------------------------------------------

def test_derives_all_fields_from_statements(sample_financial_statements):
    s = _tsmc_like(sample_financial_statements)
    values, sources = derive_dcf_parameters(s)
    rev = 2894308000
    assert values["ebitda_margin"] == pytest.approx(2000000000 / rev)
    assert values["depreciation_rate"] == pytest.approx(677947000 / rev)
    assert values["tax_rate"] == pytest.approx(232000000 / 1405000000)
    assert values["capex_rate"] == pytest.approx(956000000 / rev)  # |capex|
    assert sources["ebitda_margin"] == "derived: ebitda / revenue"
    assert sources["depreciation_rate"] == "derived: depreciation_amortization / revenue"
    assert sources["tax_rate"] == "derived: tax_expense / pretax_income"
    assert sources["capex_rate"] == "derived: |capex| / revenue"


def test_ebitda_from_operating_income_plus_da(sample_financial_statements):
    s = _tsmc_like(sample_financial_statements, ebitda=Decimal("0"))
    values, sources = derive_dcf_parameters(s)
    assert values["ebitda_margin"] == pytest.approx((1322053000 + 677947000) / 2894308000)
    assert sources["ebitda_margin"].startswith("derived: (operating_income + depreciation_amortization)")


def test_operating_margin_fallback_when_no_da(sample_financial_statements):
    s = _tsmc_like(sample_financial_statements, ebitda=Decimal("0"), depreciation_amortization=None)
    values, sources = derive_dcf_parameters(s)
    assert values["ebitda_margin"] == pytest.approx(1322053000 / 2894308000)
    assert "conservative" in sources["ebitda_margin"]
    assert "depreciation_rate" not in values
    assert sources["depreciation_rate"] == "default"


def test_depreciation_from_ebitda_minus_operating_income(sample_financial_statements):
    s = _tsmc_like(sample_financial_statements, depreciation_amortization=None)
    values, sources = derive_dcf_parameters(s)
    assert values["depreciation_rate"] == pytest.approx((2000000000 - 1322053000) / 2894308000)
    assert sources["depreciation_rate"] == "derived: (ebitda - operating_income) / revenue"


@pytest.mark.parametrize(
    "tax, pretax, expected",
    [
        (Decimal("900"), Decimal("1000"), 0.35),   # 過高 → 上限
        (Decimal("-50"), Decimal("1000"), 0.0),    # 退稅 → 下限
    ],
)
def test_tax_rate_is_clamped(sample_financial_statements, tax, pretax, expected):
    s = _tsmc_like(sample_financial_statements, tax_expense=tax, pretax_income=pretax)
    values, sources = derive_dcf_parameters(s)
    assert values["tax_rate"] == pytest.approx(expected)
    assert "clamped" in sources["tax_rate"]


def test_missing_fields_fall_back_to_defaults(sample_financial_statements):
    s = _tsmc_like(
        sample_financial_statements,
        ebitda=Decimal("0"),
        operating_income=Decimal("0"),
        depreciation_amortization=None,
        tax_expense=Decimal("0"),
        pretax_income=Decimal("-10"),
        capex=Decimal("0"),
    )
    values, sources = derive_dcf_parameters(s)
    assert values == {}
    assert set(sources.values()) == {"default"}


# ---------------------------------------------------------------------------
# MCP 執行器整合
# ---------------------------------------------------------------------------

@pytest.fixture
def server():
    return MCPServer(db_session=None, cache_enabled=False)


def _patch_statements(monkeypatch, statements):
    async def fake_latest(self, company_id):
        return statements

    async def fake_info(self, company_id):
        return {"company_id": company_id, "outstanding_shares": 25_930_372_299}

    monkeypatch.setattr(FinancialDataService, "get_latest_financial_statements", fake_latest)
    monkeypatch.setattr(CompanyDataService, "get_company_basic_info", fake_info)


def _input(**kw):
    data = dict(company_id="2330", revenue_growth_rates=[0.1, 0.1, 0.1, 0.1, 0.1], terminal_growth_rate=0.03)
    data.update(kw)
    return DCFValuationInput(**data)


@pytest.mark.asyncio
async def test_mcp_dcf_uses_company_parameters(monkeypatch, server, sample_financial_statements):
    s = _tsmc_like(sample_financial_statements)
    _patch_statements(monkeypatch, s)

    out = await server._execute_dcf_valuation(_input())

    a, src = out["assumptions"], out["assumption_sources"]
    assert a["ebitda_margin"] == pytest.approx(2000000000 / 2894308000)
    assert a["tax_rate"] == pytest.approx(232000000 / 1405000000)
    assert a["capex_rate"] == pytest.approx(956000000 / 2894308000)
    assert a["depreciation_rate"] == pytest.approx(677947000 / 2894308000)
    assert a["discount_rate"] == DEFAULTS.discount_rate
    assert a["working_capital_rate"] == DEFAULTS.working_capital_rate
    assert src["discount_rate"] == "default"
    assert src["revenue_growth_rates"] == "input"
    assert src["working_capital_rate"] == "default"
    assert all(src[f].startswith("derived") for f in ("ebitda_margin", "tax_rate", "capex_rate", "depreciation_rate"))
    assert out["statement_period"] == "2025Q4"

    # 同一份財報若用舊的固定預設值，企業價值應明顯較低（70% vs 15% EBITDA 利潤率）
    _patch_statements(
        monkeypatch,
        _tsmc_like(
            sample_financial_statements,
            ebitda=Decimal("0"), operating_income=Decimal("0"), depreciation_amortization=None,
            tax_expense=Decimal("0"), capex=Decimal("0"),
        ),
    )
    out_default = await server._execute_dcf_valuation(_input())
    assert set(out_default["assumption_sources"][f] for f in ("ebitda_margin", "tax_rate", "capex_rate", "depreciation_rate")) == {"default"}
    assert out_default["assumptions"]["ebitda_margin"] == DEFAULTS.ebitda_margin
    assert out["enterprise_value"] > 2 * out_default["enterprise_value"]


@pytest.mark.asyncio
async def test_mcp_dcf_explicit_discount_rate_wins(monkeypatch, server, sample_financial_statements):
    _patch_statements(monkeypatch, _tsmc_like(sample_financial_statements))
    out = await server._execute_dcf_valuation(_input(discount_rate=0.08))
    assert out["assumptions"]["discount_rate"] == 0.08
    assert out["assumption_sources"]["discount_rate"] == "input"
