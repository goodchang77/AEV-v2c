"""
企業評價模型
Valuation Models

實現DCF、DDM、相對評價等多種企業評價方法
"""

from typing import Dict, List, Optional, Tuple, Union
from decimal import Decimal, ROUND_HALF_UP
import numpy as np
from dataclasses import dataclass, field, replace
from enum import Enum
import math

from src.core.logging import get_logger
from src.services.financial_calculator import STATEMENT_AMOUNT_UNIT_TWD, ytd_annualization_factor

logger = get_logger("valuation_models")


class ValuationMethod(Enum):
    """評價方法類型"""
    DCF = "現金流折現法"
    DDM = "股利折現法"
    PE = "本益比法"
    PB = "股價淨值比法"
    EV_EBITDA = "企業價值倍數法"
    ASSET = "資產重置法"


# 預測期上限（年）；與 API / MCP 輸入的成長率清單長度上限一致
MAX_FORECAST_YEARS = 10

# 折現率與永續成長率的最小差距（避免浮點誤差讓 r ≈ g 通過檢查而得到天文數字終值）
MIN_DISCOUNT_GROWTH_SPREAD = 1e-9

# DCF 模型輸出的貨幣單位：元（新台幣）。財報金額為千元，需乘 STATEMENT_AMOUNT_UNIT_TWD。
DCF_AMOUNT_UNIT = "TWD"


@dataclass
class DCFParameters:
    """DCF評價參數

    預測期：若提供 ``revenue_growth_rates``，預測年數一律等於清單長度
    （1..MAX_FORECAST_YEARS），``forecast_years`` 會被改寫為該值，使投影、折現
    與終值折現年數一致；未提供成長率時才使用 ``forecast_years``（預設 5）。
    """
    # 預測期參數
    forecast_years: int = 5
    revenue_growth_rates: List[float] = field(default_factory=list)
    
    # 獲利能力參數
    ebitda_margin: float = 0.15
    depreciation_rate: float = 0.05
    tax_rate: float = 0.25
    
    # 投資需求參數
    capex_rate: float = 0.04  # 資本支出佔營收比率
    working_capital_rate: float = 0.02  # 營運資金增加率
    
    # 折現參數
    discount_rate: float = 0.10
    terminal_growth_rate: float = 0.03
    
    # 風險調整參數
    country_risk_premium: float = 0.02
    company_risk_premium: float = 0.01

    def __post_init__(self):
        if self.revenue_growth_rates:
            self.revenue_growth_rates = [float(r) for r in self.revenue_growth_rates]
            self.forecast_years = len(self.revenue_growth_rates)
        if not 1 <= int(self.forecast_years) <= MAX_FORECAST_YEARS:
            raise ValueError(
                f"預測年數必須介於 1 到 {MAX_FORECAST_YEARS} 年（成長率清單長度 {self.forecast_years}）"
            )


# 由財報推導的公司別 DCF 營運參數（其餘欄位沿用 DCFParameters 預設值）
DERIVABLE_DCF_FIELDS = ("ebitda_margin", "depreciation_rate", "tax_rate", "capex_rate")
TAX_RATE_BOUNDS = (0.0, 0.35)


