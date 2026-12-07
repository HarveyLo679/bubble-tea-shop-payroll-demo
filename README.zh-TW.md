# 示範茶飲人事薪資系統

[English](README.md)

這是為一間飲料店建置的單機網頁系統。它從 POS 打卡紀錄和班表算出出勤與加班，再算出勞保、健保、勞退，最後產出每月薪資。

> 本 repo 中的店家、員工與品牌資料全部是示範資料（品牌：「示範茶飲」）。

![薪資清冊](docs/screenshots/payroll.png)

**流程**：打卡與班表 → 出勤核算 → 月結薪資

## 作者貢獻與 AI 協作

- **作者**：羅家濠 Harvey Lo（[HarveyLo679](https://github.com/HarveyLo679)）。
- **開發方式**：AI 協作開發。程式碼由 AI 程式碼代理在作者指示下撰寫。
- **作者負責**：依原有的薪資活頁簿和計薪規則訂出需求、檢查計算結果，並決定要採用哪些變更。
- **測試基準**：測試的預期值來自原活頁簿已算好的數字，以及勞保局、健保署、勞動部公告的算式（見 `tests/`）。

## 背景與動機

這套系統是為一間飲料店建置的，目的是簡化每個月計算薪水的流程。店裡原本用 Excel 活頁簿算薪資，靠跨工作表查詢串起來；系統把同樣的參考資料（勞健保級距表、假別、獎金級距、薪資基礎）移到本機的 SQLite，每個月再從打卡、排班、請假和加減項重新計算。許多計算細項依這間店的規則設計，因此不是適用所有店家的通用薪資系統。這套系統目前由店家實際用於每月薪資計算。

`seed/extract.py` 會從原始活頁簿抽出參考表，存成 `seed/data/` 底下的 JSON。
各表之間用員工編號關聯，不用姓名。資料只存在本機，伺服器只監聽 `127.0.0.1`。

## 功能

- **員工**：分成正職（月薪）和計時人員，可以登錄健保眷屬、特休額度和薪資異動紀錄。另有班表暱稱，用來對應匯入的班表。
- **月結期間**：先建立期間，再匯入 POS 打卡 CSV（UTF-8 或 Big5）。發薪後可以鎖定期間。
- **排班表**：一張「員工 × 日期」的網格，可以點選或拖曳排班。班別可以自訂，班表能用 Excel 匯入和匯出。每一格會記錄它是匯入的還是手動排的。
- **出勤與加班**：系統依打卡和班表重新核算出勤，支援這些規則：
  - 計薪單位可以調整。
  - 遲到超過門檻才扣薪。
  - 收店班有下班寬限。
  - 兩頭班分兩段計算。
  - 休息時間另有計算規則。
  - 不打休息卡的人可以設成每分鐘計薪。

  手動改過的欄位在重新核算時會保留，每一列也都能還原。
- **日別**：分成平日、休息日、例假日、國定假日、颱風假和店休。休息日和例假日只能在「假日認定」裡指定，系統不會依週末自動推定。
- **請假、里程、加減項**：包括請假扣薪、法定特休、里程和其他加項或扣項。
- **獎金**：依考核評分和設定的獎金級距計算。
- **勞健保與勞退**：涵蓋勞保普通事故、就保、職災保險、健保、勞退和工資墊償。投保天數用 30 天制計算，各分項分別四捨五入，也支援輕度身心障礙保費補助。
- **二代健保補充保費**：系統會提供預估值，實際金額要手動填寫。
- **薪資產出**：包括薪資清冊、薪資單、轉帳表和保險明細。員工資料在上次試算之後改過的話，清冊會標出需要重算的那幾列。
- **Excel 匯出**：可以匯出薪資清冊、轉帳表、勞健保勞退明細、出勤加班核算，以及給會計師的年度活頁簿。
- **設定**：包括年度費率與級距表、假別、獎金規則、薪資基礎、出勤政策、假日認定和備份。新年度可以先複製上一年，再貼上新的級距表。

## 技術棧

| 層 | 技術 |
|---|---|
| 語言 | Python 3.11+ |
| Web | FastAPI、Uvicorn、Jinja2 模板、python-multipart |
| Session | Starlette `SessionMiddleware`（itsdangerous），用來顯示提示訊息 |
| 資料 | SQLAlchemy 2、SQLite（WAL 模式） |
| Excel | openpyxl |
| 前端 | 伺服器端渲染 HTML，搭配原生 JavaScript 與 CSS |
| 測試 | pytest |

## 架構

```mermaid
flowchart LR
    B[瀏覽器] --> R["FastAPI routers<br/>core / people / month / payroll"]
    R --> S["services<br/>attendance · shifts · leave · insurance<br/>bonus · payroll · policy · excel_export"]
    S --> M[SQLAlchemy models]
    M --> D[(SQLite<br/>data/erp.db)]
    J["seed/data/*.json<br/>級距表 · 假別 · 獎金規則"] --> SD[app.seed] --> D
    X[原始活頁簿 .xlsx] --> E[seed/extract.py] --> J
```

- **計算邏輯都放在 `app/services/`**。routers 只處理表單、轉址和模板。保費只在 `insurance.py` 這一個地方計算。
- **金額用 `Decimal` 搭配 `ROUND_HALF_UP` 計算**，因為 Python 內建的 `round` 是銀行家捨入。加班倍率依日別查表。
- **出勤是推導出來的資料**。依打卡和班表重新核算時，手動改過的欄位會保留。
- **薪資清冊是試算當下的快照**。已經試算過的薪資，不會因為之後改了員工設定就自己改變。`stale_check` 會列出需要重新試算的列。
- **費率與級距依年度分開**。建立新期間時，系統會選該年度的費率；那年還沒建立的話，就先沿用最近一年並顯示提醒。
- **個資不進版本控制**。`.gitignore` 排除了 `data/`、`seed/data/employees.json`、活頁簿和打卡 CSV。備份用 sqlite3 的 backup API，所以還留在 WAL 裡的異動也會一起備份。

## 如何執行

需要 Python 3.11 以上。

請用全新的專案副本試跑。啟動前可先將示範員工名冊複製為初始資料：

```bash
cp seed/data/employees.example.json seed/data/employees.json
```

**啟動腳本**：macOS 執行 `啟動系統.command`，Windows 執行 `啟動系統.bat`。第一次執行會建立 `.venv` 並安裝 `requirements.txt`；`data/erp.db` 不存在時會載入初始資料，然後打開瀏覽器到 <http://127.0.0.1:8760>。

**手動啟動**：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.seed --employees && python -m app.main
```

### 啟動十人薪資示範

安裝相依套件後執行：

```bash
python -m app.demo
```

開啟 <http://127.0.0.1:8761>。系統會在臨時資料庫建立 2026 年 11 月的月結，包含 4 位正職和 6 位計時員工，以及兩頭班、加班、請假、獎金與薪資加減項。從「月結與薪資」可查看出勤、薪資清冊和 Excel 匯出。關閉示範後會清除臨時資料庫。

想自己操作匯入，可在全新副本依上方步驟載入[示範員工](seed/data/employees.example.json)，建立 **2026 年 11 月**期間，再匯入[示範班表](seed/demo/shifts-2026-11.csv)和[示範打卡 CSV](seed/demo/punches-2026-11.csv)。按「重新試算薪資清冊」即可看到結果。

### 執行測試

測試使用暫存資料庫。計薪流程測試會自行建立合成打卡與出勤資料。

```bash
python -m pytest tests -q
```

## 截圖

以下截圖使用同一組 2026 年 11 月的十人示範資料。

| | |
|---|---|
| ![首頁總覽](docs/screenshots/dashboard.png) | ![月結頁](docs/screenshots/period.png) |
| 首頁總覽：在職人數、當月薪資合計、作業流程 | 月結頁 |
| ![出勤加班核算表](docs/screenshots/attendance.png) | ![勞保明細](docs/screenshots/insurance.png) |
| 出勤・加班核算表 | 勞保／職災保險明細 |
