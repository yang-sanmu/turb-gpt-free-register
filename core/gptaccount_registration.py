"""Use the maintained upstream registration steps with GptAccount Chrome."""
import logging
from datetime import datetime, timezone

from core.cloakbrowser_registration import run_cloak_registration
from core.gptaccount_driver import build_gptaccount_driver
from core.gptaccount_network import start_gptaccount_network
from core.gptaccount_session_store import (
    prune_browser_session,
    save_browser_session,
    summarize_browser_session,
)
from core.registration_token_recovery import attach_create_account_probe, recover_session_after_timeout

logger = logging.getLogger(__name__)


def _start_network_with_probe(driver, *, label):
    attach_create_account_probe(driver)
    return start_gptaccount_network(driver, label=label)


def capture_browser_state(driver):
    try:
        state = driver.context.storage_state()
    finally:
        # Stop background downloads even if the snapshot fails. Keep the CDP
        # target alive until accounting finishes and preserve the snapshot error.
        try:
            driver.get("about:blank")
        except Exception:
            pass
    return prune_browser_session({
        "schema_version": 1,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "format": "playwright-storage-state",
        "storage_state": state,
    })


def run_gptaccount_registration(**kwargs):
    captured: dict[str, dict] = {}

    def _capture_external_meta(driver):
        snapshot = capture_browser_state(driver)
        captured["snapshot"] = snapshot
        return summarize_browser_session(snapshot)

    result = run_cloak_registration(
        **kwargs, browser_factory=build_gptaccount_driver, provider="gptaccount",
        capture_state=_capture_external_meta, network_factory=_start_network_with_probe,
        on_session_error=recover_session_after_timeout,
    )
    snapshot = captured.get("snapshot")
    account_id = result.get("account_id") if isinstance(result, dict) else None
    if snapshot is not None and account_id is not None:
        try:
            save_browser_session(
                int(account_id),
                str(result.get("email") or kwargs.get("email") or ""),
                snapshot,
            )
        except Exception as exc:
            logger.exception("[GptAccount注册] 浏览器会话快照写入分库失败 account_id=%s", account_id)
            result["success"] = False
            prev_error = str(result.get("error") or "").strip()
            store_error = f"账号已保存，但 Cookies 快照分库写入失败：{type(exc).__name__}"
            result["error"] = f"{prev_error} {store_error}".strip() if prev_error else store_error
    return result