def _as_float(value) -> Optional[float]:
    """Decimal/數字轉 float；None、非數字、非有限值回傳 None"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def derive_dcf_parameters(statements) -> Tuple[Dict[str, float], Dict[str, str]]:
    """
    由最新一期財報推導公司別 DCF 參數。

    Returns ``(values, sources)``: ``values`` holds only the fields that could
    be derived (pass them as DCFParameters overrides); ``sources`` describes
    every field in DERIVABLE_DCF_FIELDS as ``"derived: <formula>"`` or
    ``"default"``.

    - ebitda_margin: ebitda / revenue; else (operating_income + D&A) / revenue;
      else operating_income / revenue (conservative, D&A unknown).
    - depreciation_rate: D&A / revenue; else (ebitda - operating_income) / revenue.
    - tax_rate: tax_expense / pretax_income, clamped to TAX_RATE_BOUNDS.
    - capex_rate: |capex| / revenue.

    All are flow/flow ratios, so year-to-date quarterly data needs no
    annualisation. The statement loader maps NULL to 0, so a zero ebitda,
    operating_income, tax_expense or capex is treated as "no data".
    """
    values: Dict[str, float] = {}
    sources: Dict[str, str] = {name: "default" for name in DERIVABLE_DCF_FIELDS}

    revenue = _as_float(getattr(statements, "revenue", None))
    if not revenue or revenue <= 0:
        return values, sources

    ebitda = _as_float(getattr(statements, "ebitda", None)) or None
    operating_income = _as_float(getattr(statements, "operating_income", None))
    da = _as_float(getattr(statements, "depreciation_amortization", None))
    da = abs(da) if da else None
    pretax_income = _as_float(getattr(statements, "pretax_income", None))
    tax_expense = _as_float(getattr(statements, "tax_expense", None))
    capex = _as_float(getattr(statements, "capex", None))

    # EBITDA 利潤率
    margin, source = None, None
    if ebitda is not None:
        margin, source = ebitda / revenue, "derived: ebitda / revenue"
    elif operating_income and da is not None:
        margin = (operating_income + da) / revenue
        source = "derived: (operating_income + depreciation_amortization) / revenue"
    elif operating_income:
        margin = operating_income / revenue
        source = "derived: operating_income / revenue (conservative: D&A unavailable)"
    if margin is not None and -1.0 <= margin <= 1.0:
        values["ebitda_margin"], sources["ebitda_margin"] = margin, source

    # 折舊攤銷率
    rate, source = None, None
    if da is not None:
        rate, source = da / revenue, "derived: depreciation_amortization / revenue"
    elif ebitda is not None and operating_income and ebitda > operating_income:
        rate, source = (ebitda - operating_income) / revenue, "derived: (ebitda - operating_income) / revenue"
    if rate is not None and 0.0 <= rate <= 1.0:
        values["depreciation_rate"], sources["depreciation_rate"] = rate, source

    # 有效稅率
    if pretax_income and pretax_income > 0 and tax_expense:
        raw = tax_expense / pretax_income
        lo, hi = TAX_RATE_BOUNDS
        clamped = min(hi, max(lo, raw))
        values["tax_rate"] = clamped
        sources["tax_rate"] = "derived: tax_expense / pretax_income" + (
            f" (clamped from {raw:.4f})" if clamped != raw else ""
        )

    # 資本支出率
    if capex:
        rate = abs(capex) / revenue
        if rate <= 1.0:
            values["capex_rate"], sources["capex_rate"] = rate, "derived: |capex| / revenue"

    return values, sources


@dataclass
class CompanyDCFBase:
    """由財報與公司基本資料整理出的 DCF 基期輸入（金額單位：元）"""
    base_revenue: float
    base_revenue_source: str
    annualization_factor: float
    statement_revenue: float          # 財報原值換算為元（季報為年初至今累計）
    net_debt: float
    net_debt_source: str
    shares_outstanding: Optional[int]
    shares_source: str
    statement_period: Optional[str] = None


def resolve_shares_outstanding(value) -> Tuple[Optional[int], str]:
    """流通股數（股）；缺值或非正數回傳 (None, 原因)，絕不以預設股數代替"""
    number = _as_float(value)
    if number is None or number <= 0:
        return None, "unavailable: companies.outstanding_shares is missing"
    return int(number), "companies.outstanding_shares (shares)"


def company_dcf_base(statements, outstanding_shares=None) -> CompanyDCFBase:
    """
    由最新財報整理 DCF 基期營收、淨負債與流通股數，並統一換算為「元」。

    - 基期營收 = revenue × ytd_annualization_factor × STATEMENT_AMOUNT_UNIT_TWD。
      台灣季報損益為年初至今累計，Q1–Q3 以 4/n 線性年化（忽略季節性），
      Q4 / 年報不調整。
    - 淨負債 = (short_term_debt + long_term_debt − cash_and_equivalents) × 千元換算；
      三者皆為 0（載入時 NULL → 0）視為無資料，淨負債取 0 並標註。
    - 流通股數單位為「股」（companies.outstanding_shares），缺值時為 None。
    """
    unit = STATEMENT_AMOUNT_UNIT_TWD
    revenue = _as_float(getattr(statements, "revenue", None)) or 0.0
    period = getattr(statements, "year_quarter", None)
    report_type = getattr(statements, "report_type", None)
    k = ytd_annualization_factor(report_type, period)

    base_revenue = revenue * k * unit
    if k != 1.0:
        base_source = (
            f"derived: revenue ({period} year-to-date) × {k:.4f} annualisation × "
            f"{unit} (thousand NTD → NTD)"
        )
    else:
        base_source = f"derived: revenue ({period or 'latest'}) × {unit} (thousand NTD → NTD)"

    short_debt = _as_float(getattr(statements, "short_term_debt", None)) or 0.0
    long_debt = _as_float(getattr(statements, "long_term_debt", None)) or 0.0
    cash = _as_float(getattr(statements, "cash_and_equivalents", None)) or 0.0
    if short_debt or long_debt or cash:
        net_debt = (short_debt + long_debt - cash) * unit
        net_debt_source = (
            "derived: (short_term_debt + long_term_debt - cash_and_equivalents) × "
            f"{unit} (thousand NTD → NTD)"
        )
        if not (short_debt or long_debt):
            net_debt_source += "; debt fields are 0/missing, so this may overstate net cash"
    else:
        net_debt = 0.0
        net_debt_source = "default: 0 (no debt or cash data in statement)"

    shares, shares_source = resolve_shares_outstanding(outstanding_shares)
    return CompanyDCFBase(
        base_revenue=base_revenue,
        base_revenue_source=base_source,
        annualization_factor=k,
        statement_revenue=revenue * unit,
        net_debt=net_debt,
        net_debt_source=net_debt_source,
        shares_outstanding=shares,
        shares_source=shares_source,
        statement_period=period,
    )


@dataclass
class DDMParameters:
    """DDM股利折現模型參數"""
    dividend_growth_rate: float = 0.05
    payout_ratio: float = 0.6
    discount_rate: float = 0.10
    stable_growth_rate: float = 0.03


@dataclass
class RelativeValuationParameters:
    """相對評價參數"""
    peer_companies: List[str] = field(default_factory=list)
    valuation_multiples: List[str] = field(default_factory=lambda: ['PE', 'PB', 'EV_EBITDA'])
    adjustment_factors: Dict[str, float] = field(default_factory=dict)


@dataclass
class ValuationResult:
    """評價結果"""
    valuation_method: ValuationMethod
    fair_value_per_share: Optional[float]
    current_price: Optional[float] = None
    upside_downside: Optional[float] = None
    
    # 詳細結果
    enterprise_value: Optional[float] = None
    equity_value: Optional[float] = None
    shares_outstanding: Optional[int] = None
    
    # DCF特定結果
    dcf_value: Optional[float] = None
    terminal_value: Optional[float] = None
    terminal_value_percentage: Optional[float] = None
    
    # 敏感性分析
    sensitivity_analysis: Dict[str, Dict[str, float]] = field(default_factory=dict)
    
    # 假設與參數
    assumptions: Dict[str, Union[float, List[float]]] = field(default_factory=dict)
    
    # 計算明細
    calculation_details: Dict[str, Union[float, List[float]]] = field(default_factory=dict)

    # 無法計算每股價值時的原因（例如缺流通股數）
    per_share_unavailable_reason: Optional[str] = None


class DCFValuationModel:
    """現金流折現評價模型

    慣例：年末折現（無 mid-year convention）；第 t 年自由現金流折現 t 期，
    終值 = FCF_N × (1+g) / (r − g) 折現 N 期，N = params.forecast_years。
    金額單位與 base_revenue / net_debt 相同（API 與 MCP 皆傳入「元」），
    每股價值 = 權益價值 / 流通股數（股）。
    """
    
    def __init__(self, parameters: DCFParameters):
        self.params = parameters
        
    def calculate_enterprise_value(self, base_revenue: float, 
                                 net_debt: float = 0,
                                 shares_outstanding: Optional[int] = None) -> ValuationResult:
        """
        計算企業價值
        
        Args:
            base_revenue: 基期營收（元，年度化）
            net_debt: 淨負債（元；負值代表淨現金）
            shares_outstanding: 流通股數（股）；None 或非正數時不計算每股價值
            
        Returns:
            ValuationResult: 評價結果
        """
        logger.calculation_log(
            company_id="dcf_valuation",
            calculation_type="DCF",
            duration=0,
            success=False
        )
        
        try:
            if self.params.discount_rate - self.params.terminal_growth_rate <= MIN_DISCOUNT_GROWTH_SPREAD:
                raise ValueError(
                    f"折現率 ({self.params.discount_rate:.2%}) 必須大於永續成長率 "
                    f"({self.params.terminal_growth_rate:.2%})"
                )

            # 1. 預測自由現金流
            projected_fcf = self._project_free_cash_flows(base_revenue)
            
            # 2. 計算現值
            pv_fcf = self._calculate_present_values(projected_fcf)
            
            # 3. 計算終值（年末折現 N = 預測期長度）
            horizon = len(projected_fcf)
            terminal_fcf = projected_fcf[-1] * (1 + self.params.terminal_growth_rate)
            terminal_value = terminal_fcf / (self.params.discount_rate - self.params.terminal_growth_rate)
            pv_terminal_value = terminal_value / ((1 + self.params.discount_rate) ** horizon)
            
            # 4. 計算企業價值
            enterprise_value = sum(pv_fcf) + pv_terminal_value
            
            # 5. 計算股權價值
            equity_value = enterprise_value - (net_debt or 0)
            shares, shares_reason = resolve_shares_outstanding(shares_outstanding)
            fair_value_per_share = equity_value / shares if shares else None
            
            # 6. 終值占比
            terminal_value_percentage = (
                (pv_terminal_value / enterprise_value) * 100 if enterprise_value else None
            )
            
            result = ValuationResult(
                valuation_method=ValuationMethod.DCF,
                fair_value_per_share=fair_value_per_share,
                enterprise_value=enterprise_value,
                equity_value=equity_value,
                shares_outstanding=shares,
                dcf_value=sum(pv_fcf),
                terminal_value=pv_terminal_value,
                terminal_value_percentage=terminal_value_percentage,
                assumptions={
                    'discount_rate': self.params.discount_rate,
                    'terminal_growth_rate': self.params.terminal_growth_rate,
                    'revenue_growth_rates': self.params.revenue_growth_rates,
                    'ebitda_margin': self.params.ebitda_margin,
                    'tax_rate': self.params.tax_rate
                },
                calculation_details={
                    'projected_fcf': projected_fcf,
                    'pv_fcf': pv_fcf,
                    'terminal_fcf': terminal_fcf,
                    'terminal_value_undiscounted': terminal_value,
                    'forecast_years': horizon,
                    'base_revenue': base_revenue,
                    'net_debt': net_debt or 0,
                },
                per_share_unavailable_reason=None if shares else shares_reason,
            )
            
            logger.calculation_log(
                company_id="dcf_calculated",
                calculation_type="DCF",
                duration=0,
                success=True,
                fair_value=fair_value_per_share,
                enterprise_value=enterprise_value
            )
            
            return result
            
        except Exception as e:
            logger.error(f"DCF評價計算失敗: {e}")
            raise
    
    def _growth_rate(self, year: int) -> float:
        """第 year 年（0 起算）營收成長率；未提供成長率時採遞減預設值"""
        if year < len(self.params.revenue_growth_rates):
            return self.params.revenue_growth_rates[year]
        return max(0.02, 0.15 * (0.8 ** year))

    def _project_free_cash_flows(self, base_revenue: float) -> List[float]:
        """預測自由現金流（FCF = NOPAT + D&A − CapEx − ΔWC）"""
        fcf_projections = []
        current_revenue = base_revenue
        
        for year in range(self.params.forecast_years):
            growth_rate = self._growth_rate(year)
            
            # 預測營收
            projected_revenue = current_revenue * (1 + growth_rate)
            
            # 計算EBITDA
            ebitda = projected_revenue * self.params.ebitda_margin
            
            # 計算折舊攤銷
            depreciation = projected_revenue * self.params.depreciation_rate
            
            # 計算EBIT
            ebit = ebitda - depreciation
            
            # 計算稅後營業利益 (NOPAT)：虧損年度不產生負稅額（無退稅）
            nopat = ebit - max(ebit, 0.0) * self.params.tax_rate
            
            # 計算資本支出（capex_rate 為正數比率，一律視為現金流出）
            capex = projected_revenue * abs(self.params.capex_rate)
            
            # 計算營運資金變動
            wc_investment = (projected_revenue - current_revenue) * self.params.working_capital_rate
            
            # 計算自由現金流
            fcf = nopat + depreciation - capex - wc_investment
            fcf_projections.append(fcf)
            
            current_revenue = projected_revenue
        
        return fcf_projections
    
    def _calculate_present_values(self, cash_flows: List[float]) -> List[float]:
        """計算現金流現值"""
        present_values = []
        
        for year, cf in enumerate(cash_flows, 1):
            pv = cf / ((1 + self.params.discount_rate) ** year)
            present_values.append(pv)
        
        return present_values
    
    def perform_sensitivity_analysis(self, base_revenue: float,
                                   net_debt: float = 0,
                                   shares_outstanding: Optional[int] = None) -> Dict[str, Dict[str, Optional[float]]]:
        """
        敏感性分析

        測試關鍵參數變動對評價結果的影響；回傳相對基準情境的權益價值
        （= 每股價值，股數不變）變動百分比。每個情境都以 self.params 的複本
        計算，不會改動模型本身的參數；折現率 ≤ 永續成長率的組合回傳 None。
        """
        base_equity = self.calculate_enterprise_value(base_revenue, net_debt, shares_outstanding).equity_value

        def _change(**overrides) -> Optional[float]:
            scenario = replace(self.params, **overrides)
            if scenario.discount_rate - scenario.terminal_growth_rate <= MIN_DISCOUNT_GROWTH_SPREAD or not base_equity:
                return None
            result = DCFValuationModel(scenario).calculate_enterprise_value(
                base_revenue, net_debt, shares_outstanding
            )
            return ((result.equity_value - base_equity) / abs(base_equity)) * 100

        p = self.params
        sensitivity_results = {}
        
        # 折現率敏感性 (-2% ~ +2%)
        sensitivity_results['折現率敏感性'] = {
            f"{rate:.1%}": _change(discount_rate=rate)
            for rate in (round(p.discount_rate + d, 10) for d in (-0.02, -0.01, 0.0, 0.01, 0.02))
        }
        
        # 終值成長率敏感性 (0% ~ 5%)
        sensitivity_results['終值成長率敏感性'] = {
            f"{rate:.1%}": _change(terminal_growth_rate=rate)
            for rate in (0.00, 0.01, 0.02, 0.03, 0.04, 0.05)
        }
        
        # EBITDA邊際率敏感性 (×0.8 ~ ×1.2)
        sensitivity_results['EBITDA邊際率敏感性'] = {
            f"{margin:.1%}": _change(ebitda_margin=margin)
            for margin in (p.ebitda_margin * f for f in (0.8, 0.9, 1.0, 1.1, 1.2))
        }
        
        return sensitivity_results


class DDMValuationModel:
    """股利折現模型"""
    
    def __init__(self, parameters: DDMParameters):
        self.params = parameters
    
    def calculate_fair_value(self, current_dividend: float,
                           shares_outstanding: int = 1000000) -> ValuationResult:
        """
        計算股利折現模型公允價值
        
        Args:
            current_dividend: 當前每股股利
            shares_outstanding: 流通股數
            
        Returns:
            ValuationResult: 評價結果
        """
        try:
            if self.params.discount_rate <= self.params.dividend_growth_rate:
                raise ValueError("折現率必須大於股利成長率")
            
            # 高成長期 (假設5年)
            high_growth_years = 5
            pv_dividends = 0
            
            for year in range(1, high_growth_years + 1):
                future_dividend = current_dividend * ((1 + self.params.dividend_growth_rate) ** year)
                pv_dividend = future_dividend / ((1 + self.params.discount_rate) ** year)
                pv_dividends += pv_dividend
            
            # 穩定成長期終值
            dividend_year_6 = current_dividend * ((1 + self.params.dividend_growth_rate) ** (high_growth_years + 1))
            stable_dividend = dividend_year_6 * (1 + self.params.stable_growth_rate)
            terminal_value = stable_dividend / (self.params.discount_rate - self.params.stable_growth_rate)
            pv_terminal_value = terminal_value / ((1 + self.params.discount_rate) ** high_growth_years)
            
            # 每股公允價值
            fair_value_per_share = pv_dividends + pv_terminal_value
            
            result = ValuationResult(
                valuation_method=ValuationMethod.DDM,
                fair_value_per_share=fair_value_per_share,
                equity_value=fair_value_per_share * shares_outstanding,
                shares_outstanding=shares_outstanding,
                assumptions={
                    'current_dividend': current_dividend,
                    'dividend_growth_rate': self.params.dividend_growth_rate,
                    'discount_rate': self.params.discount_rate,
                    'stable_growth_rate': self.params.stable_growth_rate
                },
                calculation_details={
                    'pv_dividends': pv_dividends,
                    'terminal_value': pv_terminal_value,
                    'high_growth_years': high_growth_years
                }
            )
            
            return result
            
        except Exception as e:
            logger.error(f"DDM評價計算失敗: {e}")
            raise


class RelativeValuationModel:
    """相對評價模型"""
    
    def __init__(self, parameters: RelativeValuationParameters):
        self.params = parameters
    
    def calculate_pe_valuation(self, target_eps: float,
                              peer_pe_ratios: List[float],
                              shares_outstanding: int = 1000000) -> ValuationResult:
        """
        本益比評價法
        
        Args:
            target_eps: 目標公司每股盈餘
            peer_pe_ratios: 同業本益比列表
            shares_outstanding: 流通股數
            
        Returns:
            ValuationResult: 評價結果
        """
        try:
            # 計算同業平均本益比
            peer_pe_ratios = [pe for pe in peer_pe_ratios if pe > 0]  # 過濾負值
            
            if not peer_pe_ratios:
                raise ValueError("無有效的同業本益比資料")
            
            average_pe = np.mean(peer_pe_ratios)
            median_pe = np.median(peer_pe_ratios)
            
            # 使用中位數較為保守
            applied_pe = median_pe
            
            # 風險調整
            if 'quality_adjustment' in self.params.adjustment_factors:
                applied_pe *= (1 + self.params.adjustment_factors['quality_adjustment'])
            
            # 計算公允價值
            fair_value_per_share = target_eps * applied_pe
            
            result = ValuationResult(
                valuation_method=ValuationMethod.PE,
                fair_value_per_share=fair_value_per_share,
                equity_value=fair_value_per_share * shares_outstanding,
                shares_outstanding=shares_outstanding,
                assumptions={
                    'target_eps': target_eps,
                    'peer_pe_average': average_pe,
                    'peer_pe_median': median_pe,
                    'applied_pe': applied_pe
                },
                calculation_details={
                    'peer_pe_ratios': peer_pe_ratios,
                    'pe_range': {'min': min(peer_pe_ratios), 'max': max(peer_pe_ratios)}
                }
            )
            
            return result
            
        except Exception as e:
            logger.error(f"PE評價計算失敗: {e}")
            raise
    
    def calculate_pb_valuation(self, target_bvps: float,
                              peer_pb_ratios: List[float],
                              shares_outstanding: int = 1000000) -> ValuationResult:
        """
        股價淨值比評價法
        
        Args:
            target_bvps: 目標公司每股淨值
            peer_pb_ratios: 同業股價淨值比列表
            shares_outstanding: 流通股數
            
        Returns:
            ValuationResult: 評價結果
        """
        try:
            # 過濾異常值
            peer_pb_ratios = [pb for pb in peer_pb_ratios if 0.1 <= pb <= 10.0]
            
            if not peer_pb_ratios:
                raise ValueError("無有效的同業股價淨值比資料")
            
            average_pb = np.mean(peer_pb_ratios)
            median_pb = np.median(peer_pb_ratios)
            
            # 使用中位數
            applied_pb = median_pb
            
            # 風險調整
            if 'roe_adjustment' in self.params.adjustment_factors:
                applied_pb *= (1 + self.params.adjustment_factors['roe_adjustment'])
            
            # 計算公允價值
            fair_value_per_share = target_bvps * applied_pb
            
            result = ValuationResult(
                valuation_method=ValuationMethod.PB,
                fair_value_per_share=fair_value_per_share,
                equity_value=fair_value_per_share * shares_outstanding,
                shares_outstanding=shares_outstanding,
                assumptions={
                    'target_bvps': target_bvps,
                    'peer_pb_average': average_pb,
                    'peer_pb_median': median_pb,
                    'applied_pb': applied_pb
                },
                calculation_details={
                    'peer_pb_ratios': peer_pb_ratios,
                    'pb_range': {'min': min(peer_pb_ratios), 'max': max(peer_pb_ratios)}
                }
            )
            
            return result
            
        except Exception as e:
            logger.error(f"PB評價計算失敗: {e}")
            raise


class ValuationEngine:
    """整合評價引擎"""
    
    def __init__(self):
        self.results = []
    
    def comprehensive_valuation(self, 
                              company_data: Dict,
                              peer_data: Optional[Dict] = None,
                              current_stock_price: Optional[float] = None) -> Dict[str, ValuationResult]:
        """
        綜合評價分析
        
        Args:
            company_data: 目標公司財務數據
            peer_data: 同業比較數據
            current_stock_price: 當前股價
            
        Returns:
            Dict[str, ValuationResult]: 各種評價方法的結果
        """
        results = {}
        
        try:
            # 1. DCF評價
            if all(k in company_data for k in ['revenue', 'net_debt', 'shares_outstanding']):
                dcf_params = DCFParameters(
                    revenue_growth_rates=company_data.get('revenue_growth_rates', [0.1, 0.08, 0.06, 0.05, 0.04]),
                    ebitda_margin=company_data.get('ebitda_margin', 0.15),
                    discount_rate=company_data.get('discount_rate', 0.10),
                    terminal_growth_rate=company_data.get('terminal_growth_rate', 0.03)
                )
                
                dcf_model = DCFValuationModel(dcf_params)
                dcf_result = dcf_model.calculate_enterprise_value(
                    base_revenue=company_data['revenue'],
                    net_debt=company_data.get('net_debt', 0),
                    shares_outstanding=company_data['shares_outstanding']
                )
                
                # 敏感性分析
                dcf_result.sensitivity_analysis = dcf_model.perform_sensitivity_analysis(
                    base_revenue=company_data['revenue'],
                    net_debt=company_data.get('net_debt', 0),
                    shares_outstanding=company_data['shares_outstanding']
                )
                
                results['DCF'] = dcf_result
            
            # 2. DDM評價（如果有股利數據）
            if 'dividend_per_share' in company_data:
                ddm_params = DDMParameters(
                    dividend_growth_rate=company_data.get('dividend_growth_rate', 0.05),
                    discount_rate=company_data.get('discount_rate', 0.10)
                )
                
                ddm_model = DDMValuationModel(ddm_params)
                ddm_result = ddm_model.calculate_fair_value(
                    current_dividend=company_data['dividend_per_share'],
                    shares_outstanding=company_data['shares_outstanding']
                )
                
                results['DDM'] = ddm_result
            
            # 3. 相對評價（如果有同業數據）
            if peer_data:
                rel_params = RelativeValuationParameters()
                rel_model = RelativeValuationModel(rel_params)
                
                # PE評價
                if 'eps' in company_data and 'peer_pe_ratios' in peer_data:
                    pe_result = rel_model.calculate_pe_valuation(
                        target_eps=company_data['eps'],
                        peer_pe_ratios=peer_data['peer_pe_ratios'],
                        shares_outstanding=company_data['shares_outstanding']
                    )
                    results['PE'] = pe_result
                
                # PB評價
                if 'book_value_per_share' in company_data and 'peer_pb_ratios' in peer_data:
                    pb_result = rel_model.calculate_pb_valuation(
                        target_bvps=company_data['book_value_per_share'],
                        peer_pb_ratios=peer_data['peer_pb_ratios'],
                        shares_outstanding=company_data['shares_outstanding']
                    )
                    results['PB'] = pb_result
            
            # 4. 計算上漲下跌空間
            if current_stock_price:
                for method, result in results.items():
                    result.current_price = current_stock_price
                    result.upside_downside = ((result.fair_value_per_share - current_stock_price) 
                                            / current_stock_price) * 100
            
            logger.calculation_log(
                company_id="comprehensive_valuation",
                calculation_type="COMPREHENSIVE",
                duration=0,
                success=True,
                methods_count=len(results)
            )
            
            return results
            
        except Exception as e:
            logger.error(f"綜合評價計算失敗: {e}")
            raise
    
    def calculate_weighted_fair_value(self, results: Dict[str, ValuationResult],
                                    weights: Optional[Dict[str, float]] = None) -> float:
        """
        計算加權公允價值
        
        Args:
            results: 各種評價方法結果
            weights: 各方法權重（預設相等權重）
            
        Returns:
            float: 加權公允價值
        """
        if not results:
            return 0.0
        
        if weights is None:
            # 預設相等權重
            weights = {method: 1.0/len(results) for method in results.keys()}
        
        weighted_value = 0.0
        total_weight = 0.0
        
        for method, result in results.items():
            if method in weights:
                weight = weights[method]
                weighted_value += result.fair_value_per_share * weight
                total_weight += weight
        
        return weighted_value / total_weight if total_weight > 0 else 0.0