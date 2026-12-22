# -*- coding: utf-8 -*-
"""「一条龙」服务渠道抽象基类与运行上下文定义。

新增其他一条龙渠道（如 PIX 一条龙 / 卡支付一条龙 / 其他 UPI 平台）时：
  1. 在 core/one_stop_providers/ 下新建独立模块并继承 OneStopProvider；
  2. 在 core/one_stop_providers/__init__.py 的 PROVIDERS 中登记；
  3. 在 config/one_stop.py 与 webui/config_editor.py 补充以 ONE_STOP_<NAME>_ 开头的配置字段。
通用任务调度、SQLite 持久化、实际到账时间联动、手动统一查套餐、导出与 WebUI 弹窗均可直接复用。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol


class OneStopRunContext(Protocol):
    """通用一条龙编排层传给具体子渠道的回调接口，避免子渠道直接耦合 SQLite 表细节。"""

    run_id: int
    provider_name: str
    items: list[dict[str, Any]]
    options: dict[str, Any]
    provider_options: dict[str, Any]

    def is_stop_requested(self) -> bool: ...
    def get_stop_mode(self) -> str: ...
    def is_shutting_down(self) -> bool: ...
    def wait_interruptible(self, seconds: float) -> bool: ...
    def load_checkpoint(self) -> dict[str, Any]: ...
    def save_checkpoint(self, checkpoint: dict[str, Any]) -> None: ...
    def get_run_meta(self) -> dict[str, Any]: ...
    def update_remote_snapshot(
        self,
        *,
        remote_balance: dict[str, Any] | None = None,
        remote_summary: dict[str, Any] | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None: ...
    def claim_account(self, account_id: int) -> tuple[str, dict[str, Any] | None, str]: ...
    def release_item_to_pending(self, account_id: int, message: str = "等待下一分片导入") -> None: ...
    def mark_item_progress(
        self,
        account_id: int,
        *,
        status: str = "running",
        stage: str = "",
        remote_task_id: str | None = None,
        message: str = "",
    ) -> None: ...
    def mark_item_succeeded(
        self,
        account_id: int,
        *,
        paid_at: str | None = None,
        remote_task_id: str | None = None,
        message: str = "一条龙已到账（待手动查套餐确认）",
        detail: dict[str, Any] | None = None,
    ) -> bool: ...
    def mark_item_failed(
        self,
        account_id: int,
        error: str,
        *,
        stage: str = "",
        failure_code: str = "",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None: ...
    def mark_item_skipped(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "skipped",
        remote_task_id: str | None = None,
    ) -> None: ...
    def mark_item_canceled(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "canceled",
        failure_code: str = "CANCELED",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None: ...
    def mark_item_unknown(
        self,
        account_id: int,
        message: str,
        *,
        stage: str = "unknown",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> None: ...
    def mark_items_progress(
        self,
        account_ids: list[int],
        *,
        status: str = "running",
        stage: str = "",
        remote_task_id: str | None = None,
        message: str = "",
    ) -> int: ...
    def mark_items_failed(
        self,
        account_ids: list[int],
        error: str,
        *,
        stage: str = "",
        failure_code: str = "",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int: ...
    def mark_items_canceled(
        self,
        account_ids: list[int],
        message: str,
        *,
        stage: str = "canceled",
        failure_code: str = "CANCELED",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int: ...
    def mark_items_unknown(
        self,
        account_ids: list[int],
        message: str,
        *,
        stage: str = "unknown",
        remote_task_id: str | None = None,
        update_account: bool = True,
    ) -> int: ...
    def cancel_remaining_pending(self, reason: str) -> int: ...
    def list_run_items(self) -> list[dict[str, Any]]: ...


class OneStopProvider(ABC):
    """一条龙子渠道抽象基类。"""

    name: str = ""
    label: str = ""
    payment_method: str = ""
    supports_target_count: bool = False
    supports_batch_name: bool = False
    supports_remote_stop: bool = False
    supports_sync: bool = True
    supports_resume: bool = False
    exclusive_per_credential: bool = True

    @abstractmethod
    def public_summary(self) -> dict[str, Any]:
        """返回安全配置摘要（绝不包含 CDK/密钥）。"""

    @abstractmethod
    def validate_run_options(self, provider_options: dict[str, Any] | None = None) -> dict[str, Any]:
        """校验并规范化本次启动时的渠道专属参数（同时校验基础配置完整性）。"""

    @abstractmethod
    def query_remote_status(self, *, include_emails: bool = False) -> dict[str, Any]:
        """查询远端余额、在途阶段计数等实时状态。"""

    @abstractmethod
    def execute_run(self, ctx: OneStopRunContext) -> str:
        """执行完整一条龙任务，返回终态（'completed' / 'stopped'）。"""

    @abstractmethod
    def sync_run(self, ctx: OneStopRunContext) -> dict[str, Any]:
        """手动核对已停止/中断/完成任务的远端最新到账状态，不重新提交。"""

    def resume_run(self, ctx: OneStopRunContext) -> str:
        """原地续跑已停止/中断/失败的任务（各供应商协议不同，须由支持原地续跑的子渠道定制实现）。"""
        raise NotImplementedError(f"渠道 {self.name or self.__class__.__name__} 暂不支持原地续跑")

    def describe_run_capabilities(
        self,
        run: dict[str, Any],
        checkpoint: dict[str, Any],
        *,
        is_active: bool,
    ) -> dict[str, Any]:
        """按渠道当前任务状态返回额外的安全展示与控制能力标记（如远端暂停/结束批次）。"""
        return {}

    def validate_remote_action(
        self,
        run: dict[str, Any],
        checkpoint: dict[str, Any],
        action: str,
        *,
        is_active: bool,
    ) -> None:
        """校验当前任务状态与模式是否允许执行指定远端控制动作；不允许时抛出 ValueError。"""
        if not self.supports_remote_stop:
            raise ValueError(f"渠道 {self.label or self.name} 暂不支持远端控制操作")

    def execute_remote_action(self, ctx: OneStopRunContext, action: str) -> dict[str, Any]:
        """对非运行态任务执行远端控制动作（如结束已暂停批次、撤回远端等待任务）。"""
        raise NotImplementedError(f"渠道 {self.name or self.__class__.__name__} 暂不支持远端控制动作：{action}")

    def execute_provider_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """执行不依赖本地具体任务 ID 的远端工具动作（如清空远端 AT 池、结束远端活跃批次）。"""
        raise NotImplementedError(f"渠道 {self.name or self.__class__.__name__} 暂不支持渠道动作：{action}")
