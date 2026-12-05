"""
MOPS 官方完整財報匯入（資產負債表 + 綜合損益表 + 現金流量表）
================================================================

Source: MOPS (公開資訊觀測站) "XBRL 資訊平台" inline-XBRL view of the
consolidated IFRS financial report::

    https://mopsov.twse.com.tw/server-java/t164sb01?step=1&CO_ID=2330&SYEAR=2026&SSEASON=3&REPORT_ID=C

This is the page the new MOPS site (``mops.twse.com.tw/mops/api/t164sb03`` /
``t164sb04`` / ``t164sb05``) links to as "XBRL資訊平台". One request returns all
three statements as inline XBRL with the TWSE standard account codes
(會計項目代碼, e.g. ``1100`` 現金及約當現金, ``2320`` 一年或一營業週期內到期長期負債,
``B02700`` 取得不動產、廠房及設備). The JSON API's balance sheet is the condensed
view and rolls the current portion of long-term debt / bonds into
其他流動負債, so it cannot give a correct short-term debt figure.

Facts are selected by account code + XBRL context:

- balance sheet: instant context ``AsOf{period end}``;
- income statement and cash-flow statement: year-to-date duration context
  ``From{year}0101To{period end}``. Taiwan Q1–Q3 income and cash-flow figures
  are therefore kept year-to-date cumulative, matching
  ``financial_calculator.ytd_annualization_factor``.

Units: amounts are stored in thousand NTD (``STATEMENT_AMOUNT_UNIT_TWD``); the
iXBRL ``scale`` attribute is honoured. EPS is NTD per share.

Storage: one combined row per company + period with ``statement_type = 'IS'``
(the convention of the existing TWSE OpenAPI rows). Readers either take the
latest row of any statement type (``FinancialDataService``) or filter on
``statement_type = 'IS'`` (``RiskAssessmentEngine``, ``financial_service``), so
a single combined 'IS' row is seen by all of them. ``fs_gross_profit_check``
(gross_profit = revenue − cost_of_revenue) applies to that row and is enforced
here; ``fs_total_assets_check`` only applies to 'BS' rows but is still
validated as a warning.

Sign conventions: ``capex`` is stored as a positive outflow (−B02700);
``derive_dcf_parameters`` uses ``|capex| / revenue`` so either sign works.
``free_cash_flow`` = operating cash flow − capex. ``depreciation_amortization``
= 折舊費用 (A20100) + 攤銷費用 (A20200) from the cash-flow statement.
``ebitda`` = operating income + D&A.

Scope: general-industry (一般業) consolidated reports. Banks, insurers and
securities firms use different account-code sets; their reports are rejected
with :class:`MopsFormatError` rather than mapped incorrectly.

This module has no project imports so it can be used from scripts without
application settings (``SECRET_KEY`` etc.).
"""

from __future__ import annotations

import calendar
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

MOPS_IXBRL_URL = "https://mopsov.twse.com.tw/server-java/t164sb01"
DATA_SOURCE = "mops_t164sb01_ixbrl"
USER_AGENT = "AEV-v2c-statement-importer/1.0 (+https://github.com/goodchang77/AEV-v2c)"
ROC_YEAR_OFFSET = 1911
STATEMENT_AMOUNT_UNIT_TWD = 1000  # 與 financial_calculator.STATEMENT_AMOUNT_UNIT_TWD 一致
DECIMAL_15_2_LIMIT = Decimal("10000000000000")  # DECIMAL(15,2) 上限（千元）
EPS_LIMIT = Decimal("10000")  # DECIMAL(8,4)

# 會計項目代碼對應（多個代碼 = 加總；皆缺 = None）
BALANCE_SHEET_CODES: Dict[str, Tuple[str, ...]] = {
    "current_assets": ("11XX",),
    "non_current_assets": ("15XX",),
    "total_assets": ("1XXX",),
    "current_liabilities": ("21XX",),
    "non_current_liabilities": ("25XX",),
    "total_liabilities": ("2XXX",),
    "shareholders_equity": ("3XXX",),  # 權益總計（含非控制權益），與既有 TWSE OpenAPI 列一致
    "retained_earnings": ("3300",),
    "cash_and_equivalents": ("1100",),
    # 應收票據淨額、應收票據－關係人、應收帳款淨額、應收帳款－關係人
    "accounts_receivable": ("1150", "1160", "1170", "1180"),
    "inventory": ("130X",),
    "ppe_net": ("1600",),
    # 應付票據、應付票據－關係人、應付帳款、應付帳款－關係人
    "accounts_payable": ("2150", "2160", "2170", "2180"),
    # 短期借款、應付短期票券、一年或一營業週期內到期長期負債（含一年內到期應付公司債）
    "short_term_debt": ("2100", "2110", "2320"),
    # 應付公司債（非流動）、長期借款（非流動）
    "long_term_debt": ("2530", "2540"),
}

