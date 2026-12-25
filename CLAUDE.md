# CLAUDE.md

WorldQuant BRAIN alpha simulate / research artifact 工具。Python 負責 deterministic IO（candidate 讀取、BRAIN simulate/poll/result、metrics 解析、research artifacts、attribution、validation、correlation gate），LLM 負責研究判斷。完整說明在 `README.md`，研究員 layer 的設計在 `docs/researcher-workflow.md`。

## 語言與風格

- 程式碼、識別字、註解、docstring、測試名稱：英文（沿用既有慣例）。
- 繁體中文：`README.md`、`docs/researcher-prompt.md`、本檔。英文：`docs/researcher-workflow.md`、`docs/research-policy.md`、`research/README.md`、`research/schema/*.md`、`data/` / `outputs/` / `logs/` 的 README、兩份 skill 檔。新文件依同類檔案的語言。
- 不要為一次性需求在根目錄新增腳本；需要可重複的操作就加成 `python -m app` 子命令並補測試與 README。

## 常用指令

```powershell
.venv\Scripts\python.exe -m pytest -q          # 全部測試（CI 跑 3.11 / 3.12 / 3.13）
.venv\Scripts\python.exe -m app --help         # 子命令清單
.venv\Scripts\python.exe -m app settings       # 看目前設定（不印帳密）
```

沒有 `.venv` 時：`python -m venv .venv` 後 `.venv\Scripts\pip install -e ".[dev]"`。

## 安全規則（最重要）

- `.env` 含使用者的 BRAIN 帳密。不要讀出、印出、複製到任何檔案或訊息，也不要 commit（已在 `.gitignore`）。
- 測試只能用 `app.api.MockBrainClient`，不可打 live BRAIN API；`tests/conftest.py` 的 `settings` fixture 已是 `dry_run=True`、`client_mode="mock"`。
- 會打 live API 的指令：`simulate`、`robustness-check`、`ga-run`、`login-check`、`result`、`fetch-correlations`、`validate-candidate --refresh`、`record-passed-alpha --fetch-metrics`。只有使用者明確要跑研究流程時才執行。
- `WQ_DRY_RUN=true` 是程式預設（`.env.example` 也是），此時全部走 `MockBrainClient`。CLI 在 dry-run / mock 下會拒絕六個操作：`simulate`、`ga-run`、`robustness-check` 與 `fetch-correlations` 沒帶 `--allow-mock`、`record-passed-alpha --fetch-metrics`、`validate-candidate --refresh`（後兩者沒有放行旗標；`fetch-correlations --refresh` 不是被擋的那個）。`simulate --allow-mock` 仍會寫進 `research/`，但 recorder 會在 `experiment_decisions.jsonl` 與 `passed_alphas.csv` / `failed_alphas.csv` 的 `source` 欄標 `mock`（真實結果是 `live`，`ga-run` 的真實結果是 `ga`；舊 CSV 沒有這欄，第一次 append 時會補上欄位、舊列留空並視為 live），`select-alphas` 會跳過 `source=mock` 的列並在報告印 `mock_rows_skipped`。mock 標記另外可在 `family_memory.json`、`experiment_decisions.jsonl`、`outputs/simulate_results.jsonl` 與 `outputs/current_run/results.jsonl` 的 `metrics.raw.mode=mock` / `metrics.alpha_id=mock-...` 看到；`result_id` 本身仍是 expression 的 md5 前 12 碼。family memory 的保護只有兩層：`_is_better_candidate` 一律拒收 mock，所以 mock 不會成為 `global_best`；family `best_candidate` 會收 mock，但第一筆真實結果會無條件取代它；`recent_candidates` 沒有保護。要跑真實 simulate 前先用 `python -m app settings` 確認 `dry_run=False`、`client_mode=requests`；不確定就問使用者。要在 dry-run 下跑通流程時，用單次 shell 環境變數（不要寫進 `.env`）把 `WQ_RESEARCH_DIR`、`WQ_OUTPUT_DIR`、`WQ_CANDIDATE_FILE`、`WQ_LOG_DIR` 指到暫存目錄，再加 `--allow-mock`，不要對真實 `research/` 跑。
- `research/`、`outputs/`、`data/` 都是本機研究資料，被 `.gitignore` 忽略（追蹤的只有各目錄的 README、`research/failure_taxonomy.json`、`research/schema/` 與 `*.example.*` 範例；`.gitignore` 白名單允許 `research/examples/`，但目前沒有追蹤任何檔）；不要把真實 alpha、expression、portfolio 寫進會進版控的檔案（`outputs/*.example.*`、`research/examples/` 要 sanitized）。
- 刪除 `research/` 下的任何檔案（含 `research/old/` 舊版備份）前要先問使用者。

