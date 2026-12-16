"""日志基础设施：标准 logging 分级 + 控制台 + 按天轮转文件。

设计取舍：
1. **不引入第三方依赖**：只用标准库 `logging`，与「仅 PySide6 + requests」的依赖约束一致。
2. **传统分级**：DEBUG / INFO / WARNING / ERROR / CRITICAL 五级，靠级别开关控制噪音，
   不给每种事件单独配开关（配置项越少越不容易配错）。
3. **默认 INFO**：正常业务结果（取数、入库、刷新、读库、清库）都记；
   DEBUG 才记每次 HTTP 的页码与参数 —— 排查网络问题临时开，平时不开。
4. **按天轮转 + 保留 14 天**：`app-2026-11-03.log`，跨天在 0 点切，最多留 14 个历史文件，
   总体占用可控（单日正常量 < 200KB）。
5. **控制台兜底编码**：Windows 控制台默认 GBK，中文日志会抛 UnicodeEncodeError，
   初始化时把 stdout/stderr 重设为 UTF-8 + errors="replace"；无控制台（pythonw）则跳过控制台 handler。
6. **幂等**：重复调用只生效一次，且不会重复挂 handler（否则同一条日志会打印多遍）。
7. **控制台异步 + 有界丢弃**：`log.info()` 只往内存队列塞一条就返回，真正写 stdout 由
   `zb-log-console` 守护线程做。原因见 `_ConsolePump` 的注释——cmd 窗口的「快速编辑」
   一旦选中文本，任何向控制台的写入都会被内核挂起；若日志同步写控制台，取数线程会
   跟着一起挂死（实测：取数成功 1.72s，随后卡在 `StreamHandler.emit` 三分半不动）。
   代价是一行控制台日志最多积压 2000 条，超出即丢——**业务正确性优先于控制台日志完整性**。

级别取值优先级：显式参数 > 环境变量 `ZB_LOG_LEVEL` > INFO。
"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
from logging.handlers import QueueHandler, TimedRotatingFileHandler
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"

#: 环境变量名，便于不改代码临时提级：`set ZB_LOG_LEVEL=DEBUG`
ENV_LEVEL = "ZB_LOG_LEVEL"

#: 默认级别
DEFAULT_LEVEL = "INFO"

#: 历史日志保留天数
KEEP_DAYS = 14

#: 控制台消息队列上限。满了就丢最晚的日志，绝不阻塞产生日志的线程。
CONSOLE_QUEUE_SIZE = 2000

#: 文件转轮后缀（.log 前的日期由 handler 自动追加）
FILE_PREFIX = "app"

FILE_FMT = "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
CONSOLE_FMT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
DATE_FMT = "%Y-%m-%d %H:%M:%S"
CONSOLE_DATE_FMT = "%H:%M:%S"

_LOGGER_NAME = "zb"
_configured = False
_lock = threading.Lock()
_state: dict[str, Any] = {}
_pump: "_ConsolePump | None" = None


class _ConsoleQueueHandler(QueueHandler):
    """把日志塞进有界队列就返回，绝不直接碰真实 stdout。

    `put_nowait` 满即抛 `queue.Full`，这里吞掉：少一行控制台日志无所谓，
    卡住业务线程不可接受。注意不能继承默认的 `put`（阻塞到有位置为止）。
    """

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


class _ConsolePump(threading.Thread):
    """唯一写控制台的线程。

    为什么要独立线程：Windows 控制台开着「快速编辑模式」时，用户在窗口里点一下
    （哪怕只是选中了空白）就进入标记模式，此后任何进程向该控制台写字符都会被内核
    挂起，直到按 Esc 或右键。这个挂起**不是异常**，try/except 拦不住。

    实测事故（2026-11-16）：cmd 里 `python app.py`，取数 1.72s 已成功，随后的
    `log.info("daily_basic …")` 卡在 `StreamHandler.emit`，`done` 信号永远发不出去，
    界面表现为「一直转圈、按钮全灰」，三分半钟无任何新日志。

    所以：业务线程只入队，写控制台的事全交给这里。它被挂起时只拖住自己，
    队列涨到上限后开始丢弃，取数与 UI 照常。
    """

    def __init__(
        self,
        channel: "queue.Queue[logging.LogRecord | None]",
        stream: Any,
        formatter: logging.Formatter,
    ) -> None:
        super().__init__(name="zb-log-console", daemon=True)
        self._channel = channel
        self._stream = stream
        self._fmt = formatter

    def run(self) -> None:
        while True:
            record = self._channel.get()
            if record is None:   # 停止哨兵
                return
            try:
                # 自己格式化并写流，**不做成 logging.Handler**：
                # `Handler.handle` 会 acquire 该 handler 的锁，一旦控制台被挂起，
                # 这把锁就被长期持有，解释器退出时 `logging.shutdown()` 会卡在
                # acquire 上（实测整个进程退不掉）。写裸流则完全不碰 logging 的锁。
                self._stream.write(self._fmt.format(record) + "\n")
                self._stream.flush()
            except Exception:  # noqa: BLE001 —— 日志自身出错不能再抛
                pass

    def stop(self) -> None:
        """投停止哨兵，**故意不 join**。

        控制台可能正被系统挂起，`join()` 会把调用方（自检 / 退出流程）一起拖死。
        线程是 daemon，进程退出时自然结束。
        """
        try:
            self._channel.put_nowait(None)
        except queue.Full:
            pass



def _normalize_level(level: str | int | None) -> int:
    """把 'debug' / 'DEBUG' / 10 / None 统一成 logging 的整型级别。"""
    if level is None:
        return logging.INFO
    if isinstance(level, int):
        return level
    text = str(level).strip().upper()
    if not text:
        return logging.INFO
    # 允许只写数字（"20"）—— 命令行传参时常见
    if text.isdigit():
        return int(text)
    value = logging.getLevelName(text)
    return value if isinstance(value, int) else logging.INFO


def resolve_level(level: str | int | None = None) -> int:
    """按「参数 > 环境变量 > 默认」解析最终级别。"""
    if level is not None and str(level).strip() != "":
        return _normalize_level(level)
    env = os.environ.get(ENV_LEVEL, "").strip()
    if env:
        return _normalize_level(env)
    return _normalize_level(DEFAULT_LEVEL)


def _ensure_utf8_console() -> bool:
    """把控制台流改成 UTF-8。返回是否有可用控制台。"""
    ok = False
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:  # pythonw / 打包成无控制台程序
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
            ok = True
        except (AttributeError, ValueError, OSError):
            # 被重定向到不支持 reconfigure 的流：能用就继续用
            ok = ok or True
    return ok


def _install_excepthooks(logger: logging.Logger) -> None:
    """未捕获异常统一落日志。

    注意：Qt 信号槽里抛出的异常**不走** sys.excepthook（PySide6 自行处理并打印到 stderr），
    所以 Worker 内部仍必须显式 try/except + log.exception，钩子只是最后一道网。
    """
    # 防重复包装：重复安装会让同一条异常被记录多次
    if getattr(sys.excepthook, "_zbapp", False):
        return

    prev_hook = sys.excepthook

    def _hook(exc_type, exc, tb):  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            prev_hook(exc_type, exc, tb)
            return
        logger.critical("未捕获异常，进程可能退出", exc_info=(exc_type, exc, tb))
        prev_hook(exc_type, exc, tb)

    _hook._zbapp = True  # type: ignore[attr-defined]
    sys.excepthook = _hook

    # 线程里抛到顶层的异常默认只写 stderr 且不中断进程，必须显式接管
    if hasattr(threading, "excepthook"):
        prev_thread_hook = threading.excepthook

        def _thread_hook(args):  # type: ignore[no-untyped-def]
            if args.exc_type is SystemExit:
                prev_thread_hook(args)
                return
            name = args.thread.name if args.thread else "?"
            logger.error(
                "线程 %s 内未捕获异常",
                name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
            prev_thread_hook(args)

        threading.excepthook = _thread_hook


def setup_logging(
    level: str | int | None = None,
    log_dir: str | os.PathLike | None = None,
    console: bool | None = None,
) -> dict[str, Any]:
    """初始化日志。幂等：重复调用直接返回首次结果。

    参数
    ----
    level   : 级别，缺省读环境变量 `ZB_LOG_LEVEL`，再缺省 INFO
    log_dir : 日志目录，缺省 `<项目根>/logs`。传空字符串表示**不落文件**（跑自检用）
    console : 是否输出到控制台，None = 自动（有 stdout 就输出）

    返回 `{level, level_name, dir, file, console, console_async, keep_days}`
    """
    global _configured, _pump
    with _lock:
        if _configured:
            return dict(_state)

        resolved = resolve_level(level)
        # 注意：空字符串要当成「不落文件」，不能走 Path("")——那是 Path(".")，
        # 会偷偷在当前工作目录建 app.log（自检的根目录日志就是这么来的）。
        if log_dir is None:
            target_dir: Path | None = LOG_DIR
        else:
            _dir_text = os.fspath(log_dir)
            target_dir = Path(_dir_text) if str(_dir_text) else None
        root = logging.getLogger(_LOGGER_NAME)
        root.setLevel(resolved)
        root.propagate = False  # 不和宿主程序的 root logger 混在一起

        formatter_file = logging.Formatter(FILE_FMT, DATE_FMT)
        formatter_console = logging.Formatter(CONSOLE_FMT, CONSOLE_DATE_FMT)

        file_path = ""
        if target_dir is not None:
            target_dir.mkdir(parents=True, exist_ok=True)
            file_handler = TimedRotatingFileHandler(
                filename=str(target_dir / f"{FILE_PREFIX}.log"),
                when="midnight",
                interval=1,
                backupCount=KEEP_DAYS,
                encoding="utf-8",
                delay=False,
            )
            # 轮转后的文件名形如 app.log.2026-11-03
            file_handler.suffix = "%Y-%m-%d"
            file_handler.setFormatter(formatter_file)
            file_handler.setLevel(resolved)
            root.addHandler(file_handler)
            file_path = str(target_dir / f"{FILE_PREFIX}.log")

        want_console = _ensure_utf8_console() if console is None else console
        pump: _ConsolePump | None = None
        if want_console:
            stream = sys.stdout or sys.stderr
            if stream is not None:
                # 控制台 handler 不直接挂到 logger 上，交给独立线程消费队列
                channel: "queue.Queue[logging.LogRecord | None]" = queue.Queue(
                    maxsize=CONSOLE_QUEUE_SIZE
                )
                console_route = _ConsoleQueueHandler(channel)
                console_route.setLevel(resolved)
                root.addHandler(console_route)
                pump = _ConsolePump(channel, stream, formatter_console)
                pump.start()

        _install_excepthooks(logging.getLogger(f"{_LOGGER_NAME}.app"))

        _pump = pump

        _state.update(
            {
                "level": resolved,
                "level_name": logging.getLevelName(resolved),
                "dir": str(target_dir) if target_dir is not None else "",
                "file": file_path,
                "console": bool(want_console),
                "console_async": True,
                "keep_days": KEEP_DAYS,
            }
        )
        _configured = True
        return dict(_state)


def is_configured() -> bool:
    return _configured


def reset_for_tests() -> None:
    """仅供自检：拆掉已挂的 handler，让下次 setup_logging 重新配置。"""
    global _configured, _pump
    with _lock:
        root = logging.getLogger(_LOGGER_NAME)
        for handler in list(root.handlers):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响自检
                pass
        if _pump is not None:
            _pump.stop()      # 只投哨兵不 join，控制台被挂起时也不卡自检
            _pump = None
        _state.clear()
        _configured = False


def get_logger(name: str = "") -> logging.Logger:
    """取子 logger。`get_logger("api")` → `zb.api`。"""
    return logging.getLogger(f"{_LOGGER_NAME}.{name}" if name else _LOGGER_NAME)


def log_file() -> str:
    """当前日志文件路径（未初始化或未落文件时为空串）。"""
    return _state.get("file", "")


def level_name() -> str:
    return _state.get("level_name", logging.getLevelName(resolve_level()))