INCOME_STATEMENT_CODES: Dict[str, Tuple[str, ...]] = {
    "revenue": ("4000",),
    "cost_of_revenue": ("5000",),
    "gross_profit": ("5900",),  # 營業毛利（毛損），未扣未實現銷貨損益 = 4000 − 5000
    "operating_expenses": ("6000",),
    "operating_income": ("6900",),
    "interest_income": ("7100",),
    "interest_expense": ("7050",),  # 財務成本淨額
    "pretax_income": ("7900",),
    "tax_expense": ("7950",),
    "net_income": ("8200",),  # 本期淨利（含非控制權益）
}

EPS_CODES: Dict[str, Tuple[str, ...]] = {
    "eps": ("9750",),
    "eps_diluted": ("9850",),
}

CASH_FLOW_CODES: Dict[str, Tuple[str, ...]] = {
    "operating_cash_flow": ("AAAA",),
    "investing_cash_flow": ("BBBB",),
    "financing_cash_flow": ("CCCC",),
}
CAPEX_CODE = "B02700"  # 取得不動產、廠房及設備（流出為負）
DEPRECIATION_CODE = "A20100"  # 折舊費用
AMORTISATION_CODE = "A20200"  # 攤銷費用
DIVIDENDS_PAID_CODE = "C04500"  # 發放現金股利（流出為負）

REQUIRED_FIELDS = (
    "revenue", "cost_of_revenue", "net_income",
    "current_assets", "non_current_assets", "total_assets",
)

# 寫入 financial_statements 的欄位（順序固定，方便測試與 SQL 組裝）
STATEMENT_COLUMNS = (
    "current_assets", "non_current_assets", "total_assets",
    "current_liabilities", "non_current_liabilities", "total_liabilities",
    "shareholders_equity", "cash_and_equivalents", "accounts_receivable",
    "inventory", "ppe_net", "accounts_payable", "short_term_debt", "long_term_debt",
    "revenue", "cost_of_revenue", "gross_profit", "operating_expenses",
    "operating_income", "ebitda", "depreciation_amortization", "interest_expense",
    "interest_income", "pretax_income", "tax_expense", "net_income", "eps", "eps_diluted",
    "operating_cash_flow", "investing_cash_flow", "financing_cash_flow",
    "free_cash_flow", "capex", "retained_earnings", "dividends_paid",
)
METADATA_COLUMNS = (
    "report_type", "report_date", "data_source", "data_quality_score", "is_audited",
)


class MopsError(Exception):
    """MOPS 匯入錯誤基底類別"""


class MopsNotFoundError(MopsError):
    """MOPS 查無該期財報（尚未公告、代號錯誤或非合併報表）"""


class MopsThrottledError(MopsError):
    """MOPS 回應流量管制／安全阻擋頁面"""


class MopsFormatError(MopsError):
    """回應不是可解析的一般業 iXBRL 財報"""


# ----------------------------------------------------------------------
# 期間處理
# ----------------------------------------------------------------------
def normalize_year(year: int) -> int:
    """民國年（< 1911）轉西元年；西元年原樣回傳"""
    year = int(year)
    if year <= 0:
        raise ValueError(f"invalid year: {year}")
    return year + ROC_YEAR_OFFSET if year < ROC_YEAR_OFFSET else year


def period_end(year: int, quarter: int) -> date:
    if quarter not in (1, 2, 3, 4):
        raise ValueError(f"quarter must be 1-4, got {quarter}")
    month = quarter * 3
    return date(year, month, calendar.monthrange(year, month)[1])


