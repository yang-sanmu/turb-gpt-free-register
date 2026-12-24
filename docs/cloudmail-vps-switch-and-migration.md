# Cloud Mail 双模式切换与 VPS 迁移运维手册

本文档用于指导本套自建邮箱系统在 **VPS 自托管模式（新模式）** 与 **纯 Cloudflare 免费版（老模式）** 之间安全切换，以及在 **更换/迁移新 VPS** 时无损迁移。

适用场景：
1. **彻底回归白嫖路线**：不再使用 VPS，切回老模式（纯 CF 免费版，配合本次同步完成的省额优化）。
2. **VPS 到期 / 临时故障过渡**：先临时切回老模式保证不丢验证码，后续 VPS 恢复后再切回新模式。
3. **购买了新 VPS 需要迁移**：把服务、数据、隧道平滑搬迁到新机器（支持“无损平移”和“旧机失联重装”两种方式）。

> **核心承诺**：无论切回老模式、切回新模式还是更换 VPS，只要保持 CF 账号 #2 的 `cloudmail-otp-gateway` 域名与 `SIGNING_SECRET` 不变、并遵守下文的 **`email_id` 水位线铁律**，**已发给买家的所有历史接码链接全部继续有效，无需重新生成。**

---

## 一、整体架构与「三个总开关」速查

```mermaid
flowchart LR
    SMTP["发件方 SMTP (OpenAI / iCloud / ...)"] --> CF1["CF 账号 #1 Email Routing<br/>(zhiaojiyun.com / 522eeff.tech)"]
    CF1 -- "新模式 Catch-All" --> Relay["cloud-mail-vps-relay<br/>(0 D1/KV/DO 消耗)"]
    Relay -- "HTTPS /_internal/email-ingest" --> Tunnel["Cloudflare Tunnel<br/>inbox.zhiaojiyun.com"]
    Tunnel --> VPS["VPS 本地 cloud-mail-vps<br/>(127.0.0.1:8787 + 本地 SQLite)"]
    CF1 -. "老模式 Catch-All" .-> OldCF["老 CF #1 cloud-mail Worker<br/>(mail.zhiaojiyun.com + CF D1)"]

    App["本地主程序 gpt-free-register<br/>(.env: CLOUDMAIL_API_BASE)"] --> Backend["当前生效后端<br/>(inbox 或 mail)"]
    GW["CF 账号 #2 取码网关<br/>cloudmail-otp-gateway<br/>(Secret: CLOUDMAIL_API_BASE)"] --> Backend
```

### 两种模式对比

| 维度 | 新模式（VPS 自托管） | 老模式（纯 CF 免费版） |
| --- | --- | --- |
| 邮箱访问与 API 域名 | `https://inbox.zhiaojiyun.com` | `https://mail.zhiaojiyun.com` |
| CF #1 Email Routing Catch-All 目标 | `cloud-mail-vps-relay` | `cloud-mail` |
| 邮件存储与定期清理 | VPS 本地 SQLite（`/var/lib/cloud-mail`，默认 7 天） | CF #1 D1 数据库（按后台设置定期清理） |
| CF #1 免费额度消耗 | 仅 1 次 Worker 请求/封信，**0 D1/KV/DO 消耗** | 经优化后每封仅约 4 行 D1 写入 + 增量读 |
| 原版 Vue 后台 / 搜索 / 封号监控 / Plus 确认 | 全部原样可用 | 全部原样可用 |
| 细微差异 | WebUI 的“邮箱转发 forward”与 CF 原生发信为 CF 专属；AI 提码无绑定自动降级为空；TG/Webhook/Resend 发信正常 | 全功能原生支持，受 CF 免费版每日 D1 读写上限约束 |

### 三个总开关一览（切换模式 = 同步修改这 3 处）

| 序号 | 开关位置 | 新模式（VPS）值 | 老模式（纯 CF）值 |
| --- | --- | --- | --- |
| **开关 1** | **CF 账号 #1** 控制台 → 分别进入 `zhiaojiyun.com` 与 `522eeff.tech` → 电子邮件路由 → 路由规则 → **Catch-all** | 发送到 Worker：`cloud-mail-vps-relay` | 发送到 Worker：`cloud-mail` |
| **开关 2** | 本地 `e:\gpt-free-register\.env` → `CLOUDMAIL_API_BASE`（改完需重启 `web.py`） | `https://inbox.zhiaojiyun.com` | `https://mail.zhiaojiyun.com` |
| **开关 3** | **CF 账号 #2** `cloudmail-otp-gateway` Worker 的 Secret `CLOUDMAIL_API_BASE` | `https://inbox.zhiaojiyun.com` | `https://mail.zhiaojiyun.com` |

