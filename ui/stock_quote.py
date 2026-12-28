"""「查看行情（百度股市通）」：代码规范化 / 网址拼接 / 打开浏览器 / 菜单项的统一实现。

只放在一处的原因：五个列表页（股票筛选 / 股东户数 / 每日指标 / 自选评分 / 十大股东）
都要做同一件事「右键某一行 → 用系统默认浏览器打开该股的百度股市通个股页」。
各写一份的话，URL 前缀、代码规范化、失败兜底迟早会漂移。

网址规律（2026-12 实测，详见 docs/49）：

* 路径固定 ``https://finance.baidu.com/stock/ab-{6 位代码}``；沪深北 A 股同一前缀，
  不带交易所后缀。代码必须保留前导 0（``000001`` 不能变成 ``1``）。
* ``?name=`` 只是展示用标签，不参与路由（实测传错时页面标题就显示错的）；
  所以**实际打开一律不带 name**，由服务端按代码回填正确名称。函数仍保留可选
  ``name`` 参数供将来分享文案使用，非空时按用户样例的**双重 URL 编码**拼接
  （``quote(quote(name, safe=""), safe="")``）。
"""
from __future__ import annotations

from urllib.parse import quote

from PySide6.QtCore import QUrl
from PySide6.QtGui import QAction, QDesktopServices

#: 右键菜单项文案（带来源，避免与其它行情源混淆）
MENU_TEXT = "查看行情（百度股市通）"

#: 百度股市通 A 股个股页前缀（沪深北通用）
QUOTE_URL_PREFIX = "https://finance.baidu.com/stock/ab-"

#: 只认这三个交易所后缀（大小写不敏感）；其它后缀一律视为非法代码
ALLOWED_SUFFIXES = frozenset({"SH", "SZ", "BJ"})


def normalize_stock_code(code: object) -> str:
    """把各种写法的股票代码规范成 6 位数字串；非法（含 None）返回空串。

    接受：``600276``、``600276.SH``、``600276.sh``、``sh600276``、``SH600276``、
    带首尾空白等。后缀只认 SH / SZ / BJ（大小写不敏感）；非 6 位、含非 ASCII 数字、
    未知后缀一律判非法。
    """
    if code is None:
        return ""
    text = str(code).strip()
    if not text:
        return ""
    upper = text.upper()
    # 前缀写法：SH600276 / sh600276（共 8 位：2 位交易所 + 6 位数字）
    if len(upper) == 8 and upper[:2] in ALLOWED_SUFFIXES:
        digits = upper[2:]
    elif "." in upper:
        head, _dot, tail = upper.partition(".")
        if tail not in ALLOWED_SUFFIXES:
            return ""
        digits = head.strip()
    else:
        digits = upper
    if len(digits) != 6 or not (digits.isascii() and digits.isdigit()):
        return ""
    return digits


def stock_quote_url(code: object, name: str = "") -> str:
    """拼百度股市通个股页网址；代码非法返回空串。

    ``name`` 去空白后非空时追加 ``?name=`` + 双重 URL 编码（与用户给的样例逐字一致）。
    页面实际打开时调用方不要传 name（见模块 docstring）。
    """
    code6 = normalize_stock_code(code)
    if not code6:
        return ""
    url = f"{QUOTE_URL_PREFIX}{code6}"
    label = "" if name is None else str(name).strip()
    if label:
        url += "?name=" + quote(quote(label, safe=""), safe="")
    return url


def open_stock_quote(code: object, name: str = "") -> tuple[bool, str]:
    """用系统默认浏览器打开该股的百度股市通行情页；不抛异常。

    返回 ``(ok, message)``：成功 ``(True, "已打开行情页：600276 恒瑞医药")``
    （name 空则只显示代码）；代码非法 ``(False, "无效的股票代码：...")``，
    不会碰浏览器；打开失败 ``(False, "无法调用默认浏览器打开行情页")``。
    打开时**不带 name**（见模块 docstring：由服务端按代码回填正确名称），
    name 只用于成功回执文案。
    """
    code6 = normalize_stock_code(code)
    if not code6:
        raw = "" if code is None else str(code).strip()
        return False, f"无效的股票代码：{raw}"
    url = stock_quote_url(code6)
    try:
        opened = bool(QDesktopServices.openUrl(QUrl(url)))
    except Exception:  # noqa: BLE001 —— 调用外部浏览器失败不应把页面带崩
        opened = False
    if not opened:
        return False, "无法调用默认浏览器打开行情页"
    label = "" if name is None else str(name).strip()
    suffix = f" {label}" if label else ""
    return True, f"已打开行情页：{code6}{suffix}"


def add_quote_action(menu, code: object, name: str = "") -> QAction | None:
    """给右键菜单加「查看行情（百度股市通）」项并返回该 QAction。

    代码非法（或 menu 为空）返回 None 且不给菜单加任何项，调用方可据此决定
    是否加分隔线。statusTip 给出目标网址，便于悬停时确认跳去哪。
    """
    if menu is None:
        return None
    code6 = normalize_stock_code(code)
    if not code6:
        return None
    action = menu.addAction(MENU_TEXT)
    tip = stock_quote_url(code6)
    if tip:
        action.setStatusTip(f"用默认浏览器打开 {tip}")
    return action