## 專案結構摘要

- `app/cli.py`：所有子命令入口；新功能加在這裡並在 `tests/test_cli.py` 加測試。
- `app/api/clients.py`：`BrainClient` 抽象、`RequestsBrainClient`（live）、`MockBrainClient`（測試）。新增 API 要同時實作兩個 client 並加 abstract method。
- `app/simulator.py` → `app/research.py`（recorder：family memory、decisions log、passed/failed CSV）。
- `app/attribution.py`：parent-vs-child / family best / global best 指標歸因；recorder 與 `attribute` 指令共用。父代沒有任何可比指標時 verdict 是 `incomparable`（不是 `unchanged`）；`find_in_alpha_csv` 會跳過沒有指標的 error row，回傳的 snapshot 用 `found_in` 帶檔案路徑（不是 `source`，那是 CSV 的 live/mock 欄；decisions 列也會補 `found_in`），`vs_parent` / `latest_vs_parent` 對應的欄位是 `reference_found_in`。`_compare_or_self` 判定 `is_family_best` / `is_global_best` 時兩邊都有 `result_id` 就比 `result_id`，否則比 `candidate_id`；非同一條時比較結果帶 `reference_candidate_id` 與 `reference_result_id`。`attribute --result-id` 與 `validate-candidate --result-id` 都能挑同名 `candidate_id` 中的某一條 alpha，沒給時報告帶 `warning`；只給 `--result-id` 時兩者都跨 family 搜尋（attribute 還會再找 decisions log 與 CSV），找不到的訊息是 `<any candidate> (result_id=...)`。
- `app/brief.py`：`research-brief` 子命令，把 family memory、decisions log、passed / submitted CSV 與相關性快取濃縮成有上限的 JSON，給研究員每輪開頭讀；只讀、不打 API，已在守門員白名單（`--top`、`--recent`）；`ga` 段摘要 `research/ga/` 的 GA run；`recent_families`（最近 50 個有 live 決策的 family，不論狀態）與 `research_notes`（最新 50 個筆記檔名）讓研究員開新 family 前能比對已試過的想法，上限常數是 `MAX_RECENT_FAMILIES`、`MAX_NOTES_LISTED`；`research_gate` 與各 recent family 的 `budget_left` 來自 `app/research_gate.py`；輸出是 compact JSON（`render_brief`），`fit_brief` 先依 `TRIM_STEPS` 從各清單尾端裁到最少保留數，還超過才把所有長字串值縮到 `SHORT_TEXT`（300，不縮 dict key，縮了不會更短的不縮），讓 expression 盡量保持完整；還不夠就 `over_budget`，照同順序繼續裁到低於最少保留數（放得下就停），再不夠只留 `SKELETON_KEYS`、`status_counts` 換成種類數，最後整份清空，不論輸入都保證不超過 `MAX_BRIEF_CHARS`（20,000，低於 Claude Code 預設約 30,000 字元的 Bash 輸出存檔門檻），裁切紀錄寫在 `_truncated`。
- `app/research_gate.py`：`simulate` 送出前的研究守門（`check_candidates`），任一候選不符合就整批不送、exit code 1：用到 BRAIN 已拒收的欄位或 operator（從 decisions log 與 `failed_alphas.csv` 非 mock 錯誤列的訊息即時整理，不另存狀態檔；有任何非 mock 列用這個名稱跑出指標就不列入）、family 用滿 `FAMILY_SIMULATION_BUDGET`（8）次 BRAIN 跑過或拒收的 live simulate（只算有指標、`SimulationRejected`、poll 終態 error / fail、submit 400 / 422；登入、401 / 403 / 429、連線、5xx、取消、poll 逾時不算，`_spent_a_simulation`）、family root |Sharpe| < `ROOT_MIN_ABS_SHARPE`（0.5）、新 family 缺 `research/notes/<family>_hypothesis.md`（要寫到 mechanism / proxy / direction）、`ts_*` 窗口不在 `config/fields.json` 的 `windows`（1 一律允許，`ts_decay_linear` 另可用 `decays`）。`simulate --skip-research-gate` 可略過，但守門員不放行。`read_decision_rows` 也是 brief 讀 decisions log 用的函式。
- `app/robustness.py`：`robustness-check` 子命令，把一條已記錄 alpha 換 universe 重跑一次、加 `testPeriod=P2Y`（`RECENT_TEST_PERIOD`）重跑一次並用結果的 `test` 區塊（最近兩年，門檻 `RECENT_MIN_RATIO` 0.5）判斷（2 次 live simulate，走 `SimulateRunner.submit_and_wait` 與 simulate 鎖；原本換中性化的變體對已用 `group_neutralize` 的 expression 沒有效果，已移除），基準設定優先用 `metrics.raw.settings`；`_candidate_settings_override` 因此也接受 `testPeriod` / `test_period`（`simulate` / `ga-run` 的 candidate metadata 帶 `testPeriod` 也會送出；BRAIN 在 `testPeriod` 下 `is` 區塊不變，recorder 照常用 `is`）；universe 變體 Sharpe >= 原本的 `ROBUSTNESS_MIN_RATIO`（0.7）、最近兩年 >= `RECENT_MIN_RATIO`（0.5）才 `pass`，BRAIN 拒收或比例低於該變體的 `min_ratio` 是 `fail`，沒拿到判斷是 `incomplete`（不擋）；`--allow-mock` 時接受 mock 的 decisions 列；報告 append 到 `research/logs/robustness_reports.jsonl`，不寫 decisions log / family memory / CSV。`select-alphas` 的 `reject_failed_robustness` 擋最新 live 報告為 `fail` 的 cluster winner，沒有報告不擋。守門員放行它（要 `--candidate-id`），和 `simulate` 共用每輪一次的 marker。
- `app/ga.py`：`ga-run` 子命令，模板基因演算法，一次 simulate 一條，狀態只 append 在 `research/ga/<run>/`（程序被砍掉後重跑會接續）；去重用 expression 加有效 simulation settings 的 `dedupe_key`，同一個 key 被 BRAIN 拒收（`app.api.SimulationRejected`：submit 回 400 / 422，或 poll 到 `ERROR` / `FAIL` / `FAILED`）`MAX_ERRORS_PER_KEY`（2）次就不再送，拒收在目前的 `template_key`（模板文字加有效 settings）有過成功後不算連續錯誤；其他錯誤只算連續錯誤（10 次寫 `research/ga/STOP`）；`research/ga/.lock` 讓同時只有一個 `ga-run`。通過 `app/research.py` 的 `passes_alpha_gate`（條件要和 `_decision_from_result` 一致，有測試鎖住）的結果才寫進 `passed_alphas.csv`（`source=ga`、`family=ga:<run>`）；不寫 family memory、decisions log 與 failed CSV。`app/sim_lock.py` 的 `simulation_lock`（`WQ_LOG_DIR` 下的 `brain_simulate.lock`，只在 POSIX 生效）讓 `ga-run` 與 `simulate` 不會同時有模擬在跑。守門員不放行 `ga-run`；VM 上由 `deploy/vm/run_ga.sh`（cron 呼叫，腳本自己拿 `logs/ga/run_ga.lock`）常駐，測試在 `tests/test_vm_ga_runner.py`（Windows 會 skip）。
- `app/validation.py`：validation report，`--refresh` 只覆寫同一 `result_id` 的快照；只給 `--result-id` 不給 `--candidate-id` 時用 alpha id 跨 family 搜尋。
- `app/correlations.py` + `app/selection.py`：BRAIN self/prod correlation 快取與 submit queue gate（平台 >= 0.7 或結構 >= 0.85 任一成立就擋）。快取檔 `CACHE_VERSION` 是 2；舊版或損壞的檔載入時當成空的並 log，寫入前改名成 `alpha_correlations.json.v1` / `.corrupt`。`save_correlation_cache` 用同目錄暫存檔 + `os.replace` 原子寫入；`fetch_correlations` 每成功抓一筆就存一次快取，並對每次呼叫在 stderr 印一行 `[i/n]` 進度。`RequestsBrainClient._fetch_correlation` 遇到 429 依 `THROTTLE_*` 常數做有上限的退避重試（尊重 `Retry-After`），用完丟 `ThrottledError`（`RuntimeError` 子類）；429 不佔 `WQ_MAX_POLL_ATTEMPTS`。
- `app/research_paths.py`：`research/` 的 layout。舊 flat layout（`research/*.json|csv`）與 `research/old/` 只做讀取 fallback，而且只有三個檔有：`family_memory.json`（`research.py`，`init-research` 會把它複製到新路徑）、`passed_alphas.csv` 與 `submitted_alphas.csv`（`selection.py`）；其他檔案只讀新路徑。
- artifact 欄位與 layout：`research/schema/research-artifacts.md`、`research/README.md`。
- `deploy/vm/run_research_round.sh`：Linux VM 上由 cron + `flock` 呼叫的無人值守 runner，一次跑一輪 headless Claude Code。限制 agent 的是 `deploy/vm/tool_guard.py`（runner 用 `--settings` 掛上的 PreToolUse hook，未列入白名單的工具呼叫與任何內部錯誤都回 exit code 2 擋下；寫檔只限 `data/candidates.jsonl` 與 `research/notes/` 下單層、安全檔名的 `.md`，不可是 `CLAUDE.md`，因為 Claude Code 會不經工具呼叫自動載入目錄裡的 `CLAUDE.md` 與其 `@` import）；`--permission-mode dontAsk` 加 allow list 只是第二層，因為唯讀的 Bash 指令（`cat`、`ls`、`grep`）在 Claude Code 任何模式都不需核准，不用 `--dangerously-skip-permissions`。`python -m app settings` 不是 live 或缺帳密時，preflight 以 exit code 3 拒絕且不啟動 Claude；Claude Code 低於 2.1.314 時以 exit code 2 拒絕；每個 Claude Code 版本與守門員 digest（settings JSON、`tool_guard.py`、runner 本身）的組合第一次執行前會先跑自我檢測（期間 simulate 一律被擋），守門員沒擋下探測，或一輪沒有任何守門員記錄卻成功結束或回報超過一個 turn，就寫 `logs/agent/STOP` 並以 exit code 4 結束（探測或一輪中 `claude` 失敗（含 exit 0 但 JSON 回報錯誤）、守門員完全沒紀錄、不超過一個 turn 且exit code 不是來自 `timeout` 本身（124～127、137 算一般失敗，例如逾時或 `WQ_RUNNER_TIMEOUT` 寫錯）時，視為 Claude 無法使用（兩者共用 `classify_outcome`）：額度用完、登入失效等，不計入 `WQ_RUNNER_MAX_FAILURES`、不寫 `STOP`，下一次排程重試，持續超過 `WQ_RUNNER_MAX_UNAVAILABLE_HOURS`（預設 192）才寫 `STOP`；完整條件見 `deploy/vm/README.md`）；`claude` 自己回 2、3、4 時 runner 改回報 1，避免和 runner 的 exit code 混淆；`fetch-correlations` 必須帶 `--limit`（1 到 20，`FETCH_CORRELATIONS_MAX_LIMIT`）；`logs/agent/STOP` 是暫停開關。CLI 新增子命令或選項時，預設不在守門員的 `ALLOWED_SUBCOMMANDS` / `SUBCOMMAND_OPTIONS` 裡（守門員要求選項名完整、不重複，因為 argparse 接受縮寫且重複選項取最後一個）；要給無人值守流程用就得加進兩處，並確認它沒有能寫任意路徑或一次送出多條 alpha 的參數。改守門員規則、allow list、preflight 或 `WQ_RUNNER_*` 變數時同步 `deploy/vm/README.md`、README「部署到 Linux VM 無人值守執行」段、`tests/test_vm_tool_guard.py`（跨平台）與 `tests/test_vm_runner.py`（這組在 Windows 會 skip，只有 CI 的 ubuntu 與 VM 會跑）。

