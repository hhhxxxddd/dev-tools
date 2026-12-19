"""Localized human labels; structured identifiers remain stable."""

from __future__ import annotations

import os
import re
import sys
import unicodedata

from .i18n import t

ANSI = re.compile(r"\x1b\[[0-9;]*m")
COLORS = {"red": 31, "green": 32, "yellow": 33, "muted": 90}


def color_enabled(stream=None) -> bool:
    stream = sys.stdout if stream is None else stream
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return False
    transported = os.environ.get("DEV_TOOLS_TERMINAL")
    return transported == "1" if transported in {"0", "1"} else stream.isatty()


def colored(value: str, color: str, *, stream=None) -> str:
    return f"\x1b[{COLORS[color]}m{value}\x1b[0m" if color_enabled(stream) else value


def warning(value: str, *, stream=None) -> str:
    return colored(value, "yellow", stream=stream)


def error(value: str, *, stream=None) -> str:
    return colored(value, "red", stream=stream)


def status_label(value: str) -> str:
    color = (
        "green"
        if value in {"running", "healthy", "ok", "created", "started"}
        else "red"
        if value
        in {
            "error",
            "failed",
            "unhealthy",
            "invalid",
            "timeout",
            "access-unavailable",
            "unexpected-stop",
            "monitor-down",
        }
        else "muted"
        if value in {"stopped", "unknown"}
        else "yellow"
    )
    return colored(label(value), color)


LABELS = {
    "windows": "Windows",
    "wsl": "WSL",
    "all": "全部环境",
    "register": "注册项目",
    "list": "项目列表",
    "check": "检查项目",
    "prepare": "准备项目",
    "start": "启动项目",
    "stop": "停止项目",
    "restart": "重启项目",
    "status": "项目状态",
    "show": "项目配置与绑定",
    "build": "构建项目",
    "health": "健康检查",
    "runtime": "服务运行",
    "monitor": "项目监控",
    "access": "访问检查",
    "rename": "重命名项目",
    "unregister": "注销项目",
    "created": "已生成",
    "preserved": "保留已有文件",
    "preview": "待生成（仅预览）",
    "no-tools": "未识别到工具版本",
    "unresolved": "仍有待解决问题",
    "exact": "明确声明",
    "compatible": "兼容版本要求",
    "starting": "启动中",
    "running": "运行中",
    "restarting": "重启中",
    "not-ready": "未就绪",
    "partially-running": "部分运行",
    "recovery-pending": "待恢复",
    "unexpected-stop": "异常停止",
    "monitor-down": "监控异常",
    "updating": "更新中",
    "recovering": "恢复中",
    "unprepared": "未准备",
    "stopped": "已停止",
    "healthy": "正常",
    "unhealthy": "异常",
    "access-unavailable": "Windows访问异常",
    "access-unknown": "Windows访问待检查",
    "unknown": "未知",
    "loaded": "已加载",
    "missing": "未配置",
    "invalid": "无效",
    "ok": "成功",
    "failed": "失败",
    "partial": "部分完成",
    "updates": "存在可更新项",
    "parse-error": "解析失败",
    "timeout": "超时",
    "skipped": "已跳过",
    "refreshed": "已刷新",
    "cached": "缓存结果",
    "clean": "无修改",
    "dirty": "有未提交修改",
    "error": "检查失败",
    "no-upstream": "未设置上游分支",
    "tracking-error": "无法检查分支关系",
    "diverged": "与上游分支存在分歧",
    "ahead": "领先上游分支",
    "behind": "落后上游分支",
    "even": "与上游分支一致",
    "invalid-path": "目录不存在",
    "scan-limit": "已达到扫描上限",
    "unreadable": "目录无法读取",
}


def label(value: str | bool | None) -> str:
    if value is None:
        return t("未知")
    if value is True:
        return t("是")
    if value is False:
        return t("否")
    return t(LABELS.get(value, value))


def display_width(value: str) -> int:
    return sum(
        0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        for char in ANSI.sub("", value)
    )


def wrap_text(value: str, width: int, *, initial_indent="", subsequent_indent="") -> str:
    """Wrap plain terminal prose by display cells, including Chinese and long tokens."""
    lines = []
    indent = initial_indent
    for paragraph in ANSI.sub("", value).splitlines() or [""]:
        line = indent
        for word in re.findall(r"\S+\s*|\s+", paragraph):
            if line.strip() and display_width(line + word.rstrip()) > width:
                lines.append(line.rstrip())
                indent = subsequent_indent
                line = indent
            for char in word:
                if line.strip() and display_width(line + char) > width:
                    lines.append(line.rstrip())
                    indent = subsequent_indent
                    line = indent
                if char.isspace() and not line.strip():
                    continue
                line += char
        lines.append(line.rstrip())
        indent = subsequent_indent
    return "\n".join(lines)


def format_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:

    widths = [
        max(display_width(row[index]) for row in [headers, *rows]) for index in range(len(headers))
    ]

    def line(row):
        return "  ".join(
            value + " " * (size - display_width(value))
            for value, size in zip(row, widths, strict=True)
        ).rstrip()

    return "\n".join([line(headers), line(tuple("-" * size for size in widths)), *map(line, rows)])
