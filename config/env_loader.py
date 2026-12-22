# -*- coding: utf-8 -*-
"""从项目根目录 .env 加载密钥/敏感配置。

设计目标：
  - 重要 API Key 不进 git 跟踪的 config/*.py 默认值
  - config 模块启动 / reload 时读取环境变量
  - WebUI 可读写 .env 中的密钥字段
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENV_PATH = _PROJECT_ROOT / ".env"
_LOADED = False
_WINDOWS_ENV_LIMIT = 32767 if os.name == "nt" else None
_FILE_ONLY: dict[str, str] = {}
_LOAD_LOCK = threading.RLock()

# 这些多行列表字段允许用空值显式覆盖为 []。
# 例如 WebUI 清空代理池后会写入 PROXY_POOL="" / PROXY_POOL="[]"，不能再回退到源码默认本地代理。
EXPLICIT_EMPTY_LIST_ENV_KEYS = {"PROXY_POOL", "PLAN_CHECK_PROXY"}
# 这些字符串配置的空值具有明确语义，不能回退到源码默认值。
EXPLICIT_EMPTY_STRING_ENV_KEYS = {"GENERIC_API_PROXY", "SMS_COUNTRY"}

# 统一管理：env key -> 说明（.env.example 用）
SECRET_ENV_KEYS: dict[str, str] = {
    "WEBUI_AUTH_CODE": "WebUI 登录授权码",
    "WEBUI_SESSION_SECRET": "WebUI Session Cookie 签名密钥",
    "BROWSER_USE_API_KEY": "Browser Use Cloud API Key",
    "SKYVERN_API_KEY": "Skyvern API Key",
    "ROXY_API_TOKEN": "RoxyBrowser 本地 API Token",
    "PLAN_CHECK_PROXY": "套餐查询专用代理（可能包含认证信息）",
    "PLAN_CHECK_UPSTREAM_PROXY": "套餐查询本地上游代理地址（用于代理链）",
    "PROXY_POOL_UPSTREAM_PROXY": "代理池本地上游代理地址（用于代理链）",
    "QQ_IMAP_PASSWORD": "QQ 邮箱 IMAP 授权码（不是 QQ 密码）",
    "GPTMAIL_API_KEY": "GPTMail API Key",
    "CLOUDFLARE_API_KEY": "Cloudflare Worker 临时邮箱 API Key / ADMIN_PASSWORD",
    "CLOUDFLARE_CUSTOM_AUTH": "Cloudflare Worker 全局密码 x-custom-auth",
    "MAIL_NEST_API_KEY": "MailNest API Key",
    "CLOUDMAIL_AUTH_TOKEN": "CloudMail Authorization Token",
    "CLOUDMAIL_PASSWORD": "CloudMail 登录密码",
    "OTP_GATEWAY_SIGNING_SECRET": "CloudMail OTP 接码网关 HMAC 签名主密钥（只写不回显）",
    "REMAIL_API_KEY": "Remail 开放 API Key",
    "CPA_MANAGEMENT_KEY": "CPA 管理接口密钥",
    "EXTRACT_LINK_CDK": "提链服务 CDK",
    "PIX_CDK": "Colorarr PIX 仅提链 CDK",
    "LUMEN_FLOW_CDK": "Lumen Flow 提链 CDK",
    "LUMEN_FLOW_PROXY_POOL": "Lumen Flow 自定义代理池",
    "SUB2API_API_KEY": "sub2api 管理接口 API Key",
    "SUB2API_API_TOKEN": "sub2api 管理接口鉴权 Token（旧配置名，兼容）",
    "SMS_API_KEY": "接码平台 API Key（如 GrizzlySMS）",
    "TIGER_SMS_API_KEY": "Tiger SMS API Key",
    "SMSBOWER_API_KEY": "SMSBower API Key",
    "L_ADMIN_AUTH_CODE": "本地 L 接码服务 ADMIN_AUTH_CODE",
    "H_ADMIN_AUTH_CODE": "本地 H 接码服务 ADMIN_AUTH_CODE",
}


def env_path() -> Path:
    return _ENV_PATH


def load_env(*, override: bool = False) -> Path:
    """加载项目根 .env 到进程环境。可重复调用（reload 时用 override=True）。

    优先使用 python-dotenv；未安装时使用本文件内置的轻量 parser，避免配置读取强依赖。
    Windows 超长项只保留在本次文件快照中，供配置读取函数使用。
    """
    global _LOADED, _FILE_ONLY
    with _LOAD_LOCK:
        values: dict[str, str | None] = {}
        try:
            from dotenv import find_dotenv, load_dotenv
        except ImportError:
            values = read_env_file()
        else:
            if _WINDOWS_ENV_LIMIT is None:
                if _ENV_PATH.exists():
                    load_dotenv(dotenv_path=_ENV_PATH, override=override)
                else:
                    load_dotenv(override=override)
                _FILE_ONLY = {}
                _LOADED = True
                return _ENV_PATH
            if os.getenv("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
                _LOADED = True
                return _ENV_PATH
            target = _ENV_PATH if _ENV_PATH.exists() else find_dotenv()
            if target:
                # 沿用 load_dotenv 的变量插值优先级，在写入进程环境前检查长度。
                from dotenv.main import DotEnv
                values = DotEnv(target, override=override, encoding="utf-8").dict()

        file_only = {} if override else dict(_FILE_ONLY)
        short_updates: dict[str, tuple[str, str]] = {}
        pop_keys: dict[str, set[str]] = {}
        for key, value in values.items():
            norm_key = key.upper() if _WINDOWS_ENV_LIMIT is not None else key
            if value is None or (not override and (key in os.environ or norm_key in file_only)):
                continue
            # Windows 按整个 KEY=VALUE 的 UTF-16 代码单元数计限。
            if _WINDOWS_ENV_LIMIT is not None and len(f"{key}={value}".encode("utf-16-le")) > 2 * _WINDOWS_ENV_LIMIT:
                file_only[norm_key] = value
                short_updates.pop(norm_key, None)
                pop_keys.setdefault(norm_key, set()).update((key, norm_key))
            else:
                file_only.pop(norm_key, None)
                short_updates[norm_key] = (key, value)
                pop_keys.pop(norm_key, None)

        # 先写短值、再替换快照、最后移除转入快照的旧短值，避免并发读取出现短暂空窗。
        for key, value in short_updates.values():
            os.environ[key] = value
        _FILE_ONLY = file_only
        for keys in pop_keys.values():
            for key in keys:
                os.environ.pop(key, None)
        _LOADED = True
        return _ENV_PATH


def _get_env(key: str) -> str | None:
    return os.getenv(key, _FILE_ONLY.get(key.upper()))


def ensure_loaded() -> None:
    if not _LOADED:
        load_env(override=False)


def env_str(key: str, default: str = "") -> str:
    ensure_loaded()
    value = _get_env(key)
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip()


def _escape_env_value(value: str) -> str:
    # 统一双引号，避免空格/特殊字符问题
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )
    return f'"{escaped}"'


def read_env_file() -> dict[str, str]:
    """解析 .env 文件为 dict（不依赖 os.environ）。"""
    if not _ENV_PATH.exists():
        return {}
    out: dict[str, str] = {}
    for raw in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
            val = val.replace("\\n", "\n").replace("\\\"", '"').replace("\\\\", "\\")
        out[key] = val
    return out


def write_env_values(updates: dict[str, str]) -> list[str]:
    """更新 .env 中的若干 key；不存在则追加。返回实际写入的 key 列表。"""
    if not updates:
        return []

    existing_lines: list[str] = []
    if _ENV_PATH.exists():
        existing_lines = _ENV_PATH.read_text(encoding="utf-8").splitlines()

    remaining = {str(k): ("" if v is None else str(v)) for k, v in updates.items()}
    written: list[str] = []
    out_lines: list[str] = []
    key_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

    seen_updated: set[str] = set()
    for line in existing_lines:
        m = key_re.match(line)
        if not m:
            out_lines.append(line)
            continue
        key = m.group(1)
        if key in remaining:
            out_lines.append(f"{key}={_escape_env_value(remaining.pop(key))}")
            written.append(key)
            seen_updated.add(key)
        elif key in updates and key in seen_updated:
            # Collapse duplicate keys being edited so no later stale value can
            # shadow the value the user just saved.
            continue
        else:
            out_lines.append(line)

    if remaining:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append("# ---- updated by WebUI / config.env_loader ----")
        for key, value in remaining.items():
            out_lines.append(f"{key}={_escape_env_value(value)}")
            written.append(key)

    text = "\n".join(out_lines).rstrip() + "\n"
    tmp = _ENV_PATH.with_suffix(".env.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(_ENV_PATH)

    # 让当前进程立刻看到新值
    load_env(override=True)
    return written


def _coerce_env_value(raw: str, default, vtype: str | None = None):
    if vtype is None:
        if isinstance(default, bool):
            vtype = "bool"
        elif isinstance(default, int) and not isinstance(default, bool):
            vtype = "int"
        elif isinstance(default, float):
            vtype = "float"
        elif isinstance(default, (list, tuple)):
            vtype = "list_str_multiline"
        else:
            vtype = "str"
    if vtype == "bool":
        return str(raw).strip().lower() in ("true", "1", "yes", "on", "y")
    if vtype == "int":
        return int(str(raw).strip())
    if vtype == "float":
        return float(str(raw).strip())
    if vtype == "list_str_multiline":
        text = str(raw)
        # 兼容旧值：PROXY_POOL='["http://..."]'
        try:
            import ast
            val = ast.literal_eval(text)
            if isinstance(val, (list, tuple)):
                return [str(x).strip() for x in val if str(x).strip()]
        except Exception:
            pass
        return [line.strip() for line in text.splitlines() if line.strip()]
    return str(raw).strip()


def env_value(key: str, default=None, vtype: str | None = None):
    ensure_loaded()
    raw = _get_env(key)
    # `.env.example` 和 WebUI 里常见 `KEY=` / `KEY=""` 这种空配置。
    # 空值表示“未配置，使用 config/*.py 里的默认值”，否则 bool 默认 True
    # 会被空字符串误覆盖成 False，str/list 默认值也会被误清空。
    if raw is None:
        return default
    if str(raw).strip() == "":
        if vtype == "list_str_multiline" and key in EXPLICIT_EMPTY_LIST_ENV_KEYS:
            return []
        if vtype == "str" and key in EXPLICIT_EMPTY_STRING_ENV_KEYS:
            return ""
        return default
    try:
        return _coerce_env_value(raw, default, vtype)
    except Exception:
        return default


def env_bool(key: str, default: bool = False) -> bool:
    return bool(env_value(key, default, "bool"))


def env_int(key: str, default: int = 0) -> int:
    return int(env_value(key, default, "int"))


def env_float(key: str, default: float = 0.0) -> float:
    return float(env_value(key, default, "float"))


def env_list(key: str, default: list[str] | None = None) -> list[str]:
    return list(env_value(key, default or [], "list_str_multiline"))


def apply_env_overrides(namespace: dict, schema: dict[str, str] | None = None) -> None:
    """用 .env/环境变量覆盖模块 globals() 中的配置常量。

    schema: {KEY: type}，type 支持 bool/int/float/str/list_str_multiline。
    没传 schema 时，会对 namespace 里已有的大写常量按默认值类型推断。
    """
    ensure_loaded()
    keys = schema.keys() if schema else [k for k in namespace if k.isupper()]
    for key in keys:
        if _get_env(key) is None:
            continue
        default = namespace.get(key)
        vtype = schema.get(key) if schema else None
        namespace[key] = env_value(key, default, vtype)