> **重要提醒**：`e:\cloudmail-otp-gateway` 与 `e:\cloud-mail` 分别属于 **两个不同的 Cloudflare 账号**：
> - **CF 账号 #1**：托管 `zhiaojiyun.com` / `522eeff.tech`、老 `cloud-mail` Worker、新 `cloud-mail-vps-relay` Worker、Cloudflare Tunnel。
> - **CF 账号 #2**：托管 `cloudmail-otp-gateway` Worker。
>
> 每次执行 `wrangler` 命令前，务必先执行 `npx wrangler whoami` 确认当前登录的是 CF #1 还是 CF #2，如需切换先运行 `npx wrangler login`。

---

## 二、切换前必读：`email_id` 水位线单调递增铁律

这是切换模式和重装 VPS 时**最容易踩的隐蔽大坑**：

- 本地 `gpt-free-register` 的封号监控（`ban_monitor_state.last_email_id`）、Plus 订阅邮件确认（`wzyp_plan_email_sync_state.last_email_id`）以及买家浏览器里已打开的 `/view` 接码页（`after_id`），都依赖 `email_id` **单调递增**。
- 如果当前正在用的数据库最大 `email_id` 是 `125000`，而你切到了另一个数据库，它的自增 ID 还停在 `75000`，那么新收进来的邮件 ID（`75001`、`75002`...）都会小于 `125000`，导致：
  1. 封号监控与 Plus 邮件确认**静默跳过所有新邮件**；
  2. 买家已打开的接码页点「接新码」刷不到新验证码。

**铁律**：每次跨库切换（新 → 老、老 → 新、或重装空库的新 VPS），**切流量之前，必须先把目标库的 `email` 表 `sqlite_sequence` 垫高到 `当前最大 email_id + 50000` 以上！**

### 如何查询当前全局最大水位线（Windows PowerShell）

如果当前源库还能访问，直接查它的最新一封邮件 ID；如果源 VPS 已经失联，直接查本地 `turb.sqlite3` 记录的最高水位（两者取较大值再 `+ 50000`）：

```powershell
@'
import sqlite3, requests
from pathlib import Path

env = {}
for line in Path(r"e:\gpt-free-register\.env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")

max_id = 0
# 1. 查本地 turb.sqlite3 记录的水位
db_path = Path(r"e:\gpt-free-register\data\turb.sqlite3")
if db_path.exists():
    conn = sqlite3.connect(db_path)
    for tbl in ("ban_monitor_state", "wzyp_plan_email_sync_state"):
        try:
            row = conn.execute(f"SELECT value FROM {tbl} WHERE key = 'last_email_id'").fetchone()
            if row and str(row[0]).isdigit():
                print(f"local {tbl}.last_email_id =", row[0])
                max_id = max(max_id, int(row[0]))
        except Exception:
            pass
    conn.close()

# 2. 尝试查当前在线后端的最大 emailId
base = env.get("CLOUDMAIL_API_BASE", "").rstrip("/")
token = env.get("CLOUDMAIL_AUTH_TOKEN", "")
if base and token:
    try:
        r = requests.post(
            f"{base}/api/public/emailList",
            headers={"Authorization": token, "Content-Type": "application/json"},
            json={"type": 0, "isDel": 0, "num": 1, "size": 1, "timeSort": "desc", "includeBody": False},
            timeout=10,
        )
        rows = (r.json() or {}).get("data") or []
        if rows:
            remote_id = int(rows[0].get("emailId") or 0)
            print(f"remote ({base}) max emailId =", remote_id)
            max_id = max(max_id, remote_id)
    except Exception as exc:
        print("remote query skipped:", exc)

target_seq = max_id + 50000
print(f"\n>>> 建议目标库垫高后的 sqlite_sequence 值: {target_seq}")
'@ | & 'e:\gpt-free-register\.venv\Scripts\python.exe' -
```

---

## 三、场景一：从「新模式（VPS）」切回「老模式（纯 CF 免费版）」

适用：**不再使用 VPS 回归白嫖**，或 **VPS 到期/故障临时切回老模式**。

### 第 1 步：查出目标水位值 `<TARGET_SEQ>`

先运行上面第二节的 PowerShell 脚本，记下输出的 `<TARGET_SEQ>`（例如 `200000`）。

### 第 2 步：升级老 CF #1 `cloud-mail` 并垫高 D1 水位（关键！）

