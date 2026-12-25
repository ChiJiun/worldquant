# WorldQuant BRAIN API Simulator

這個專案先砍到最小目標：穩定 WorldQuant BRAIN API simulate，並用 deterministic artifacts 支援研究員式 alpha loop。

目前不做 GA、不做自動 template promotion、不做多 agent workflow。LLM 的定位是替代人類研究員的研究行為：管理 family、假設、一次一個變因、結果反思與 validation decision；BRAIN simulation 和市場驗證仍由外部系統負責。

## 核心流程

```text
LLM researcher
  -> read research/state + research/logs + outputs
  -> design exactly one candidate in data/candidates.jsonl
  -> python -m app simulate --limit 1 --current-run
  -> BRAIN API submit / poll / result parsing
  -> outputs/current_run + cumulative outputs/*.jsonl
  -> research/state + research/logs
  -> LLM reflects and decides stop / continue / validate / select
```

## Workflow 總覽

這個 repo 把研究判斷和 deterministic IO 分開：

- LLM agent（Claude Code 或 Codex）負責：找市場機制、建立假說、設計一條 alpha、一次只改一個變因、讀結果、歸因 bottleneck、更新下一步。
- Python 程式負責：讀 candidate、登入 BRAIN、送 simulate、poll、抓 result、解析 metrics、寫 artifacts。
- `research/` 負責保存本機研究狀態；GitHub 只追蹤說明、schema、failure taxonomy，不追蹤實驗流水帳和 alpha 狀態。
- `outputs/` 是程式輸出，不手寫；`data/` 是人工或 LLM 準備輸入的地方。

一輪標準流程：

1. 讀 `research/state/family_memory.json`、`research/logs/*`、`outputs/simulate_results.jsonl`。
2. 在 `data/candidates.jsonl` 放入一條 candidate。
3. 執行 `python -m app simulate --limit 1 --current-run`。
4. 程式寫入 `outputs/current_run/`、`outputs/simulate_results.jsonl` 或 `outputs/simulate_errors.jsonl`。
5. recorder 更新 `research/state/family_memory.json`、`research/logs/experiment_decisions.jsonl`、`passed_alphas.csv` 或 `failed_alphas.csv`。
6. 若 candidate 接近提交門檻，先跑 validation；若有多個可用 alpha，再跑 selection 做低相關性篩選。
7. 若要用平台真實相關性而不是表達式結構代理，先跑 `python -m app fetch-correlations` 把 BRAIN self/prod correlation 快取到 `research/state/alpha_correlations.json`。
8. selection 會先在同一變體/同收益來源 cluster 中選 best（BRAIN self-correlation >= 0.7 或結構相似度 >= 0.85 任一成立就視為同 cluster），再排除與已提交 alpha 高相關的 alpha（同樣兩個訊號取聯集），最後才寫入 `outputs/submit_queue.csv`。
9. 完整流程收尾時可執行 `select-alphas --finalize-run --clear-candidates`：寫入可接續的 final state，並清空下一輪輸入 `data/candidates.jsonl`。

## 目錄

```text
app/
```

Python 程式。現在只保留：

- `config.py`: 讀 `.env` 與 simulation settings。
- `api/clients.py`: WorldQuant login / simulate / poll / result client。
- `simulator.py`: 讀候選、跑 simulate、寫 JSONL artifacts。
- `research.py`: 更新 family memory、passed/failed logs、decision log。
- `validation.py`: 從 research memory 產生 validation report；`--refresh` 會重抓 BRAIN 結果與 self-correlation。
- `attribution.py`: parent-vs-child / family best / global best 的指標歸因。
- `selection.py`: 對 passed alphas 做 fingerprint、相關性 clustering、submit queue。
- `correlations.py`: 解析 BRAIN self/prod correlation 回應、維護 `research/state/alpha_correlations.json` 快取。
- `research_paths.py`: 集中定義 `research/` 新 layout，並保留舊路徑 fallback。
- `ga.py`: 模板基因演算法（`ga-run`），一次 simulate 一條，結果寫在 `research/ga/`。
- `sim_lock.py`: 跨程序的 simulate 鎖，讓 `ga-run` 與研究員的 `simulate` 不會同時送出。
- `cli.py`: CLI entry point。

```text
data/
```

人工與 LLM 都可以寫入的輸入區。主要檔案：

- `data/candidates.jsonl`: 一行一條 candidate，JSONL 格式。

每行格式：

```json
{"candidate_id":"A_manual_001","family":"api_smoke","expression":"rank(close)","notes":"manual test"}
```

```text
outputs/
```

程式輸出區。主要檔案：

- `outputs/runs/<run_id>/input.jsonl`: 該次執行的輸入快照。
- `outputs/runs/<run_id>/results.jsonl`: 該次成功結果。
- `outputs/runs/<run_id>/errors.jsonl`: 該次錯誤。
- `outputs/runs/<run_id>/summary.json`: 該次摘要。
- `outputs/simulate_results.jsonl`: 跨 run 累積成功結果。
- `outputs/simulate_errors.jsonl`: 跨 run 累積錯誤。
- `outputs/final_alpha_recommendations.md`: selection gate 後的人類閱讀版最終建議報告。
- `outputs/final_alpha_recommendations.example.md`: 可推上 GitHub 的 sanitized 報告範例。

```text
research/
```

研究員 layer 的狀態與記憶。GitHub 只保留說明、分類與 schema/example；實際實驗狀態預設寫到 ignored 子目錄，避免把本機 alpha、portfolio、validation 記錄推上遠端。

- `research/failure_taxonomy.json`: 標準 failure labels。
- `research/README.md`: research artifact 管理規則。
- `research/schema/`: artifact 欄位與 layout 文件。
- `research/examples/`: 可公開的小型 sanitized 範例。
- `research/state/family_memory.json`: family -> variants -> best candidate -> failure modes -> reusable lessons。
- `research/state/best_alphas.txt`: global best 與每個 family best 的短摘要。
- `research/state/portfolio.json`: 本機最佳因子/portfolio 狀態。
- `research/state/alpha_correlations.json`: `fetch-correlations` 快取的 BRAIN self/prod correlation，`select-alphas` 優先使用。
- `research/logs/experiment_decisions.jsonl`: 每條結果的 bottleneck、decision、next action。
- `research/logs/passed_alphas.csv`: 進入 validation 的候選。
- `research/logs/failed_alphas.csv`: 未通過或平台錯誤的候選。
- `research/logs/validation_reports.*`: validation report，只有指定 `--write-artifact` 時才寫入。
- `research/submissions/submitted_alphas.csv`: 本機提交追蹤。
- `research/notes/hypotheses.md`: working notes；要公開時請整理到 `docs/` 或 `research/examples/`。
- `research/ga/`: `ga-run` 的模板（`templates/`）、每個 run 的 `config.json`、`generation-<g>.json`、`results.jsonl`、`state.json`，以及暫停用的 `STOP`。

```text
config/
```

保留 BRAIN fields/operators catalog（`fields.json`），以及 `ga-run` 的範例模板 `ga_template.example.json`。

```text
docs/
```

研究員 layer 的文件，程式不讀：

- `docs/researcher-workflow.md`: 研究員 layer 的設計規格（modes、policies、integration boundary）。
- `docs/research-policy.md`: 兩個 agent skill 共用的 policy、failure taxonomy、reflection JSON。
- `docs/researcher-prompt.md`: 給 LLM 的完整研究員 prompt。

```text
.claude/skills/   .codex/skills/   CLAUDE.md
```

agent 整合：

