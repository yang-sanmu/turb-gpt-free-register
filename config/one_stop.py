# -*- coding: utf-8 -*-
"""独立「一条龙」（提链 + 支付直充到账）服务配置。

设计原则：
  - 与「仅提链」（config/link_providers.py）彻底分离，避免语义混淆；
  - ONE_STOP_PROVIDER 决定当前启用的一条龙子渠道；
  - 各子渠道参数以 ONE_STOP_<PROVIDER>_ 为前缀，便于配置页自动分子标签及后续扩展新渠道。
"""
from config.env_loader import apply_env_overrides

# 当前启用的一条龙服务渠道；支持 sboai_upi / seashore_upi，后续可继续登记新渠道。
ONE_STOP_PROVIDER = "sboai_upi"

# ---- Rolls-bao / upi.sboai.xyz UPI 一条龙（全流程） ----
ONE_STOP_SBOAI_UPI_API_BASE = "https://upi.sboai.xyz"
# v2 = 全流程积分卡（/api/customer/v2）；v1 = 全流程计次卡（/api/customer/v1）
ONE_STOP_SBOAI_UPI_API_VERSION = "v2"
# 客户 CDK（仅保存于 .env，请求头 Authorization: Bearer <CDK>）
ONE_STOP_SBOAI_UPI_CDK = ""
# 单次 POST /imports 分片数量（平台单次上限 5000，默认 500 降低大包超时风险）
ONE_STOP_SBOAI_UPI_BATCH_SIZE = 500
# 轮询间隔（秒），实际取 max(此值, 服务端 poll_after_seconds, 3)
ONE_STOP_SBOAI_UPI_POLL_INTERVAL = 3
# 单次 HTTP 请求超时（秒）
ONE_STOP_SBOAI_UPI_REQUEST_TIMEOUT = 30
# 单片导入等待入库完成超时（秒）
ONE_STOP_SBOAI_UPI_IMPORT_TIMEOUT = 600
# 远端工作追踪最大等待时长（秒），超时后仅停止本地轮询，可随时点击「核对最新结果」继续同步
ONE_STOP_SBOAI_UPI_TRACK_TIMEOUT = 7200

# ---- Seashore / seashore.lol 任务撮合平台一条龙 ----
ONE_STOP_SEASHORE_UPI_API_BASE = "https://seashore.lol/api/publisher"
# 一条龙 CDK（以 YTL- 开头，仅保存于 .env，请求头 Authorization: Bearer <CDK>）
ONE_STOP_SEASHORE_UPI_CDK = ""
# 默认提交模式：batch = AT 池 + 批次模式（官方推荐）；direct = 直接提交模式（POST /onestop/submit）
ONE_STOP_SEASHORE_UPI_SUBMIT_MODE = "batch"
# 单次导入/提交分片数量（AT 池导入上限 500，直提模式自动按 300 封顶）
ONE_STOP_SEASHORE_UPI_BATCH_SIZE = 500
# 轮询间隔（秒），文档建议 5 秒，最小 3 秒
ONE_STOP_SEASHORE_UPI_POLL_INTERVAL = 5
# 单次 HTTP 请求超时（秒）
ONE_STOP_SEASHORE_UPI_REQUEST_TIMEOUT = 30
# 远端任务追踪最大等待时长（秒），超时后仅停止本地轮询，可随时点击「核对最新结果」继续同步
ONE_STOP_SEASHORE_UPI_TRACK_TIMEOUT = 7200

apply_env_overrides(globals(), {
    "ONE_STOP_PROVIDER": "str",
    "ONE_STOP_SBOAI_UPI_API_BASE": "str",
    "ONE_STOP_SBOAI_UPI_API_VERSION": "str",
    "ONE_STOP_SBOAI_UPI_CDK": "str",
    "ONE_STOP_SBOAI_UPI_BATCH_SIZE": "int",
    "ONE_STOP_SBOAI_UPI_POLL_INTERVAL": "int",
    "ONE_STOP_SBOAI_UPI_REQUEST_TIMEOUT": "int",
    "ONE_STOP_SBOAI_UPI_IMPORT_TIMEOUT": "int",
    "ONE_STOP_SBOAI_UPI_TRACK_TIMEOUT": "int",
    "ONE_STOP_SEASHORE_UPI_API_BASE": "str",
    "ONE_STOP_SEASHORE_UPI_CDK": "str",
    "ONE_STOP_SEASHORE_UPI_SUBMIT_MODE": "str",
    "ONE_STOP_SEASHORE_UPI_BATCH_SIZE": "int",
    "ONE_STOP_SEASHORE_UPI_POLL_INTERVAL": "int",
    "ONE_STOP_SEASHORE_UPI_REQUEST_TIMEOUT": "int",
    "ONE_STOP_SEASHORE_UPI_TRACK_TIMEOUT": "int",
})