def instant_context(year: int, quarter: int) -> str:
    return f"AsOf{period_end(year, quarter):%Y%m%d}"


def ytd_context(year: int, quarter: int) -> str:
    return f"From{year}0101To{period_end(year, quarter):%Y%m%d}"


# ----------------------------------------------------------------------
# 擷取
# ----------------------------------------------------------------------
def ixbrl_params(company_id: str, year: int, quarter: int) -> Dict[str, str]:
    return {
        "step": "1",
        "CO_ID": str(company_id),
        "SYEAR": str(year),
        "SSEASON": str(quarter),
        "REPORT_ID": "C",  # 合併報表
    }


def decode_mops_html(content: bytes) -> str:
    """MOPS t164sb01 以 Big5 輸出（雖然內嵌 XML 宣告寫 UTF-8）"""
    for encoding in ("big5hkscs", "cp950"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("big5hkscs", errors="replace")


_NOT_FOUND_MARKERS = ("檔案不存在", "查無資料", "查無所需資料")
_THROTTLE_MARKERS = ("FOR SECURITY REASONS", "查詢過於頻繁", "頁面無法執行", "Overrun")


def classify_response(text: str) -> None:
    """非財報頁面時拋出對應例外"""
    if re.search(r"<ix:nonFraction\b", text, re.I):
        return
    if any(marker in text for marker in _THROTTLE_MARKERS):
        raise MopsThrottledError("MOPS returned a throttling / security page")
    if any(marker in text for marker in _NOT_FOUND_MARKERS):
        raise MopsNotFoundError("MOPS reports no such filing (檔案不存在)")
    raise MopsFormatError("MOPS response contains no inline-XBRL facts")


def fetch_ixbrl_html(
    company_id: str,
    year: int,
    quarter: int,
    *,
    client=None,
    max_attempts: int = 4,
    backoff_seconds: float = 3.0,
    timeout: float = 45.0,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """
    擷取單一公司單一期的 iXBRL 頁面（單一請求；失敗時指數退避重試）。

    重試：連線／逾時錯誤、HTTP 429/5xx、MOPS 流量管制頁。
    不重試：檔案不存在（MopsNotFoundError）、其他 4xx、格式錯誤。
    """
    import httpx

    year = normalize_year(year)
    params = ixbrl_params(company_id, year, quarter)
    own_client = client is None
    if own_client:
        client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
            follow_redirects=True,
        )
    last_error: Optional[Exception] = None
    try:
        for attempt in range(1, max_attempts + 1):
            try:
                response = client.get(MOPS_IXBRL_URL, params=params)
                if response.status_code == 429 or response.status_code >= 500:
                    raise MopsThrottledError(f"HTTP {response.status_code}")
                if response.status_code >= 400:
                    raise MopsError(f"HTTP {response.status_code} from MOPS")
                text = decode_mops_html(response.content)
                classify_response(text)
                return text
            except (httpx.TransportError, MopsThrottledError) as exc:
                last_error = exc
                if attempt == max_attempts:
                    break
                delay = backoff_seconds * (2 ** (attempt - 1))
                logger.warning("MOPS request failed (%s); retry %d/%d in %.0fs",
                               exc, attempt, max_attempts - 1, delay)
                sleep(delay)
    finally:
        if own_client:
            client.close()
    raise MopsError(f"MOPS request failed after {max_attempts} attempts: {last_error}")


# ----------------------------------------------------------------------
# 解析
# ----------------------------------------------------------------------
_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_CODE_RE = re.compile(r"<td[^>]*text-align\s*:\s*center[^>]*>\s*([0-9A-Z]{4,6})\s*</td>", re.I)
_FACT_RE = re.compile(r"<ix:nonFraction\b([^>]*)>(.*?)</ix:nonFraction>", re.S | re.I)
_ATTR_RE = re.compile(r"([\w:.-]+)\s*=\s*\"([^\"]*)\"")
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class Fact:
    name: str
    context: str
    value: Decimal  # 千元（貨幣）或原值（每股盈餘等）
    unit: str


def _parse_fact(attr_text: str, inner: str) -> Optional[Fact]:
    attrs = dict(_ATTR_RE.findall(attr_text))
    raw = _TAG_RE.sub("", inner).strip().replace(",", "")
    if raw in ("", "-"):
        raw = "0"
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if attrs.get("sign") == "-":
        value = -value
    unit = attrs.get("unitRef", "")
    scale = int(attrs.get("scale", "0") or 0)
    if unit.upper() == "TWD":
        # 換算為千元：顯示值 × 10^scale 元 ÷ 1000
        value = value.scaleb(scale) / STATEMENT_AMOUNT_UNIT_TWD
    elif scale:
        value = value.scaleb(scale)
    return Fact(attrs.get("name", ""), attrs.get("contextRef", ""), value, unit)


def parse_ixbrl_facts(html: str) -> Dict[str, Dict[str, Fact]]:
    """回傳 {會計項目代碼: {context: Fact}}；同代碼同 context 取第一個"""
    facts: Dict[str, Dict[str, Fact]] = {}
    for row in _ROW_RE.findall(html):
        code_match = _CODE_RE.search(row)
        if not code_match:
            continue
        code = code_match.group(1).upper()
        bucket = facts.setdefault(code, {})
        for attr_text, inner in _FACT_RE.findall(row):
            fact = _parse_fact(attr_text, inner)
            if fact is None:
                continue
            existing = bucket.get(fact.context)
            if existing is None:
                bucket[fact.context] = fact
            elif existing.value != fact.value:
                logger.warning("conflicting values for %s/%s: %s vs %s",
                               code, fact.context, existing.value, fact.value)
    return facts


def _pick(facts, codes: Iterable[str], context: str) -> Optional[Decimal]:
    total, found = Decimal("0"), False
    for code in codes:
        fact = facts.get(code, {}).get(context)
        if fact is not None:
            total += fact.value
            found = True
    return total if found else None


@dataclass
class ParsedStatement:
    company_id: str
    year: int
    quarter: int
    values: Dict[str, Optional[Decimal]]
    warnings: List[str] = field(default_factory=list)

    @property
    def year_quarter(self) -> str:
        return f"{self.year}Q{self.quarter}"

    @property
    def report_type(self) -> str:
        return "annual" if self.quarter == 4 else "quarterly"

    @property
    def report_date(self) -> date:
        return period_end(self.year, self.quarter)

    def to_row(self) -> Dict[str, object]:
        row: Dict[str, object] = {
            "company_id": self.company_id,
            "year_quarter": self.year_quarter,
            "statement_type": "IS",
            "report_type": self.report_type,
            "report_date": self.report_date,
            "data_source": DATA_SOURCE,
            "data_quality_score": Decimal("1.00") if not self.warnings else Decimal("0.90"),
            "is_audited": self.quarter == 4,  # 年報經查核；Q1–Q3 為核閱
        }
        for column in STATEMENT_COLUMNS:
            row[column] = self.values.get(column)
        return row


def parse_statement(html: str, company_id: str, year: int, quarter: int) -> ParsedStatement:
    """由 iXBRL 頁面解析出 financial_statements 欄位（千元）"""
    year = normalize_year(year)
    facts = parse_ixbrl_facts(html)
    if not facts:
        raise MopsFormatError("no account-coded inline-XBRL rows found")
    at, ytd = instant_context(year, quarter), ytd_context(year, quarter)

    values: Dict[str, Optional[Decimal]] = {}
    for column, codes in BALANCE_SHEET_CODES.items():
        values[column] = _pick(facts, codes, at)
    for column, codes in {**INCOME_STATEMENT_CODES, **EPS_CODES, **CASH_FLOW_CODES}.items():
        values[column] = _pick(facts, codes, ytd)

    missing = [name for name in REQUIRED_FIELDS if values.get(name) is None]
    if missing:
        raise MopsFormatError(
            f"{company_id} {year}Q{quarter}: required items missing {missing} "
            f"(contexts {at}/{ytd}); only general-industry consolidated reports are supported"
        )

    warnings: List[str] = []

    capex_raw = _pick(facts, (CAPEX_CODE,), ytd)
    values["capex"] = -capex_raw if capex_raw is not None else None  # 正數 = 流出
    dep = _pick(facts, (DEPRECIATION_CODE,), ytd)
    amort = _pick(facts, (AMORTISATION_CODE,), ytd)
    values["depreciation_amortization"] = (
        (dep or Decimal("0")) + (amort or Decimal("0")) if dep is not None or amort is not None else None
    )
    dividends = _pick(facts, (DIVIDENDS_PAID_CODE,), ytd)
    values["dividends_paid"] = abs(dividends) if dividends is not None else None

    ocf, capex = values.get("operating_cash_flow"), values.get("capex")
    values["free_cash_flow"] = ocf - capex if ocf is not None and capex is not None else None
    op_income, da = values.get("operating_income"), values.get("depreciation_amortization")
    values["ebitda"] = op_income + da if op_income is not None and da is not None else None

    # fs_gross_profit_check：gross_profit 必須等於 revenue − cost_of_revenue
    revenue, cost = values["revenue"], values["cost_of_revenue"]
    current, non_current, total = (
        values["current_assets"], values["non_current_assets"], values["total_assets"],
    )
    assert revenue is not None and cost is not None  # REQUIRED_FIELDS 已檢查
    assert current is not None and non_current is not None and total is not None
    expected_gp = revenue - cost
    if values.get("gross_profit") is None:
        values["gross_profit"] = expected_gp
    elif values["gross_profit"] != expected_gp:
        warnings.append(
            f"gross profit 5900 ({values['gross_profit']}) != revenue - cost "
            f"({expected_gp}); stored revenue - cost to satisfy fs_gross_profit_check"
        )
        values["gross_profit"] = expected_gp

    if total != current + non_current:
        warnings.append("total_assets != current_assets + non_current_assets")
    tl, eq = values.get("total_liabilities"), values.get("shareholders_equity")
    if tl is not None and eq is not None and tl + eq != total:
        warnings.append("total_liabilities + equity != total_assets")

    for column, value in values.items():
        if value is None:
            continue
        limit = EPS_LIMIT if column in EPS_CODES else DECIMAL_15_2_LIMIT
        if abs(value) >= limit:
            raise MopsFormatError(f"{column}={value} exceeds the column precision")

    return ParsedStatement(str(company_id), year, quarter, values, warnings)


# ----------------------------------------------------------------------
# 寫入資料庫
# ----------------------------------------------------------------------
def _update_sql() -> str:
    assignments = ", ".join(f"{c} = %({c})s" for c in METADATA_COLUMNS + STATEMENT_COLUMNS)
    return (
        f"UPDATE financial_statements SET {assignments}, updated_at = CURRENT_TIMESTAMP "
        "WHERE company_id = %(company_id)s AND year_quarter = %(year_quarter)s "
        "AND statement_type = %(statement_type)s"
    )


def _insert_sql() -> str:
    columns = ("company_id", "year_quarter", "statement_type") + METADATA_COLUMNS + STATEMENT_COLUMNS
    return (
        f"INSERT INTO financial_statements ({', '.join(columns)}) "
        f"VALUES ({', '.join(f'%({c})s' for c in columns)})"
    )


def upsert_statement(conn, row: Dict[str, object]) -> str:
    """
    冪等寫入一筆合併財報列（company_id + year_quarter + statement_type）。

    先 UPDATE，無列時 INSERT；不依賴 ON CONFLICT，舊版本地 schema 缺唯一索引也可用。
    所有對應欄位一律覆寫（缺值寫 NULL），確保整列來自同一來源。
    回傳 "updated" 或 "inserted"。呼叫端負責 commit。
    """
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM companies WHERE company_id = %s", (row["company_id"],))
        if cur.fetchone() is None:
            raise MopsError(
                f"company {row['company_id']} is not in the companies table; add it first"
            )
        cur.execute(_update_sql(), row)
        if cur.rowcount and cur.rowcount > 0:
            return "updated"
        cur.execute(_insert_sql(), row)
        return "inserted"


def import_statement(company_id: str, year: int, quarter: int, *, conn=None,
                     fetch: Optional[Callable[..., str]] = None) -> Tuple[ParsedStatement, Optional[str]]:
    """擷取 → 解析 →（有 conn 時）寫入並 commit"""
    year = normalize_year(year)
    html = (fetch or fetch_ixbrl_html)(company_id, year, quarter)
    parsed = parse_statement(html, company_id, year, quarter)
    action = None
    if conn is not None:
        try:
            action = upsert_statement(conn, parsed.to_row())
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return parsed, action
