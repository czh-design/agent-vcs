import argparse
import html
import json
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import history_manager
import workspace_manager

HTML_MARKER = "<!-- agent-vcs-review-html -->"
DEFAULT_MAX_DIFF_LINES = 300
DEFAULT_MAX_DIFF_CHARS = 24000


def _validate_output_path(output_path: str, force: bool = False) -> Path:
    """复用 history_manager 统一路径安全底线，并拦截非本工具生成文件的误覆盖"""
    target = history_manager._resolve_safe_output_path(output_path)
    if target.exists() and not force:
        head = target.read_text(encoding="utf-8", errors="ignore")[:512]
        if HTML_MARKER not in head:
            raise ValueError(
                f"目标文件已存在且不是本工具生成的 HTML 视图：{output_path}（确认覆盖请加 --force）"
            )
    return target


def _git_commit_patch(
    repo_root: Path,
    commit_sha: str,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
    max_chars: int = DEFAULT_MAX_DIFF_CHARS,
) -> dict[str, Any]:
    """提取指定提交的真实 Unified Patch Diff（-m --first-parent 兼容非快进合并提交，带双截断保护）"""
    diff_res = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "show",
            "--patch",
            "-m",
            "--first-parent",
            "--no-color",
            "--format=",
            commit_sha,
        ],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if diff_res.returncode != 0:
        return {
            "patch": "",
            "truncated": False,
            "error": (diff_res.stderr or "无法读取 Git 提交 Diff").strip(),
        }

    raw_patch = diff_res.stdout
    lines = raw_patch.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    patch = "\n".join(lines)
    if len(patch) > max_chars:
        patch = patch[:max_chars]
        truncated = True

    return {
        "patch": patch,
        "truncated": truncated,
        "error": "",
    }


def _git_main_timeline(repo_root: Path, tracked_shas: set[str]) -> tuple[str, list[dict[str, Any]]]:
    """读取主分支真实物理提交时间线（保留所有归档提交及紧邻其前的 1 个基础/初始提交）"""
    branch_res = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    branch_name = branch_res.stdout.strip() if branch_res.returncode == 0 else "main"
    if not branch_name or branch_name == "HEAD":
        branch_name = "main"

    ref = branch_name
    check_ref = subprocess.run(
        ["git", "rev-parse", "--verify", ref],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if check_ref.returncode != 0:
        ref = "HEAD"

    log_res = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "log",
            "--reverse",
            "--first-parent",
            "-n",
            "200",
            "--format=%H%x1f%s%x1f%ct",
            ref,
        ],
        cwd=repo_root,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    if log_res.returncode != 0:
        return branch_name, []

    all_nodes: list[dict[str, Any]] = []
    for raw in log_res.stdout.splitlines():
        parts = raw.split("\x1f")
        if len(parts) < 3:
            continue
        sha, subject, ts = parts[0].strip(), parts[1].strip(), parts[2].strip()
        try:
            time_str = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OSError):
            time_str = ""
        all_nodes.append(
            {
                "sha": sha,
                "short_sha": sha[:8],
                "subject": subject,
                "time": time_str,
                "tracked": sha in tracked_shas,
            }
        )

    if not all_nodes:
        return branch_name, []

    first_tracked_idx = next((i for i, n in enumerate(all_nodes) if n["tracked"]), None)
    if first_tracked_idx is None:
        return branch_name, all_nodes[-8:]

    # 仅保留紧邻首个归档提交之前的 1 个基线/初始提交（如 chore: initial repo），避免老仓库刷屏
    start_idx = max(0, first_tracked_idx - 1)
    trimmed = all_nodes[start_idx:]
    timeline = [
        n
        for idx, n in enumerate(trimmed)
        if n["tracked"] or (idx == 0 and first_tracked_idx > 0)
    ]
    return branch_name, timeline


def _normalize_commit_row(row: dict[str, Any], repo_root: Path, include_diff: bool) -> dict[str, Any]:
    sha = str(row.get("commit_sha") or "")
    files = row.get("files") or []
    if isinstance(files, str):
        try:
            files = json.loads(files)
        except json.JSONDecodeError:
            files = [f for f in files.split(",") if f]
    ts = row.get("created_at") or row.get("timestamp") or 0
    try:
        time_str = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S") if ts else ""
    except (ValueError, TypeError, OSError):
        time_str = str(ts)

    diff_info = (
        _git_commit_patch(repo_root, sha)
        if include_diff and sha
        else {"patch": "", "truncated": False, "error": ""}
    )
    return {
        "sha": sha,
        "short_sha": sha[:8],
        "task_id": str(row.get("task_id") or history_manager.DEFAULT_TASK_ID),
        "agent_id": str(row.get("agent_id") or "unknown"),
        "message": str(row.get("message") or ""),
        "files": [str(f) for f in files],
        "alternative_to": str(row.get("alternative_to") or ""),
        "fixes": str(row.get("fixes") or ""),
        "status": str(row.get("status") or "merged"),
        "time": time_str,
        "patch": diff_info["patch"],
        "truncated": diff_info["truncated"],
        "diff_error": diff_info["error"],
    }


