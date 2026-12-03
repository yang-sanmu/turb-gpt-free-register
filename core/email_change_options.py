"""批量换绑的来源与域名选项，不领取邮箱或访问外部邮箱服务。"""
from __future__ import annotations

import re

from config import email as email_config


SOURCES = {
    "outlook": "Outlook 邮箱库", "generic_api": "通用 API 邮箱库",
    "imap": "IMAP 邮箱库", "cloudflare_domain": "Cloudflare 域名邮箱（QQ IMAP）",
    "cloudflare": "Cloudflare Worker 临时邮箱", "gptmail": "GPTMail",
    "mailnest": "MailNest", "cloudmail": "CloudMail", "remail": "Remail",
    "xigua": "西瓜邮箱", "mailcode": "MailCode",
}


def normalize_domains(values) -> list[str]:
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("跳过域名必须为最多 100 个域名的数组")
    domains = []
    for value in values:
        if not isinstance(value, str) or len(value) > 253:
            raise ValueError("请输入有效的邮箱域名，例如 zhiaojiyun.com")
        domain = value.strip().lower().lstrip("@").rstrip(".")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", domain):
            raise ValueError("请输入有效的邮箱域名，例如 zhiaojiyun.com")
        if domain not in domains:
            domains.append(domain)
    return domains


def configured_domains(source: str) -> list[str]:
    key = {"cloudflare_domain": "EMAIL_DOMAIN", "cloudflare": "CLOUDFLARE_DEFAULT_DOMAINS",
           "cloudmail": "CLOUDMAIL_DOMAINS", "remail": "REMAIL_EMAIL_SUFFIX"}.get(source)
    values = getattr(email_config, key, []) if key else []
    if isinstance(values, str):
        values = [v for v in re.split(r"[,;\s]+", values.strip()) if v]
    try:
        return normalize_domains(values)
    except ValueError:
        return []


def public_options() -> dict:
    configured = str(email_config.EMAIL_SOURCE or "").split(",")[0].strip().lower()
    return {"default_source": configured if configured in SOURCES else "outlook",
            "sources": [{"value": source, "label": label, "domains": configured_domains(source)}
                        for source, label in SOURCES.items()]}


def validate_options(source, skip_same_domain, domains) -> dict:
    if not isinstance(source, str) or source.strip().lower() not in SOURCES:
        raise ValueError("请选择有效的邮箱来源")
    source = source.strip().lower()
    if type(skip_same_domain) is not bool:
        raise ValueError("跳过同域名选项必须为布尔值")
    if skip_same_domain:
        domains = configured_domains(source) if domains is None else normalize_domains(domains)
    else:
        domains = []
    if skip_same_domain and not domains:
        raise ValueError("当前邮箱来源未配置固定域名，请填写要跳过的邮箱域名")
    return {"email_source": source, "skip_same_domain": skip_same_domain, "email_domains": domains}


def matches_skipped_domain(email: str, selection: dict) -> bool:
    return bool(selection.get("skip_same_domain") and "@" in email and
                email.strip().lower().rsplit("@", 1)[1] in selection.get("email_domains", []))