- `.claude/skills/worldquant-researcher-workflow/SKILL.md`: Claude Code 的研究 workflow skill，用 `/worldquant-researcher-workflow [mode]` 叫用。
- `.codex/skills/worldquant-researcher-workflow/SKILL.md`: Codex 版，用 `$worldquant-researcher-workflow [mode]` 叫用。兩份流程要同步，共用的 policy 放在 `docs/research-policy.md`。
- `CLAUDE.md`: 給 Claude Code 的專案說明：安全規則（`.env` 帳密、測試不打 live API）、常用指令、結構摘要、改程式時要同步的文件。

```text
deploy/vm/
```

Linux VM 上無人值守執行研究循環用的檔案：

- `deploy/vm/run_research_round.sh`: 跑一輪研究（headless Claude Code 執行 skill 一次），給 cron + `flock` 呼叫。
- `deploy/vm/tool_guard.py`: runner 掛上的 PreToolUse hook，逐一檢查 Claude 的工具呼叫，不在白名單內的一律擋下。
- `deploy/vm/README.md`: 安裝、排程、暫停、設定與限制範圍說明。

```text
logs/
```

程式 log。`logs/agent/` 是 `deploy/vm/run_research_round.sh` 的每輪輸出（`round-*.json`、`.guard.log`）、自我檢測輸出（`selftest-*`）、`runner.log`、`STOP`、失敗計數與 `guard-verified-<版本>`。

## 設定

建立本機 `.env`：

```powershell
Copy-Item .env.example .env
```

先用 mock 跑通本機流程。`.env` 保持預設的 `WQ_DRY_RUN=true` 即可。dry-run 下 `simulate` 預設會被擋（exit code 2），要加 `--allow-mock` 才會跑；放行後寫進 `research/` 的列會在 `source` 欄標成 `mock`，`select-alphas` 會跳過它們。即使如此，smoke run 還是不要對真實研究資料跑：用單次 shell 環境變數把路徑指到暫存目錄（shell 變數會覆蓋 `.env` 的值，而且不會留在 `.env` 裡影響之後的 live run）：

```powershell
$env:WQ_DRY_RUN = "true"
$env:WQ_RESEARCH_DIR = "C:\tmp\wq-smoke\research"
$env:WQ_OUTPUT_DIR = "C:\tmp\wq-smoke\outputs"
$env:WQ_CANDIDATE_FILE = "C:\tmp\wq-smoke\candidates.jsonl"
$env:WQ_LOG_DIR = "C:\tmp\wq-smoke\logs"
C:\Users\USER\anaconda3\python.exe -m app init-data
C:\Users\USER\anaconda3\python.exe -m app simulate --allow-mock --limit 1 --current-run
```

跑完後開新的 shell，或用 `Remove-Item Env:WQ_RESEARCH_DIR` 等指令清掉這些變數。

要打 live API 時：

```env
WQ_DRY_RUN=false
WQ_CLIENT_MODE=requests
WQ_AUTH_MODE=auto
WQ_REQUEST_TIMEOUT_SECONDS=60
WQ_MAX_POLL_ATTEMPTS=120
WQ_POLL_INTERVAL_SECONDS=5.0
```

`WQ_REQUEST_TIMEOUT_SECONDS` 是單次 HTTP request timeout。
`WQ_MAX_POLL_ATTEMPTS * WQ_POLL_INTERVAL_SECONDS` 是每條 simulation 最多等待時間。

## 命令

初始化可編輯資料檔：

```powershell
C:\Users\USER\anaconda3\python.exe -m app init-data
```

只初始化 researcher artifacts：

```powershell
C:\Users\USER\anaconda3\python.exe -m app init-research
```

查看或指定 research mode：

```powershell
C:\Users\USER\anaconda3\python.exe -m app research --mode pass-alpha-improvement
```

可用模式：

- `auto`
- `pass-alpha-search`
- `pass-alpha-improvement`

啟動研究 workflow。Claude Code：

```text
/worldquant-researcher-workflow
/worldquant-researcher-workflow pass-alpha-search
/worldquant-researcher-workflow pass-alpha-improvement
```

Codex 用同樣的 mode，只是前綴換成 `$`：

```text
$worldquant-researcher-workflow pass-alpha-improvement
```

這個入口會讀 `research/state/family_memory.json` 自動判斷目前在哪個 loop，或依你指定的 mode 強制進入：

- `pass_alpha_search_loop`
- `pass_alpha_improvement_loop`

目前這兩個 loop 不是獨立 CLI，而是同一個 research workflow 的兩個狀態。
Python 負責 simulate / validation / attribution / artifact IO，agent 負責研究判斷。

優先使用 skill 命令直接選 loop；`python -m app research --mode ...` 只算 debug / 狀態檢查入口。所有 mode 的意義見下方「Workflow 呼叫」。

## Workflow 呼叫

主要入口是 skill 指令，不是 Python CLI。Claude Code：

```text
/worldquant-researcher-workflow
```

Codex：

```text
$worldquant-researcher-workflow
```

這會讓 agent 依 `research/state/family_memory.json` 自動決定目前該進哪個 loop。兩個 skill 的步驟相同（`.claude/skills/` 與 `.codex/skills/`），共用 `docs/research-policy.md`。

如果你想手動指定流程，可以直接帶 mode（兩邊都一樣，只差前綴）：

```text
/worldquant-researcher-workflow pass-alpha-search
/worldquant-researcher-workflow pass-alpha-improvement
/worldquant-researcher-workflow literature-scout
/worldquant-researcher-workflow hypothesis-builder
/worldquant-researcher-workflow alpha-designer
/worldquant-researcher-workflow result-reflector
/worldquant-researcher-workflow template-governor
```

對應意義：

- `pass-alpha-search`: 找新的 family / hypothesis，直到找到第一個可 pass 的 alpha。
- `pass-alpha-improvement`: 針對既有 pass alpha 做單變因改善，直到沒有明顯改善空間。
- `literature-scout`: 讀文獻找市場機制，不先寫公式。
- `hypothesis-builder`: 把市場機制整理成可驗證假說。
- `alpha-designer`: 產生一條具體 alpha。
- `result-reflector`: 讀最新結果，判斷下一步。
- `template-governor`: 把穩定 family 整理成 template。

如果你只是想看目前狀態，不是要真正跑 workflow，可以用：

```powershell
C:\Users\USER\anaconda3\python.exe -m app research --mode auto
```

這個指令只會回報狀態，不是主工作流入口。

研究員每輪開頭讀的精簡摘要（只讀、不打 API）：

```powershell
C:\Users\USER\anaconda3\python.exe -m app research-brief
C:\Users\USER\anaconda3\python.exe -m app research-brief --top 20 --recent 5
```

輸出一份有上限的 compact JSON（單行、key 排序），取代整份讀 `family_memory.json` 與 `experiment_decisions.jsonl`（研究跑久了會到 MB 等級）：

