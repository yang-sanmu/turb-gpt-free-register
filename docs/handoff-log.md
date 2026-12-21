# 交付与跨模型复审日志（Handoff Log）

## 阶段：一键提链 & 一条龙 联动链动小铺验活自动上架（`batch-auto-list`）

- **状态**：`已完成`
- **基准提交**：`15e347f`（`15e347f0da2e8f6f76923d75f20330884939bdf3`）
- **完整提交链（本地，未 push）**：
  1. R1 初版实现：`b01239f`（`b01239faff7bcd453ecce3df7fba8cde8becee2a` — `feat(wzyp,batch-list): add refresh-AT verified auto-listing for extract-link and one-stop`）
  2. R1 全部 11 项阻断修复：`96bcb42`（`96bcb42a9ff1975ae7d53484797d763ff5cb24db` — `fix(wzyp,batch-list): close all R1 review blockers (P0-01 and P1-01..P1-10)`）
  3. R2 唯一 P0 回归修复：`442c618`（`442c6189ef668d06ebdf543be2646ca5d1eb32d2` — `fix(wzyp,batch-list): protect unverified partial-duplicate accounts from false listing and cost clearing (P0-R2-01)`）
  4. 最终封口归档：本提交（更新 `docs/handoff-log.md` 为 `已完成`）
- **技术栈 / 数据库**：Python 3.11 + Flask WebUI + SQLite WAL（`turb.sqlite3`，非 Oracle 19c）+ 原生 JS 模板弹窗
- **上游原则（`AGENTS.md`）**：新增独立扩展模块与数据表，仅通过 `core/db_perf_ext.py` 与极薄回调钩子接入，未修改上游 `core/db.py`、`core/live_check_service.py`、`core/plan_check_service.py`、`webui/app.py`。

### 1. 需求与验收范围

1. **商品与本批成本（动态继承）**：
   - 手动选择链动小铺目标商品，支持为本批所有成功账号统一设置单号成本；
   - 成本输入框默认留空（仅 placeholder 提示商品默认成本），留空传 `unit_cost = None`，**不写死固化到 `accounts.payload.sale_cost`**（且重新上架留空时会清除旧账号覆盖的 `sale_cost`），与商品 `wzyp_goods.default_cost` 保持动态继承（修改商品默认成本后利润/封号亏损自动联动）。
2. **先刷新 AT 验活，确认 Plus 再上架（防重复登录 + 延时队列重试 + 手动补上架）**：
   - 刷新 AT 前置预检：先跳过 `already_sold` / `already_listed` / `deactivated` / 缺密码或 2FA / 无法生成取码链接的账号，不浪费查活与代理资源；
   - 默认强制先刷新 AT，提供可选勾选（默认关闭）「跳过已确认 Plus 且近期查活正常的账号」（需 24h 内查活正常、未发生套餐失败/401、AT 未过期且已确认 Plus）；
   - **防重复登录**：若 AT 刷新成功但仅套餐查询失败，后续延时重试优先使用新 AT 直接调用 `plan_check_service` 重查套餐，**仅当套餐接口返回 401 / AT 过期失效时才回退重新登录刷新 AT**；
   - **选项 2A（非 Plus 延时复查 1 次）**：首次刷新 AT 查到 `free` 时，按配置（默认 60s，设 0 关闭）用新 AT 自动复查 1 次套餐（不重复登录），仍非 Plus 则标记 `not_plus` 不上架；
   - **限流与重试**：独立后台刷新调度线程（起步错峰 + 任务/全局并发上限 + 指数退避带抖动重试）+ 独立单线程串行推送链动小铺（按明细各自商品/成本分组，最多 50 条微批、`<=5` 条走关键词精准反查卡密 ID、推送前本地复核最新停用/套餐状态、遇鉴权/风控限频立即熔断暂停）；
   - 自动重试耗尽或手动停止后，支持在详情页单行一键上架或顶部一键重试全部失败项。
3. **一条龙流式自动上架**：
   - 启动一条龙弹窗可预设自动上架（目标商品、可选本批成本、自动生成取码、重试参数与默认 10s 到账初始缓冲）；
   - 一条龙每确认到账一个账号即刻通过钩子异步入队执行刷新 AT → 验 Plus → 上架，无需等待整批完成；
   - 一键提链仅在进度/历史详情弹窗触发手动一键上架；一条龙同时支持启动弹窗流式预设与详情弹窗手动一键上架/重试。

### 2. 变更文件清单

#### 新增文件
- `core/batch_auto_list_ext.py`：独立状态机、SQLite 独立表（`wzyp_batch_list_jobs` / `wzyp_batch_list_items`）、前置预检、防重复登录重试策略、双后台守护线程（调度器 + 串行小铺消费器）、进程重启恢复与控制 API。
- `webui/batch_auto_list_routes.py`：7 个 WebUI API（`preview` / `start` / `by-source` / `retry-failed` / `pause` / `resume` / `stop`），统一 `Cache-Control: no-store`。
- `webui/templates/batch_auto_list_dialog.html`：共享 `<dialog id="batchAutoListDialog">` 及复用的汇总条/状态列渲染函数。
- `tests/test_batch_auto_list_ext.py`：20 个后端单元与集成测试（隔离临时 SQLite DB，完整覆盖 R1 阻断项回归）。
- `tests/test_batch_auto_list_ui.cjs`：前端模板接入、语法与 VM 行为测试。

