# 手動檢查腳本

早期開發時放在根目錄的探索／驗證腳本（TWSE、Yahoo Finance、PDF 擷取、元大 0050 等）。

- **不在 CI 內執行**，多數需要網路、外部 API 金鑰或本機資料庫。
- 正式自動化測試在 [`tests/`](../../tests/)，以 `python -m pytest tests/` 執行。
- 請在 repo 根目錄執行，例如 `python scripts/manual_checks/test_yahoo_finance.py`；腳本會自行把專案根目錄加入 `sys.path`。
