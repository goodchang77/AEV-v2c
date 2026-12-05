"""
匯入 MOPS 官方完整合併財報（資產負債表、綜合損益表、現金流量表）
================================================================

用法（於專案根目錄）::

    DATABASE_URL=postgresql://user:pass@host:5432/financial_analysis \\
        python -m scripts.import_mops_statements --company 2330 --year 2026 --quarter 3

    # 民國年亦可：--year 115
    # 只擷取解析、不寫入資料庫：--dry-run

每次執行只對 MOPS 發出一個請求（失敗時指數退避重試），
結果以 statement_type='IS' 的單一合併列冪等 upsert 進 financial_statements。
詳見 src/services/mops_statements.py。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.services.mops_statements import (  # noqa: E402
    MopsError,
    MopsNotFoundError,
    import_statement,
    normalize_year,
)


def _libpq_url(url: str) -> str:
    """postgresql+asyncpg:// 等 SQLAlchemy URL 轉為 psycopg2 可用的 postgresql://"""
    scheme, sep, rest = url.partition("://")
    return f"{scheme.split('+', 1)[0]}{sep}{rest}" if sep else url


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Import full MOPS consolidated statements")
    parser.add_argument("--company", required=True, help="stock code, e.g. 2330")
    parser.add_argument("--year", required=True, type=int, help="Western (2026) or ROC (115) year")
    parser.add_argument("--quarter", required=True, type=int, choices=(1, 2, 3, 4))
    parser.add_argument("--dry-run", action="store_true", help="fetch and parse only; no DB write")
    parser.add_argument("--database-url", default=None, help="defaults to $DATABASE_URL")
    return parser


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    return str(value) if value is not None and not isinstance(value, (int, float, bool, str)) else value


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    year = normalize_year(args.year)

    conn = None
    if not args.dry_run:
        url = args.database_url or os.environ.get("DATABASE_URL")
        if not url:
            print("DATABASE_URL is not set (or pass --dry-run)", file=sys.stderr)
            return 2
        import psycopg2

        conn = psycopg2.connect(_libpq_url(url), connect_timeout=10)

    try:
        parsed, action = import_statement(args.company, year, args.quarter, conn=conn)
    except MopsNotFoundError as exc:
        print(f"{args.company} {year}Q{args.quarter}: {exc}", file=sys.stderr)
        return 3
    except MopsError as exc:
        print(f"{args.company} {year}Q{args.quarter}: import failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()

    row = parsed.to_row()
    print(json.dumps({k: _jsonable(v) for k, v in row.items()}, ensure_ascii=False, indent=1))
    for warning in parsed.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(f"{args.company} {parsed.year_quarter}: {action or 'dry-run (not written)'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
