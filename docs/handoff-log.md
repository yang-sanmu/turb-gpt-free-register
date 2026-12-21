# 交付与跨模型复审日志（Handoff Log）

## 阶段：一键提链 & 一条龙 联动链动小铺验活自动上架（`batch-auto-list`）

- **状态**：`R1 待复审`
- **基准提交**：`15e347f`（`feat(ban-monitor): add incremental ban email sync, wzyp stock cleanup, reissue alerts, and 1/3/5d ban rates`）
- **初版提交**：见当前 R1 初版提交（R2 封口后回填完整提交链，仅本地 commit，不 push）
- **技术栈 / 数据库**：Python 3.11 + Flask WebUI + SQLite WAL（`turb.sqlite3`，非 Oracle 19c）+ 原生 JS 模板弹窗
- **上游原则（`AGENTS.md`）**：新增独立扩展模块与数据表，仅通过 `core/db_perf_ext.py` 与极薄回调钩子接入，未修改上游 `core/db.py`、`core/live_check_service.py`、`core/plan_check_service.py`、`webui/app.py`。

### 1. 需求与验收范围

1. **商品与本批成本（动态继承）**：
   - 手动选择链动小铺目标商品，支持为本批所有成功账号统一设置单号成本；
   - 成本输入框默认留空（仅 placeholder 提示商品默认成本），留空传 `unit_cost = None`，**不写死固化到 `accounts.payload.sale_cost`**，与商品 `wzyp_goods.default_cost` 保持动态继承（修改商品默认成本后利润/封号亏损自动联动）。
2. **先刷新 AT 验活，确认 Plus 再上架（防重复登录 + 延时队列重试 + 手动补上架）**：
   - 刷新 AT 前置预检：先跳过 `already_sold` / `already_listed` / `deactivated` / 缺密码或 2FA / 无法生成取码链接的账号，不浪费查活与代理资源；
   - 默认强制先刷新 AT，提供可选勾选（默认关闭）「跳过已确认 Plus 且近期查活正常的账号」（需 24h 内查活正常、AT 未过期且已确认 Plus）；
   - **防重复登录**：若 AT 刷新成功但仅套餐查询失败，后续延时重试优先使用新 AT 直接调用 `plan_check_service` 重查套餐，**仅当套餐接口返回 401 / AT 过期失效时才回退重新登录刷新 AT**；
   - **选项 2A（非 Plus 延时复查 1 次）**：首次刷新 AT 查到 `free` 时，按配置（默认 60s，设 0 关闭）用新 AT 自动复查 1 次套餐（不重复登录），仍非 Plus 则标记 `not_plus` 不上架；
   - **限流与重试**：独立后台刷新调度线程（起步错峰 + 任务/全局并发上限 + 指数退避带抖动重试）+ 独立单线程串行推送链动小铺（最多 50 条微批、`<=5` 条走关键词精准反查卡密 ID、遇鉴权/风控限频立即熔断暂停）；
   - 自动重试耗尽或手动停止后，支持在详情页单行一键上架或顶部一键重试全部失败项。
3. **一条龙流式自动上架**：
   - 启动一条龙弹窗可预设自动上架（目标商品、可选本批成本、自动生成取码、重试参数与默认 10s 到账初始缓冲）；
   - 一条龙每确认到账一个账号即刻通过钩子异步入队执行刷新 AT → 验 Plus → 上架，无需等待整批完成；
   - 一键提链与一条龙进度/历史详情弹窗均支持手动点击「一键上架小铺」、查看实时汇总条与单账号小铺状态列。

### 2. 变更文件清单

#### 新增文件
- `core/batch_auto_list_ext.py`：独立状态机、SQLite 独立表（`wzyp_batch_list_jobs` / `wzyp_batch_list_items`）、前置预检、防重复登录重试策略、双后台守护线程（调度器 + 串行小铺消费器）、进程重启恢复与控制 API。
- `webui/batch_auto_list_routes.py`：7 个 WebUI API（`preview` / `start` / `by-source` / `retry-failed` / `pause` / `resume` / `stop`），统一 `Cache-Control: no-store`。
- `webui/templates/batch_auto_list_dialog.html`：共享 `<dialog id="batchAutoListDialog">` 及复用的汇总条/状态列渲染函数。
- `tests/test_batch_auto_list_ext.py`：10 个后端单元与集成测试（隔离临时 SQLite DB）。
- `tests/test_batch_auto_list_ui.cjs`：前端模板接入、语法与 VM 行为测试。