## 研究 workflow

- 用 skill `/worldquant-researcher-workflow [mode]`（`.claude/skills/worldquant-researcher-workflow/SKILL.md`）。Codex 版在 `.codex/skills/`，兩份流程要同步；共用的 policy、failure taxonomy、reflection JSON 在 `docs/research-policy.md`。
- 一輪只送一條 alpha、只改一個 design dimension；`data/candidates.jsonl` 要填 `parent_candidate_id` 與 `changed_dimension`，否則 `vs_parent` 會是 `no_parent_recorded`、recorder 不會推導 family lesson（family best / global best 比較仍會做）。
- 特定 family 的研究結論與具體 alpha expression 不放進 skill 或任何會進版控的檔案（`.codex/.../SKILL.md` 原有的「Current Best-Family Heuristic」段已移除）；這類結論屬於 `research/state/family_memory.json` 的 lessons（本機、gitignore）。
- 研究員 prompt 全文在 `docs/researcher-prompt.md`，調整研究行為改那份，不要複製進 README。

## 修改程式時

- 改 CLI 參數或輸出欄位時同步更新 README「命令」段與對應 skill 步驟；改 artifact 欄位時同步 `research/schema/research-artifacts.md`。
- 門檻常數集中：`SELF_CORRELATION_THRESHOLD`（`app/correlations.py`）、`CORRELATION_THRESHOLD`（`app/selection.py`）。
- 寫入 `passed_alphas.csv` / `failed_alphas.csv` 一律走 `app/research.py` 的 `_append_csv` 與 `PASSED_FIELDS` / `FAILED_FIELDS`（`validation.py` 的 `validation_reports.csv` 有自己的 writer），不要自己開檔寫。`_append_csv` 遇到舊 header 缺欄位時會重寫整檔補欄位（只加欄、不改值；寫到同目錄暫存檔、`shutil.copymode` 保留權限再 `os.replace`），所以新增欄位要放在 `PASSED_FIELDS` 裡；header 含程式不認識的欄位或重複欄名時不升級、照既有 header append、丟掉對不上的欄並 `LOGGER.warning`。這幾個 CSV 的讀取端（`research.py`、`attribution.py`、`selection.py`）一律用 `utf-8-sig`，帶 BOM 的檔不會被當成未知 header。
- `app/research.py` 的 `_load_memory` 遇到不是合法 JSON 的 `family_memory.json` 會丟 `ValueError`（訊息含 corrupt），不再當成空 memory；CLI 用 `CLI_ERRORS` 把 `ValueError`、`KeyError`、`RuntimeError`、`TimeoutError`、`OSError`、requests 例外轉成 `error:` 與 exit code 1。
- 真實 `research/logs/passed_alphas.csv` 含舊腳本留下的重複 `result_id`，`record-passed-alpha` 只防新增，不會清理既有資料。
