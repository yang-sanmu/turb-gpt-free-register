# -*- coding: utf-8 -*-
"""iCloud 邮箱来源（支持转发到 QQ IMAP 或 CloudMail 自建域名邮箱收码）。"""
from config.env_loader import apply_env_overrides

# 母邮箱列表，每行一个，例如 foam_grungy8c@icloud.com。
ICLOUD_EMAILS = []

# plus = 循环使用母邮箱，每次注册追加 +随机后缀（不限次数）。
# split_once = 每个母邮箱最多使用两次：裸母邮箱 1 次 + 唯一固定 +随机后缀 1 次；
#              分裂不依赖裸邮箱是否注册成功，失败未落库回收后沿用同后缀，注册成功永久标记 used。
#              兼容历史配置值 direct / plus_once（自动归一化为 split_once）。
ICLOUD_MODE = "plus"

# plus / split_once 模式下新后缀长度（小写字母 + 数字），不影响已生成的固定后缀。
ICLOUD_PLUS_LENGTH = 7

# iCloud 转发到 QQ 邮箱通常要 1.5～2.5 分钟；调用方未指定等待时间时，
# 取 OTP_MAX_WAIT 与本值中较大者。
ICLOUD_OTP_MAX_WAIT = 180

# iCloud 收码通道：qq = QQ 邮箱 IMAP（默认）；cloudmail = 经 CloudMail API 收取转发邮件。
ICLOUD_INBOX_BACKEND = "qq"

# ICLOUD_INBOX_BACKEND="cloudmail" 时传给 /api/public/emailList 的 toEmail 通配过滤（SQL LIKE），
# 例如 "icloud-%@zhiaojiyun.com"；支持逗号或换行分隔多个模式，留空则查全部收件。
ICLOUD_CLOUDMAIL_TO_PATTERN = ""


def normalize_icloud_mode(raw: str | None) -> str:
    """将历史模式 direct / plus_once 兼容归一化为 split_once。"""
    mode = (str(raw).strip().lower() if raw is not None else "") or "plus"
    if mode in ("direct", "plus_once", "split_once"):
        return "split_once"
    return mode


def normalize_icloud_inbox_backend(raw: str | None) -> str:
    """规范化 iCloud 收码通道配置。"""
    backend = (str(raw).strip().lower() if raw is not None else "") or "qq"
    if backend in ("cloudmail", "cloud_mail", "cloud-mail"):
        return "cloudmail"
    if backend in ("qq", "qq_imap", "imap"):
        return "qq"
    return backend


apply_env_overrides(globals(), {
    "ICLOUD_EMAILS": "list_str_multiline",
    "ICLOUD_MODE": "str",
    "ICLOUD_PLUS_LENGTH": "int",
    "ICLOUD_OTP_MAX_WAIT": "int",
    "ICLOUD_INBOX_BACKEND": "str",
    "ICLOUD_CLOUDMAIL_TO_PATTERN": "str",
})