> **为什么首次切回必须先升级老 CF #1？**
> 1. VPS 模式已经让本地 `ban_monitor_state` 启用了新版元数据游标（`cloudmail_meta_supported=1`），老 CF #1 同步部署最新代码后可直接走 `afterEmailId` + `includeBody=false` + 通配查询优化，避免回退扫描。
> 2. 同步执行 `0003` 索引迁移后，老 CF #1 D1 单封写入从 6 行降到 4 行，并启用 KV 60 秒缓存和全部 OpenAI 噪声静默丢弃，白嫖免费额度更耐扛。

```powershell
cd e:\cloud-mail\mail-worker

# 1. 登录并确认当前是 CF 账号 #1（托管 zhiaojiyun.com 的账号）
npx wrangler login
npx wrangler whoami

# 2. 执行幂等索引减写迁移（已执行过再次运行完全安全）
npx wrangler d1 execute mail --remote --file migrations/0003_drop_redundant_email_indexes.sql

# 3. 部署最新省额版 cloud-mail 到老 CF #1
npx wrangler deploy

# 4. 垫高老 CF #1 D1 的 email 自增水位（把 200000 替换为你第 1 步算出的 <TARGET_SEQ>）
npx wrangler d1 execute mail --remote --command "DELETE FROM sqlite_sequence WHERE name = 'email'; INSERT INTO sqlite_sequence (name, seq) VALUES ('email', 200000);"

# 5. 核验老 CF #1 当前 seq 与服务健康
npx wrangler d1 execute mail --remote --command "SELECT name, seq FROM sqlite_sequence WHERE name = 'email';"
curl.exe -s https://mail.zhiaojiyun.com/api/setting/websiteConfig
```

> **核对公共 API 令牌（通常无需改动）**：确保老 CF #1 的 `PUBLIC_KEY` 与 `e:\gpt-free-register\.env` 里的 `CLOUDMAIL_AUTH_TOKEN` 一致。可用下面命令快速验证返回 `"code":200`（不会打印令牌）：
> ```powershell
> @'
> import requests
> from pathlib import Path
> env = dict(l.split("=",1) for l in Path(r"e:\gpt-free-register\.env").read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#") and "=" in l)
> tok = env["CLOUDMAIL_AUTH_TOKEN"].strip().strip('"').strip("'")
> r = requests.post("https://mail.zhiaojiyun.com/api/public/emailList", headers={"Authorization": tok}, json={"type":0,"isDel":0,"num":1,"size":1,"includeBody":False}, timeout=10)
> print(r.status_code, r.json().get("code"))
> '@ | & 'e:\gpt-free-register\.venv\Scripts\python.exe' -
> ```

### 第 3 步：切换三个总开关到老模式

1. **开关 1（CF 账号 #1 网页后台）**：
   - 分别进入 **`zhiaojiyun.com`** 和 **`522eeff.tech`** 两个域名：
   - 左侧菜单：**电子邮件 → 电子邮件路由 → 路由规则 → Catch-all（全部拦截）→ 编辑**；
   - 将目标 Worker 从 `cloud-mail-vps-relay` 改回 **`cloud-mail`**，点击保存。
   - **切记两个域名都要改！**
2. **开关 2（本地主程序 `.env`）**：
   - 打开 `e:\gpt-free-register\.env`，修改：
     ```env
     CLOUDMAIL_API_BASE=https://mail.zhiaojiyun.com
     ```
   - **重启 `web.py`** 使新环境变量生效。
3. **开关 3（CF 账号 #2 取码网关）**：
   ```powershell
   cd e:\cloudmail-otp-gateway

   # 切换到 CF 账号 #2（托管 cloudmail-otp-gateway 的账号）
   npx wrangler login
   npx wrangler whoami

   # 更新上游地址 Secret 为老域名
   "https://mail.zhiaojiyun.com" | npx wrangler secret put CLOUDMAIL_API_BASE
   ```

### 第 4 步：切回后验证清单

- [ ] 用任意外部邮箱往 `test@zhiaojiyun.com` 和 `test@522eeff.tech` 各发一封测试信。
- [ ] 打开老后台 `https://mail.zhiaojiyun.com`，确认两封测试信都在几秒内收到，且 `emailId > <TARGET_SEQ>`。
- [ ] 在本地主程序跑一次查活/取码 + 手动点一次「封号监控同步」，确认无报错。
- [ ] 打开任意历史买家接码链接，确认页面正常打开且不报上游错误。
- [ ] 在主程序侧边栏观察 CF #1 免费额度面板，确认 D1 写入/读取增长处于预期低水位。

### 第 5 步（可选）：彻底弃用 VPS 时的清理

