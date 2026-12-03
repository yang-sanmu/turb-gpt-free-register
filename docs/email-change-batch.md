# 一键换绑邮箱

账号管理工具栏新增「一键换绑邮箱」，新旧页面均可使用，沿用账号任务进度与历史面板。

- 支持当前归档范围的全部账号、当前筛选结果（跨页）、已勾选账号、最近一次换绑失败的账号。
- 历史任务的「重试换绑失败项」仅重试该任务中失败的账号，保留上次邮箱来源与域名选项；已删除、已换邮箱或后来成功的账号不再重试。
- 选择新邮箱来源，可配置 1–32 个并发线程。已废、忙碌账号自动排除。
- 进度每 5 秒刷新，记录处理数量、换绑成功/失败、跳过数量和失败原因。关闭弹窗后继续运行，返回账号页可恢复进度。

## 跳过同域名邮箱账号

勾选后，按账号邮箱 `@` 后的完整域名匹配，忽略大小写。例如填写 `zhiaojiyun.com` 会排除 `user@zhiaojiyun.com` 和 `user@ZHIAOJIYUN.COM`，不会排除 `user@sub.zhiaojiyun.com` 或 `user@notzhiaojiyun.com`。

Cloudflare 域名邮箱、Cloudflare Worker、CloudMail、Remail 会自动填入各自配置的域名，也可手动填写多个域名。动态分配域名且未配置固定域名的来源需要手动指定；这里的域名仅用于跳过账号，不改变新邮箱的生成配置。

预览显示排除数量，启动时再次确认账号范围并保存域名快照。执行前再次检查账号邮箱，避免排队期间已经换到目标域名的账号被重复换绑。因域名排除的账号不进入任务执行总数。

## 结果与重试

换绑沿用已有流程，需要当前 AT；缺少 AT 记为换绑失败，不会领取新邮箱。可先查活刷新 AT 后重试。

任务成功/失败统计仅表示邮箱换绑结果。换绑成功后自动查活刷新 AT；后续查活异常不会把已经成功的换绑改为失败。查活结果在账号状态和换绑日志中查看。

任务记录与失败明细保存在现有账号任务表中，服务重启保留已完成统计，中断的任务不自动重新提交。

## 验证

- `python -m unittest discover -s tests -p "test_email_change*.py"`
- `python -m unittest discover -s tests -p "test_account_inspection*.py"`
- `node tests/test_account_inspection_ui.cjs`
- `python tests/browser_account_inspection_check.py`（需要 Playwright 与 Chrome）

测试使用临时数据库与模拟邮箱/网络接口，不对真实账号执行换绑。
