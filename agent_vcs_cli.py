"""Agent-VCS 统一命令行入口（全局命令：agent-vcs）"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import shutil
import sys
from pathlib import Path
from typing import Any

FALLBACK_VERSION = "1.2.0"

# (子命令名 -> 目标模块名)：与原模块 argparse 子命令 1:1 透传
SUBCOMMAND_MODULE_MAP: dict[str, str] = {
    # 工作区隔离与合并
    "spawn": "workspace_manager",
    "finish": "workspace_manager",
    "abort": "workspace_manager",
    "reap": "workspace_manager",
    "list": "workspace_manager",
    # 文件锁管理
    "lock": "lock_manager",
    "renew": "lock_manager",
    "unlock": "lock_manager",
    "status": "lock_manager",
    # 关注订阅与 Agent 信箱
    "watch": "inbox_manager",
    "unwatch": "inbox_manager",
    "watchers": "inbox_manager",
    "notify": "inbox_manager",
    "inbox": "inbox_manager",
    "ack": "inbox_manager",
    "prune": "inbox_manager",
    # 史官账本与审查视图
    "log": "history_manager",
    "view": "history_manager",
    "record": "history_manager",
    "mark": "history_manager",
    # 多语言接口签名与依赖分析
    "inspect": "ast_analyzer",
    "diff": "ast_analyzer",
    "deps": "ast_analyzer",
}

HELP_TEXT = """\
Agent-VCS 统一命令行工具（多 Agent 协作 · 文件锁 · 多语言接口变更感知 · 史官审查视图）

用法:
  agent-vcs <command> [args...]
  agent-vcs <command> --help       查看具体子命令的完整参数说明
  agent-vcs --version              查看当前版本号

常用子命令分组:
  [工作区协作]
    spawn       为 Agent 分配隔离 worktree 并加锁（自动订阅本地依赖）
    finish      安检并合并 Agent 改动到主分支，触发多语言接口变更通知
    abort       放弃任务并回收 worktree 与文件锁
    reap        清理过期锁与孤儿 worktree
    list        列出当前活跃工作区

  [文件锁管理]
    lock        申请文件锁
    renew       续期文件锁
    unlock      释放文件锁
    status      查看当前文件锁状态

  [关注与收件箱]
    watch       订阅关注文件
    unwatch     取消关注文件
    watchers    查看当前关注列表
    notify      手动向关注者投递通知
    inbox       查看 Agent 收件箱
    ack         确认已读收件箱消息
    prune       清理已读消息

  [史官账本与审查视图]
    log         查看按任务聚合的提交历史
    view        导出 Markdown 任务审查视图
    review-html 导出离线交互式 HTML 审查视图（别名: html）
    record      手动补录史官提交记录
    mark        标记提交状态（merged / candidate / discarded）

  [接口签名与依赖分析]
    inspect     提取单个源码文件接口签名（支持 .py / C·C++ / Verilog）
    diff        比对两版源码的对外接口签名差异
    deps        扫描本地模块依赖

  [MCP 服务]
    mcp         启动 Agent-VCS MCP 服务（需安装可选依赖: pip install -e ".[mcp]"）
    mcp-config  生成可直接粘贴到 MCP 客户端的 JSON 配置模板
"""


def get_version() -> str:
    try:
        return importlib.metadata.version("agent-vcs")
    except importlib.metadata.PackageNotFoundError:
        return FALLBACK_VERSION


def _dispatch_module_main(module_name: str, new_argv: list[str]) -> int:
    mod = importlib.import_module(module_name)
    old_argv = sys.argv[:]
    try:
        sys.argv = new_argv
        rc = mod.main()
        return int(rc) if isinstance(rc, int) else 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = old_argv


def _cmd_mcp(rest: list[str]) -> int:
    if any(arg in ("-h", "--help") for arg in rest):
        print("用法: agent-vcs mcp\n\n启动 Agent-VCS MCP stdio 服务（需要安装 mcp 可选依赖）。")
        return 0
    try:
        import mcp_server
    except ImportError as exc:
        if getattr(exc, "name", "") == "mcp" or "mcp" in str(exc):
            print('[错误] 未检测到可选依赖 "mcp"。请先运行：python -m pip install -e ".[mcp]"')
            return 1
        raise
    mcp_server.main()
    return 0


def _cmd_mcp_config(rest: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-vcs mcp-config",
        description="输出可直接粘贴到 Claude Desktop / Cursor / Gemini CLI 的 MCP JSON 配置",
    )
    parser.add_argument(
        "--name",
        default="agent-vcs",
        help="MCP Server 在客户端中的名称（默认 agent-vcs）",
    )
    parser.add_argument(
        "--cwd",
        help="可选：固定工作目录（默认不写，随客户端当前项目目录）",
    )
    parser.add_argument(
        "--use-script",
        action="store_true",
        help="优先使用 PATH 中的 agent-vcs-mcp 可执行入口（默认使用当前 Python -m mcp_server，更兼容 Windows）",
    )
    try:
        args = parser.parse_args(rest)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0

    entry: dict[str, Any]
    if getattr(sys, "frozen", False):
        entry = {"command": str(Path(sys.executable).resolve()), "args": ["mcp"]}
    else:
        script_path = shutil.which("agent-vcs-mcp") if args.use_script else None
        if script_path:
            entry = {"command": script_path, "args": []}
        else:
            entry = {"command": sys.executable, "args": ["-m", "mcp_server"]}

    if args.cwd:
        entry["cwd"] = str(Path(args.cwd).resolve())

    config = {"mcpServers": {args.name: entry}}
    print(json.dumps(config, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        if len(args) >= 2 and args[0] == "help":
            return main([args[1], "--help"])
        print(HELP_TEXT)
        return 0

    if args[0] in ("-V", "--version"):
        print(f"agent-vcs {get_version()}")
        return 0

    cmd, rest = args[0], args[1:]

    if cmd in SUBCOMMAND_MODULE_MAP:
        return _dispatch_module_main(SUBCOMMAND_MODULE_MAP[cmd], ["agent-vcs", cmd, *rest])

    if cmd in ("review-html", "html"):
        return _dispatch_module_main("review_html", [f"agent-vcs {cmd}", *rest])

    if cmd == "mcp":
        return _cmd_mcp(rest)

    if cmd == "mcp-config":
        return _cmd_mcp_config(rest)

    print(f"[错误] 未知子命令：{cmd}\n运行 `agent-vcs --help` 查看全部可用命令。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        for _stream in (sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
    sys.exit(main())