如果只是**临时切回老模式**，VPS 侧不需要任何清理。
如果决定**彻底回归白嫖、不再用 VPS**：
1. 在 VPS 上停用并关闭开机自启（**绝不触碰 `sing-box`**）：
   ```bash
   sudo systemctl disable --now cloud-mail-vps cloudflared-mail
   ```
2. （可选）在 CF 账号 #1 → Zero Trust → 网络 → Tunnels 中删除 `sg-mail-vault`，并在 `zhiaojiyun.com` DNS 记录里删除 `inbox`（及如有残留的 `vps-mail`）CNAME 记录。`cloud-mail-vps-relay` Worker 闲置 0 费用，可保留也可删除。

---

## 四、场景二：从「老模式（CF）」再切回「新模式（VPS）」

适用：VPS 续费/恢复后，想再次切回 0 D1 消耗的 VPS 自托管模式。

### 第 1 步：确认 VPS 服务健康并更新代码（按需）

```bash
ssh <你的VPS别名> "sudo systemctl status cloud-mail-vps cloudflared-mail --no-pager && curl -s http://127.0.0.1:8787/_internal/health"
```
在本地 Windows 确认公网隧道通畅：
```powershell
curl.exe -s https://inbox.zhiaojiyun.com/_internal/health
# 期望输出: {"ok":true,"service":"cloud-mail"}
```

### 第 2 步：垫高 VPS 的 `email_id` 水位线（关键！）

1. 在老模式运行期间，老 CF #1 的 `email_id` 会继续增长。先运行第二节的 PowerShell 脚本，得到比老 CF #1 当前最大 ID 高至少 `50000` 的 `<TARGET_SEQ>`。
2. 直接修改 VPS 上的 `/etc/cloud-mail/config.json` 中的 `"min_email_id"` 并重启 `cloud-mail-vps`（`server.mjs` 启动时会自动把本地 SQLite 的 `sqlite_sequence` 垫高到该值，无需手写 SQL）：
   ```bash
   # 在 VPS 上执行（把 300000 替换为你的 <TARGET_SEQ>）
   sudo /opt/node22/bin/node -e "
   const fs = require('fs');
   const p = '/etc/cloud-mail/config.json';
   const c = JSON.parse(fs.readFileSync(p, 'utf8'));
   c.min_email_id = 300000;
   fs.writeFileSync(p, JSON.stringify(c, null, 2) + '\n', { mode: 0o600 });
   "
   sudo systemctl restart cloud-mail-vps
   sudo journalctl -u cloud-mail-vps -n 15 --no-pager
   # 确认日志出现: [bootstrap] Advanced email sqlite_sequence from ... to 300000
   ```

### 第 3 步：切换三个总开关回新模式

1. **开关 1（CF 账号 #1 网页后台）**：
   - 分别进入 **`zhiaojiyun.com`** 和 **`522eeff.tech`** → 电子邮件路由 → 路由规则 → **Catch-all** → 编辑 → 目标 Worker 改为 **`cloud-mail-vps-relay`** → 保存。
2. **开关 2（本地主程序 `.env`）**：
   - 将 `e:\gpt-free-register\.env` 的 `CLOUDMAIL_API_BASE` 改为 `https://inbox.zhiaojiyun.com`，**重启 `web.py`**。
3. **开关 3（CF 账号 #2 取码网关）**：
   ```powershell
   cd e:\cloudmail-otp-gateway
   npx wrangler login    # 登录 CF 账号 #2
   npx wrangler whoami
   "https://inbox.zhiaojiyun.com" | npx wrangler secret put CLOUDMAIL_API_BASE
   ```

### 第 4 步：切回后验证

- [ ] 发测试信到 `zhiaojiyun.com` 与 `522eeff.tech`，打开 `https://inbox.zhiaojiyun.com` 确认几秒内收到，且 `emailId > <TARGET_SEQ>`。
- [ ] 跑一次查活 / 注册 / 封号监控同步 / 历史买家接码页，确认全部正常。
- [ ] 次日观察 CF #1 额度面板：D1 读写接近 0%，仅 `cloud-mail-vps-relay` 有 Worker 请求。

---

## 五、场景三：更换 / 迁移到新 VPS

新 VPS 推荐配置：
- 系统：Debian 12 / 13 或 Ubuntu 22.04 / 24.04（`x86_64` 或 `arm64` 均可）。
- 内存：1 GB RAM 及以上（若为 1 GB 机器，强烈建议开启 1 GB Swap）。
- **网络安全**：**不需要**在云厂商防火墙开放 8787 端口，**不需要**把新 VPS IP 配进公网 DNS A 记录（全部通过 `cloudflared` 出站加密隧道访问）。

