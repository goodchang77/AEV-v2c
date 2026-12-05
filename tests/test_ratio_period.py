"""
calculate_and_store_ratios 期別測試
===================================

比率必須寫入「計算所依據的財務報表」的期別，而非寫死的期別。
以假 session 取代資料庫，不需 DB 連線。
"""

import dataclasses
from contextlib import asynccontextmanager

import pytest

from src.services import data_service as ds
from src.services.data_service import FinancialDataService


class _FakeResult:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _FakeSession:
    def __init__(self, existing=None):
        self.existing = existing
        self.statements = []
        self.added = []
        self.committed = False

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _FakeResult(self.existing)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


def _install(monkeypatch, statements, session):
    async def fake_latest(self, company_id):
        return statements

    @asynccontextmanager
    async def fake_session():
        yield session

    monkeypatch.setattr(FinancialDataService, "get_latest_financial_statements", fake_latest)
    monkeypatch.setattr(ds, "get_async_session", fake_session)


def _where_sql(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.asyncio
async def test_new_ratio_row_uses_statement_period(monkeypatch, sample_financial_statements):
    stmts = dataclasses.replace(sample_financial_statements, year_quarter="2026Q2", report_type="quarterly")
    session = _FakeSession(existing=None)
    _install(monkeypatch, stmts, session)

    ok = await FinancialDataService().calculate_and_store_ratios("2330")

    assert ok is True
    assert session.committed
    assert len(session.added) == 1
    assert session.added[0].year_quarter == "2026Q2"
    assert session.added[0].company_id == "2330"
    sql = _where_sql(session.statements[0])
    assert "'2026Q2'" in sql
    assert "2024Q3" not in sql


@pytest.mark.asyncio
async def test_existing_ratio_row_is_looked_up_by_statement_period(monkeypatch, sample_financial_statements):
    stmts = dataclasses.replace(sample_financial_statements, year_quarter="2025Q4", report_type="annual")

    class _Existing:
        year_quarter = "2025Q4"

    existing = _Existing()
    session = _FakeSession(existing=existing)
    _install(monkeypatch, stmts, session)

    ok = await FinancialDataService().calculate_and_store_ratios("2330")

    assert ok is True
    assert session.added == []  # 更新既有記錄，不新增
    assert "'2025Q4'" in _where_sql(session.statements[0])
    assert existing.roe == pytest.approx(
        float(stmts.net_income) / float(stmts.shareholders_equity), abs=1e-4
    )


@pytest.mark.asyncio
async def test_missing_period_does_not_write(monkeypatch, sample_financial_statements):
    session = _FakeSession()
    _install(monkeypatch, sample_financial_statements, session)  # year_quarter is None

    ok = await FinancialDataService().calculate_and_store_ratios("2330")

    assert ok is False
    assert session.statements == []
    assert session.added == []
    assert not session.committed
