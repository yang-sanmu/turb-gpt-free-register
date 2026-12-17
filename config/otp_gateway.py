# -*- coding: utf-8 -*-
"""CloudMail OTP Gateway 独立接码网关配置模块。

所有运行时配置均通过项目根 `.env` 持久化；
`OTP_GATEWAY_SIGNING_SECRET` 仅在后端参与 HMAC-SHA256 签名，严禁通过接口回显给浏览器。
"""
from __future__ import annotations

from config.env_loader import apply_env_overrides, env_str

# CloudMail OTP Gateway 根地址，例如 https://cloudmail-otp-gateway.xxx.workers.dev 或 https://otp.example.com
OTP_GATEWAY_BASE_URL = ""

# 单邮箱 HMAC 签名主密钥（与网关 CF Secret 中的 SIGNING_SECRET 保持一致；仅存 .env，绝不回显前端）
OTP_GATEWAY_SIGNING_SECRET = env_str("OTP_GATEWAY_SIGNING_SECRET", "")

# 默认链接有效期（秒）：默认 604800 = 7 天
OTP_GATEWAY_DEFAULT_TTL_SECONDS = 604800

# 本地允许签发的最大有效期（秒）：默认 7776000 = 90 天（与网关 MAX_LINK_TTL_SECONDS 对齐；0 表示不限）
OTP_GATEWAY_MAX_TTL_SECONDS = 7776000

# 强制要求所有生成的签名链接都带 exp 过期时间，防止误签永久链接
OTP_GATEWAY_REQUIRE_EXP = True

# 默认生成的链接类型：view（网页接码）/ code（JSON 接口）/ both（两者都生成）
OTP_GATEWAY_DEFAULT_ENDPOINT = "view"

# 是否允许为 iCloud 转发邮箱（@icloud.com / @me.com / @mac.com）签发接码链接
OTP_GATEWAY_ALLOW_ICLOUD = True

# 可选：直收邮箱允许域名白名单（每行一个或逗号分隔）。
# 留空时自动继承 CLOUDMAIL_DOMAINS，避免误给外购 Outlook/Gmail 等非托管邮箱签发链接。
OTP_GATEWAY_ALLOWED_DOMAINS: list[str] = []

# 可选：额外禁止签发接码链接的邮箱或通配符（例如 admin@example.com、icloud-*@example.com）。
# 后端还会自动拉黑 CLOUDMAIL_ADMIN_EMAIL 以及所有 icloud-* 转发母箱。
OTP_GATEWAY_BLOCKED_EMAILS: list[str] = []

# 可选：检测网关 /health 连通性使用的代理（例如 http://127.0.0.1:7897）；留空时回退 GENERIC_API_PROXY。
OTP_GATEWAY_PROXY = ""


def normalize_endpoint(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val in ("view", "code", "both"):
        return val
    return "view"


apply_env_overrides(
    globals(),
    {
        "OTP_GATEWAY_BASE_URL": "str",
        "OTP_GATEWAY_SIGNING_SECRET": "str",
        "OTP_GATEWAY_DEFAULT_TTL_SECONDS": "int",
        "OTP_GATEWAY_MAX_TTL_SECONDS": "int",
        "OTP_GATEWAY_REQUIRE_EXP": "bool",
        "OTP_GATEWAY_DEFAULT_ENDPOINT": "str",
        "OTP_GATEWAY_ALLOW_ICLOUD": "bool",
        "OTP_GATEWAY_ALLOWED_DOMAINS": "list_str_multiline",
        "OTP_GATEWAY_BLOCKED_EMAILS": "list_str_multiline",
        "OTP_GATEWAY_PROXY": "str",
    },
)