#### 修改文件（最小钩子）
- `core/db_perf_ext.py`：挂载 `batch_auto_list_ext.install_db(db)` 与 `install_webui(app)`。
- `core/wzyp_shop_ext.py`：`execute_auto_list` 新增向后兼容参数 `lookup_by_keyword: bool = False` 与 `clear_account_cost_when_none: bool = False`；`<= 5` 条走 `list_cards(keywords=email)` 并按单邮箱独立追踪库存核验完整性；反查遇鉴权/限流不吞异常并透出熔断信号；未核实的 `all_duplicate` 绝不误标已上架。
- `core/one_stop_service.py`：校验并持久化 `auto_list`（`WzypConfigError` 转 `ValueError` 返回 400），`start_run` 创建流式任务（失败时自动标 `failed` 防残留 `queued`），`mark_item_succeeded` 首次成功时异步入队，`get_run_detail` 附加上架状态。
- `webui/one_stop_routes.py`：`_request_options` 白名单允许 `auto_list`。
- `webui/extract_link_routes.py`：详情接口附加上架任务与账号小铺状态。
- `webui/templates/index.html`、`webui/templates/index_legacy.html`：引入 `batch_auto_list_dialog.html`。
- `webui/templates/extract_link_batch.html`：进度/历史弹窗新增「一键上架小铺」按钮（空筛选禁用并拦截）、实时汇总条、小铺状态列及活跃上架轮询支持。
- `webui/templates/one_stop_dialog.html`：启动弹窗新增自动上架预设折叠区与未配置校验；进度弹窗新增「一键上架小铺」按钮、实时汇总条、小铺状态列及轮询保活。

### 3. R1 跨模型复审分诊与修复清单

经逐项核对代码与 Rule 1 阻断标准，R1 报告的 **1 项 P0 + 10 项强 P1 全部接受修复**，**10 项 `[F1]`–`[F10]` 严格转后续工单（本轮不改）**：

- **`[P0-01]` 已关闭**：单行手动上架（`triggerBatchAutoListSingle`）显式传 `mode='manual'`；后端 `start_batch_auto_list` 只要限定了 `account_ids` 一律保持 `manual`，绝不因来源一条龙运行中而静默开启 `auto_stream`。
- **`[强P1-01]` 已关闭**：`extract_link_batch.html` 在有筛选词且匹配数为 0 时禁用并拦截上架入口；`batch_auto_list_dialog.html` 严格区分 `null`（整批）与 `[]`（空范围），空范围不发无范围请求且禁用提交。
- **`[强P1-02]` 已关闭**：`_claim_next_shop_batch` 与 `_process_shop_batch` 严格按明细自身的 `(goods_id, unit_cost)` 分组领取与推送（利用 SQLite `unit_cost IS ?`）；子集操作不覆盖父任务默认商品/成本，重试未显式改商品/成本时保留明细原配置。
- **`[强P1-03]` 已关闭**：`_is_recently_live_confirmed_plus` 校验排除 `plan_check_status='failed'` / `plan_check_ok=False` / `plan_check_http_status=401` / `token_expired=True`；`_run_refresh_step_for_item` 仅首次 `ACTION_REFRESH_AT` 且未重试时允许快速放行；`_enqueue_items_in_conn` 失败重试优先尊重已持久化 `next_action`；`_is_confirmed_plus` 在本次 `plan_res` 明确返回套餐时不被旧账号字段反向覆盖。
- **`[强P1-04]` 已关闭**：`_enqueue_items_in_conn` 在复用本轮新 AT 重试失败的 `recheck_free_plan` 时保留 `next_action=recheck_free_plan` 与 `free_rechecked=1`，复查仍 `free` 直接收口 `not_plus`，不再触发第二次延时复查。
- **`[强P1-05]` 已关闭**：`on_one_stop_item_succeeded` 在写事务内复核父任务最新状态，允许 `paused` 状态下幂等记录新到账明细（不擅自解除暂停）；`ensure_one_stop_stream_job`、`start_batch_auto_list`（`auto_stream`）与 `resume_job` 均在 `BEGIN IMMEDIATE` 写事务内通过 `_reconcile_one_stop_succeeded_in_conn` 补齐已到账账号，消除并发漏单窗口。
- **`[强P1-06]` 已关闭**：`stop_job` 取消流式订阅（`mode='manual'`）并为在途 `refreshing_at`/`listing` 项打上独立 `skip_code='stop_requested'` 标记；`_item_job_is_stopped` 同时判断父状态与 `stop_requested`；`retry_failed_items` 与子集 `start_batch_auto_list` 禁止静默解除 `paused` 熔断（前端同步禁用 paused 态重试失败按钮并提示先点「继续上架」）；`recover_interrupted_jobs` 对 `stopped`/`stop_requested` 下的 `refreshing_at` 收口为可重试 `failed`。
- **`[强P1-07]` 已关闭**：`_process_shop_batch_group` 推送前本地复核最新账号状态，对已变 `deactivated` 标 `skipped(deactivated)`、对最新非 Plus 标 `not_plus`，拦截不上架。
- **`[强P1-08]` 已关闭**：`wzyp_shop_ext.execute_auto_list` 新增向后兼容参数 `clear_account_cost_when_none=False`，批次留空成本时传 `True`，同事务清除账号旧 `sale_cost` 并保持 `wzyp_listings.unit_cost=NULL`，利润与封号亏损均真正动态继承商品默认成本。
- **`[强P1-09]` 已关闭**：`wzyp_shop_ext.execute_auto_list` 按单邮箱独立记录 `verified_complete_emails`，反查遇 `WzypAuthError`/`WzypRateLimitError` 记录并回传 `circuit_break_error`（同时先落盘已成功添加卡密防重推），`all_duplicate` 且未核实标 `remote_duplicate_unverified` 绝不误标已上架；`_process_shop_batch_group` 收到熔断信号立即暂停任务并放回未核实项。
- **`[强P1-10]` 已关闭**：`one_stop_service._validate_request` 将 `WzypConfigError` 转为 `ValueError`（路由映射 HTTP 400）；`one_stop_dialog.html` 提交前同步校验 `osAutoListConfigured`。