#### 修改文件（最小钩子）
- `core/db_perf_ext.py`：挂载 `batch_auto_list_ext.install_db(db)` 与 `install_webui(app)`。
- `core/wzyp_shop_ext.py`：`execute_auto_list` 新增向后兼容参数 `lookup_by_keyword: bool = False`，`<= 5` 条小批推送走 `list_cards(keywords=email)` 避免 30 页全表扫描。
- `core/one_stop_service.py`：校验并持久化 `auto_list`，`start_run` 创建流式任务（失败时自动标 `failed` 防残留 `queued`），`mark_item_succeeded` 首次成功时异步入队，`get_run_detail` 附加上架状态。
- `webui/one_stop_routes.py`：`_request_options` 白名单允许 `auto_list`。
- `webui/extract_link_routes.py`：详情接口附加上架任务与账号小铺状态。
- `webui/templates/index.html`、`webui/templates/index_legacy.html`：引入 `batch_auto_list_dialog.html`。
- `webui/templates/extract_link_batch.html`：进度/历史弹窗新增「一键上架小铺」按钮、实时汇总条、小铺状态列及活跃上架轮询支持。
- `webui/templates/one_stop_dialog.html`：启动弹窗新增自动上架预设折叠区；进度弹窗新增「一键上架小铺」按钮、实时汇总条、小铺状态列及轮询保活。

### 3. 自检 Review 修复记录

1. **一键提链完成态轮询遗漏**：`extract_link_batch.html` 定时轮询原仅在提链运行中触发，对已完成提链发起「一键上架小铺」时界面不会自动刷新；已补充活跃上架任务判断，并在切换批次时清空汇总栏。
2. **暂停/停止状态停止无效轮询**：`one_stop_dialog.html` 与 `extract_link_batch.html` 改为按 `status === 'active' || refreshing_at_count > 0 || listing_count > 0` 保活，避免熔断暂停后无限轮询。
3. **停止任务与在途刷新线程竞态**：`core/batch_auto_list_ext.py` 在写回 `waiting_delay` / `queued_list` 时校验父任务非 `stopped`，避免停止后产生幽灵在途项，同时保留 `next_action` 与 `at_refreshed` 以便手动补上架复用已刷结果；熔断暂停也不再覆盖已 `stopped` 任务。
4. **一条龙启动失败原子性**：`core/one_stop_service.py` 在 `ensure_one_stop_stream_job` 异常时自动回滚标记 `one_stop_runs` 为 `failed`，避免残留 `queued` 僵尸任务阻塞后续启动。
5. **共享弹窗表单残留与流式配置调整**：`batch_auto_list_dialog.html` 每次打开先重置默认值再按 `existing_job` 回填；汇总条「调整配置」透传 `job.mode`，流式任务 0 待处理项时仍可保存新商品/成本。
6. **测试隔离修复**：修正 `tests/test_batch_auto_list_ext.py` 通过 `db._ACCOUNTS_JSON` 完整隔离临时 SQLite 数据库（与 `test_wzyp_shop_ext.py` 对齐），并核验正式库零残留。

### 4. 自动化验证结果

- `python -m py_compile ...`：通过（0 错误）
- `python -m unittest tests.test_batch_auto_list_ext tests.test_wzyp_shop_ext tests.test_one_stop tests.test_batch_extract_link -v`：**60 tests OK**
- `node tests/test_batch_auto_list_ui.cjs`、`test_one_stop_ui.cjs`、`test_extract_link_batch_ui.cjs`、`test_wzyp_shop_ui.cjs`：**4/4 全部通过**

### 5. 跨模型复审记录与后续工单

- **R1 复审**：待执行
- **R2 封口**：待执行
- **后续工单 `[F*]`**：暂无
