"""按工作台开页事件检查真实日线。下载和校验不阻塞本地试算及报告回放。"""
import asyncio
import logging
import math
import os
import time
from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, timedelta, timezone

from riskapp.market import live_data as live_market
from riskapp.market import data_source as sync_source
from riskapp.market.coverage import LAST
from riskapp.runtime.launcher.runtime import log_handler
from riskapp.market.snapshots import PROJECT
from riskapp.reports.storage import data_root

_SHANGHAI = timezone(timedelta(hours=8))
_COOLDOWN = 30
_LOG = logging.getLogger(__name__)
_TRIGGERS = {"open", "visible", "recover", "retry"}
_MESSAGES = {
    "idle": "", "disabled": "", "checking": "正在检查最新市场数据…",
    "syncing": "正在同步市场数据…", "publishing": "正在等待发布新交易日…",
    "updated": "市场数据已更新。", "current": "已同步至上一个交易日，不同步当日行情。",
    "pending": "行情尚未发布完整，稍后可重试。",
    "failed": "暂时无法同步，仍可使用本地数据。",
}


def sync_enabled() -> bool:
    # 隔离的演示、测试目录默认离线。正式工作台开页即启用。
    setting = os.getenv("RISKAPP_MARKET_SYNC")
    if setting is not None:
        return setting == "1"
    return data_root().resolve() == (PROJECT / "var").resolve()


def closed_through(now=None):
    local = (now or datetime.now(_SHANGHAI)).astimezone(_SHANGHAI)
    # 每次检查只补到北京时间昨天，实际日期由 trading_days 过滤周末和休市日。
    return local.date() - timedelta(days=1)


@contextmanager
def _writer():
    """同一数据目录只允许一个进程补采。进程退出时操作系统释放锁。"""
    path = live_market.manifest_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class MarketSync:
    def __init__(self):
        self.task = None
        self.state = "idle"
        self.completed = self.total = self.added = 0
        self.retry_at = 0.0
        self.checked_through = self.target = self.blocked_day = None
        self.reason = ""
        self.phase = "行情清单"

    def status(self):
        state = self.state if sync_enabled() else "disabled"
        latest = live_market.live_end()
        through = closed_through().isoformat()
        retry = max(0, math.ceil(self.retry_at - time.monotonic()))
        # 北京昨天是检查上限。周末、休市日等由交易日历确定实际目标，GET 不取外部行情。
        current = (state in ("current", "updated") and self.checked_through == through
                   and self.target == latest)
        ready = state != "disabled" and not retry and (self.task is None or self.task.done())
        return {"state": state, "latest": latest, "completed": self.completed,
                "total": self.total, "added": self.added, "message": _MESSAGES[state],
                "through": through, "checked_through": self.checked_through, "target": self.target,
                "needs_check": ready and not current,
                "blocked_day": self.blocked_day if state in ("pending", "failed") else None,
                "reason": self.reason, "retry_after": retry}

    def start(self, app, trigger="open"):
        # 登记与创建任务之间没有 await，同一服务的所有标签页共享进行中的任务。
        snapshot = self.status()
        if not snapshot["needs_check"]:
            return snapshot
        self.completed = self.total = self.added = 0
        self.phase, self.reason = "行情清单", ""
        self.target = self.blocked_day = None
        self.state = "checking"
        self.task = asyncio.create_task(self._run(app, snapshot["through"],
                                                  trigger if trigger in _TRIGGERS else "open"))
        return self.status()

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def _record(self, trigger, through, error="-"):
        # 图形启动器没有控制台。只写受控的状态、日期和异常类别，日志故障不影响补采。
        with suppress(OSError), closing(log_handler(data_root() / "market_sync.log")) as handler:
            days = live_market.live_dates()[-self.added:] if self.added else ()
            message = (f"trigger={trigger} through={through} state={self.state} target={self.target or '-'} "
                       f"latest={live_market.live_end()} added={self.added} days={','.join(days) or '-'} "
                       f"blocked={self.blocked_day or '-'} phase={self.phase} reason={self.reason or '-'} "
                       f"error={error}")
            handler.handle(_LOG.makeRecord(__name__, logging.INFO, __file__, 0, message, (), None))

    async def _run(self, app, through, trigger):
        self._record(trigger, through)
        error_type = "-"
        try:
            with _writer():
                self.state = await self._update(app, date.fromisoformat(through))
        except sync_source.PendingData:
            self.state = "pending"
        except Exception as error:  # noqa: BLE001  第三方库故障不得中断本地工作台
            # 供应商异常可能包含完整请求。仅记录错误类别，页面保留本地可用日期。
            error_type = type(error).__name__
            _LOG.warning("行情同步未完成，阶段 %s，错误类型 %s", self.phase, error_type)
            self.state = "failed"
        if self.state in ("pending", "failed"):
            self.retry_at = time.monotonic() + _COOLDOWN
            if self.state == "failed":
                self.reason = self.phase + "处理失败"
            elif not self.reason:
                self.reason = self.phase + "未齐"
        else:
            self.checked_through = through
        self._record(trigger, through, error_type)

    async def _update(self, app, end):
        original = live_market.published(strict=True)
        latest = original[-1]["as_of"] if original else LAST
        start = date.fromisoformat(latest) + timedelta(days=1)
        if start > end:
            self.target = latest
            return "current"
        self.phase = "交易日历"
        days = await asyncio.to_thread(sync_source.trading_days, start.isoformat(), end.isoformat())
        if not days:
            self.target = latest
            return "current"
        if list(days) != sorted(set(days)) or days[0] < start.isoformat() or days[-1] > end.isoformat():
            raise ValueError("交易日范围异常")
        self.target = days[-1]
        self.state = "syncing"
        self.total = len(days)
        self.phase = "收盘价"
        try:
            prices = await asyncio.to_thread(sync_source.close_prices, days[0], days[-1])
        except sync_source.PendingData:
            self.blocked_day = days[0]
            raise
        extra = []
        for day in days:
            self.blocked_day = day
            if day not in prices:
                self.reason = "收盘价未齐"
                break
            self.phase = "期权行情"
            try:
                doc = await asyncio.to_thread(sync_source.market_document, day, prices[day])
            except sync_source.PendingData:
                self.reason = "期权行情未齐"
                break
            self.phase = "快照校验"
            row = await asyncio.to_thread(live_market.stage, day, prices[day], doc)
            extra.append(row)
            self.completed = len(extra)
            self.blocked_day = None
        # 单个交易日未发布完整时，只发布此前连续可核验的部分。网络或校验失败不换清单。
        if extra:
            self.state = "publishing"
            self.phase = "行情发布"
            while True:
                async with app.state.configuration_lock:
                    if not any(not job.done() for job in app.state.workers):
                        live_market.commit(original, extra)
                        self.added = len(extra)
                        break
                await asyncio.sleep(.25)
        return "updated" if self.added == self.total else "pending"