HTML_TEMPLATE = r"""__MARKER__
<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
  :root, [data-theme="light"] {
    --canvas-default: #ffffff;
    --canvas-subtle: #f6f8fa;
    --canvas-inset: #f6f8fa;
    --border-default: #d0d7de;
    --border-muted: #d8dee4;
    --fg-default: #1f2328;
    --fg-muted: #656d76;
    --fg-subtle: #6e7781;
    --accent-fg: #0969da;
    --accent-subtle: #ddf4ff;
    --accent-border: rgba(9, 105, 218, 0.4);
    --success-fg: #1a7f37;
    --success-subtle: #dafbe1;
    --success-ln-bg: #ccffd8;
    --success-border: rgba(26, 127, 55, 0.38);
    --danger-fg: #cf222e;
    --danger-subtle: #ffebe9;
    --danger-ln-bg: #ffd7d5;
    --danger-border: rgba(207, 34, 46, 0.38);
    --attention-fg: #9a6700;
    --attention-subtle: #fff8c5;
    --attention-border: rgba(154, 103, 0, 0.38);
    --done-fg: #8250df;
    --done-subtle: #fbefff;
    --done-border: rgba(130, 80, 223, 0.35);
    --neutral-subtle: rgba(175, 184, 193, 0.2);
    --btn-bg: #f6f8fa;
    --btn-hover: #f3f4f6;
    --btn-active: #ebecf0;
    --tab-underline: #fd8c73;
    --hunk-bg: #ddf4ff;
    --hunk-fg: #0969da;
    --shadow-highlight: rgba(9, 105, 218, 0.25);
  }
  [data-theme="dark"] {
    --canvas-default: #0d1117;
    --canvas-subtle: #161b22;
    --canvas-inset: #010409;
    --border-default: #30363d;
    --border-muted: #21262d;
    --fg-default: #e6edf3;
    --fg-muted: #848d97;
    --fg-subtle: #6e7681;
    --accent-fg: #58a6ff;
    --accent-subtle: rgba(56, 139, 253, 0.15);
    --accent-border: rgba(88, 166, 255, 0.4);
    --success-fg: #3fb950;
    --success-subtle: rgba(46, 160, 67, 0.15);
    --success-ln-bg: rgba(46, 160, 67, 0.24);
    --success-border: rgba(63, 185, 80, 0.4);
    --danger-fg: #f85149;
    --danger-subtle: rgba(248, 81, 73, 0.15);
    --danger-ln-bg: rgba(248, 81, 73, 0.24);
    --danger-border: rgba(248, 81, 73, 0.4);
    --attention-fg: #d29922;
    --attention-subtle: rgba(187, 128, 9, 0.15);
    --attention-border: rgba(210, 153, 34, 0.4);
    --done-fg: #a371f7;
    --done-subtle: rgba(163, 113, 247, 0.15);
    --done-border: rgba(163, 113, 247, 0.4);
    --neutral-subtle: rgba(110, 118, 129, 0.22);
    --btn-bg: #21262d;
    --btn-hover: #30363d;
    --btn-active: #282e33;
    --tab-underline: #f78166;
    --hunk-bg: rgba(56, 139, 253, 0.14);
    --hunk-fg: #79c0ff;
    --shadow-highlight: rgba(88, 166, 255, 0.35);
  }

  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 14px;
    line-height: 1.5;
    color: var(--fg-default);
    background: var(--canvas-default);
  }
  .mono {
    font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
  }
  .octicon {
    display: inline-block;
    vertical-align: text-bottom;
    fill: currentColor;
    flex-shrink: 0;
  }

  /* GitHub 风格顶部导航区 */
  .gh-header {
    background: var(--canvas-subtle);
    border-bottom: 1px solid var(--border-default);
  }
  .gh-header-inner {
    max-width: 1280px;
    margin: 0 auto;
    padding: 16px 24px 0;
  }
  .repo-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 12px;
  }
  .repo-title {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    font-size: 18px;
    line-height: 1.25;
  }
  .repo-title .owner { color: var(--fg-muted); font-weight: 400; }
  .repo-title .sep { color: var(--fg-muted); }
  .repo-title .repo-name { color: var(--fg-default); font-weight: 600; }
  .label-outline {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 12px;
    font-weight: 500;
    line-height: 18px;
    padding: 0 7px;
    border-radius: 2em;
    border: 1px solid var(--border-default);
    color: var(--fg-muted);
    background: var(--canvas-default);
  }
  .header-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .gh-btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 30px;
    padding: 0 12px;
    font-size: 12px;
    font-weight: 500;
    color: var(--fg-default);
    background: var(--btn-bg);
    border: 1px solid var(--border-default);
    border-radius: 6px;
    cursor: pointer;
    user-select: none;
    transition: background-color .12s ease, border-color .12s ease;
  }
  .gh-btn:hover { background: var(--btn-hover); }
  .gh-btn:active { background: var(--btn-active); }
  .gh-btn-group {
    display: inline-flex;
  }
  .gh-btn-group .gh-btn { border-radius: 0; margin-left: -1px; }
  .gh-btn-group .gh-btn:first-child { border-radius: 6px 0 0 6px; margin-left: 0; }
  .gh-btn-group .gh-btn:last-child { border-radius: 0 6px 6px 0; }

  /* Underline Tabs */
  .underline-nav {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: -1px;
  }
  .nav-tab {
    position: relative;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 8px 12px 10px;
    font-size: 14px;
    font-weight: 400;
    color: var(--fg-default);
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 6px 6px 0 0;
    cursor: pointer;
  }
  .nav-tab:hover { background: var(--neutral-subtle); }
  .nav-tab.active {
    font-weight: 600;
    border-bottom-color: var(--tab-underline);
  }
  .counter {
    display: inline-block;
    min-width: 20px;
    padding: 0 6px;
    font-size: 12px;
    font-weight: 500;
    line-height: 18px;
    text-align: center;
    color: var(--fg-default);
    background: var(--neutral-subtle);
    border-radius: 2em;
  }

  /* 两栏主体布局（仿 GitHub 仓库页：左主内容 + 右 About 边栏） */
  .layout {
    max-width: 1280px;
    margin: 24px auto 64px;
    padding: 0 24px;
    display: grid;
    grid-template-columns: minmax(0, 1fr) 288px;
    gap: 24px;
    align-items: start;
  }
  @media (max-width: 960px) {
    .layout { grid-template-columns: 1fr; }
    .sidebar { order: -1; }
  }

  /* 主列工具栏 */
  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 16px;
  }
  .toolbar-left, .toolbar-right {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .branch-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 30px;
    padding: 0 10px;
    font-size: 12px;
    font-weight: 600;
    color: var(--fg-default);
    background: var(--btn-bg);
    border: 1px solid var(--border-default);
    border-radius: 6px;
  }
  .search-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }
  .search-wrap .octicon {
    position: absolute;
    left: 9px;
    color: var(--fg-muted);
    pointer-events: none;
  }
  .search-input {
    height: 30px;
    width: 240px;
    padding: 0 10px 0 30px;
    font-size: 13px;
    color: var(--fg-default);
    background: var(--canvas-default);
    border: 1px solid var(--border-default);
    border-radius: 6px;
  }
  .search-input:focus {
    outline: none;
    border-color: var(--accent-fg);
    box-shadow: inset 0 0 0 1px var(--accent-fg);
  }
  .check-toggle {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 30px;
    padding: 0 10px;
    font-size: 12px;
    color: var(--fg-default);
    background: var(--canvas-default);
    border: 1px solid var(--border-default);
    border-radius: 6px;
    cursor: pointer;
    user-select: none;
  }
  .check-toggle:hover { background: var(--canvas-subtle); }

  /* GitHub 经典 Box 容器 */
  .gh-box {
    border: 1px solid var(--border-default);
    border-radius: 6px;
    background: var(--canvas-default);
    margin-bottom: 16px;
    overflow: hidden;
  }
  .gh-box.hidden { display: none; }
  .gh-box-header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 16px;
    background: var(--canvas-subtle);
    border-bottom: 1px solid var(--border-default);
  }
  .gh-box-title {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    color: var(--fg-default);
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .gh-box-sub {
    font-size: 12px;
    color: var(--fg-muted);
    margin: 2px 0 0;
  }
  .gh-box-body {
    padding: 14px 16px;
    overflow-x: auto;
  }
  .legend {
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    font-size: 12px;
    color: var(--fg-muted);
    align-items: center;
  }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .legend-line { width: 18px; height: 0; border-top: 2px solid var(--fg-muted); display: inline-block; }
  .legend-line.fix { border-top: 2px dashed var(--success-fg); }
  .legend-line.alt { border-top: 2px dashed var(--attention-fg); }
  .panel-note {
    padding: 8px 16px;
    font-size: 12px;
    color: var(--fg-muted);
    border-top: 1px solid var(--border-muted);
    background: var(--canvas-subtle);
  }
  .panel-note:empty { display: none; }

  /* 任务聚合框 & 紧凑提交行 */
  .task-group > summary {
    list-style: none;
    cursor: pointer;
    padding: 10px 16px;
    background: var(--canvas-subtle);
    border-bottom: 1px solid var(--border-default);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    font-weight: 600;
    user-select: none;
  }
  .task-group:not([open]) > summary { border-bottom: none; }
  .task-group > summary::-webkit-details-marker { display: none; }
  .task-group > summary:hover { background: var(--btn-hover); }
  .task-title-left {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .task-dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    display: inline-block;
    flex-shrink: 0;
  }
  .commit-list { display: flex; flex-direction: column; }
  .commit-card {
    padding: 12px 16px;
    border-bottom: 1px solid var(--border-muted);
    background: var(--canvas-default);
    transition: background-color .15s ease, box-shadow .2s ease;
  }
  .commit-card:last-child { border-bottom: none; }
  .commit-card.discarded { opacity: 0.66; }
  .commit-card.highlight {
    background: var(--accent-subtle);
    box-shadow: inset 3px 0 0 var(--accent-fg);
  }
  .commit-row-top {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
  }
  .commit-msg {
    font-size: 14px;
    font-weight: 600;
    color: var(--fg-default);
    white-space: pre-wrap;
    word-break: break-word;
  }
  .sha-chip {
    display: inline-flex;
    align-items: center;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 500;
    color: var(--accent-fg);
    background: var(--canvas-subtle);
    border: 1px solid var(--border-default);
    border-radius: 6px;
    flex-shrink: 0;
  }
  .commit-meta {
    margin-top: 6px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--fg-muted);
  }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 0 7px;
    font-size: 11px;
    font-weight: 500;
    line-height: 18px;
    border-radius: 2em;
    border: 1px solid transparent;
  }
  .badge.merged { color: var(--success-fg); background: var(--success-subtle); border-color: var(--success-border); }
  .badge.candidate { color: var(--attention-fg); background: var(--attention-subtle); border-color: var(--attention-border); }
  .badge.discarded { color: var(--danger-fg); background: var(--danger-subtle); border-color: var(--danger-border); }
  .badge.agent { color: var(--done-fg); background: var(--done-subtle); border-color: var(--done-border); }
  .badge.rel {
    color: var(--accent-fg);
    background: var(--accent-subtle);
    border-color: var(--accent-border);
    cursor: pointer;
  }
  .badge.rel:hover { text-decoration: underline; }

  .files-row {
    margin-top: 8px;
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .file-chip {
    font-size: 12px;
    color: var(--fg-muted);
    background: var(--canvas-subtle);
    border: 1px solid var(--border-muted);
    border-radius: 6px;
    padding: 1px 7px;
  }

  /* GitHub PR Files Changed 风格 Diff */
  .diff-details {
    margin-top: 10px;
    border: 1px solid var(--border-default);
    border-radius: 6px;
    overflow: hidden;
  }
  .diff-details > summary {
    cursor: pointer;
    padding: 7px 12px;
    font-size: 12px;
    font-weight: 500;
    color: var(--fg-muted);
    background: var(--canvas-subtle);
    user-select: none;
  }
  .diff-details > summary:hover { color: var(--fg-default); }
  .diff-files-wrap {
    padding: 10px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    border-top: 1px solid var(--border-default);
    background: var(--canvas-inset);
  }
  .diff-file {
    border: 1px solid var(--border-default);
    border-radius: 6px;
    overflow: hidden;
    background: var(--canvas-default);
  }
  .diff-file > summary {
    list-style: none;
    cursor: pointer;
    padding: 7px 12px;
    background: var(--canvas-subtle);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    font-size: 12px;
    user-select: none;
  }
  .diff-file > summary::-webkit-details-marker { display: none; }
  .diff-file > summary:hover { background: var(--btn-hover); }
  .diff-file-title {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    color: var(--fg-default);
    font-weight: 600;
  }
  .diff-file-counts {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-weight: 600;
  }
  .cnt-add { color: var(--success-fg); }
  .cnt-del { color: var(--danger-fg); }
  .diff-table {
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 12px;
    line-height: 20px;
    border-top: 1px solid var(--border-default);
  }
  .diff-table td { padding: 0 8px; vertical-align: top; }
  .diff-table td.ln {
    width: 46px;
    text-align: right;
    color: var(--fg-subtle);
    user-select: none;
    border-right: 1px solid var(--border-muted);
    background: var(--canvas-subtle);
  }
  .diff-table td.sign {
    width: 22px;
    text-align: center;
    user-select: none;
    font-weight: 600;
  }
  .diff-table td.code {
    white-space: pre-wrap;
    word-break: break-all;
    color: var(--fg-default);
  }
  .diff-table tr.add { background: var(--success-subtle); }
  .diff-table tr.add td.ln { background: var(--success-ln-bg); color: var(--success-fg); }
  .diff-table tr.add td.sign { color: var(--success-fg); }
  .diff-table tr.del { background: var(--danger-subtle); }
  .diff-table tr.del td.ln { background: var(--danger-ln-bg); color: var(--danger-fg); }
  .diff-table tr.del td.sign { color: var(--danger-fg); }
  .diff-table tr.hunk { background: var(--hunk-bg); color: var(--hunk-fg); }
  .diff-table tr.hunk td { padding: 4px 10px; font-size: 11px; }
  .trunc-tip {
    padding: 8px 12px;
    font-size: 12px;
    color: var(--attention-fg);
    background: var(--attention-subtle);
    border: 1px solid var(--attention-border);
    border-radius: 6px;
  }
  .empty { text-align: center; padding: 32px 16px; color: var(--fg-muted); }

  /* 右侧 About 风格边栏（无厚重外框，细线分区） */
  .sidebar-section {
    padding-bottom: 18px;
    margin-bottom: 18px;
    border-bottom: 1px solid var(--border-muted);
  }
  .sidebar-section:last-child { border-bottom: none; margin-bottom: 0; }
  .sidebar-title {
    margin: 0 0 10px;
    font-size: 14px;
    font-weight: 600;
    color: var(--fg-default);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .about-desc {
    margin: 0 0 12px;
    font-size: 13px;
    color: var(--fg-muted);
  }
  .stat-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 7px;
    font-size: 13px;
    color: var(--fg-muted);
  }
  .stat-list li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .stat-list .k {
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }
  .stat-list strong { color: var(--fg-default); font-weight: 600; }

  .agent-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .agent-row {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 5px 8px;
    font-size: 13px;
    color: var(--fg-default);
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    cursor: pointer;
    text-align: left;
  }
  .agent-row:hover { background: var(--canvas-subtle); border-color: var(--border-muted); }
  .agent-row.active {
    background: var(--accent-subtle);
    border-color: var(--accent-border);
    color: var(--accent-fg);
    font-weight: 600;
  }
  .agent-left {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }
  .avatar-dot {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 11px;
    font-weight: 600;
    background: var(--neutral-subtle);
    color: var(--fg-default);
    flex-shrink: 0;
  }
  .file-side-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 3px;
    max-height: 280px;
    overflow-y: auto;
  }
  .file-side-btn {
    width: 100%;
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 6px;
    font-size: 12px;
    color: var(--fg-muted);
    background: transparent;
    border: none;
    border-radius: 5px;
    cursor: pointer;
    text-align: left;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .file-side-btn:hover { background: var(--canvas-subtle); color: var(--accent-fg); }

  /* SVG 交互 */
  svg.graph text {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif;
  }
  svg.graph .node { cursor: pointer; transition: opacity .15s; }
  svg.graph .node:hover rect.card-box { stroke: var(--accent-fg); stroke-width: 2; }
  svg.graph .node.dimmed { opacity: 0.28; }
  svg.graph .node.dimmed:hover { opacity: 0.85; }
</style>
</head>
<body>
<header class="gh-header">
  <div class="gh-header-inner">
    <div class="repo-bar">
      <div class="repo-title">
        <svg class="octicon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 .75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.714 1.7.75.75 0 1 1-1.072 1.05A2.495 2.495 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.708A2.486 2.486 0 0 1 4.5 9h8ZM5 12.25a.25.25 0 0 1 .25-.25h3.5a.25.25 0 0 1 .25.25v3.25a.25.25 0 0 1-.4.2l-1.45-1.087a.249.249 0 0 0-.3 0L5.4 15.7a.25.25 0 0 1-.4-.2Z"></path></svg>
        <span class="owner">agent-vcs</span>
        <span class="sep">/</span>
        <span class="repo-name" id="repoName"></span>
        <span class="label-outline">Review</span>
      </div>
      <div class="header-actions">
        <span class="label-outline mono" id="genTimeMeta"></span>
        <button id="themeToggleBtn" type="button" class="gh-btn" title="切换浅色/深色主题"></button>
      </div>
    </div>
    <nav class="underline-nav" id="viewTabs" aria-label="视图切换">
      <button type="button" class="nav-tab active" data-mode="both">
        <svg class="octicon" width="16" height="16" viewBox="0 0 16 16"><path d="M1.75 1h12.5c.966 0 1.75.784 1.75 1.75v10.5A1.75 1.75 0 0 1 14.25 15H1.75A1.75 1.75 0 0 1 0 13.25V2.75C0 1.784.784 1 1.75 1ZM1.5 2.75v10.5c0 .138.112.25.25.25h5.5v-11h-5.5a.25.25 0 0 0-.25.25Zm7.25 10.75h5.5a.25.25 0 0 0 .25-.25V2.75a.25.25 0 0 0-.25-.25h-5.5Z"></path></svg>
        双视图对照
        <span class="counter" id="tabTotalCounter">0</span>
      </button>
      <button type="button" class="nav-tab" data-mode="physical">
        <svg class="octicon" width="16" height="16" viewBox="0 0 16 16"><path d="M11.93 8.5a4.002 4.002 0 0 1-7.86 0H.75a.75.75 0 0 1 0-1.5h3.32a4.002 4.002 0 0 1 7.86 0h3.32a.75.75 0 0 1 0 1.5Zm-1.43-.75a2.5 2.5 0 1 0-5 0 2.5 2.5 0 0 0 5 0Z"></path></svg>
        物理时间线
      </button>
      <button type="button" class="nav-tab" data-mode="logical">
        <svg class="octicon" width="16" height="16" viewBox="0 0 16 16"><path d="M9.5 3.25a2.25 2.25 0 1 1 3 2.122V6A2.5 2.5 0 0 1 10 8.5H6a1 1 0 0 0-1 1v1.128a2.251 2.251 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.5 0v1.836A2.493 2.493 0 0 1 6 7h4a1 1 0 0 0 1-1v-.628A2.25 2.25 0 0 1 9.5 3.25Z"></path></svg>
        逻辑任务泳道
      </button>
    </nav>
  </div>
</header>

<div class="layout">
  <main class="main-col">
    <div class="toolbar">
      <div class="toolbar-left">
        <span class="branch-pill mono" id="branchBadge"></span>
        <div class="search-wrap">
          <svg class="octicon" width="14" height="14" viewBox="0 0 16 16"><path d="M10.68 11.74a6 6 0 0 1-7.922-8.982 6 6 0 0 1 8.982 7.922l3.04 3.04a.749.749 0 0 1-.326 1.275.749.749 0 0 1-.734-.215ZM11.5 7a4.499 4.499 0 1 0-8.997 0A4.499 4.499 0 0 0 11.5 7Z"></path></svg>
          <input id="searchBox" class="search-input" type="search" placeholder="筛选任务 / 提交 / 文件..." />
        </div>
      </div>
      <div class="toolbar-right">
        <label class="check-toggle"><input id="showDiscarded" type="checkbox" /> 显示已淘汰 (discarded)</label>
        <div class="gh-btn-group">
          <button id="expandAllBtn" type="button" class="gh-btn">全部展开</button>
          <button id="collapseAllBtn" type="button" class="gh-btn">全部折叠</button>
        </div>
      </div>
    </div>

    <section class="gh-box" id="physicalPanel">
      <div class="gh-box-header">
        <div>
          <h2 class="gh-box-title" id="physicalTitle">Git 主分支物理提交时间线</h2>
          <p class="gh-box-sub" id="physicalSubtitle"></p>
        </div>
      </div>
      <div class="gh-box-body" id="physicalContainer"></div>
      <div id="physicalNote" class="panel-note"></div>
    </section>

    <section class="gh-box" id="logicalPanel">
      <div class="gh-box-header">
        <div>
          <h2 class="gh-box-title">逻辑任务演化泳道图</h2>
          <p class="gh-box-sub">按 task_id 业务聚合，同色标签与物理主干一一对应，点击节点定位到提交详情</p>
        </div>
        <div class="legend">
          <span class="legend-item"><span class="legend-line"></span>顺序交付</span>
          <span class="legend-item"><span class="legend-line fix"></span>修复 (fixes)</span>
          <span class="legend-item"><span class="legend-line alt"></span>平行备选 (alt)</span>
        </div>
      </div>
      <div class="gh-box-body" id="graphContainer"></div>
    </section>

    <section id="tasksContainer"></section>
  </main>

  <aside class="sidebar">
    <section class="sidebar-section">
      <h3 class="sidebar-title">About</h3>
      <p class="about-desc" id="aboutDesc"></p>
      <ul class="stat-list" id="statsList"></ul>
    </section>

    <section class="sidebar-section">
      <h3 class="sidebar-title">
        <span>Agents</span>
        <span class="counter" id="agentCountBadge">0</span>
      </h3>
      <div class="agent-list" id="agentPills"></div>
    </section>

    <section class="sidebar-section">
      <h3 class="sidebar-title">
        <span>Changed files</span>
        <span class="counter" id="fileCountBadge">0</span>
      </h3>
      <ul class="file-side-list" id="changedFilesList"></ul>
    </section>
  </aside>
</div>

<script id="review-data" type="application/json">__PAYLOAD__</script>
<script>
const DATA = JSON.parse(document.getElementById("review-data").textContent);
let activeAgent = "";
let viewMode = "both";
let currentTheme = "light";

const SVG_THEMES = {
  light: {
    cardFill: "#ffffff",
    baseFill: "#f6f8fa",
    baseStroke: "#afb8c1",
    edge: "#6e7781",
    fg: "#1f2328",
    muted: "#656d76",
    accent: "#0969da",
    agent: "#8250df",
    merged: "#1a7f37",
    discarded: "#cf222e",
    candidate: "#9a6700",
    tasks: [
      { stroke: "#0969da", bg: "#ddf4ff", text: "#0969da" },
      { stroke: "#bc4c00", bg: "#fff1e5", text: "#953800" },
      { stroke: "#bf3989", bg: "#ffeff7", text: "#99286e" },
      { stroke: "#1b7c83", bg: "#e6f7f8", text: "#145d63" },
      { stroke: "#8250df", bg: "#fbefff", text: "#6639ba" },
      { stroke: "#1a7f37", bg: "#dafbe1", text: "#116329" },
    ],
  },
  dark: {
    cardFill: "#0d1117",
    baseFill: "#161b22",
    baseStroke: "#484f58",
    edge: "#6e7681",
    fg: "#e6edf3",
    muted: "#848d97",
    accent: "#58a6ff",
    agent: "#d2a8ff",
    merged: "#3fb950",
    discarded: "#f85149",
    candidate: "#d29922",
    tasks: [
      { stroke: "#58a6ff", bg: "rgba(56, 139, 253, 0.16)", text: "#79c0ff" },
      { stroke: "#f0883e", bg: "rgba(240, 136, 62, 0.16)", text: "#ffa657" },
      { stroke: "#db61a2", bg: "rgba(219, 97, 162, 0.16)", text: "#ff9bce" },
      { stroke: "#39c5cf", bg: "rgba(57, 197, 207, 0.16)", text: "#56d4dd" },
      { stroke: "#a371f7", bg: "rgba(163, 113, 247, 0.16)", text: "#d2a8ff" },
      { stroke: "#3fb950", bg: "rgba(63, 185, 80, 0.16)", text: "#56d364" },
    ],
  },
};

const taskIndexMap = new Map();
[...new Set(DATA.commits.map(c => c.task_id))].forEach((tid, idx) => taskIndexMap.set(tid, idx));

function getTheme() {
  return SVG_THEMES[currentTheme] || SVG_THEMES.light;
}
function getTaskColor(tid) {
  const palette = getTheme().tasks;
  const idx = taskIndexMap.get(tid) ?? 0;
  return palette[idx % palette.length];
}

function esc(s) {
  const amp = String.fromCharCode(38);
  return String(s ?? "")
    .replaceAll("&", amp + "amp;")
    .replaceAll("<", amp + "lt;")
    .replaceAll(">", amp + "gt;")
    .replaceAll('"', amp + "quot;")
    .replaceAll("'", amp + "#39;");
}

function clip(s, maxLen) {
  const str = String(s ?? "").replace(/\s+/g, " ").trim();
  return str.length > maxLen ? str.slice(0, maxLen - 1) + "…" : str;
}

const ICON_BRANCH = `<svg class="octicon" width="14" height="14" viewBox="0 0 16 16"><path d="M9.5 3.25a2.25 2.25 0 1 1 3 2.122V6A2.5 2.5 0 0 1 10 8.5H6a1 1 0 0 0-1 1v1.128a2.251 2.251 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.5 0v1.836A2.493 2.493 0 0 1 6 7h4a1 1 0 0 0 1-1v-.628A2.25 2.25 0 0 1 9.5 3.25Z"></path></svg>`;
const ICON_FILE = `<svg class="octicon" width="14" height="14" viewBox="0 0 16 16"><path d="M2 1.75C2 .784 2.784 0 3.75 0h6.586c.464 0 .909.184 1.237.513l2.914 2.914c.329.328.513.773.513 1.237v9.586A1.75 1.75 0 0 1 13.25 16h-9.5A1.75 1.75 0 0 1 2 14.25Zm1.75-.25a.25.25 0 0 0-.25.25v12.5c0 .138.112.25.25.25h9.5a.25.25 0 0 0 .25-.25V6h-2.75A1.75 1.75 0 0 1 9 4.25V1.5Zm6.75.062V4.25c0 .138.112.25.25.25h2.688l-.011-.013-2.914-2.914-.013-.011Z"></path></svg>`;
const ICON_SUN = `<svg class="octicon" width="14" height="14" viewBox="0 0 16 16"><path d="M8 12a4 4 0 1 1 0-8 4 4 0 0 1 0 8Zm0-1.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Zm5.657-8.157a.75.75 0 0 1 0 1.061l-1.061 1.06a.749.749 0 0 1-1.275-.326.749.749 0 0 1 .215-.734l1.06-1.06a.75.75 0 0 1 1.06 0Zm-9.193 9.193a.75.75 0 0 1 0 1.06l-1.06 1.061a.75.75 0 1 1-1.061-1.06l1.06-1.061a.75.75 0 0 1 1.061 0ZM8 0a.75.75 0 0 1 .75.75v1.5a.75.75 0 0 1-1.5 0V.75A.75.75 0 0 1 8 0ZM3 8a.75.75 0 0 1-.75.75H.75a.75.75 0 0 1 0-1.5h1.5A.75.75 0 0 1 3 8Zm13 0a.75.75 0 0 1-.75.75h-1.5a.75.75 0 0 1 0-1.5h1.5A.75.75 0 0 1 16 8Zm-8 5a.75.75 0 0 1 .75.75v1.5a.75.75 0 0 1-1.5 0v-1.5A.75.75 0 0 1 8 13Zm3.536-1.464a.75.75 0 0 1 1.06 0l1.061 1.06a.75.75 0 0 1-1.06 1.061l-1.061-1.06a.75.75 0 0 1 0-1.061ZM2.343 2.343a.75.75 0 0 1 1.061 0l1.06 1.061a.751.751 0 0 1-.018 1.042.751.751 0 0 1-1.042.018l-1.06-1.06a.75.75 0 0 1 0-1.06Z"></path></svg>`;
const ICON_MOON = `<svg class="octicon" width="14" height="14" viewBox="0 0 16 16"><path d="M9.598 1.591a.749.749 0 0 1 .785-.175 7.001 7.001 0 1 1-8.967 8.967.75.75 0 0 1 .961-.96 5.5 5.5 0 0 0 7.046-7.046.75.75 0 0 1 .175-.786Zm1.616 1.945a7 7 0 0 1-7.678 7.678 5.499 5.499 0 1 0 7.678-7.678Z"></path></svg>`;

function applyTheme(theme) {
  currentTheme = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = currentTheme;
  const btn = document.getElementById("themeToggleBtn");
  btn.innerHTML = currentTheme === "light" ? `${ICON_MOON} 深色模式` : `${ICON_SUN} 浅色模式`;
  try { localStorage.setItem("agent-vcs-review-theme", currentTheme); } catch {}
}

function initHeader() {
  const branch = DATA.main_branch || "main";
  document.getElementById("repoName").textContent = DATA.repo_name;
  document.getElementById("genTimeMeta").textContent = `生成于 ${DATA.generated_at}`;
  document.getElementById("branchBadge").innerHTML = `${ICON_BRANCH} ${esc(branch)}`;
  document.getElementById("physicalTitle").textContent = `Git ${branch} 主分支物理提交时间线`;
  document.getElementById("physicalSubtitle").textContent = `物理层单一 ${branch} 主干按真实时间线性排列，下方彩色标签标明所属逻辑任务`;
  document.getElementById("aboutDesc").textContent = `离线单文件史官审查视图 · 仓库 ${DATA.repo_name}（主分支 ${branch}）`;

  let savedTheme = "light";
  try {
    const t = localStorage.getItem("agent-vcs-review-theme");
    if (t === "dark" || t === "light") savedTheme = t;
  } catch {}
  applyTheme(savedTheme);

  document.getElementById("themeToggleBtn").addEventListener("click", () => {
    applyTheme(currentTheme === "light" ? "dark" : "light");
    renderAll();
  });

  document.querySelectorAll("#viewTabs .nav-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      viewMode = btn.dataset.mode;
      document.querySelectorAll("#viewTabs .nav-tab").forEach(b => b.classList.toggle("active", b.dataset.mode === viewMode));
      applyViewMode();
    });
  });
}

function applyViewMode() {
  document.getElementById("physicalPanel").classList.toggle("hidden", viewMode === "logical");
  document.getElementById("logicalPanel").classList.toggle("hidden", viewMode === "physical");
}

function getBaseCommits() {
  const q = document.getElementById("searchBox").value.trim().toLowerCase();
  const showDisc = document.getElementById("showDiscarded").checked;
  return DATA.commits.filter(c => {
    if (!showDisc && c.status === "discarded") return false;
    if (q) {
      const hay = `${c.task_id} ${c.sha} ${c.agent_id} ${c.message} ${c.files.join(" ")}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function getFilteredCommits() {
  const base = getBaseCommits();
  return activeAgent ? base.filter(c => c.agent_id === activeAgent) : base;
}

function renderSidebar(baseCommits, filtered) {
  const totalTasks = new Set(filtered.map(c => c.task_id)).size;
  const merged = filtered.filter(c => c.status === "merged").length;
  const discardedTotal = DATA.commits.filter(c => c.status === "discarded").length;
  const allAgents = [...new Set(DATA.commits.map(c => c.agent_id))].sort();

  document.getElementById("tabTotalCounter").textContent = String(filtered.length);
  document.getElementById("agentCountBadge").textContent = String(allAgents.length);

  document.getElementById("statsList").innerHTML = `
    <li><span class="k">可见任务数</span><strong>${totalTasks}</strong></li>
    <li><span class="k">可见提交数</span><strong>${filtered.length}</strong></li>
    <li><span class="k">已合并 (merged)</span><strong style="color:var(--success-fg)">${merged}</strong></li>
    <li><span class="k">淘汰方案 (discarded)</span><strong style="color:var(--danger-fg)">${discardedTotal}</strong></li>
  `;

  const wrap = document.getElementById("agentPills");
  const rows = [
    `<button type="button" class="agent-row ${activeAgent === "" ? "active" : ""}" data-agent="">
      <span class="agent-left"><span class="avatar-dot">*</span><span>全部 Agent</span></span>
      <span class="counter">${baseCommits.length}</span>
    </button>`,
    ...allAgents.map(a => {
      const cnt = baseCommits.filter(c => c.agent_id === a).length;
      const initial = (a.replace(/^agent[_-]?/i, "")[0] || a[0] || "A").toUpperCase();
      return `<button type="button" class="agent-row ${activeAgent === a ? "active" : ""}" data-agent="${esc(a)}">
        <span class="agent-left"><span class="avatar-dot">${esc(initial)}</span><span>@${esc(a)}</span></span>
        <span class="counter">${cnt}</span>
      </button>`;
    }),
  ];
  wrap.innerHTML = rows.join("");
  wrap.querySelectorAll(".agent-row").forEach(btn => {
    btn.addEventListener("click", () => {
      activeAgent = btn.dataset.agent;
      renderAll();
    });
  });

  const fileCounts = new Map();
  filtered.forEach(c => c.files.forEach(f => fileCounts.set(f, (fileCounts.get(f) || 0) + 1)));
  const sortedFiles = [...fileCounts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  document.getElementById("fileCountBadge").textContent = String(sortedFiles.length);

  const filesEl = document.getElementById("changedFilesList");
  if (!sortedFiles.length) {
    filesEl.innerHTML = `<li style="font-size:12px;color:var(--fg-muted)">暂无文件记录</li>`;
  } else {
    filesEl.innerHTML = sortedFiles.map(([fp, cnt]) => `
      <li>
        <button type="button" class="file-side-btn mono" data-file="${esc(fp)}" title="点击按文件筛选：${esc(fp)}">
          ${ICON_FILE}
          <span style="overflow:hidden;text-overflow:ellipsis">${esc(fp)}</span>
          <span style="margin-left:auto;color:var(--fg-subtle)">${cnt}</span>
        </button>
      </li>
    `).join("");
    filesEl.querySelectorAll(".file-side-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        const box = document.getElementById("searchBox");
        box.value = box.value === btn.dataset.file ? "" : btn.dataset.file;
        renderAll();
      });
    });
  }
}

function renderMainTimeline(baseCommits) {
  const th = getTheme();
  const container = document.getElementById("physicalContainer");
  const noteEl = document.getElementById("physicalNote");
  const visibleMap = new Map(baseCommits.map(c => [c.sha, c]));
  const rawTimeline = DATA.main_timeline || [];

  const nodes = [];
  rawTimeline.forEach(item => {
    if (!item.tracked) {
      nodes.push({ isBase: true, item });
    } else if (visibleMap.has(item.sha)) {
      nodes.push({ isBase: false, item, commit: visibleMap.get(item.sha) });
    }
  });

  const onMainShas = new Set(nodes.filter(n => !n.isBase).map(n => n.commit.sha));
  const offMainCount = baseCommits.filter(c => !onMainShas.has(c.sha)).length;

  if (!nodes.some(n => !n.isBase)) {
    container.innerHTML = `<div class="empty" style="padding:16px">当前筛选条件下，主分支上没有匹配的归档提交</div>`;
    noteEl.textContent = offMainCount > 0 ? `注：有 ${offMainCount} 个非主分支提交，请在下方逻辑任务泳道图中查看。` : "";
    return;
  }

  const baseW = 126, nodeW = 166, nodeH = 66, gapX = 32, padX = 12, padY = 12;
  const tagGap = 18, tagH = 22;
  let curX = padX;
  const placed = nodes.map(n => {
    const w = n.isBase ? baseW : nodeW;
    const rec = { ...n, x: curX, y: padY, w };
    curX += w + gapX;
    return rec;
  });

  const width = Math.max(620, curX + 8);
  const height = padY + nodeH + tagGap + tagH + 12;
  const edges = [];

  for (let i = 1; i < placed.length; i++) {
    const p1 = placed[i - 1], p2 = placed[i];
    const x1 = p1.x + p1.w, y1 = p1.y + nodeH / 2;
    const x2 = p2.x - 4, y2 = p2.y + nodeH / 2;
    edges.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${th.edge}" stroke-width="1.6" marker-end="url(#arrow-phys)" />`);
  }

  const nodesSvg = placed.map(p => {
    const cx = p.x + p.w / 2;
    const tagY = p.y + nodeH + tagGap;
    if (p.isBase) {
      return `
        <g transform="translate(${p.x},${p.y})">
          <rect width="${p.w}" height="${nodeH}" rx="6" fill="${th.baseFill}" stroke="${th.baseStroke}" stroke-width="1.2" stroke-dasharray="4,3" />
          <text x="${p.w / 2}" y="25" text-anchor="middle" fill="${th.fg}" font-size="11.5" font-weight="600" font-family="ui-monospace,Consolas,monospace">${esc(p.item.short_sha)}</text>
          <text x="${p.w / 2}" y="45" text-anchor="middle" fill="${th.muted}" font-size="10.5">${esc(clip(p.item.subject, 16))}</text>
        </g>
        <line x1="${cx}" y1="${p.y + nodeH}" x2="${cx}" y2="${tagY}" stroke="${th.baseStroke}" stroke-width="1" stroke-dasharray="2,2" />
        <rect x="${cx - 38}" y="${tagY}" width="76" height="${tagH}" rx="11" fill="${th.baseFill}" stroke="${th.baseStroke}" stroke-width="1" />
        <text x="${cx}" y="${tagY + 14.5}" text-anchor="middle" fill="${th.muted}" font-size="10.5">基线提交</text>`;
    }

    const c = p.commit;
    const tc = getTaskColor(c.task_id);
    const stroke = c.status === "discarded" ? th.discarded : c.status === "candidate" ? th.candidate : tc.stroke;
    const dash = c.status === "discarded" ? 'stroke-dasharray="4,2"' : "";
    const dimmed = activeAgent && c.agent_id !== activeAgent ? "dimmed" : "";
    const pillW = Math.min(p.w - 8, Math.max(84, c.task_id.length * 7.5 + 22));

    return `
      <g class="node ${dimmed}" data-sha="${esc(c.sha)}">
        <g transform="translate(${p.x},${p.y})">
          <rect class="card-box" width="${p.w}" height="${nodeH}" rx="6" fill="${th.cardFill}" stroke="${stroke}" stroke-width="1.4" ${dash} />
          <text x="10" y="19" fill="${th.accent}" font-size="11" font-weight="600" font-family="ui-monospace,Consolas,monospace">${esc(c.short_sha)}</text>
          <text x="${p.w - 10}" y="19" text-anchor="end" fill="${th.agent}" font-size="10.5" font-weight="600">@${esc(clip(c.agent_id, 11))}</text>
          <text x="10" y="37" fill="${th.fg}" font-size="11">${esc(clip(c.message, 20))}</text>
          <text x="10" y="54" fill="${th.muted}" font-size="10" font-family="ui-monospace,Consolas,monospace">${esc(c.files.length ? clip(c.files[0], 17) + (c.files.length > 1 ? " +" + (c.files.length - 1) : "") : "")}</text>
        </g>
        <line x1="${cx}" y1="${p.y + nodeH}" x2="${cx}" y2="${tagY}" stroke="${tc.stroke}" stroke-width="1.2" opacity="0.75" />
        <rect x="${cx - pillW / 2}" y="${tagY}" width="${pillW}" height="${tagH}" rx="11" fill="${tc.bg}" stroke="${tc.stroke}" stroke-width="1" />
        <text x="${cx}" y="${tagY + 14.5}" text-anchor="middle" fill="${tc.text}" font-size="10.5" font-weight="600">${esc(clip(c.task_id, 15))}</text>
      </g>`;
  }).join("");

  container.innerHTML = `
    <svg class="graph" width="${width}" height="${height}">
      <defs>
        <marker id="arrow-phys" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${th.edge}" />
        </marker>
      </defs>
      ${edges.join("")}
      ${nodesSvg}
    </svg>`;

  noteEl.textContent = offMainCount > 0
    ? `注：另有 ${offMainCount} 个提交不在当前主分支线性历史上，已在下方逻辑任务泳道图中完整展示。`
    : "";

  container.querySelectorAll(".node").forEach(el => {
    el.addEventListener("click", () => jumpToCommit(el.dataset.sha));
  });
}

function renderGraph(baseCommits) {
  const th = getTheme();
  const container = document.getElementById("graphContainer");
  if (!baseCommits.length) {
    container.innerHTML = `<div class="empty" style="padding:16px">暂无可绘制的提交节点</div>`;
    return;
  }

  const groups = new Map();
  baseCommits.forEach(c => {
    if (!groups.has(c.task_id)) groups.set(c.task_id, []);
    groups.get(c.task_id).push(c);
  });

  const taskW = 148, taskH = 62;
  const nodeW = 212, nodeH = 72;
  const gapX = 50, gapY = 26, padX = 12, padY = 36;
  const pos = new Map();
  const taskNodes = [];
  const edges = [];
  let maxRight = 620;
  let curY = padY;

  for (const [tid, list] of groups.entries()) {
    const tc = getTaskColor(tid);
    const shaSet = new Set(list.map(c => c.sha));
    const findInTask = (ref) => ref ? list.find(x => x.sha.startsWith(ref)) : null;
    const mainList = [];
    const altList = [];
    list.forEach(c => {
      const target = findInTask(c.alternative_to);
      if (target && target.sha !== c.sha && shaSet.has(target.sha)) {
        altList.push({ c, target });
      } else {
        mainList.push(c);
      }
    });

    const taskX = padX;
    const taskY = curY + (nodeH - taskH) / 2;
    taskNodes.push({ tid, count: list.length, x: taskX, y: taskY, tc });

    const startX = taskX + taskW + gapX;
    mainList.forEach((c, idx) => {
      const x = startX + idx * (nodeW + gapX);
      const y = curY;
      pos.set(c.sha, { x, y, c });
      maxRight = Math.max(maxRight, x + nodeW + 24);
    });

    if (mainList.length > 0) {
      const first = pos.get(mainList[0].sha);
      const x1 = taskX + taskW, y1 = taskY + taskH / 2;
      const x2 = first.x - 4, y2 = first.y + nodeH / 2;
      edges.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${tc.stroke}" stroke-width="1.6" marker-end="url(#arrow-main)" />`);
    }

    for (let i = 1; i < mainList.length; i++) {
      const p1 = pos.get(mainList[i - 1].sha);
      const p2 = pos.get(mainList[i].sha);
      const x1 = p1.x + nodeW, y1 = p1.y + nodeH / 2;
      const x2 = p2.x - 4, y2 = p2.y + nodeH / 2;
      const mx = (x1 + x2) / 2;
      edges.push(
        `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${th.edge}" stroke-width="1.6" marker-end="url(#arrow-main)" />` +
        `<text x="${mx}" y="${y1 - 7}" text-anchor="middle" font-size="10" fill="${th.muted}">交付</text>`
      );
    }

    const branchRowUsed = new Map();
    let maxSubRow = 0;
    altList.forEach(({ c, target }) => {
      const tp = pos.get(target.sha);
      if (!tp) return;
      const subRow = (branchRowUsed.get(target.sha) || 0) + 1;
      branchRowUsed.set(target.sha, subRow);
      maxSubRow = Math.max(maxSubRow, subRow);
      const x = tp.x + 32;
      const y = curY + subRow * (nodeH + gapY);
      pos.set(c.sha, { x, y, c });
      maxRight = Math.max(maxRight, x + nodeW + 24);

      const sx = tp.x + 18, sy = tp.y + nodeH;
      const ex = x - 4, ey = y + nodeH / 2;
      edges.push(
        `<path d="M ${sx} ${sy} L ${sx} ${ey} L ${ex} ${ey}" fill="none" stroke="${th.candidate}" stroke-width="1.6" stroke-dasharray="5,3" marker-end="url(#arrow-alt)" />` +
        `<text x="${sx + 6}" y="${ey - 6}" font-size="10" fill="${th.candidate}">alt</text>`
      );
    });

    curY += (maxSubRow + 1) * (nodeH + gapY) + 10;
  }

  const findAny = (ref) => {
    if (!ref) return null;
    for (const [sha, p] of pos.entries()) if (sha.startsWith(ref)) return p;
    return null;
  };
  for (const p of pos.values()) {
    const target = findAny(p.c.fixes);
    if (target && target !== p) {
      const x1 = p.x + nodeW / 2, y1 = p.y;
      const x2 = target.x + nodeW / 2, y2 = target.y - 4;
      const cy = Math.min(y1, y2) - 24;
      edges.push(
        `<path d="M ${x1} ${y1} Q ${(x1 + x2) / 2} ${cy} ${x2} ${y2}" fill="none" stroke="${th.merged}" stroke-width="1.6" stroke-dasharray="4,3" marker-end="url(#arrow-fix)" />` +
        `<text x="${(x1 + x2) / 2}" y="${cy - 2}" text-anchor="middle" font-size="10" font-weight="600" fill="${th.merged}">fixes</text>`
      );
    }
  }

  const taskSvg = taskNodes.map(t => `
    <g transform="translate(${t.x},${t.y})">
      <rect width="${taskW}" height="${taskH}" rx="6" fill="${t.tc.bg}" stroke="${t.tc.stroke}" stroke-width="1.4" />
      <text x="12" y="25" fill="${t.tc.text}" font-size="12.5" font-weight="600">${esc(clip(t.tid, 16))}</text>
      <text x="12" y="45" fill="${th.muted}" font-size="11">${t.count} 次协作提交</text>
    </g>
  `).join("");

  const nodesSvg = [...pos.values()].map(({ x, y, c }) => {
    const stroke = c.status === "merged" ? th.merged : c.status === "discarded" ? th.discarded : th.candidate;
    const dash = c.status === "discarded" ? 'stroke-dasharray="4,2"' : "";
    const dimmed = activeAgent && c.agent_id !== activeAgent ? "dimmed" : "";
    const fileLabel = c.files.length === 0
      ? "无文件记录"
      : c.files.length === 1
        ? clip(c.files[0], 24)
        : `${clip(c.files[0], 18)} +${c.files.length - 1}`;
    return `
      <g class="node ${dimmed}" data-sha="${esc(c.sha)}" transform="translate(${x},${y})">
        <rect class="card-box" width="${nodeW}" height="${nodeH}" rx="6" fill="${th.cardFill}" stroke="${stroke}" stroke-width="1.4" ${dash} />
        <text x="11" y="20" fill="${th.agent}" font-size="11.5" font-weight="600">@${esc(clip(c.agent_id, 15))}</text>
        <text x="${nodeW - 11}" y="20" text-anchor="end" fill="${th.accent}" font-size="11" font-family="ui-monospace,Consolas,monospace">${esc(c.short_sha)}</text>
        <text x="11" y="39" fill="${th.fg}" font-size="11" font-family="ui-monospace,Consolas,monospace">${esc(fileLabel)}</text>
        <text x="11" y="57" fill="${th.muted}" font-size="11">${esc(clip(c.message, 25))}</text>
      </g>`;
  }).join("");

  const height = Math.max(132, curY + 6);
  container.innerHTML = `
    <svg class="graph" width="${maxRight}" height="${height}">
      <defs>
        <marker id="arrow-main" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${th.edge}" />
        </marker>
        <marker id="arrow-fix" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${th.merged}" />
        </marker>
        <marker id="arrow-alt" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${th.candidate}" />
        </marker>
      </defs>
      ${edges.join("")}
      ${taskSvg}
      ${nodesSvg}
    </svg>`;

  container.querySelectorAll(".node").forEach(el => {
    el.addEventListener("click", () => jumpToCommit(el.dataset.sha));
  });
}

function parsePatchFiles(patch) {
  if (!patch) return [];
  const rawChunks = patch.split(/^diff --git /m).filter(Boolean);
  return rawChunks.map(chunk => {
    const lines = chunk.split("\n");
    const first = lines[0] || "";
    let filePath = first.split(" b/")[1] || first.trim();
    let kind = "修改";
    let adds = 0, dels = 0;
    let oldLn = 0, newLn = 0;
    const rows = [];

    for (let i = 1; i < lines.length; i++) {
      const line = lines[i];
      if (line.startsWith("new file mode")) { kind = "新增"; continue; }
      if (line.startsWith("deleted file mode")) { kind = "删除"; continue; }
      if (line.startsWith("index ") || line.startsWith("old mode") || line.startsWith("similarity ") || line.startsWith("rename ")) continue;
      if (line.startsWith("--- ")) continue;
      if (line.startsWith("+++ ")) {
        const p = line.slice(4).trim();
        if (p !== "/dev/null") filePath = p.startsWith("b/") ? p.slice(2) : p;
        continue;
      }
      if (line.startsWith("@@")) {
        const m = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/);
        if (m) {
          oldLn = parseInt(m[1], 10);
          newLn = parseInt(m[2], 10);
          const ctx = (m[3] || "").trim();
          rows.push({ type: "hunk", text: `@@ -${oldLn} +${newLn} @@${ctx ? " " + ctx : ""}` });
        }
        continue;
      }
      if (line.startsWith("\\ No newline")) continue;
      if (line.startsWith("+")) {
        adds++;
        rows.push({ type: "add", oldLn: "", newLn: newLn++, sign: "+", code: line.slice(1) });
      } else if (line.startsWith("-")) {
        dels++;
        rows.push({ type: "del", oldLn: oldLn++, newLn: "", sign: "-", code: line.slice(1) });
      } else if (line.startsWith(" ")) {
        rows.push({ type: "ctx", oldLn: oldLn++, newLn: newLn++, sign: "", code: line.slice(1) });
      }
    }
    return { filePath, kind, adds, dels, rows };
  });
}

function renderDiffFilesHtml(patch) {
  const files = parsePatchFiles(patch);
  if (!files.length) return "";
  return files.map(f => `
    <details class="diff-file" open>
      <summary>
        <span class="diff-file-title mono">${ICON_FILE} ${esc(f.filePath)} <span class="label-outline">${esc(f.kind)}</span></span>
        <span class="diff-file-counts mono">
          <span class="cnt-add">+${f.adds}</span>
          <span class="cnt-del">-${f.dels}</span>
        </span>
      </summary>
      <table class="diff-table mono">
        <tbody>
          ${f.rows.map(r => r.type === "hunk"
            ? `<tr class="hunk"><td colspan="4">${esc(r.text)}</td></tr>`
            : `<tr class="${r.type}"><td class="ln">${r.oldLn}</td><td class="ln">${r.newLn}</td><td class="sign">${r.sign}</td><td class="code">${esc(r.code)}</td></tr>`
          ).join("")}
        </tbody>
      </table>
    </details>
  `).join("");
}

function jumpToCommit(shaPrefix) {
  let cards = [...document.querySelectorAll(".commit-card")];
  let card = cards.find(el => el.dataset.sha.startsWith(shaPrefix));
  if (!card && activeAgent) {
    activeAgent = "";
    renderAll();
    cards = [...document.querySelectorAll(".commit-card")];
    card = cards.find(el => el.dataset.sha.startsWith(shaPrefix));
  }
  if (!card) return;
  const group = card.closest("details.task-group");
  if (group) group.open = true;
  card.scrollIntoView({ behavior: "smooth", block: "center" });
  card.classList.add("highlight");
  setTimeout(() => card.classList.remove("highlight"), 1600);
}

function renderTasks(filtered) {
  const container = document.getElementById("tasksContainer");
  if (!filtered.length) {
    container.innerHTML = `<div class="gh-box"><div class="empty">没有匹配的提交记录（试试切回“全部 Agent”或清空搜索词）。</div></div>`;
    return;
  }
  const groups = new Map();
  filtered.forEach(c => {
    if (!groups.has(c.task_id)) groups.set(c.task_id, []);
    groups.get(c.task_id).push(c);
  });

  container.innerHTML = [...groups.entries()].map(([tid, list]) => {
    const tc = getTaskColor(tid);
    return `
      <details class="gh-box task-group" open>
        <summary>
          <span class="task-title-left">
            <span class="task-dot" style="background:${tc.stroke}"></span>
            <span>${esc(tid)}</span>
          </span>
          <span class="counter">${list.length} commits</span>
        </summary>
        <div class="commit-list">
          ${list.map(c => `
            <article class="commit-card ${esc(c.status)}" data-sha="${esc(c.sha)}">
              <div class="commit-row-top">
                <div class="commit-msg">${esc(c.message)}</div>
                <span class="sha-chip mono">${esc(c.short_sha)}</span>
              </div>
              <div class="commit-meta">
                <span class="badge ${esc(c.status)}">${esc(c.status)}</span>
                <span class="badge agent">@${esc(c.agent_id)}</span>
                ${c.fixes ? `<span class="badge rel" data-jump-sha="${esc(c.fixes)}">fixes ${esc(c.fixes.slice(0,8))}</span>` : ""}
                ${c.alternative_to ? `<span class="badge rel" data-jump-sha="${esc(c.alternative_to)}">alt of ${esc(c.alternative_to.slice(0,8))}</span>` : ""}
                <span>· ${esc(c.time)}</span>
              </div>
              <div class="files-row">${c.files.map(f => `<span class="file-chip mono">${esc(f)}</span>`).join("")}</div>
              ${(c.patch || c.diff_error) ? `
                <details class="diff-details">
                  <summary>查看代码变更 Diff（${c.files.length} 个文件）</summary>
                  <div class="diff-files-wrap">
                    ${c.diff_error ? `<div class="trunc-tip">${esc(c.diff_error)}</div>` : ""}
                    ${renderDiffFilesHtml(c.patch)}
                    ${c.truncated ? `<div class="trunc-tip">Diff 内容较长已截断，完整补丁请在终端运行 git show ${esc(c.short_sha)}</div>` : ""}
                  </div>
                </details>` : ""}
            </article>
          `).join("")}
        </div>
      </details>
    `;
  }).join("");

  container.querySelectorAll(".badge.rel[data-jump-sha]").forEach(el => {
    el.addEventListener("click", () => jumpToCommit(el.dataset.jumpSha));
  });
}

function renderAll() {
  const base = getBaseCommits();
  const filtered = getFilteredCommits();
  renderSidebar(base, filtered);
  renderMainTimeline(base);
  renderGraph(base);
  renderTasks(filtered);
  applyViewMode();
}

initHeader();
renderAll();
["searchBox", "showDiscarded"].forEach(id =>
  document.getElementById(id).addEventListener("input", renderAll)
);
document.getElementById("expandAllBtn").addEventListener("click", () =>
  document.querySelectorAll("details.task-group, details.diff-details, details.diff-file").forEach(d => d.open = true)
);
document.getElementById("collapseAllBtn").addEventListener("click", () =>
  document.querySelectorAll("details.task-group, details.diff-details").forEach(d => d.open = false)
);
</script>
</body>
</html>
"""


