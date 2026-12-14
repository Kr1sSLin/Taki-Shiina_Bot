from __future__ import annotations

import asyncio
from datetime import datetime
import os
import platform
import sys
import threading
import time

import httpx

# 加载 .env 文件（惰性按需加载，避免 import 期产生磁盘 I/O 副作用）
try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None  # 如果没有 python-dotenv，继续使用系统环境变量

# ================= 🔧 飞书配置 =================
# 可能的飞书域名（按优先级排序）
FEISHU_DOMAINS = [
    "https://open.larksuite.com",       # 海外版 Lark（优先尝试）
    "https://open.feishu.cn",           # 中国大陆
    "https://open.feishu.net",          # 备用域名
    "https://open-sg.feishu.cn",        # 新加坡节点
]
_base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_dotenv_loaded: bool = False


def _normalize_webhook_url(raw_url: str | None, *, announce: bool = False) -> str | None:
    """如果仅设置了 token，自动补全默认飞书域名。"""
    if raw_url and not raw_url.startswith("http"):
        if announce:
            print(f"🔧 自动补全 Webhook URL: {FEISHU_DOMAINS[0]}")
        return f"{FEISHU_DOMAINS[0]}/open-apis/bot/v2/hook/{raw_url}"
    return raw_url


# 从当前进程环境变量读取 Webhook URL（不触发磁盘 .env 读取）
FEISHU_WEBHOOK_URL: str | None = _normalize_webhook_url(os.getenv("FEISHU_WEBHOOK_URL"))


def _ensure_dotenv_loaded() -> None:
    """首次发送告警或 CLI 测试时惰性加载同目录 .env 并补全 Webhook URL。"""
    global _dotenv_loaded, FEISHU_WEBHOOK_URL
    if _dotenv_loaded:
        return
    _dotenv_loaded = True
    if load_dotenv is not None:
        load_dotenv(os.path.join(_base_dir, ".env"))
    if not FEISHU_WEBHOOK_URL:
        FEISHU_WEBHOOK_URL = _normalize_webhook_url(os.getenv("FEISHU_WEBHOOK_URL"), announce=True)


# ================= ⏱️ 限流与异步任务跟踪 =================
_rate_limit_lock = threading.Lock()
_last_send_time: float | None = None
MIN_SEND_INTERVAL = 60  # 最小发送间隔：60秒
_pending_tasks: set[asyncio.Task[bool]] = set()


def _get_system_info() -> tuple[str, str, str]:
    """获取系统信息。"""
    try:
        hostname = platform.node()
        system = f"{platform.system()} {platform.release()}"
        python_ver = f"{sys.version.split()[0]}"
        return hostname, system, python_ver
    except (OSError, ValueError, RuntimeError, AttributeError, IndexError):
        return "Unknown", "Unknown", "Unknown"


def _should_send_alert() -> bool:
    """检查是否应该发送告警（线程安全单调时钟防抖）。"""
    global _last_send_time
    now = time.monotonic()
    with _rate_limit_lock:
        if _last_send_time is not None and now - _last_send_time < MIN_SEND_INTERVAL:
            time_remaining = int(MIN_SEND_INTERVAL - (now - _last_send_time))
            print(f"⚠️ 告警发送间隔过短，还需等待 {time_remaining} 秒")
            return False
        _last_send_time = now
        return True


def _prepare_alert(*, bypass_rate_limit: bool) -> str | None:
    _ensure_dotenv_loaded()
    webhook_url = (FEISHU_WEBHOOK_URL or "").strip()
    if not webhook_url:
        print("⚠️ 飞书告警未配置，跳过发送")
        return None
    if not bypass_rate_limit and not _should_send_alert():
        return None
    return webhook_url


async def _post_alert_async(webhook_url: str, error_message: object) -> bool:
    try:
        hostname, system, python_ver = _get_system_info()
        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        alert_text = (
            f"🚨 [立希Bot] 重要事件报警\n\n"
            f"⏰ 错误时间: {current_time}\n"
            f"🖥️ 服务器: {hostname} ({system})\n"
            f"🐍 Python版本: {python_ver}\n\n"
            f"📋 错误详情:\n{str(error_message)}"
        )
        payload = {"msg_type": "text", "content": {"text": alert_text}}
        headers = {"Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(webhook_url, json=payload, headers=headers)
        if response.status_code == 200:
            result = response.json()
            if isinstance(result, dict) and result.get("code") == 0:
                print("✅ 飞书告警已发送")
                return True
            print(f"❌ 飞书API返回错误: {result}")
            return False
        print(f"❌ HTTP请求失败: {response.status_code}")
        return False
    except httpx.TimeoutException:
        print("❌ 飞书请求超时，请检查网络连接")
        return False
    except httpx.HTTPError as exc:
        print(f"❌ 网络请求异常: {exc}")
        return False
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        print(f"❌ 发送告警时发生未知错误: {exc}")
        return False


async def send_alert_async(error_message: object, bypass_rate_limit: bool = False) -> bool:
    """异步发送告警信息到飞书群。"""
    webhook_url = _prepare_alert(bypass_rate_limit=bypass_rate_limit)
    if not webhook_url:
        return False
    return await _post_alert_async(webhook_url, error_message)


def send_alert(error_message: object, bypass_rate_limit: bool = False) -> bool:
    """发送告警信息到飞书群（在运行中的事件循环内非阻塞调度，否则同步等待结果）。"""
    webhook_url = _prepare_alert(bypass_rate_limit=bypass_rate_limit)
    if not webhook_url:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_post_alert_async(webhook_url, error_message))
    task: asyncio.Task[bool] = loop.create_task(_post_alert_async(webhook_url, error_message))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
    return True


def test_alert() -> bool:
    """测试函数 - 发送测试告警。"""
    test_message = "这是一条测试告警消息，用于验证飞书通知功能是否正常工作。"
    print("📤 正在发送测试告警...")
    success = send_alert(test_message)
    if success:
        print("✅ 测试完成，请检查飞书群是否收到消息")
    else:
        print("❌ 测试失败，请检查配置")
    return success


# ================= 🧪 测试入口 =================
if __name__ == "__main__":
    _ensure_dotenv_loaded()
    print("🔧 飞书告警模块测试")
    if FEISHU_WEBHOOK_URL:
        print("📡 Webhook 已配置")
        test_alert()
    else:
        print("❌ 环境变量 FEISHU_WEBHOOK_URL 未设置")
        print("请设置环境变量后重试")
