"""诊股工作台 · 入口。

用法：
    python app.py                       # 正常启动
    python app.py --selftest            # 自检：自动执行一次查询后退出
    python app.py --log-level DEBUG     # 本次临时开调试级（会记录每次 HTTP 明细）

日志：
    落在 logs/app.log（按天轮转，保留 14 天），同时输出到控制台。
    级别也可用环境变量设置：set ZB_LOG_LEVEL=DEBUG
"""
from __future__ import annotations

import sys

from core import applog


def _parse_log_level(argv: list[str]) -> str | None:
    """支持 `--log-level DEBUG` 与 `--log-level=DEBUG` 两种写法。"""
    for i, arg in enumerate(argv):
        if arg == "--log-level" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--log-level="):
            return arg.split("=", 1)[1]
    return None


def main() -> int:
    # 日志最先初始化：后面任何一步失败都要能留下证据
    info = applog.setup_logging(level=_parse_log_level(sys.argv), console=True)
    log = applog.get_logger("app")
    log.info(
        "启动 · 级别=%s · 日志=%s · 保留=%s天 · Python=%s",
        info["level_name"], info["file"] or "(未落文件)",
        info["keep_days"], sys.version.split()[0],
    )

    # 日志就绪后再导入 UI，避免导入期异常无人接管
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("诊股工作台")

    window = MainWindow()
    window.show()
    log.info("主窗口已显示 · %sx%s", window.width(), window.height())

    if "--selftest" in sys.argv:
        log.info("进入 --selftest 模式")

        def _fire() -> None:
            page = window._pages.get("rating")
            if page is not None:
                log.info("selftest 触发拉取")
                page.run_query()

        def _report() -> None:
            page = window._pages.get("rating")
            if page is not None:
                print(f"[selftest] rows_all={len(page._rows_all)} hits={len(page._rows_view)}")
                print(f"[selftest] page_label={page.lb_page.text()} stat={page.lb_stat.text()}")
                print(f"[selftest] hint={page.lb_hint.text()}")
                log.info(
                    "selftest 结束 · rows_all=%s hits=%s",
                    len(page._rows_all), len(page._rows_view),
                )
            app.quit()

        # 轮询等待真实取数结束，不用固定延时：网络慢时固定 9s 会报出 rows_all=0 的假失败
        state = {"elapsed": 0}

        def _poll() -> None:
            page = window._pages.get("rating")
            state["elapsed"] += 300
            if page is None or state["elapsed"] >= 60000:
                _report()
                return
            # 至少等 3s 才认「没在取数」，避免 run_query 尚未启动时的误判
            if not page._busy and state["elapsed"] >= 3000:
                _report()

        timer = QTimer()
        timer.setInterval(300)
        timer.timeout.connect(_poll)
        QTimer.singleShot(600, _fire)
        QTimer.singleShot(700, timer.start)

    code = app.exec()
    log.info("退出 · code=%s", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