根据旧 VPS 是否还能 SSH 登录，分为 **方案 A（无损平移，强烈推荐）** 和 **方案 B（旧机失联，干净重装）**。

---

### 准备工作（方案 A / B 通用）：在新 VPS 安装基础运行环境

SSH 登录新 VPS 后执行：

```bash
set -euo pipefail

# 1. 如新机器是 1GB RAM 且未开 Swap，先开 1GB Swap（已有可跳过）
if ! swapon --show | grep -q .; then
  sudo fallocate -l 1G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
fi

# 2. 安装独立 Node.js 22 LTS 到 /opt/node22（Miniflare v5 需要 Node 22+）
ARCH=$(uname -m)
case "$ARCH" in
  x86_64)  NODE_ARCH="x64" ;;
  aarch64) NODE_ARCH="arm64" ;;
  *) echo "Unsupported arch: $ARCH"; exit 1 ;;
esac
NODE_VER="v22.24.0"
curl -fsSLO "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-${NODE_ARCH}.tar.xz"
sudo mkdir -p /opt/node22
sudo tar -xJf "node-${NODE_VER}-linux-${NODE_ARCH}.tar.xz" --strip-components=1 -C /opt/node22
rm -f "node-${NODE_VER}-linux-${NODE_ARCH}.tar.xz"
/opt/node22/bin/node -v

# 3. 安装 cloudflared
case "$ARCH" in
  x86_64)  CF_ARCH="amd64" ;;
  aarch64) CF_ARCH="arm64" ;;
esac
curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}.deb" -o /tmp/cloudflared.deb
sudo dpkg -i /tmp/cloudflared.deb
rm -f /tmp/cloudflared.deb
cloudflared --version

# 4. 创建程序、配置与数据目录（把下面的 admin 替换为你新 VPS 的运行用户名）
APP_USER="$(whoami)"
sudo mkdir -p /opt/cloud-mail/bundle /opt/cloud-mail/dist /etc/cloud-mail /var/lib/cloud-mail /etc/cloudflared
sudo chown -R "${APP_USER}:${APP_USER}" /opt/cloud-mail /etc/cloud-mail /var/lib/cloud-mail
sudo chmod 700 /etc/cloud-mail
```

从本地 Windows 重新打包并上传程序文件到新 VPS（把 `<NEW_VPS>` 换成你的新 SSH 别名）：

```powershell
# 1. 本地构建最新 Worker bundle 与 Vue 前端 dist
cd e:\cloud-mail\mail-worker
npx wrangler deploy --dry-run --outdir ..\vps-deploy\bundle

# 2. 上传程序文件与 306 个前端静态资源到新 VPS（tar 管道比 scp -r 快很多）
scp e:\cloud-mail\vps-deploy\package.json <NEW_VPS>:/opt/cloud-mail/package.json
scp e:\cloud-mail\vps-deploy\server.mjs <NEW_VPS>:/opt/cloud-mail/server.mjs
scp e:\cloud-mail\vps-deploy\bundle\index.js <NEW_VPS>:/opt/cloud-mail/bundle/index.js
scp e:\cloud-mail\vps-deploy\cloud-mail-vps.service <NEW_VPS>:/tmp/cloud-mail-vps.service
tar -C e:\cloud-mail\mail-worker\dist -czf - . | ssh <NEW_VPS> "tar -xzf - -C /opt/cloud-mail/dist"

# 3. 在新 VPS 安装 Miniflare 依赖并安装 systemd 服务（自动适配当前登录用户名）
ssh <NEW_VPS> 'set -euo pipefail
cd /opt/cloud-mail
PATH=/opt/node22/bin:$PATH /opt/node22/bin/npm install --omit=dev
APP_USER="$(whoami)"
sed "s/User=admin/User=${APP_USER}/; s/Group=admin/Group=${APP_USER}/" /tmp/cloud-mail-vps.service | sudo tee /etc/systemd/system/cloud-mail-vps.service >/dev/null
rm -f /tmp/cloud-mail-vps.service
sudo systemctl daemon-reload'
```

---

### 方案 A（强烈推荐）：旧 VPS 仍可登录 —— 无损平移（0 丢信、0 改 CF 配置）

直接把旧 VPS 的三份状态（`config.json` + SQLite 数据目录 + Tunnel 凭据）平移过去：
- **不需要改 CF #1 Email Routing / Relay Secret**；
- **不需要改 `.env` 和 CF #2 取码网关**；
- **完整保留 7 天历史邮件、设置、Token、`email_id` 水位与 `inbox.zhiaojiyun.com` 域名**；
- 整个停机切换窗口通常不到 30 秒，期间若有新邮件到达，CF Relay 会自动退避重试且发件方 SMTP 会排队重投，不会丢码。