def render_html_view(
    task_id: str | None = None,
    include_discarded: bool = True,
    include_diff: bool = True,
) -> str:
    """渲染自包含离线单文件 HTML 审查视图（含 Git 物理时间线 + 逻辑任务泳道双视图）"""
    if task_id is not None and not history_manager.validate_task_id(task_id):
        raise ValueError(f"非法的 task_id: {task_id}")

    repo_root = workspace_manager.get_main_repo_root()
    rows = history_manager.fetch_commits(task_id=task_id, include_discarded=include_discarded)
    commits = [_normalize_commit_row(r, repo_root, include_diff=include_diff) for r in rows]

    tracked_shas = {c["sha"] for c in commits if c["sha"]}
    main_branch, main_timeline = _git_main_timeline(repo_root, tracked_shas)

    tasks_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in commits:
        tasks_map[c["task_id"]].append(c)

    payload = {
        "repo_name": repo_root.name,
        "main_branch": main_branch,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "filter_task_id": task_id or "",
        "main_timeline": main_timeline,
        "commits": commits,
        "tasks": [{"task_id": tid, "commits": items} for tid, items in tasks_map.items()],
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    title = html.escape(f"Agent-VCS Review · {repo_root.name}")

    return (
        HTML_TEMPLATE
        .replace("__MARKER__", HTML_MARKER, 1)
        .replace("__TITLE__", title, 1)
        .replace("__PAYLOAD__", safe_json, 1)
    )


def export_html_view(
    output_path: str = "REVIEW.html",
    task_id: str | None = None,
    include_discarded: bool = True,
    include_diff: bool = True,
    force: bool = False,
) -> Path:
    target = _validate_output_path(output_path, force=force)
    html_text = render_html_view(
        task_id=task_id,
        include_discarded=include_discarded,
        include_diff=include_diff,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")
    print(f"[史官] 已导出交互式 HTML 审查视图到：{target}")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent-VCS 离线交互式 HTML 任务审查视图生成器")
    parser.add_argument("-o", "--output", default="REVIEW.html", help="输出 HTML 文件路径（默认 REVIEW.html）")
    parser.add_argument("--task", dest="task_id", help="仅导出指定任务 ID")
    parser.add_argument("--no-diff", action="store_true", help="跳过逐条 git patch Diff 提取")
    parser.add_argument("--force", action="store_true", help="允许覆盖非本工具生成的同名文件")
    args = parser.parse_args()
    try:
        export_html_view(
            output_path=args.output,
            task_id=args.task_id,
            include_diff=not args.no_diff,
            force=args.force,
        )
        return 0
    except Exception as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
