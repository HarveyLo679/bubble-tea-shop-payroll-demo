@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 示範茶飲人事薪資系統

rem 示範茶飲人事薪資系統 — Windows 一鍵啟動腳本
rem 第一次執行會建立 .venv、安裝 requirements.txt、初始化 SQLite 資料庫，再啟動本機伺服器。

rem ── 找 Python ────────────────────────────────────────────────
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
  where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo.
  echo   找不到 Python，請先安裝。
  echo.
  echo   1. 打開 https://www.python.org/downloads/windows/
  echo   2. 下載 Python 3.11 以上的 Windows installer
  echo   3. 安裝時務必勾選 "Add python.exe to PATH"
  echo   4. 裝完後重新雙擊這個檔案
  echo.
  pause
  exit /b 1
)

rem ── 第一次啟動：建立虛擬環境並安裝元件 ──────────────────────
if not exist ".venv\Scripts\python.exe" (
  echo.
  echo   第一次啟動，正在安裝所需元件，約需 1~3 分鐘，請稍候...
  echo.
  %PY% -m venv .venv
  if errorlevel 1 (
    echo   建立虛擬環境失敗，請確認 Python 安裝完整。
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
  ".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
  if errorlevel 1 (
    echo   元件安裝失敗，請確認可以連上網路。
    pause
    exit /b 1
  )
  echo   安裝完成。
)

rem ── 資料庫不存在就載入初始資料 ──────────────────────────────
if not exist "data\erp.db" (
  echo   正在建立資料庫並載入級距表與預設設定...
  ".venv\Scripts\python.exe" -m app.seed --employees
)

echo.
echo   示範茶飲人事薪資系統啟動中...
echo   瀏覽器會自動打開；若沒有，請手動開啟 http://127.0.0.1:8760
echo   要關閉系統，直接關掉這個視窗，或按 Ctrl + C。
echo.
".venv\Scripts\python.exe" -m app.main

echo.
echo   系統已關閉。
pause