### 4. 自动化验证结果

- `python -m py_compile ...`：通过（0 错误）
- `python -m unittest tests.test_batch_auto_list_ext tests.test_wzyp_shop_ext tests.test_one_stop tests.test_batch_extract_link -v`：**70 tests OK**
- `python -m unittest tests.test_ban_monitor_ext -v`：**7 tests OK**
- `node tests/test_batch_auto_list_ui.cjs`、`test_one_stop_ui.cjs`、`test_extract_link_batch_ui.cjs`、`test_wzyp_shop_ui.cjs`：**4/4 全部通过**
- 正式库 `turb.sqlite3` 隔离校验：0 测试残留

### 5. 跨模型复审记录与后续工单

- **R1 复审**：已完成（针对 `b01239f`，发现 1 P0 + 10 强 P1 + 10 `[F*]`；全部 11 项阻断项已在 `96bcb42` 修复并由 R2 确认关闭）
- **R2 复审**：已完成（针对 `96bcb42`，确认 R1 全部 11 项关闭；发现唯一 P0 回归 `[P0-R2-01]`：部分重复且反查中断时误清未上架账号显式 `sale_cost` 并标 `listed`；新增 2 项非阻断工单 `[F11]`、`[F12]`）
- **R3 定向封口验收**：**已通过（R3 FINAL PASS，准予收网）**
  - 独立复审方针对 `442c618`（`442c6189ef668d06ebdf543be2646ca5d1eb32d2`）执行 R2/R3 同条件差分复现及 6 类部分重复组合回归，确认 `[P0-R2-01]` 彻底关闭、新增阻断项 0、新增非阻断工单 0；独立复跑 77 个 Python 单测与 4 套 Node UI 测试全部通过。
- **剩余阻断项**：0
- **后续工单 `[F*]`（非阻断，全部延期登记，共 12 项）**：
  - `[F1]` 共享弹窗调整配置时保留/支持配置 `initial_delay_sec`
  - `[F2]` 弹窗切换批次异步加载时清除旧商品与提交按钮短暂残留；一条龙启动弹窗高级选项统一复位
  - `[F3]` 已有任务回填配置后同步重算预览，并区分已在流水线中的明细
  - `[F4]` 非规范手工构造 JSON 类型（如列表/对象充当 `goods_id`/`source_run_id`、字符串 `"false"`）统一 400 校验
  - `[F5]` 领取阶段 SQLite 写异常时的内存并发计数回滚保护与零值键清理
  - `[F6]` 多任务大批量调度公平性（避免 `LIMIT 32` 饥饿与 50ms 密集唤醒）
  - `[F7]` 同库多端口并发启动 WebUI 时的库级恢复互斥
  - `[F8]` 既有小铺写回事务内复核账号最新 `sold` 状态（防与订单同步交错覆盖，基准版本既有行为）
  - `[F9]` 同邮箱多张在售历史卡密时的 `remote_card_id` 精确内容匹配
  - `[F10]` 既有提链/一条龙详情接口与全局 401 响应统一 `Cache-Control: no-store`
  - `[F11]` 已有任务的子集提交除商品/成本外的其他执行选项（如 `skip_confirmed_plus`/`auto_generate_otp`）作用范围统一
  - `[F12]` 已在途小铺请求遇熔断写回时同步尊重逐项 `stop_requested` 停止标记
