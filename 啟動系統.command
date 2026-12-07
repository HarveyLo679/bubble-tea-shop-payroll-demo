#!/bin/bash
# 示範茶飲人事薪資系統 — macOS / Linux 一鍵啟動腳本
# 第一次執行會建立 .venv 並安裝 requirements.txt，接著初始化 SQLite 資料庫並啟動本機伺服器。
# 也可以手動執行：python -m app.seed --employees && python -m app.main
# Windows 請使用 啟動系統.bat
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "第一次啟動，正在安裝所需元件（約需 1~3 分鐘）…"
  python3 -m venv .venv || { echo "找不到 python3，請先安裝 Python 3.11 以上版本"; read -r; exit 1; }
  ./.venv/bin/pip install --quiet --upgrade pip
  ./.venv/bin/pip install --quiet -r requirements.txt || { echo "元件安裝失敗，請確認可以連上網路"; read -r; exit 1; }
  echo "安裝完成。"
fi

if [ ! -f data/erp.db ]; then
  echo "正在建立資料庫並載入級距表與預設設定…"
  if ! ./.venv/bin/python -m app.seed --employees; then
    echo ""
    echo "初始資料載入失敗，系統不會啟動。"
    echo "請確認 seed/data/ 內的級距表 .json 檔案都在。"
    read -r; exit 1
  fi
fi

echo ""
echo "  示範茶飲人事薪資系統啟動中…"
echo "  瀏覽器會自動打開；若沒有，請手動開啟 http://127.0.0.1:8760"
echo "  要關閉系統，直接關掉這個視窗，或按 Control + C。"
echo ""
./.venv/bin/python -m app.main