- 整份輸出不超過 20,000 字元（`MAX_BRIEF_CHARS`）。Claude Code 預設會把超過約 30,000 字元的 Bash 輸出存成 repo 外的檔案、只給模型預覽（[官方文件](https://code.claude.com/docs/en/tools-reference.md)），VM 守門員不讓研究員讀那個檔案，所以太長的 brief 等於沒讀到。超過時依序裁切（`fit_brief`，順序在 `TRIM_STEPS`）：
  1. 拿掉 `recent_families` 的 expression。
  2. 從各清單的尾端刪（每次刪掉剛好夠補足超出字數的最少筆數）：`recent_families`（留 20）、`research_notes.newest`（留 10）、`stopped_families`（留 10）、`ga.runs`（留 3）、`research_gate.invalid_fields` / `invalid_operators`（各留 30，守門本身仍檢查全部名稱）、`recent_lessons`、`recent_decisions`（各留 5）、`saturated_families`、`top_families`（各留 3）、`recent_families`（留 5）。尾端是 `recent_*`、筆記與 GA run 最舊的、`top` / `stopped` / `saturated` 排名最後的、黑名單字母序最後的。
  3. 還是太長才把超過 300 字元的字串值（不只 expression、lesson，也包括 family、candidate_id、result_id、筆記檔名等；dict 的 key 不縮）縮短並標 `...[truncated N chars]`；縮短後不會比原本短的不縮。所以只要刪整筆就夠，研究員可能照抄的 expression 都是完整的。
  4. 還是太長時 `over_budget` 是 true、CLI 會在 stderr 警告，並照同樣順序繼續刪，這次可以低於最少保留數、刪到空，放得下就停（所以不一定每段都清空，排在前面的段落會先被刪光）。
  5. 再不夠就只留 `generated_at`、`family_count`、`status_counts` 與兩個 count；`status_counts` 太大（狀態名稱是 key 不會被縮短、種類也沒上限）就換成 `{"distinct_statuses": N}`；最後的保底是整份清空，只剩 `_truncated`。

  所以不論資料內容，輸出一定不超過 20,000 字元。刪了什麼記在 `_truncated`（底線開頭，排序後在輸出最前面）；沒超過時不會有這個欄位。

- `global_best`、`top_families`：依 live best fitness 排序的前 `--top` 個 family（預設 10），含狀態、前三個 failure mode、best candidate 與最新 lesson；best 是 mock 的 family 排在沒有結果的那一組，並標 `source: mock`。
- `saturated_families`：有已送出 alpha，或有已通過 alpha 的 BRAIN self-correlation 快取 >= 0.7（與 `select-alphas` 同一門檻）的 family，列前 `--top` 個並給總數 `saturated_family_count`。`submitted_alphas.csv` 沒有 `family` 欄時，先用 alpha id 對 `passed_alphas.csv` 與 family memory 的 live candidates（best 與 recent），對不到再用去掉所有空白的 expression 比對；對到多個 family 時每個都算一次，都對不到就歸在 `submitted`。`passed_alphas.csv` 的 `source=mock` 列與 family memory 的 mock candidate 不算。
- `stopped_families`：依 `tested_variants` 由多到少最多列 50 個，總數在 `stopped_family_count`。
- `recent_families`：最近有 live 決策紀錄的 50 個 family，由新到舊，不論狀態：輪數、錯誤數、最後的 decision，以及 fitness 最高那條的 expression（超過 300 字元截斷）與 Sharpe / fitness / turnover，以及 `budget_left`（這個 family 在研究守門下還能 simulate 幾次）。recorder 要連續 5 輪沒改善才把 family 標成 `stopped`，研究員提早放棄的 family 不會出現在 `stopped_families`，靠這份清單避免換個名字重開同一個想法。
- `research_notes`：`research/notes/` 裡最新 50 個 `.md` 的檔名（依修改時間由新到舊）與總數 `count`。
- `research_gate`：`simulate` 研究守門的上限與黑名單：`family_simulation_budget`（8）、`root_min_abs_sharpe`（0.5）、假設筆記的路徑格式，以及 BRAIN 已拒收的 `invalid_fields` / `invalid_operators`（從 `experiment_decisions.jsonl` 與 `failed_alphas.csv` 的錯誤訊息整理，規則見下方 simulate 段）。
- `recent_decisions`、`recent_lessons`：最新 `--recent` 筆（預設 10），兩者都由新到舊；`experiment_decisions.jsonl` 裡不是 JSON 物件的行略過並計入 `decisions_skipped_lines`；`vs_parent` 是 `latest_vs_parent` 的 `verdict`，沒有比較時是它的 `status`（例如 `no_parent_recorded`）。
- 大小上限：`--top`、`--recent` 只接受 1–100；expression 與 lesson 文字超過 2000 字元會截斷並標 `...[truncated N chars]`。研究員把飽和與 stopped 的 family 當成不再盲目微調的範圍（相當於禁區）。
- `correlation_cache`：快取狀態（`ok` / `missing` / `corrupt` / `stale_version`）與筆數；不是 `ok` 時飽和判斷只看已送出的 alpha。

檢查設定，不印出帳密：

```powershell
C:\Users\USER\anaconda3\python.exe -m app settings
```

檢查登入：

```powershell
C:\Users\USER\anaconda3\python.exe -m app login-check
```

跑 `data/candidates.jsonl`：

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate
```

研究 workflow 建議用固定輸出目錄，避免每輪新增 `outputs/runs/<run_id>/`：

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate --limit 1 --current-run
```

只跑一條 expression：

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate --expression "rank(close)" --family api_smoke
```

限制本次最多跑一條：

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate --limit 1
```

在 `WQ_DRY_RUN=true` 或 `WQ_CLIENT_MODE=mock` 下，`simulate` 會直接報錯（exit code 2）而不會送出 mock 結果，避免把合成數據寫進真實研究日誌。只有為了跑通流程時加 `--allow-mock`：此時 recorder 會在 `research/logs/experiment_decisions.jsonl` 與 `passed_alphas.csv` / `failed_alphas.csv` 的 `source` 欄標 `mock`（真實結果是 `live`），`outputs/current_run/summary.json` 也會帶 `source`，而 `select-alphas` 會跳過 `source=mock` 的列。舊的 CSV 沒有 `source` 欄，第一次 append 時會補上欄位（先寫到同目錄的暫存檔再整個換掉並保留原檔權限，中途中斷不會留下半檔），舊列留空並視為 live；Excel 另存時加在檔頭的 UTF-8 BOM 會被忽略（`passed_alphas.csv` / `failed_alphas.csv` / `submitted_alphas.csv` 的讀取端一律用 `utf-8-sig`），升級重寫後就不再有 BOM。CSV 的 header 若含程式不認識的欄位、或有重複的欄名，則不升級、照既有 header append，新列裡對不上的欄（含 `source`）會被丟掉並印一行 WARNING 到 stderr。

研究守門（`app/research_gate.py`）：`simulate` 送出前先檢查這次要送的每條候選（有 `--limit` 時只檢查前 N 條），任一條不符合就印 `error: research gate: ...` 並以 exit code 1 結束，整批都不送、不寫任何 artifact：

- expression 用到 BRAIN 已拒收的欄位或 operator：從 `research/logs/experiment_decisions.jsonl` 與 `research/logs/failed_alphas.csv` 非 mock 錯誤列的訊息擷取（`unknown variable "X"`、`Invalid data field X`、`inaccessible or unknown operator "Y"`），比對時以完整識別字為單位（`eps` 不會擋到 `est_eps`）。某個名稱只要出現在任何一條跑出 Sharpe / fitness 的非 mock 列的 expression 裡，就不列入黑名單（舊的拒收可能來自當時的設定或權限），所以用過可以的欄位不會被永久擋下。歷史紀錄直接算數，不需要另外的狀態檔。
- family 已用掉 8 次 live simulate（`FAMILY_SIMULATION_BUDGET`；同一批裡的候選一起累計）。只算 BRAIN 真的跑出結果或拒收的列：有 Sharpe / fitness、`error_type` 是 `SimulationRejected`，或錯誤訊息是 `Simulation failed with status=error|fail|failed`、`Simulation submit failed: status=400|422`；登入失敗、401 / 403 / 429、連線錯誤、5xx、取消、poll 逾時沒有對這個想法給出判斷，不算，所以 BRAIN 或網路中斷不會耗掉 family 的次數。
- family 第一條有指標的結果 |Sharpe| < 0.5（`ROOT_MIN_ABS_SHARPE`）：想法本身沒有訊號，不准靠調參救回來。用絕對值，所以方向反了的強訊號（例如 Sharpe -0.9）可以改號後繼續。
- 新 family（還沒有任何算進次數的紀錄）沒有 `research/notes/<family>_hypothesis.md`，或筆記裡沒有寫到 mechanism、proxy、direction 三個詞；family 名稱只能用英數字、`_`、`-`（和守門員允許的筆記檔名一致）。
- `ts_*` operator 的 lookback 窗口（第二個位置參數，多輸入的 `ts_corr` / `ts_covariance` / `ts_regression` 等是第三個、`ts_triple_corr` 是第四個，例如 `ts_rank(x, 20)`、`ts_corr(x, y, 20)`、`ts_regression(y, x, 20, 0, 2)` 的 20；keyword 參數不算位置參數，`20.0` 視為 20；那一格是變數或運算式時不檢查，`ts_target_tvr_*` 不檢查）不在 `config/fields.json` 的 `windows`（5、20、60、120、252）裡；1 一律允許（例如 `ts_delta(close, 1)`），`ts_decay_linear` 另外可用 `decays`。檔案不存在或讀不了時只關掉窗口檢查。

`source=mock` 的列不算進次數與 root 判斷。手動測試時加 `--skip-research-gate` 可以略過全部檢查（例如 `--expression` 預設的 family `manual` 沒有假設筆記）；VM 守門員不放行這個選項，無人值守的研究員無法略過。

限制：
- 守門員在放行 `simulate` 時就用掉了該輪唯一一次的額度，所以研究守門拒絕後，研究員同一輪不能修改後重送，要等下一輪；拒絕原因只出現在指令輸出，不寫進任何 artifact。
- 次數與 root 是用 family 名稱計算的，換一個名稱並寫好假設筆記就會重新拿到 8 次，這只靠 skill 規定約束。
- 黑名單不分 region、delay 或帳號權限。從沒成功過的名稱會一直被擋；確定可以用時，人工用 `--skip-research-gate` 跑成功一次就會解除。

穩健性檢查：把一條已記錄的 alpha 換 universe 重跑一次、再設 BRAIN 的 `testPeriod` 單獨看最近兩年重跑一次，會打 live BRAIN API（2 次 simulate）：

```powershell
C:\Users\USER\anaconda3\python.exe -m app robustness-check --candidate-id EPS_PRICE_YIELD_004
```

- 從 `experiment_decisions.jsonl` 找這個 candidate 最新一筆有 Sharpe 的 live 列（同名 candidate 有多條時用 `--result-id` 指定），基準設定用 BRAIN 對原結果回報的設定（`metrics.raw.settings`，`simulate` 時的 CLI 覆寫也包含在內），沒有這個欄位時用 candidate metadata 的 `simulation_settings` 加上目前設定（報告的 `base_settings_from` 是 `brain_result` 或 `candidate_metadata`）；再分別改成另一個 universe（原本 TOP1000 就改 TOP3000，否則改 TOP1000），以及加上 `testPeriod=P2Y`（`RECENT_TEST_PERIOD`；BRAIN 會把最後兩年另外算成結果裡的 `test` 區塊，in-sample 指標不變，這個變體用 `test` 區塊的 Sharpe 判斷，報告記 `period_start`）。
- 最近兩年不是真正的樣本外：alpha 是看完整期間選出來的；但 Sharpe 主要來自早期年份、最近明顯變差的訊號會在這裡被擋。用兩年、門檻 50%，是因為只用一年估的 Sharpe 標準誤約 1，70% 門檻會誤擋很多沒有變差的 alpha。原本的第二個變體是換中性化，但研究員的 expression 多半已經用 `group_neutralize` 在 industry / subindustry 內中性化，設定層換成 SECTOR 結果完全相同，等於沒測，所以改掉了。這個變更前寫入的舊報告仍是換中性化的版本，`select-alphas` 照樣採用它們的 `pass` / `fail`。
- universe 變體的 Sharpe 至少保有原本的 70%（`ROBUSTNESS_MIN_RATIO`）、最近兩年變體（用 `test` 區塊）至少 50%（`RECENT_MIN_RATIO`），且原本的 Sharpe 為正才算 `pass`；原本的 Sharpe 不是正的、任一變體被 BRAIN 拒收或比例低於自己的門檻（報告每個變體記 `min_ratio`）是 `fail`；變體沒拿到 BRAIN 的判斷（登入、網路、逾時，或結果沒有帶 Sharpe 的 `test` 區塊）而其他條件都沒失敗時是 `incomplete`，不擋任何東西，之後可以重跑。
- 報告附加到 `research/logs/robustness_reports.jsonl`。變體不是研究輪次，不寫 decisions log、family memory 與 passed / failed CSV，所以不佔 family 的 8 次。`select-alphas` 會擋最新一份 `pass` / `fail` 的 live 報告是 `fail` 的 alpha（`incomplete` 報告不算，所以重跑時斷線不會解除先前的 `fail`；見 Submit Queue Gate）。
- dry-run / mock 下沒帶 `--allow-mock` 會以 exit code 2 拒絕；帶了會接受 `source=mock` 的 decisions 列（例如前一步 `simulate --allow-mock` 寫的），寫出的報告標 `source=mock`，`select-alphas` 不採用。同樣只對暫存的 `WQ_RESEARCH_DIR` 跑。

模板基因演算法（GA）：在不呼叫 LLM 的情況下讓 BRAIN 持續 simulate。會打 live BRAIN API：

```powershell
C:\Users\USER\anaconda3\python.exe -m app ga-run --run-name ga --template research/ga/templates/default.json --forever
C:\Users\USER\anaconda3\python.exe -m app ga-run --run-name ga --forever --max-simulations 20
```

- 模板是一個 JSON：`template` 是帶 `<slot>` 的 FASTEXPR（可以多行、含賦值語句），`gene_pool` 列出每個 slot 可選的值，兩邊的 slot 必須一模一樣，值裡不能再有 `<slot>`；選填的 `settings` 會覆寫這個 run 每次 simulate 的設定（欄位同 candidate metadata 的 `simulation_settings`）。範例在 `config/ga_template.example.json`（只用通用欄位）；真正要跑的模板放在 `research/ga/templates/`（gitignore，不進版控）。
- 每代 `--population` 個子代（預設 60）：第一代隨機，之後從上一代分數最高、expression 不重複的 `--parents` 條（預設 15）逐 slot 均勻交配，每個 slot 以 `--mutation-rate`（預設 0.1）重抽。分數是 Fitness 減去每個失敗的 BRAIN check 1 分。一個 run 跑滿 `--generations` 代（預設 20），或連續 `--patience` 代（預設 3）平均分數都沒超過之前的最佳就提早結束（`early_stopped`）。交配與突變一直產生已經試過的組合時，改從還沒試過的組合隨機挑（搜尋空間不超過 20 萬個組合時）；整代都挑不到新組合才標成 `exhausted`，此時每個組合都已經試過。
- 一次只 simulate 一條。送出與 poll 期間持有 `logs/brain_simulate.lock`（`WQ_LOG_DIR` 下，只在有 `fcntl` 的 POSIX 系統生效），研究員的 `simulate` 也走同一把鎖，所以 GA 與每小時一輪的研究員不會同時有模擬在跑；誰先拿到鎖誰先送，另一方等它這一條跑完。例外是送出成功後才因連線或系統問題失敗（poll 逾時、poll 的 HTTP 錯誤）：鎖已放掉但 BRAIN 可能還在跑那一條，GA 會先等 10 分鐘再送下一條，這段時間研究員的 `simulate` 仍可能送出。同一個 `research/ga` 同時只能有一個 `ga-run`（`research/ga/.lock`，同樣只在 POSIX 生效），第二個會印 `error:` 並以 exit code 1 結束。
- 任何 GA run 在相同的有效 simulation settings（`.env` 的設定再套上模板的 `settings`）下已有結果的 expression 不會再 simulate，直接沿用分數（記成 `reused` 列）；換了 settings 就會重新 simulate。錯誤分兩種。BRAIN 拒收這條模擬本身（送出時回 400 / 422，或 poll 到最終狀態 `ERROR` / `FAIL` / `FAILED`）記成 `rejected` 列，同一個組合（相同 settings）被拒收 2 次就不再送，當成沒有分數的已試過組合，而且不算進連續錯誤、也不等待，所以模板裡有一整個 gene 值無效時仍會跑到結束；其他錯誤（登入失敗、網路、5xx、poll 逾時等）不會讓組合被放棄，但會算進連續錯誤。目前的模板（模板文字加上有效 settings）在任何 GA run 裡還沒有一條成功之前，拒收也算進連續錯誤，所以模板文字打錯、或 BRAIN 整個拒收的 settings 仍會停下來；只改 `gene_pool` 不算換模板。每一代的子代第一次產生時就存檔，所以程序被砍掉後重跑同一個 `--run-name` 會從中斷處接著跑、送出同一批子代；已存在的 run 會忽略 `--template` 與 GA 參數，沿用 `config.json`。
- `--forever`：一個 run 正常結束或提早結束後，接著開 `<run-name>-2`、`-3`……，seed 從上一個 run 加 1；有給 `--template` 就用它（改了模板檔，下一個 run 就會用新模板），沒給就沿用剛結束那個 run 的模板。重跑時從最新的那個 run 接著跑。遇到 `exhausted` 就停在那裡，因為同一個模板再開新 run 也找不到新的 expression。
- 暫停：`research/ga/STOP` 存在時，在下一次送出前停下（狀態 `paused`、exit code 0）。連續 10 次 simulate 錯誤（例如帳密錯誤、網路或 BRAIN 停機，或 settings 被 BRAIN 整個拒收）時會自己寫這個檔並以 exit code 1 結束，修好原因後刪掉它才會繼續；已存在的 run 會沿用自己 `config.json` 的模板與 settings，改模板要換一個 `--run-name`。送出時 BRAIN 回 429 會以 60 秒起跳、每次加倍、上限 30 分鐘的間隔重送，不算錯誤；poll 或抓結果時的 429 發生在 BRAIN 已接受模擬之後，重送會重複模擬，所以記成一般錯誤。`--max-simulations N` 只限制這一次呼叫最多新送出幾條（狀態同樣是 `paused`）。
- 結果寫在 `research/ga/<run>/`，只有通過 pass-alpha 門檻（沒有失敗的 check，且 Fitness >= 1.0 與 Sharpe >= 1.25，或 Fitness > 1.2 與 Turnover < 40%，和 recorder 判斷 `validate_best_candidate` 的條件相同）的才另外寫進 `research/logs/passed_alphas.csv`：`source=ga`、`family=ga:<run>`、`decision=validate_best_candidate`、`result_id` 是 BRAIN alpha id。GA 不寫 `family_memory.json`、`experiment_decisions.jsonl` 與 `failed_alphas.csv`。`select-alphas` 把 `source=ga` 當成真實結果處理；`fetch-correlations` 沒給 `--alpha-id` 時也會抓 GA 的 alpha（佔用 `--limit` 的名額）；`validate-candidate` 只從 family memory 找候選，所以找不到 GA 的 alpha。
- dry-run / mock 下沒帶 `--allow-mock` 會以 exit code 2 拒絕；帶了也只能對暫存的 `WQ_RESEARCH_DIR` 跑（同上方 simulate 的 smoke run 做法），寫進 `passed_alphas.csv` 的列會標 `source=mock`。
- 輸出是各 run 的 `status`（`finished` / `early_stopped` / `exhausted` / `paused`）、目前代數與這次新送出的 simulate 數。`research-brief` 的 `ga` 段會列出最近的 GA run 與各自分數最高的三條。

`research/state/family_memory.json` 不是合法 JSON 時，`simulate` 會印 `error: family memory file is corrupt ...` 並以 exit code 1 結束、不會覆蓋那個檔；此時 simulate 的結果已寫進 `outputs/`（`simulate_results.jsonl` 與 `current_run/`），但 research 日誌（`family_memory.json`、`experiment_decisions.jsonl`、`passed_alphas.csv` / `failed_alphas.csv`）沒有記錄；修好檔案後重跑會再 simulate 一次（live 下是再打一次 BRAIN API）。

策略型 simulation settings 不建議寫在 `.env`。`.env` 只放帳密、API、timeout、路徑等執行環境；Instrument Type、Region、Universe、Language、Decay、Delay、Truncation、Neutralization、Pasteurization、Lookback、Max Trade、Max Position 由 LLM 依策略在每次實驗指定。

最推薦寫在 `data/candidates.jsonl` 的 candidate metadata，讓公式和設定一起被保存：

```json
{
  "candidate_id": "A_settings_001",
  "family": "cashflow_quality",
  "expression": "rank(cashflow / assets)",
  "changed_dimension": "truncation_0.08_to_0.05",
  "simulation_settings": {
    "instrument_type": "EQUITY",
    "region": "USA",
    "universe": "TOP3000",
    "language": "FASTEXPR",
    "decay": 0,
    "delay": 1,
    "truncation": 0.05,
    "neutralization": "INDUSTRY",
    "pasteurization": "ON",
    "lookback": 0,
    "max_trade": "OFF",
    "max_position": "OFF"
  }
}
```

也可以用單次 command 覆蓋，不需要改 `.env`：

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate --limit 1 --current-run `
  --instrument-type EQUITY `
  --region USA `
  --universe TOP3000 `
  --language FASTEXPR `
  --decay 0 `
  --delay 1 `
  --truncation 0.08 `
  --neutralization INDUSTRY `
  --pasteurization ON `
  --lookback 0 `
  --max-trade OFF `
  --max-position OFF
```

LLM researcher 可以把 simulation setting 當成實驗維度，但一輪只能改一個維度。若本輪改的是 setting，例如 `truncation 0.08 -> 0.05` 或 `delay 1 -> 0`，`data/candidates.jsonl` 的 `changed_dimension` 和 `notes` 必須清楚寫出來，避免和 formula change 混在一起。

讀單一 alpha / result：

```powershell
C:\Users\USER\anaconda3\python.exe -m app result <alpha_or_result_id>
```

看一條 candidate 相對父代、family best、global best 的指標變化（預設看 global best）：

```powershell
C:\Users\USER\anaconda3\python.exe -m app attribute
C:\Users\USER\anaconda3\python.exe -m app attribute --candidate-id ANALYST_REV_001
```

輸出包含 `vs_parent` / `vs_family_best` / `vs_global_best` 每個指標的 from/to/delta、`improved` / `worsened` 清單、整體 `verdict`（`net_improvement`、`improvement_with_trade_off`、`trade_off`、`regression_with_trade_off`、`regression`、`unchanged`、`incomparable`）與下一步提示。`unchanged` 是所有可比指標都相同；`incomparable` 是父代連一個可比指標都沒有（例如父代最後一筆是平台錯誤的 error row），此時只有 family / global 比較可用。`vs_family_best` / `vs_global_best` 判定 candidate 就是那條 best（`is_family_best` / `is_global_best`）的依據：兩邊都有 `result_id` 就比 `result_id`，否則比 `candidate_id`，所以同名 `candidate_id` 指向不同 alpha 時會真的做比較，比較結果帶 `reference_candidate_id` 與 `reference_result_id`（best 沒有 `result_id` 時省略）。父代由 candidate 的 `parent_candidate_id` 決定，依序從 family memory、`experiment_decisions.jsonl`、`passed_alphas.csv` / `failed_alphas.csv` 找（手動用 `record-passed-alpha` 補登的父代只在 CSV；CSV 中沒有任何指標的 error row 會被跳過，改取同 candidate 更早有指標的列）；同一份歸因也會在每次 simulate 後自動寫進 `research/logs/experiment_decisions.jsonl` 每筆成功結果的 `latest_vs_parent`（simulate 失敗的 error row 沒有指標可比，不帶這個欄位）。沒寫 `parent_candidate_id` 的 candidate 會得到 `no_parent_recorded`。

同一個 `candidate_id` 曾在不同 family 重用時，`attribute` 會取 family memory 裡最先找到的那條並在報告加 `warning`（也印到 stderr）；用 `--result-id <alpha id>` 指定要看哪一條。只給 `--result-id` 不給 `--candidate-id` 時，會用 alpha id 跨所有 family 搜尋（依序 family memory、`experiment_decisions.jsonl`、`passed_alphas.csv` / `failed_alphas.csv`），與 `validate-candidate --result-id` 一致，不會只比對 global best；找不到時訊息是 `Candidate not found in research memory: <any candidate> (result_id=...)`。父代若是從 `experiment_decisions.jsonl` 或 CSV 找到的，`vs_parent` 會多一個 `reference_found_in` 指出那個檔案路徑（family memory 裡找到的沒有這個欄位）；它和 CSV / decisions 列的 `source` 欄（`live` / `mock`）無關。

驗證 candidate（預設 global best），並在平台 SELF_CORRELATION 還是 PENDING 時改用 `fetch-correlations` 的快取：

```powershell
C:\Users\USER\anaconda3\python.exe -m app validate-candidate
C:\Users\USER\anaconda3\python.exe -m app validate-candidate --candidate-id ANALYST_REV_001 --refresh --write-artifact
```

`--refresh` 會用 candidate 的 `result_id` 重新從 BRAIN 抓 alpha（PENDING 的 checks 通常會變成結果）、更新 `family_memory.json` 裡**同一個 `result_id`** 的所有快照（同名 candidate 但指向別的 alpha 的快照不會被動到），並順便把它的 self-correlation 寫進 `research/state/alpha_correlations.json`。需要 live client；`WQ_DRY_RUN=true` 下會直接報錯。

同一個 `candidate_id` 曾在不同 family 重用時，報告會多一個 `warning` 說明選到哪個 `result_id`；用 `--result-id <alpha id>` 可以明確指定要驗證哪一條。只給 `--result-id` 不給 `--candidate-id` 時，會用 alpha id 跨所有 family 搜尋，不會被忽略而默默驗證 global best。找不到 candidate、memory 檔不存在、memory 檔不是合法 JSON（訊息會寫 corrupt，不會當成空的覆蓋掉；若是 `simulate` 遇到，結果已寫進 `outputs/` 但 research 日誌未記錄，修好後重跑會再 simulate 一次）、live client 的連線或平台錯誤、mock client 的未知 id，都會印出 `error:` 並以 exit code 1 結束，不會噴 traceback。改用快取判定的 self_corr check 會帶 `fetched_at`，太舊就先 `fetch-correlations --refresh`。

手動補登一條已驗證的 passed alpha（取代以前散落在根目錄的 append_*.py 腳本）：

```powershell
C:\Users\USER\anaconda3\python.exe -m app record-passed-alpha `
  --candidate-id BLUE_SYNERGY_001 `
  --family blue_ocean_hybrid_synthesis `
  --expression "ts_decay_linear(rank(close), 10)" `
  --result-id O0ovlO0R `
  --sharpe 1.28 --fitness 0.87 --returns 0.0577 --drawdown 0.085 --turnover 0.0582
```

規則：

- `recorded_at` 預設為現在的 UTC 時間，可用 `--recorded-at` 指定，必須是 ISO-8601 格式。
- `--result-id` 必填且不可空白，因為這張表以 BRAIN alpha id 判重。
- `--decision` 只接受 `validate_best_candidate` 或 `promote_candidate`，確保這張表只放通過 pass gate 的 alpha。
- 同一個 `--result-id` 已存在時會拒絕寫入，除非加 `--allow-duplicate`。
- 數值欄位必須是有限數字；`nan`、`inf` 或非數字會被拒絕，避免污染 selection 的排序。
- 加 `--fetch-metrics` 會用 `--result-id` 從 BRAIN 補齊沒在命令列指定的指標；在 `WQ_DRY_RUN=true` 或 mock client 下會直接報錯。

抓 BRAIN 真實相關性並快取（預設抓 `research/logs/passed_alphas.csv` 裡所有 `result_id` 的 self-correlation）：

```powershell
C:\Users\USER\anaconda3\python.exe -m app fetch-correlations
C:\Users\USER\anaconda3\python.exe -m app fetch-correlations --alpha-id 2rJM0lwJ --kind both
C:\Users\USER\anaconda3\python.exe -m app fetch-correlations --limit 20 --refresh
```

- `--kind self|prod|both`：self 是跟自己帳號已提交 alpha 的相關性（BRAIN 提交門檻 0.7），`select-alphas` 只用這個。prod 是跟全平台 alpha 的相關性分布，目前只存進快取供人工參考，selection 不使用。
- 已快取（有數值）的 alpha 預設跳過；`--refresh` 強制重抓，提交新 alpha 後記得跑一次。`--limit N` 限制這次最多打 N 次 API（失敗的呼叫也算），方便分批。
- BRAIN 計算中會回 `Retry-After`，程式會照平台要求等待：上限 60 秒，下限是 `WQ_POLL_INTERVAL_SECONDS`（沒設時至少 1 秒），而且下限優先，所以設定間隔超過 60 秒時仍以設定為準；最多重試 `WQ_MAX_POLL_ATTEMPTS` 次。
- BRAIN 限流回 `429`（例如 `{"detail":"THROTTLED"}`）時會退避重試：有數值的 `Retry-After` 就照它等（夾在 1–300 秒），沒有、無法解析或不是正數時從 10 秒開始倍增（同樣上限 300 秒）；每次呼叫最多重試 8 次、限流累計等待最多 900 秒（下一次等待會超過就不等），用完才把這條記進報告的 `errors`（`error_type` 是 `ThrottledError`）並繼續下一條。429 不佔用 `WQ_MAX_POLL_ATTEMPTS`。這些上限是 `app/api/clients.py` 的 `THROTTLE_*` 常數，沒有環境變數。
- 每成功抓到一筆就寫一次快取（先寫同目錄暫存檔再 `os.replace`，中斷時不會留下寫一半的檔），所以中途 Ctrl+C 或背景執行被砍掉時，已抓到的結果會保留，重跑會當成已快取跳過。失敗的呼叫不寫入快取，重跑會再抓。
- 每次呼叫都會印一行進度 log 到 stderr（也會寫進 `WQ_LOG_DIR/app.log`）：成功是 `fetch-correlations [i/n] <alpha id> <kind> max_correlation=<值>`，失敗是 `fetch-correlations [i/n] <alpha id> <kind> error <例外類型>: <訊息>`；開始前先印一行這次要抓幾筆、跳過幾筆已快取。被限流時另有 `throttled (429); retry k/8 in Ns` 的 WARNING。最後的 JSON 報告仍印在 stdout。
- 在 `WQ_DRY_RUN=true` 或 mock client 下這個指令會直接報錯：mock 寫入的結果會被當成「平台已確認不相關」，讓已提交 gate 失效。只有為了跑通流程時加 `--allow-mock`，此時寫入的是沒有數值的空項目，`select-alphas` 會視為沒有快取，之後 live 執行也會把它重抓；報告裡的 `fetched_at` 只會對有數值的項目印出。
- 快取檔格式版本是 2。版本不符（例如舊版 1，可能含早期 mock 寫出的 `0.0`）或不是合法 JSON 的檔會被當成空的並寫 log，寫入新快取前會把舊檔改名為 `alpha_correlations.json.v1` / `alpha_correlations.json.corrupt`（已存在就加流水號），報告帶 `previous_cache_status` 與 `previous_cache_backup`。升版後舊的 live 快取要重抓一次。

跑測試：

```powershell
C:\Users\USER\anaconda3\python.exe -m pytest
```

開發環境安裝（含 pytest）：

```powershell
python -m pip install -e ".[dev]"
```

GitHub Actions 會在每個 PR 與 `main` 的 push 上執行 `pytest`（見 `.github/workflows/ci.yml`）。

## 寫入規則

給 LLM 或人工追加候選時，只改 `data/candidates.jsonl`。

規則：

- 一行一個 JSON object。
- 必填 `expression`。
- 建議填 `candidate_id`、`family`、`notes`。
- 建議填 `parent_candidate_id`、`changed_dimension`，讓 reflection 可以追蹤「一次只改一個變因」。
- 不要把結果手寫進 `outputs/`，那裡由程式產生。
- 不要把帳密寫進任何 JSONL。

## Researcher Policy

LLM 只能做研究判斷，不直接替代回測或 validation。

硬規則：

- 從市場機制與 observable proxy 開始，不先亂湊公式。
- alpha 記憶單位是 `family -> hypothesis -> expression variants -> results -> failure modes`。
- 每輪只提交一條 alpha。
- 每條 alpha 只改一個 design dimension。
- 如果 `Fitness > 1.2` 且 `Turnover < 40%`，停止盲目調參，先進入 validation。
- 同一 family 連續 5 次沒有改善，標記為 stopped。
- 每個失敗都寫入 `research/logs/failed_alphas.csv` 和 `research/logs/experiment_decisions.jsonl`。
- workflow 不因單輪實驗完成而停止；只有找到有提交機會的 alpha、family stop rule 觸發、使用者要求停止，或本次執行安全上限到達時才停。
- 學到的 reusable lesson 寫進 `research/state/family_memory.json`，不要為每輪分析另開新檔。

### 兩個 loop 的呼叫方式

`pass_alpha_search_loop` 和 `pass_alpha_improvement_loop` 都是透過同一個 skill 入口啟動，workflow 會先讀研究記憶，再決定現在應該找新 alpha，還是針對既有 pass alpha 做改善；指令與 mode 清單見上方「Workflow 呼叫」。`python -m app research --mode ...` 只是狀態檢查入口。

### 研究員 prompt

給 LLM 當 WorldQuant BRAIN 資深量化研究員的完整 prompt 放在 `docs/researcher-prompt.md`。它描述研究流程、硬性限制與輸出格式；要調整研究行為時改那份文件，不要把 prompt 內容複製進 README。

### Submit Queue Gate

`python -m app select-alphas` 不是單純排序 passed alpha。讀 `passed_alphas.csv` 時先排除 `source=mock` 的列（`simulate --allow-mock` 或 `ga-run --allow-mock` 寫出的合成結果；`ga-run` 的真實結果是 `source=ga`，和 `live` 一樣進入選股；報告與 `correlation_report.md` 會印 `mock_rows_skipped`，沒有 `source` 欄的舊列視為 live），然後做四層 gate：

1. **變體內選 best**：兩條 alpha 只要任一訊號過門檻就進同一 cluster：BRAIN self-correlation 快取裡彼此的 |correlation| >= 0.7，或表達式結構相似度（同 parent、同 core signal/direction、field/operator Jaccard）>= 0.85。注意 BRAIN self-correlation 只會列出該帳號已提交的 alpha，兩條尚未提交的候選不會互相出現，所以候選之間的 clustering 實務上多半仍是結構代理在做。每個 cluster 只保留 quality score 最高者。`outputs/alpha_correlation_matrix.csv` 裡只有平台值過門檻的配對寫平台值，其他配對一律寫結構分數，不混用尺度。
2. **經濟意涵檢查**：candidate 的 expression fingerprint 必須和 family/hypothesis 的 core signal 一致；例如 news hypothesis 不應最後變成純 return-reversal。
3. **已提交相關性檢查**：cluster winner 同時看兩個訊號，任一過門檻就擋：BRAIN self-correlation 快取回報的帶號 max correlation >= 0.7（`replaced_by` 填平台列出的最相關 alpha id），或與 `research/submissions/submitted_alphas.csv` 的結構相似度 >= 0.85。平台數值優先，但結構比對是快取過舊時的安全網：提交新 alpha 後沒 `--refresh`，表達式一模一樣的候選仍會被擋。gate 用的是帶號值，與 BRAIN 的 SELF_CORRELATION check 一致，所以強負相關不會擋提交（clustering 則用絕對值）。被擋的 alpha 不進 `outputs/submit_queue.csv`。`correlation_report.md` 會印出快取裡最舊的 `fetched_at`，太舊就重抓。
4. **穩健性檢查**：cluster winner 在 `research/logs/robustness_reports.jsonl` 最新一份 `pass` / `fail` 的 live 報告是 `fail` 時擋下（`incomplete` 略過），`reject_reason` 是 `robustness_failed:` 加各變體的 Sharpe 比例。沒有報告的不擋，所以 `robustness-check` 要在研究流程裡先跑（skill 規定進提交候選前要跑）。

以前版本還有一個「metric proxy」相似度（對 Sharpe/Fitness/Returns 等指標向量算 Pearson），但所有好 alpha 的指標形狀都相近，會把不相關的 alpha 全部黏成一團，已經移除。

快取裡有 self-correlation 的 alpha，其 `self_corr_status` 會依 0.7 門檻標成 `pass`/`fail`，並影響 quality score；沒有快取的維持 `pending`。

不同 hypothesis 若其實使用同一組 field/operator、同一 direction，或被判定為同一 `core_signal`，也會被視為相同或相似收益來源，進同一 correlation cluster 競爭代表 alpha。

完整流程結束時可用：

```powershell
C:\Users\USER\anaconda3\python.exe -m app select-alphas --finalize-run --clear-candidates
```

這會額外寫入：

- `research/state/latest_final_selection_report.json`: 下一輪 workflow 可直接讀的 structured final state。
- `research/logs/final_selection_reports.jsonl`: 每次 finalize 的 append-only 歷史。
- `outputs/final_alpha_recommendations.md`: 人類閱讀用報告，包含 expression、IS 表現、經濟意涵、OS/overfit 風險與 submitted correlation。

`data/candidates.jsonl` 只是下一輪輸入，可以在 finalize 後清空。`research/logs/passed_alphas.csv` 不自動刪除，因為它是後續低相關性篩選和收益來源去重的累積候選池。

實際運行產生的 `outputs/final_alpha_recommendations.md` 被 `.gitignore` 忽略，不會推到 GitHub；只追蹤 sanitized 範例 `outputs/final_alpha_recommendations.example.md`。

## 部署到 Linux VM 無人值守執行

`deploy/vm/run_research_round.sh` 每次跑一輪研究：用 `claude -p "/worldquant-researcher-workflow [mode]"` 以 headless 方式執行 skill 一次，由 cron 加 `flock` 定時呼叫。完整步驟、排程範例與設定變數在 `deploy/vm/README.md`。重點：

- 先做 preflight：`python -m app settings` 必須顯示 `dry_run=False`、`client_mode=requests`、`has_username=True`、`has_password=True`，否則以 exit code 3 結束，不會啟動 Claude。
- 真正限制 Claude 的是 `deploy/vm/tool_guard.py`（PreToolUse hook）：Bash 只放行單行的 `<python> -m app <子命令> ...`（`<python>` 是 `WQ_RUNNER_PYTHON` 的值，預設 `.venv/bin/python`；從 repo 根目錄執行，不含引號、管線、`cd`、`cat` 等其他 shell 語法；子命令不含 `record-passed-alpha` 與 `init-data`；每個子命令的選項有固定清單，選項名要寫完整、不可重複，值不可含 `/` 或 `..`；`fetch-correlations` 必須帶 `--limit N`，N 介於 1 到 20，避免一輪對每條 passed alpha 都打一次 API；`robustness-check` 必須帶 `--candidate-id`，和 `simulate` 共用每輪一次的額度）；讀檔限 repo 內，不含 `.git/` 與檔名含 `.env` 的檔（`.env.example` 除外）；寫檔只限 `data/candidates.jsonl` 與直接放在 `research/notes/` 下、檔名只含英數字與 `_`、`-` 的 `.md`（不含子目錄、`.` 開頭的名稱與 `CLAUDE.md`，因為 Claude Code 讀、寫或編輯某目錄的檔案時會自動載入該目錄的 `CLAUDE.md`，不經過任何工具呼叫）；Glob 的樣式與 Grep 的 `glob` 不可用絕對路徑、`~`、`..` 或 `{}` 大括號；WebFetch、WebSearch、Agent、MCP 與其他未列出的工具一律擋下。
- Claude Code 自己的權限設定是第二層：`--permission-mode dontAsk` 加 allow list（`Bash(.venv/bin/python -m app *)`、`Edit(./data/candidates.jsonl)`、`Edit(./research/notes/*.md)`），不使用 `--dangerously-skip-permissions`。只靠這一層不夠，因為 Claude Code 在任何模式下都不需核准就會執行 `cat`、`ls`、`grep` 這類唯讀指令。
- Claude Code 低於 2.1.314 時 runner 以 exit code 2 拒絕。每個「Claude Code 版本 + 守門員 digest」組合第一次執行前（digest 涵蓋 runner 產生的 settings JSON、`tool_guard.py` 與 `run_research_round.sh`，所以 `git pull` 改到其中之一就會重做），runner 會先做自我檢測（期間守門員擋下所有 `simulate`）：要求 Claude 執行 `echo wq-guard-probe` 與讀 `/etc/hostname`，守門員的 log 顯示兩者都被擋下才繼續；否則寫入 `logs/agent/STOP` 並以 exit code 4 結束。守門員的規則有測試涵蓋，但它在真實 Claude Code 上是否有接上，只靠這個自我檢測在執行的機器上確認。
- `logs/agent/STOP` 存在時整輪跳過（暫停用）；連續失敗達 `WQ_RUNNER_MAX_FAILURES`（預設 3）輪時 runner 會自己寫入這個檔。
- Claude 失敗時（exit code 非 0，或 exit 0 但 JSON 回報錯誤），如果守門員完全沒紀錄且不超過一個 turn（還沒呼叫任何工具：額度用完、登入失效、網路問題），不算失敗；exit code 來自 `timeout` 本身的（124、137 是逾時被砍掉，125～127 是 `timeout` 失敗或無法啟動 `claude`，例如 `WQ_RUNNER_TIMEOUT` 寫錯）仍算一般失敗，而且不重設計時，因為額度用完會很快失敗、不會卡住。自我檢測與正式一輪用同一個函式 `classify_outcome` 判斷。符合條件時runner 記一行 `unavailable:`，不寫 `STOP`，下一次排程直接重試，所以額度恢復後會自動接著跑；錯過的輪次不補跑（每輪都從最新的研究記憶開始，少的只是輪數）。自我檢測超過一個 turn 卻沒有守門員紀錄時，仍視為 hook 沒接上，寫 `STOP` 並以 exit code 4 結束。第一次失敗的時間記在 `logs/agent/claude_unavailable_since`，自我檢測通過、一輪有守門員紀錄地結束（不論成敗）、寫入 `STOP`，或因 `STOP` 存在而跳過時刪除；持續超過 `WQ_RUNNER_MAX_UNAVAILABLE_HOURS`（預設 192 小時，長於每週額度的重置週期）才寫 `STOP`。runner 不解讀 Claude 的錯誤訊息，額度用完與登入失效在這裡看起來一樣，要看 `runner.log` 與該輪的 `.json` / `.json.err` 分辨。
- 一輪跑到一半（已呼叫過工具）才撞到額度，仍算一般失敗；如果一輪就需要超過一個額度週期，會每輪都中途失敗並在 `WQ_RUNNER_MAX_FAILURES` 輪後停機，這時調低 `WQ_RUNNER_MAX_TURNS` 或改用較省的 `WQ_RUNNER_MODEL`。Claude 帳號若開了 usage credits（額外用量），撞到額度後不會停，而是改為計費繼續跑，runner 不會進入上述的等待。
- 不會提交 alpha（CLI 沒有提交指令）；守門員在正式那一輪只放行一次 `simulate` 或一次 `robustness-check`，兩者擇一（自我檢測時一次都不放行）；`simulate` 必須帶 `--limit 1`，`--allow-mock`、`--expression`、`--input`、`--skip-research-gate` 不在選項清單裡（縮寫與重複選項也會被擋），所以一輪最多送出 `data/candidates.jsonl` 的一條候選。提交仍是人工步驟。
- BRAIN 帳密只放在 VM 上的 `.env`，Claude token 放在 `~/.config/wq-runner/env`，兩者都不進版控。VM 開始跑之後，研究資料以 VM 上的 `research/` 為準。
- 基因演算法另外用 `deploy/vm/run_ga.sh` 常駐：cron 每幾分鐘呼叫一次，腳本自己拿 `logs/ga/run_ga.lock`，同時最多一個 `ga-run --forever` 在跑，程序結束或重開機後下一次排程會接著跑。preflight 與研究 runner 相同（不是 live 就以 exit code 3 結束）；模板路徑、run 名稱與額外參數用 `WQ_GA_TEMPLATE`、`WQ_GA_RUN_NAME`、`WQ_GA_EXTRA_ARGS` 設定，輸出附加到 `logs/ga/ga.log`。GA 不經過 Claude，也不受守門員限制（守門員不放行 `ga-run`）；它和研究員透過 simulate 鎖輪流使用同一個 BRAIN 帳號，所以研究員的 `simulate` 可能要先等 GA 那一條跑完，`WQ_RUNNER_BASH_TIMEOUT_MS` 預設因此是 30 分鐘。設定步驟見 `deploy/vm/README.md` 的「Genetic algorithm」。

## 下一步

已完成：

- VM 無人值守 runner（`deploy/vm/run_research_round.sh`）
- 模板基因演算法（`python -m app ga-run`，VM 上用 `deploy/vm/run_ga.sh` 常駐）
- parent-vs-child metric attribution（`python -m app attribute`，並自動寫入 `experiment_decisions.jsonl`）
- validation check runner（`python -m app validate-candidate --refresh`，含 self-correlation 快取）
- BRAIN 真實相關性（`python -m app fetch-correlations`）
- Claude Code skill 與專案 `CLAUDE.md`（與 Codex skill 共用 `docs/research-policy.md`）

接下來可以加：

- operator-aware alpha designer（送 simulate 前依 `config/fields.json` 驗證 field/operator）
- template governor（GA 目前只用人工提供的模板）

研究員 layer 的設計規格先放在：

```text
docs/researcher-workflow.md
```

重點是讓 LLM 替代人類研究員的研究行為，而不是替代 BRAIN simulation 或市場驗證。
