"""
分析 API 端點
Analysis API Endpoints
=====================

對齊真實服務層簽名的分析端點：
- POST /analysis/dcf             DCF 現金流折現評價（顯式參數優先，缺者由 DB 財報補齊）
- POST /analysis/peer-comparison 同業比較（顯式提供資料，不需 DB）
- POST /analysis/risk-assessment 綜合風險評估（DB-backed，需公司財務資料）
"""

from dataclasses import asdict
from datetime import datetime
import statistics
from typing import List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.core.exceptions import FinancialDataNotFoundError
from src.schemas.requests import (
    AutoPeerComparisonRequest,
    DCFValuationRequest,
    PeerComparisonDataRequest,
    RiskAssessmentRequest,
)
from src.schemas.responses import StandardResponse
from src.services.peer_analysis import (
    IndustryBenchmark,
    PeerAnalyzer,
    PeerCompanyData,
)
from src.services.risk_assessment import RiskAssessmentEngine
from src.services.valuation_models import (
    DCF_AMOUNT_UNIT,
    DCFParameters,
    DCFValuationModel,
    company_dcf_base,
    derive_dcf_parameters,
    resolve_shares_outstanding,
)
from src.services.data_service import CompanyDataService, FinancialDataService

router = APIRouter()


def _to_peer_company(d) -> PeerCompanyData:
    """將 Pydantic 輸入轉為 PeerCompanyData dataclass"""
    return PeerCompanyData(**d.model_dump())


def _to_industry_benchmark(d) -> IndustryBenchmark:
    """將 Pydantic 輸入轉為 IndustryBenchmark dataclass"""
    return IndustryBenchmark(**d.model_dump())


# 可由公司財報／基本資料補齊的請求欄位；全部顯式提供時端點不查 DB（完全無狀態）
_DCF_COMPANY_FIELDS = ("base_revenue", "shares_outstanding", "net_debt", "ebitda_margin", "tax_rate", "capex_rate")
# 可由財報推導的營運參數（請求中顯式提供者優先）
_DCF_OPERATING_FIELDS = ("ebitda_margin", "tax_rate", "capex_rate")


