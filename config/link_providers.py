# -*- coding: utf-8 -*-
"""独立提链服务配置；cdk 表示使用上游 extract_link 的 CDK 提链服务。"""
from config.env_loader import apply_env_overrides

# 提链服务可选 cdk / pix / nerver_upi / lumen_flow
LINK_PROVIDER = "cdk"

# Colorarr PIX 仅提链模式。一键提链由官网调度，单账号和勾选批量沿用本地队列。
PIX_API_BASE = "https://pix.colorarr.ggff.net"
PIX_CDK = ""
PIX_RETRY_COUNT = 2
PIX_POLL_INTERVAL = 3
PIX_TIMEOUT = 300

# Nerver UPI 接口地址；请求本身直连，不走注册代理池。
NERVER_UPI_API_BASE = "https://cha.nerver.cc"
# stream=流式进度 /api/v1/upi/stream；json=非流式结果 /api/v1/upi。
NERVER_UPI_MODE = "stream"
# 作为接口参数交给 Nerver 服务端使用的代理（公网可达，建议印度出口），每次随机取一条。
NERVER_UPI_PROXY_POOL = []
# 单次提链等待超时（秒），非流式建议至少 300 秒。
NERVER_UPI_TIMEOUT = 300

# Lumen Flow Checkout API 配置（https://int31.space/public/checkout-api）
LUMEN_FLOW_API_BASE = "https://api.int31.space"
LUMEN_FLOW_CDK = ""
# 支持：IDEAL / UPI / PIX / PAYPAL / KAKAO_PAY / MOMO / BLIK / TWINT / GCASH / GOPAY
LUMEN_FLOW_PAYMENT_METHOD = "IDEAL"
# 支持：chatgptplusplan / chatgptgoplan / chatgptprolite
LUMEN_FLOW_PLAN_NAME = "chatgptplusplan"
# auto=自动跟随服务端 /status 的 strictModePaymentMethods；STANDARD=标准模式；STRICT=严格模式
LUMEN_FLOW_PROCESSING_MODE = "auto"
# 仅 PAYPAL 生效的两位 ISO 国家代码（如 DE）；留空表示自动选择
LUMEN_FLOW_CHECKOUT_COUNTRY = ""
# auto=按套餐默认（Plus 默认开启，Go/Pro Lite 默认关闭）；true=强制开启；false=强制关闭
LUMEN_FLOW_APPLY_PROMOTION = "auto"
# 可选优惠活动 ID（如 plus-1-month-free / plus-1-month-50-pct-off）；留空使用套餐默认
LUMEN_FLOW_PROMOTION_CAMPAIGN_ID = ""
# Go 套餐优惠码；不能与 applyPromotion=true 或 promotionCampaignId 同时使用
LUMEN_FLOW_PROMO_CODE = ""
# 金额上限（最小货币单位）；0=仅接受零金额，负数（如 -1）=不限制
LUMEN_FLOW_MAX_AMOUNT_CENTS = 0
# 可选自定义代理池（仅当 /status 的 acceptUserProxy=true 时生效，需含会话标识）
LUMEN_FLOW_PROXY_POOL = []
# 0=沿用 CDK 默认并发；>0 时通过 submit-batch 顶层 maxConcurrent 下发（不超过 CDK maxConcurrent）
LUMEN_FLOW_MAX_CONCURRENT = 0
# 轮询间隔（秒），文档建议约 5 秒
LUMEN_FLOW_POLL_INTERVAL = 5
# 单个任务最大等待超时（秒），服务端 checkout 超时为 30 分钟（1800 秒）
LUMEN_FLOW_TIMEOUT = 1800

apply_env_overrides(globals(), {
    "LINK_PROVIDER": "str",
    "PIX_API_BASE": "str",
    "PIX_CDK": "str",
    "PIX_RETRY_COUNT": "int",
    "PIX_POLL_INTERVAL": "int",
    "PIX_TIMEOUT": "int",
    "NERVER_UPI_API_BASE": "str",
    "NERVER_UPI_MODE": "str",
    "NERVER_UPI_PROXY_POOL": "list_str_multiline",
    "NERVER_UPI_TIMEOUT": "int",
    "LUMEN_FLOW_API_BASE": "str",
    "LUMEN_FLOW_CDK": "str",
    "LUMEN_FLOW_PAYMENT_METHOD": "str",
    "LUMEN_FLOW_PLAN_NAME": "str",
    "LUMEN_FLOW_PROCESSING_MODE": "str",
    "LUMEN_FLOW_CHECKOUT_COUNTRY": "str",
    "LUMEN_FLOW_APPLY_PROMOTION": "str",
    "LUMEN_FLOW_PROMOTION_CAMPAIGN_ID": "str",
    "LUMEN_FLOW_PROMO_CODE": "str",
    "LUMEN_FLOW_MAX_AMOUNT_CENTS": "int",
    "LUMEN_FLOW_PROXY_POOL": "list_str_multiline",
    "LUMEN_FLOW_MAX_CONCURRENT": "int",
    "LUMEN_FLOW_POLL_INTERVAL": "int",
    "LUMEN_FLOW_TIMEOUT": "int",
})