#### 步骤 A1：停旧 VPS 服务并打包状态文件

```bash
# 在【旧 VPS】上执行（先停服务确保 SQLite WAL 刷盘一致，绝不碰 sing-box）
sudo systemctl stop cloud-mail-vps cloudflared-mail
sudo tar -czf /tmp/cloud-mail-migrate.tar.gz \
  /etc/cloud-mail/config.json \
  /var/lib/cloud-mail \
  /etc/cloudflared
sudo chmod 600 /tmp/cloud-mail-migrate.tar.gz
sudo chown "$(whoami):$(whoami)" /tmp/cloud-mail-migrate.tar.gz
```

#### 步骤 A2：经本地 Windows 中转到新 VPS（安全且不依赖两台 VPS 互通）

```powershell
# 在本地 Windows PowerShell 执行
scp <OLD_VPS>:/tmp/cloud-mail-migrate.tar.gz "$env:TEMP\cloud-mail-migrate.tar.gz"
scp "$env:TEMP\cloud-mail-migrate.tar.gz" <NEW_VPS>:/tmp/cloud-mail-migrate.tar.gz

# 立刻删除本地临时压缩包（内含密钥）
Remove-Item -Force "$env:TEMP\cloud-mail-migrate.tar.gz"
```

#### 步骤 A3：在新 VPS 解包并启动服务

```bash
# 在【新 VPS】上执行
set -euo pipefail
APP_USER="$(whoami)"
sudo tar -xzf /tmp/cloud-mail-migrate.tar.gz -C /
rm -f /tmp/cloud-mail-migrate.tar.gz

# 修正目录属主与严格权限
sudo chown -R "${APP_USER}:${APP_USER}" /etc/cloud-mail /var/lib/cloud-mail
sudo chmod 700 /etc/cloud-mail
sudo chmod 600 /etc/cloud-mail/config.json
sudo chown -R root:root /etc/cloudflared
sudo chmod 600 /etc/cloudflared/*.json

# 创建 cloudflared-mail systemd 服务
sudo tee /etc/systemd/system/cloudflared-mail.service >/dev/null <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for Cloud Mail VPS
After=network-online.target cloud-mail-vps.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=/usr/bin/cloudflared --no-autoupdate --config /etc/cloudflared/config.yml tunnel run
Restart=always
RestartSec=3
OOMScoreAdjust=100
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now cloud-mail-vps cloudflared-mail
sleep 3
curl -s http://127.0.0.1:8787/_internal/health; echo ""
sudo systemctl status cloud-mail-vps cloudflared-mail --no-pager
```

#### 步骤 A4：核验并下线旧 VPS

1. 在本地 Windows 验证 `curl.exe -s https://inbox.zhiaojiyun.com/_internal/health` 返回 `{"ok":true,"service":"cloud-mail"}`。
2. 打开 `https://inbox.zhiaojiyun.com`，确认历史邮件都在；发一封测试信确认新 VPS 几秒内收到。
3. **清理旧 VPS 防止双机争抢同一 Tunnel**：
   ```bash
   # 在【旧 VPS】上执行
   sudo rm -f /tmp/cloud-mail-migrate.tar.gz
   sudo systemctl disable --now cloud-mail-vps cloudflared-mail
   ```

---

### 方案 B（兜底）：旧 VPS 已到期/失联 —— 在新 VPS 干净重装

如果旧 VPS 已经登不上去，按下面步骤在全新机器上拉起并接管 `inbox.zhiaojiyun.com`：

#### 步骤 B1：计算新库的 `min_email_id`

运行第二节的 PowerShell 脚本，从本地 `turb.sqlite3` 算出 `<TARGET_SEQ>`（高于历史最大 `last_email_id` 至少 `50000`）。

#### 步骤 B2：在新 VPS 写入 `/etc/cloud-mail/config.json`

从本地现有配置中准备以下字段（不要写入 Git）：
- `admin` / `password` / `jwt_secret`：可沿用 `e:\cloud-mail\mail-worker\wrangler.toml` 中的值（或新设强随机串）。
- `initial_public_token`：**务必填 `e:\gpt-free-register\.env` 里的原 `CLOUDMAIL_AUTH_TOKEN`**，这样 `.env` 和 CF #2 取码网关都不用改！
- `ingest_secret`：生成新的 64 位随机十六进制串（`openssl rand -hex 32`）。
- `min_email_id`：填步骤 B1 算出的 `<TARGET_SEQ>`。