@router.post("/dcf", response_model=StandardResponse)
async def calculate_dcf_valuation(request: DCFValuationRequest):
    """DCF 現金流折現評價（含敏感性分析）

    請求中顯式提供的欄位優先；其餘由最新財報補齊：營運參數以
    derive_dcf_parameters 推導、基期營收由「千元」換算為「元」並年化 Q1–Q3
    累計值、淨負債取自財報、流通股數取自公司資料。查無流通股數時
    fair_value_per_share 為 None（不再以 1,000,000 股代替）。
    所有金額單位為元（amount_unit = "TWD"）；預測年數 = 成長率清單長度。
    """
    explicit = request.model_fields_set

    def _given(name: str) -> bool:
        return name in explicit and getattr(request, name) is not None

    statements = None
    if not all(_given(f) for f in _DCF_COMPANY_FIELDS):
        statements = await FinancialDataService().get_latest_financial_statements(request.company_id)
        if statements is not None and not statements.revenue:
            statements = None
    if statements is None and request.base_revenue is None:
        raise HTTPException(status_code=404, detail=f"找不到公司 {request.company_id} 的財務資料")

    shares_input = request.shares_outstanding
    if shares_input is None:
        info = await CompanyDataService().get_company_basic_info(request.company_id)
        shares_input = (info or {}).get("outstanding_shares")
    base = company_dcf_base(statements, shares_input) if statements is not None else None

    derived, derived_sources = derive_dcf_parameters(statements) if statements is not None else ({}, {})
    sources = {"revenue_growth_rates": "input", "forecast_years": "derived: len(revenue_growth_rates)"}
    operating = {}
    for name in _DCF_OPERATING_FIELDS:
        if name in explicit:
            operating[name], sources[name] = getattr(request, name), "input"
        elif name in derived:
            operating[name], sources[name] = derived[name], derived_sources[name]
        else:
            operating[name], sources[name] = getattr(request, name), "default"
    if "depreciation_rate" in derived:
        operating["depreciation_rate"] = derived["depreciation_rate"]
    sources["depreciation_rate"] = derived_sources.get("depreciation_rate", "default")
    for name in ("working_capital_rate", "discount_rate", "terminal_growth_rate"):
        sources[name] = "input" if name in explicit else "default"

    try:
        params = DCFParameters(
            revenue_growth_rates=request.revenue_growth_rates,
            working_capital_rate=request.working_capital_rate,
            discount_rate=request.discount_rate,
            terminal_growth_rate=request.terminal_growth_rate,
            **operating,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if request.base_revenue is not None:
        base_revenue, sources["base_revenue"] = float(request.base_revenue), "input"
    else:
        base_revenue, sources["base_revenue"] = base.base_revenue, base.base_revenue_source

    if "net_debt" in explicit:
        net_debt, sources["net_debt"] = float(request.net_debt or 0), "input"
    elif base is not None:
        net_debt, sources["net_debt"] = base.net_debt, base.net_debt_source
    else:
        net_debt, sources["net_debt"] = 0.0, "default: 0"

    if request.shares_outstanding is not None:
        shares_outstanding, sources["shares_outstanding"] = request.shares_outstanding, "input"
    else:
        shares_outstanding, sources["shares_outstanding"] = resolve_shares_outstanding(shares_input)

    model = DCFValuationModel(params)
    result = model.calculate_enterprise_value(base_revenue, net_debt, shares_outstanding)

    sensitivity = None
    if request.sensitivity_analysis:
        sensitivity = model.perform_sensitivity_analysis(
            base_revenue, net_debt, shares_outstanding
        )

    data = {
        "valuation": asdict(result),
        "sensitivity_analysis": sensitivity,
        "amount_unit": DCF_AMOUNT_UNIT,
        "statement_period": getattr(statements, "year_quarter", None),
    }
    if request.include_assumptions:
        data["assumptions"] = {
            "revenue_growth_rates": params.revenue_growth_rates,
            "forecast_years": params.forecast_years,
            "terminal_growth_rate": params.terminal_growth_rate,
            "discount_rate": params.discount_rate,
            "ebitda_margin": params.ebitda_margin,
            "depreciation_rate": params.depreciation_rate,
            "tax_rate": params.tax_rate,
            "capex_rate": params.capex_rate,
            "working_capital_rate": params.working_capital_rate,
            "base_revenue": base_revenue,
            "annualization_factor": base.annualization_factor if base is not None and request.base_revenue is None else 1.0,
            "net_debt": net_debt,
            "shares_outstanding": shares_outstanding,
        }
        data["assumption_sources"] = sources

    return StandardResponse(
        success=True,
        data=data,
        meta={
            "company_id": request.company_id,
            "model_type": "DCF",
            "calculation_date": datetime.utcnow().isoformat(),
        },
    )


@router.post("/peer-comparison", response_model=StandardResponse)
async def peer_comparison_analysis(request: PeerComparisonDataRequest):
    """同業比較分析（顯式提供目標公司、同業與產業基準資料）"""
    target = _to_peer_company(request.target)
    peers = [_to_peer_company(p) for p in request.peers]
    benchmark = _to_industry_benchmark(request.industry_benchmark)

    analyzer = PeerAnalyzer()
    result = analyzer.analyze_peer_comparison(target, peers, benchmark)
    report = analyzer.generate_peer_comparison_report(result)

    return StandardResponse(
        success=True,
        data=report,
        meta={
            "company_id": target.company_id,
            "num_peers": len(peers),
            "analysis_date": datetime.utcnow().isoformat(),
        },
    )


@router.post("/peer-comparison/auto", response_model=StandardResponse)
async def auto_peer_comparison(request: AutoPeerComparisonRequest):
    """同業比較分析（自動由 DB 抓取目標與同業的財務資料）"""
    fin_svc = FinancialDataService()
    comp_svc = CompanyDataService()

    def _pct(v):
        return round((v or 0) * 100, 2)

    def _entry(cid, info, stmts, ratios) -> PeerCompanyData:
        return PeerCompanyData(
            company_id=cid,
            company_name=info.get("company_name", cid),
            market_cap=float(info.get("capital_amount") or 0) * 1000,
            revenue=float(stmts.revenue or 0) * 1000,
            net_income=float(stmts.net_income or 0) * 1000,
            total_assets=float(stmts.total_assets or 0) * 1000,
            shareholders_equity=float(stmts.shareholders_equity or 0) * 1000,
            roe=_pct(ratios.get("roe")),
            roa=_pct(ratios.get("roa")),
            current_ratio=round(ratios.get("current_ratio") or 0, 2),
            debt_ratio=_pct(ratios.get("debt_to_asset_ratio")),
            net_margin=_pct(ratios.get("net_margin")),
            pe_ratio=round(ratios["pe_ratio"], 2) if ratios.get("pe_ratio") else None,
            pb_ratio=round(ratios["pb_ratio"], 2) if ratios.get("pb_ratio") else None,
            ev_ebitda=round(ratios["ev_ebitda"], 2) if ratios.get("ev_ebitda") else None,
        )

    entries = {}
    for cid in [request.target_company_id] + list(request.peer_company_ids):
        info = await comp_svc.get_company_basic_info(cid)
        stmts = await fin_svc.get_latest_financial_statements(cid)
        ratios = await fin_svc.get_financial_ratios(cid)
        if info is None or stmts is None or not ratios:
            raise HTTPException(status_code=404, detail=f"找不到公司 {cid} 的財務資料")
        entries[cid] = _entry(cid, info, stmts, ratios)

    target = entries[request.target_company_id]
    peers = [entries[c] for c in request.peer_company_ids]

    def _avg(vals):
        return round(sum(vals) / len(vals), 2) if vals else 0.0

    def _med(vals):
        return round(statistics.median(vals), 2) if vals else 0.0

    def _pctile(vals, p):
        if len(vals) < 2:
            return round(vals[0], 2) if vals else 0.0
        return round(statistics.quantiles(sorted(vals), n=100)[p - 1], 2)

    def _std(vals):
        return round(statistics.stdev(vals), 2) if len(vals) > 1 else 0.0

    roe_l = [p.roe for p in peers]
    roa_l = [p.roa for p in peers]
    cr_l = [p.current_ratio for p in peers]
    debt_l = [p.debt_ratio for p in peers]
    nm_l = [p.net_margin for p in peers]
    pe_l = [p.pe_ratio for p in peers if p.pe_ratio is not None]
    pb_l = [p.pb_ratio for p in peers if p.pb_ratio is not None]

    benchmark = IndustryBenchmark(
        industry_code=(
            await comp_svc.get_company_basic_info(request.target_company_id)
        ).get("industry_code", "AUTO"),
        industry_name="自動同業群組",
        company_count=len(peers),
        avg_roe=_avg(roe_l),
        avg_roa=_avg(roa_l),
        avg_current_ratio=_avg(cr_l),
        avg_debt_ratio=_avg(debt_l),
        avg_gross_margin=0.0,
        avg_net_margin=_avg(nm_l),
        avg_pe_ratio=_avg(pe_l),
        avg_pb_ratio=_avg(pb_l),
        median_roe=_med(roe_l),
        median_roa=_med(roa_l),
        median_current_ratio=_med(cr_l),
        median_debt_ratio=_med(debt_l),
        roe_25_percentile=_pctile(roe_l, 25),
        roe_75_percentile=_pctile(roe_l, 75),
        pe_25_percentile=_pctile(pe_l, 25),
        pe_75_percentile=_pctile(pe_l, 75),
        debt_25_percentile=_pctile(debt_l, 25),
        debt_75_percentile=_pctile(debt_l, 75),
        roe_std_dev=_std(roe_l),
        roa_std_dev=_std(roa_l),
    )

    analyzer = PeerAnalyzer()
    result = analyzer.analyze_peer_comparison(target, peers, benchmark)
    report = analyzer.generate_peer_comparison_report(result)

    return StandardResponse(
        success=True,
        data=report,
        meta={
            "company_id": target.company_id,
            "num_peers": len(peers),
            "analysis_date": datetime.utcnow().isoformat(),
        },
    )


@router.post("/risk-assessment", response_model=StandardResponse)
async def risk_assessment(request: RiskAssessmentRequest):
    """綜合風險評估（需資料庫中的公司財務資料）"""
    try:
        engine = RiskAssessmentEngine()
        result = engine.assess_overall_risk(company_id=request.company_id)
    except FinancialDataNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message)

    return StandardResponse(
        success=True,
        data=result,
        meta={
            "company_id": request.company_id,
            "assessment_date": datetime.utcnow().isoformat(),
            "risk_grade": result.get("risk_grade"),
        },
    )


class BacktestRequest(BaseModel):
    """回測請求（顯式提供價格序列，無狀態）"""

    prices: List[float] = Field(..., min_length=30, description="收盤價序列（由舊到新）")
    strategy: str = Field("sma_crossover", description="sma_crossover / buy_and_hold")
    fast_period: int = Field(20, ge=2, le=250)
    slow_period: int = Field(50, ge=3, le=250)
    initial_capital: float = Field(1_000_000, gt=0)


@router.post("/backtest", response_model=StandardResponse)
def backtest(request: BacktestRequest):
    """歷史回測（SMA 交叉策略或買進持有）"""
    from src.services.backtest import run_buy_and_hold, run_sma_crossover_backtest

    if request.strategy == "buy_and_hold":
        result = run_buy_and_hold(request.prices, request.initial_capital)
    else:
        result = run_sma_crossover_backtest(
            request.prices, request.fast_period, request.slow_period, request.initial_capital
        )

    return StandardResponse(
        success=True,
        data=result,
        meta={"strategy": request.strategy, "data_points": len(request.prices)},
    )