```bash
# 在【新 VPS】上创建配置（请替换所有占位符）
cat <<'JSON' | sudo tee /etc/cloud-mail/config.json >/dev/null
{
  "host": "127.0.0.1",
  "port": 8787,
  "persist_dir": "/var/lib/cloud-mail",
  "domain": ["zhiaojiyun.com", "522eeff.tech"],
  "admin": "你的管理员邮箱",
  "password": "你的管理员密码",
  "jwt_secret": "32位随机十六进制串",
  "ingest_secret": "64位随机十六进制串",
  "initial_public_token": "原CLOUDMAIL_AUTH_TOKEN",
  "min_email_id": 250000,
  "auto_clean_days": 7,
  "no_recipient": 0,
  "ws_notify": true
}
JSON
APP_USER="$(whoami)"
sudo chown "${APP_USER}:${APP_USER}" /etc/cloud-mail/config.json
sudo chmod 600 /etc/cloud-mail/config.json

sudo systemctl daemon-reload
sudo systemctl enable --now cloud-mail-vps
sleep 3
curl -s http://127.0.0.1:8787/_internal/health; echo ""
```

#### 步骤 B3：在新 VPS 创建新 Tunnel 并覆盖绑定 `inbox.zhiaojiyun.com`

> **命名避坑**：国内网络直连 Cloudflare 时，`vps-mail.` / `vps-*` 这类子域名容易触发 SNI 握手重置。请直接继续复用 **`inbox.zhiaojiyun.com`**（或使用 `box.` / `mx.` 等中性前缀）。

```bash
# 在【新 VPS】上执行
# 1. 终端会打印一个 Cloudflare 授权链接，在浏览器登录【CF 账号 #1】选择 zhiaojiyun.com 点击授权
cloudflared tunnel login

# 2. 创建新隧道（名字任取，例如 vps2-mail-vault）
cloudflared tunnel create vps2-mail-vault

# 3. 覆盖绑定 DNS，让 inbox.zhiaojiyun.com 指向新隧道
cloudflared tunnel route dns --overwrite-dns vps2-mail-vault inbox.zhiaojiyun.com

# 4. 复制凭据并写入 /etc/cloudflared/config.yml
TUNNEL_JSON=$(ls -t ~/.cloudflared/*.json | head -n 1)
TUNNEL_ID=$(basename "$TUNNEL_JSON" .json)
sudo cp "$TUNNEL_JSON" "/etc/cloudflared/${TUNNEL_ID}.json"
sudo chmod 600 "/etc/cloudflared/${TUNNEL_ID}.json"
sudo tee /etc/cloudflared/config.yml >/dev/null <<EOF
tunnel: ${TUNNEL_ID}
credentials-file: /etc/cloudflared/${TUNNEL_ID}.json

ingress:
  - hostname: inbox.zhiaojiyun.com
    service: http://127.0.0.1:8787
  - service: http_status:404
EOF

# 5. 安装并启动 cloudflared-mail.service（与方案 A 步骤 A3 相同）
sudo tee /etc/systemd/system/cloudflared-mail.service >/dev/null <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for Cloud Mail VPS
After=network-online.target cloud-mail-vps.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=/usr/bin/cloudflared --no-autoupdate --config /etc/cloudflared/config.yml tunnel run
Restart=always
RestartSec=3
OOMScoreAdjust=100
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now cloudflared-mail
```

#### 步骤 B4：把新生成的 `ingest_secret` 同步到 CF #1 的 `cloud-mail-vps-relay`

```powershell
cd e:\cloud-mail\cf-email-relay
npx wrangler login    # 登录 CF 账号 #1
npx wrangler whoami
npx wrangler secret put INGEST_SECRET
# 粘贴步骤 B2 中写入新 VPS config.json 的 ingest_secret
```

完成！若此前停留在老模式，再按**场景二第 3 步**把三个总开关切回新模式即可；若此前本来就是新模式且继续复用 `inbox.zhiaojiyun.com` 和原 `CLOUDMAIL_AUTH_TOKEN`，则无需再动 `.env` 与 CF #2。

---

## 六、日常运维与常见排坑附录

### 1. 日常将最新代码发布到 VPS

```powershell
# 1. 本地重新打包 Worker 与前端
cd e:\cloud-mail\mail-worker
npx wrangler deploy --dry-run --outdir ..\vps-deploy\bundle

# 2. 上传并重启（约 1 秒恢复，期间 CF Relay 自动退避重试不丢信）
scp e:\cloud-mail\vps-deploy\bundle\index.js <你的VPS别名>:/opt/cloud-mail/bundle/index.js
scp e:\cloud-mail\vps-deploy\server.mjs <你的VPS别名>:/opt/cloud-mail/server.mjs
ssh <你的VPS别名> "sudo systemctl restart cloud-mail-vps"
```

如果 `e:\cloud-mail\cf-email-relay` 也有代码更新（例如将重试升级为 3 次退避），切到 CF 账号 #1 后运行：
```powershell
cd e:\cloud-mail\cf-email-relay
npx wrangler login    # CF 账号 #1
npx wrangler deploy
```

### 2. VPS 健康与日志巡检命令

```bash
# 查看三大服务状态与内存（确认 sing-box 正常且 NRestarts=0）
sudo systemctl status cloud-mail-vps cloudflared-mail sing-box --no-pager

# 查看最近日志与每小时自动清理（cron）是否按时执行
sudo journalctl -u cloud-mail-vps -n 50 --no-pager
sudo journalctl -u cloud-mail-vps --since "24 hours ago" --no-pager | grep -E "cron|error|Error|bootstrap"

# 查看本地数据库磁盘占用与内存
du -sh /var/lib/cloud-mail && free -h
```

### 3. 万一忘记垫高水位线的紧急补救脚本

如果切换后发现新邮件已经在后台收到了，但主程序的「封号监控」或「Plus 邮件确认」一直扫描 0 封，说明本地水位高于新库当前 `email_id`。

**优先做法**：仍然按前文步骤把目标库 `sqlite_sequence` 垫高到超过本地水位（最干净，连买家已打开页面的 `after_id` 也一并修复）。

**临时补救**（仅当目标库已收进一批低 ID 邮件需要补扫时）：先停止 `web.py`，执行下面脚本把本地水位重置到今天之前的 UTC 锚点，再重启 `web.py`：

```powershell
@'
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path

db_path = Path(r"e:\gpt-free-register\data\turb.sqlite3")
now = datetime.now().isoformat(timespec="seconds")
# 回退到 2 小时前的 UTC 时间，并把 last_email_id 清 0 以重新探测游标
anchor_utc = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")

conn = sqlite3.connect(db_path)
with conn:
    for tbl in ("ban_monitor_state", "wzyp_plan_email_sync_state"):
        conn.execute(f"INSERT OR REPLACE INTO {tbl}(key, value, updated_at) VALUES('last_email_id', '0', ?)", (now,))
        conn.execute(f"INSERT OR REPLACE INTO {tbl}(key, value, updated_at) VALUES('last_email_create_time_utc', ?, ?)", (anchor_utc, now))
        conn.execute(f"INSERT OR REPLACE INTO {tbl}(key, value, updated_at) VALUES('cloudmail_meta_supported', '0', ?)", (now,))
print("Reset local email sync watermarks to", anchor_utc)
'@ | & 'e:\gpt-free-register\.venv\Scripts\python.exe' -
```

### 4. 常见坑速查表

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| 国内直连新域名报 `TLS handshake failed` / 连接重置，国外正常 | 子域名包含 `vps-` 等敏感前缀触发 SNI 重置 | 改用中性前缀（当前已使用 `inbox.zhiaojiyun.com`），不要用 `vps-mail.*` |
| 改了 `.env` 的 `CLOUDMAIL_API_BASE` 却还在查老地址 | `web.py` 启动时加载环境变量，未重启 | 重启 `web.py` |
| 买家接码页提示上游错误 / 502 | VPS 上 `cloud-mail-vps` 或 `cloudflared-mail` 异常 | SSH 查 `systemctl status cloud-mail-vps cloudflared-mail` 及 `journalctl`；若 VPS 故障按场景一 3 分钟切回老 CF |
| `wrangler deploy` 报找不到数据库或 Worker | Wrangler 登录在了另一个 CF 账号 | 先 `npx wrangler whoami`，按需 `npx wrangler login` 切到正确账号 |
| 1 GB VPS 内存紧张，担心影响 `sing-box` | 内存争抢 | 已对 `cloud-mail-vps` 设置 `OOMScoreAdjust=200` + `MemoryHigh=500M` + `MemoryMax=650M`，对 `cloudflared-mail` 设置 `OOMScoreAdjust=100`，`sing-box` 保持 `0` 最高保护优先级 |
| 提交 Git 时出现敏感文件变更 | `wrangler.toml` / `.env` / `config.json` / Tunnel JSON 含明文密钥 | **严禁提交这些文件**，只提交 `.example` 模板与源码 |
