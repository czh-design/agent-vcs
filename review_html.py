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
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0d1117; --surface: #161b22; --surface2: #1f2630; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff;
    --green: #3fb950; --green-bg: rgba(46, 160, 67, 0.16);
    --red: #f85149; --red-bg: rgba(248, 81, 73, 0.16);
    --yellow: #d29922; --purple: #a371f7;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.55;
  }
  header {
    position: sticky; top: 0; z-index: 20;
    background: rgba(13, 17, 23, 0.94); backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--border); padding: 12px 24px;
    display: flex; flex-direction: column; gap: 10px;
  }
  .header-top {
    display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
  }
  .brand { display: flex; align-items: baseline; gap: 10px; }
  .brand h1 { margin: 0; font-size: 18px; color: var(--text); }
  .brand .meta { font-size: 12px; color: var(--muted); }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  input[type="search"], button {
    background: var(--surface); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 10px; font-size: 13px;
  }
  input[type="search"] { min-width: 210px; }
  input[type="search"]:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; transition: border-color .15s, background .15s; }
  button:hover { border-color: var(--accent); background: var(--surface2); }
  label.toggle {
    display: inline-flex; align-items: center; gap: 6px; font-size: 13px;
    background: var(--surface); border: 1px solid var(--border); border-radius: 6px;
    padding: 5px 10px; cursor: pointer; user-select: none;
  }
  .agent-pills {
    display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
  }
  .agent-pills .pill-label { font-size: 12px; color: var(--muted); margin-right: 4px; }
  .pill {
    font-size: 12px; padding: 4px 11px; border-radius: 999px;
    background: var(--surface); color: var(--muted); border: 1px solid var(--border);
    cursor: pointer; transition: all .15s;
  }
  .pill:hover { color: var(--text); border-color: var(--purple); }
  .pill.active {
    background: rgba(163, 113, 247, 0.2); color: #d2a8ff; border-color: var(--purple); font-weight: 600;
  }
  main { max-width: 1200px; margin: 20px auto 64px; padding: 0 20px; }
  .stats-bar {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px; margin-bottom: 18px;
  }
  .stat-card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 12px 16px;
  }
  .stat-card .k { font-size: 12px; color: var(--muted); }
  .stat-card .v { font-size: 22px; font-weight: 700; margin-top: 2px; }
  .view-tabs {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 14px;
  }
  .view-tab {
    font-size: 13px; padding: 6px 14px; border-radius: 8px;
    background: var(--surface); color: var(--muted); border: 1px solid var(--border);
    cursor: pointer; transition: all .15s;
  }
  .view-tab:hover { color: var(--text); border-color: var(--accent); }
  .view-tab.active {
    background: rgba(88, 166, 255, 0.16); color: var(--accent); border-color: var(--accent); font-weight: 600;
  }
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 16px; margin-bottom: 18px; overflow-x: auto;
  }
  .panel.hidden { display: none; }
  .panel-head {
    display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
    gap: 10px; margin-bottom: 10px;
  }
  .panel-title-wrap h2 { margin: 0; font-size: 15px; color: var(--accent); }
  .panel-subtitle { margin: 3px 0 0; font-size: 12px; color: var(--muted); }
  .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); align-items: center; }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .legend-line { width: 20px; height: 0; border-top: 2px solid var(--accent); display: inline-block; }
  .legend-line.fix { border-top: 2px dashed var(--green); }
  .legend-line.alt { border-top: 2px dashed var(--yellow); }
  .panel-note { margin-top: 8px; font-size: 12px; color: var(--muted); }
  .task-group {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    margin-bottom: 16px; overflow: hidden;
  }
  .task-group > summary {
    list-style: none; cursor: pointer; padding: 14px 18px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    background: var(--surface2); font-weight: 600;
  }
  .task-group > summary::-webkit-details-marker { display: none; }
  .task-dot {
    width: 10px; height: 10px; border-radius: 999px; display: inline-block; margin-right: 6px;
  }
  .task-body { padding: 14px 18px; display: flex; flex-direction: column; gap: 12px; }
  .commit-card {
    border: 1px solid var(--border); border-radius: 8px; background: var(--bg); overflow: hidden;
  }
  .commit-card.discarded { opacity: 0.65; border-style: dashed; }
  .commit-card.highlight { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(88,166,255,.32); }
  .commit-head {
    padding: 12px 14px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    justify-content: space-between; border-bottom: 1px solid var(--border);
  }
  .commit-left { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .sha {
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px;
    background: var(--surface2); padding: 2px 7px; border-radius: 5px; color: var(--accent);
  }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
  .badge.merged { background: var(--green-bg); color: var(--green); }
  .badge.candidate { background: rgba(210,153,34,.18); color: var(--yellow); }
  .badge.discarded { background: var(--red-bg); color: var(--red); }
  .badge.agent { background: rgba(163,113,247,.16); color: var(--purple); }
  .badge.rel { background: rgba(88,166,255,.14); color: var(--accent); cursor: pointer; }
  .commit-msg { padding: 10px 14px 6px; white-space: pre-wrap; font-size: 14px; }
  .files-row { padding: 0 14px 10px; display: flex; flex-wrap: wrap; gap: 6px; }
  .file-chip {
    font-family: ui-monospace, Consolas, monospace; font-size: 12px;
    background: var(--surface); border: 1px solid var(--border); padding: 1px 7px; border-radius: 4px; color: var(--muted);
  }
  .diff-details { border-top: 1px solid var(--border); }
  .diff-details > summary {
    cursor: pointer; padding: 9px 14px; font-size: 12px; color: var(--muted); user-select: none;
  }
  .diff-details > summary:hover { color: var(--text); }
  .diff-files-wrap {
    padding: 10px 14px 14px; display: flex; flex-direction: column; gap: 10px;
    border-top: 1px solid var(--border); background: #0a0e14;
  }
  .diff-file {
    border: 1px solid var(--border); border-radius: 7px; overflow: hidden; background: var(--bg);
  }
  .diff-file > summary {
    list-style: none; cursor: pointer; padding: 7px 12px; background: var(--surface);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    font-family: ui-monospace, Consolas, monospace; font-size: 12px; user-select: none;
  }
  .diff-file > summary::-webkit-details-marker { display: none; }
  .diff-file > summary:hover { background: var(--surface2); }
  .diff-file-title { display: flex; align-items: center; gap: 8px; color: var(--text); }
  .diff-file-counts { display: flex; align-items: center; gap: 6px; font-weight: 600; }
  .cnt-add { color: var(--green); }
  .cnt-del { color: var(--red); }
  .diff-table {
    width: 100%; border-collapse: collapse; table-layout: fixed;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px;
    border-top: 1px solid var(--border);
  }
  .diff-table td { padding: 1px 8px; vertical-align: top; }
  .diff-table td.ln {
    width: 44px; text-align: right; color: #6e7681; user-select: none;
    border-right: 1px solid rgba(48,54,61,.6); background: rgba(22,27,34,.55);
  }
  .diff-table td.sign {
    width: 22px; text-align: center; user-select: none; font-weight: 700;
  }
  .diff-table td.code { white-space: pre-wrap; word-break: break-all; }
  .diff-table tr.add { background: var(--green-bg); color: #aff5b4; }
  .diff-table tr.add td.sign { color: var(--green); }
  .diff-table tr.del { background: var(--red-bg); color: #ffdcd7; }
  .diff-table tr.del td.sign { color: var(--red); }
  .diff-table tr.hunk { background: rgba(88,166,255,.12); color: var(--accent); }
  .diff-table tr.hunk td { padding: 4px 10px; font-size: 11px; }
  .trunc-tip { padding: 8px 12px; font-size: 12px; color: var(--yellow); background: rgba(210,153,34,.1); border-radius: 6px; }
  .empty { text-align: center; padding: 36px 20px; color: var(--muted); }
  svg.graph text { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", ui-monospace, Consolas, sans-serif; }
  svg.graph .node { cursor: pointer; transition: opacity .15s; }
  svg.graph .node:hover rect.card-box { stroke: var(--accent); stroke-width: 2.2; }
  svg.graph .node.dimmed { opacity: 0.28; }
  svg.graph .node.dimmed:hover { opacity: 0.85; }
</style>
</head>
<body>
<header>
  <div class="header-top">
    <div class="brand">
      <h1>Agent-VCS 史官审查视图</h1>
      <span class="meta" id="repoMeta"></span>
    </div>
    <div class="controls">
      <input id="searchBox" type="search" placeholder="搜索任务 / 提交 / 文件..." />
      <label class="toggle"><input id="showDiscarded" type="checkbox" /> 显示已淘汰方案 (discarded)</label>
      <button id="expandAllBtn" type="button">全部展开</button>
      <button id="collapseAllBtn" type="button">全部折叠</button>
    </div>
  </div>
  <div class="agent-pills" id="agentPills"></div>
</header>
<main>
  <section class="stats-bar" id="statsBar"></section>

  <div class="view-tabs" id="viewTabs">
    <button type="button" class="view-tab active" data-mode="both">双视图对照（物理 + 逻辑）</button>
    <button type="button" class="view-tab" data-mode="physical">仅看 Git 物理时间线</button>
    <button type="button" class="view-tab" data-mode="logical">仅看逻辑任务泳道图</button>
  </div>

  <section class="panel" id="physicalPanel">
    <div class="panel-head">
      <div class="panel-title-wrap">
        <h2 id="physicalTitle">Git 主分支物理提交时间线（真实时间顺序 · 单一主干）</h2>
        <p class="panel-subtitle" id="physicalSubtitle"></p>
      </div>
    </div>
    <div id="physicalContainer"></div>
    <div id="physicalNote" class="panel-note"></div>
  </section>

  <section class="panel" id="logicalPanel">
    <div class="panel-head">
      <div class="panel-title-wrap">
        <h2>逻辑任务演化泳道图（按 Task 业务聚合）</h2>
        <p class="panel-subtitle">史官数据库按 task_id 提取的逻辑分组（同色标签与上方物理主干一一对应，点击节点跳转到提交卡片）</p>
      </div>
      <div class="legend">
        <span class="legend-item"><span class="legend-line"></span>顺序交付</span>
        <span class="legend-item"><span class="legend-line fix"></span>修复 (fixes)</span>
        <span class="legend-item"><span class="legend-line alt"></span>平行备选 (alt)</span>
      </div>
    </div>
    <div id="graphContainer"></div>
  </section>

  <section id="tasksContainer"></section>
</main>
<script id="review-data" type="application/json">__PAYLOAD__</script>
<script>
const DATA = JSON.parse(document.getElementById("review-data").textContent);
let activeAgent = "";
let viewMode = "both";

const TASK_PALETTE = [
  { stroke: "#58a6ff", bg: "rgba(88, 166, 255, 0.14)", text: "#79c0ff" },
  { stroke: "#f0883e", bg: "rgba(240, 136, 62, 0.14)", text: "#ffa657" },
  { stroke: "#db61a2", bg: "rgba(219, 97, 162, 0.14)", text: "#ff9bce" },
  { stroke: "#39c5cf", bg: "rgba(57, 197, 207, 0.14)", text: "#56d4dd" },
  { stroke: "#a371f7", bg: "rgba(163, 113, 247, 0.14)", text: "#d2a8ff" },
  { stroke: "#3fb950", bg: "rgba(63, 185, 80, 0.14)", text: "#56d364" },
];
const taskColorMap = new Map();
[...new Set(DATA.commits.map(c => c.task_id))].forEach((tid, idx) => {
  taskColorMap.set(tid, TASK_PALETTE[idx % TASK_PALETTE.length]);
});
function getTaskColor(tid) {
  return taskColorMap.get(tid) || TASK_PALETTE[0];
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

function initHeader() {
  const branch = DATA.main_branch || "main";
  document.getElementById("repoMeta").textContent = `${DATA.repo_name} (${branch}) · 生成于 ${DATA.generated_at}`;
  document.getElementById("physicalTitle").textContent = `Git ${branch} 主分支物理提交时间线（真实时间顺序 · 单一主干）`;
  document.getElementById("physicalSubtitle").textContent = `Git 物理层仅有一条 ${branch} 主分支，所有提交按真实时间顺序线性排队，下方彩色标签标明其所属逻辑任务`;

  document.querySelectorAll("#viewTabs .view-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      viewMode = btn.dataset.mode;
      document.querySelectorAll("#viewTabs .view-tab").forEach(b => b.classList.toggle("active", b.dataset.mode === viewMode));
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

function renderAgentPills(baseCommits) {
  const allAgents = [...new Set(DATA.commits.map(c => c.agent_id))].sort();
  const wrap = document.getElementById("agentPills");
  const pills = [
    `<span class="pill-label">按 Agent 筛选：</span>`,
    `<button type="button" class="pill ${activeAgent === "" ? "active" : ""}" data-agent="">全部 (${baseCommits.length})</button>`,
    ...allAgents.map(a => {
      const cnt = baseCommits.filter(c => c.agent_id === a).length;
      return `<button type="button" class="pill ${activeAgent === a ? "active" : ""}" data-agent="${esc(a)}">@${esc(a)} (${cnt})</button>`;
    }),
  ];
  wrap.innerHTML = pills.join("");
  wrap.querySelectorAll(".pill").forEach(btn => {
    btn.addEventListener("click", () => {
      activeAgent = btn.dataset.agent;
      renderAll();
    });
  });
}

function renderStats(filtered) {
  const totalTasks = new Set(filtered.map(c => c.task_id)).size;
  const merged = filtered.filter(c => c.status === "merged").length;
  const discardedTotal = DATA.commits.filter(c => c.status === "discarded").length;
  const agents = new Set(filtered.map(c => c.agent_id)).size;
  document.getElementById("statsBar").innerHTML = `
    <div class="stat-card"><div class="k">可见任务数</div><div class="v">${totalTasks}</div></div>
    <div class="stat-card"><div class="k">可见提交数</div><div class="v">${filtered.length}</div></div>
    <div class="stat-card"><div class="k">已合并 (merged)</div><div class="v" style="color:var(--green)">${merged}</div></div>
    <div class="stat-card"><div class="k">淘汰方案 (discarded)</div><div class="v" style="color:var(--red)">${discardedTotal}</div></div>
    <div class="stat-card"><div class="k">参与 Agent</div><div class="v" style="color:var(--purple)">${agents}</div></div>
  `;
}

function renderMainTimeline(baseCommits) {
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

  const baseW = 128, nodeW = 166, nodeH = 68, gapX = 34, padX = 18, padY = 18;
  const tagGap = 20, tagH = 22;
  let curX = padX;
  const placed = nodes.map(n => {
    const w = n.isBase ? baseW : nodeW;
    const rec = { ...n, x: curX, y: padY, w };
    curX += w + gapX;
    return rec;
  });

  const width = Math.max(680, curX + 12);
  const height = padY + nodeH + tagGap + tagH + 16;
  const edges = [];

  for (let i = 1; i < placed.length; i++) {
    const p1 = placed[i - 1], p2 = placed[i];
    const x1 = p1.x + p1.w, y1 = p1.y + nodeH / 2;
    const x2 = p2.x - 4, y2 = p2.y + nodeH / 2;
    edges.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#6e7681" stroke-width="2" marker-end="url(#arrow-phys)" />`);
  }

  const nodesSvg = placed.map(p => {
    const cx = p.x + p.w / 2;
    const tagY = p.y + nodeH + tagGap;
    if (p.isBase) {
      return `
        <g transform="translate(${p.x},${p.y})">
          <rect width="${p.w}" height="${nodeH}" rx="8" fill="#161b22" stroke="#484f58" stroke-width="1.5" stroke-dasharray="4,3" />
          <text x="${p.w / 2}" y="26" text-anchor="middle" fill="#e6edf3" font-size="12" font-weight="700">init (${esc(p.item.short_sha)})</text>
          <text x="${p.w / 2}" y="47" text-anchor="middle" fill="#8b949e" font-size="10.5">${esc(clip(p.item.subject, 16))}</text>
        </g>
        <line x1="${cx}" y1="${p.y + nodeH}" x2="${cx}" y2="${tagY}" stroke="#484f58" stroke-width="1.2" stroke-dasharray="2,2" />
        <rect x="${cx - 42}" y="${tagY}" width="84" height="${tagH}" rx="11" fill="rgba(139,148,158,0.12)" stroke="#484f58" stroke-width="1" />
        <text x="${cx}" y="${tagY + 15}" text-anchor="middle" fill="#8b949e" font-size="10.5">基线提交</text>`;
    }

    const c = p.commit;
    const tc = getTaskColor(c.task_id);
    const stroke = c.status === "discarded" ? "#f85149" : c.status === "candidate" ? "#d29922" : tc.stroke;
    const dash = c.status === "discarded" ? 'stroke-dasharray="4,2"' : "";
    const dimmed = activeAgent && c.agent_id !== activeAgent ? "dimmed" : "";
    const pillW = Math.min(p.w - 8, Math.max(88, c.task_id.length * 8 + 22));

    return `
      <g class="node ${dimmed}" data-sha="${esc(c.sha)}">
        <g transform="translate(${p.x},${p.y})">
          <rect class="card-box" width="${p.w}" height="${nodeH}" rx="8" fill="#0d1117" stroke="${stroke}" stroke-width="1.7" ${dash} />
          <text x="10" y="20" fill="#58a6ff" font-size="11" font-weight="700" font-family="ui-monospace,Consolas,monospace">${esc(c.short_sha)}</text>
          <text x="${p.w - 10}" y="20" text-anchor="end" fill="#d2a8ff" font-size="10.5" font-weight="600">@${esc(clip(c.agent_id, 11))}</text>
          <text x="10" y="39" fill="#e6edf3" font-size="11">${esc(clip(c.message, 20))}</text>
          <text x="10" y="56" fill="#8b949e" font-size="10">${esc(c.files.length ? "📄 " + clip(c.files[0], 16) + (c.files.length > 1 ? " +" + (c.files.length - 1) : "") : "")}</text>
        </g>
        <line x1="${cx}" y1="${p.y + nodeH}" x2="${cx}" y2="${tagY}" stroke="${tc.stroke}" stroke-width="1.4" opacity="0.8" />
        <rect x="${cx - pillW / 2}" y="${tagY}" width="${pillW}" height="${tagH}" rx="11" fill="${tc.bg}" stroke="${tc.stroke}" stroke-width="1.2" />
        <text x="${cx}" y="${tagY + 15}" text-anchor="middle" fill="${tc.text}" font-size="10.5" font-weight="600">${esc(clip(c.task_id, 15))}</text>
      </g>`;
  }).join("");

  container.innerHTML = `
    <svg class="graph" width="${width}" height="${height}">
      <defs>
        <marker id="arrow-phys" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#6e7681" />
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

  const taskW = 156, taskH = 66;
  const nodeW = 216, nodeH = 76;
  const gapX = 56, gapY = 28, padX = 20, padY = 44;
  const pos = new Map();
  const taskNodes = [];
  const edges = [];
  let maxRight = 680;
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
      maxRight = Math.max(maxRight, x + nodeW + 30);
    });

    if (mainList.length > 0) {
      const first = pos.get(mainList[0].sha);
      const x1 = taskX + taskW, y1 = taskY + taskH / 2;
      const x2 = first.x - 4, y2 = first.y + nodeH / 2;
      edges.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${tc.stroke}" stroke-width="2" marker-end="url(#arrow-main)" />`);
    }

    for (let i = 1; i < mainList.length; i++) {
      const p1 = pos.get(mainList[i - 1].sha);
      const p2 = pos.get(mainList[i].sha);
      const x1 = p1.x + nodeW, y1 = p1.y + nodeH / 2;
      const x2 = p2.x - 4, y2 = p2.y + nodeH / 2;
      const mx = (x1 + x2) / 2;
      edges.push(
        `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#6e7681" stroke-width="2" marker-end="url(#arrow-main)" />` +
        `<text x="${mx}" y="${y1 - 8}" text-anchor="middle" font-size="10" fill="#8b949e">交付</text>`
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
      const x = tp.x + 36;
      const y = curY + subRow * (nodeH + gapY);
      pos.set(c.sha, { x, y, c });
      maxRight = Math.max(maxRight, x + nodeW + 30);

      const sx = tp.x + 18, sy = tp.y + nodeH;
      const ex = x - 4, ey = y + nodeH / 2;
      edges.push(
        `<path d="M ${sx} ${sy} L ${sx} ${ey} L ${ex} ${ey}" fill="none" stroke="#d29922" stroke-width="1.8" stroke-dasharray="5,3" marker-end="url(#arrow-alt)" />` +
        `<text x="${sx + 6}" y="${ey - 6}" font-size="10" fill="#d29922">alt</text>`
      );
    });

    curY += (maxSubRow + 1) * (nodeH + gapY) + 14;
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
      const cy = Math.min(y1, y2) - 26;
      edges.push(
        `<path d="M ${x1} ${y1} Q ${(x1 + x2) / 2} ${cy} ${x2} ${y2}" fill="none" stroke="#3fb950" stroke-width="1.8" stroke-dasharray="4,3" marker-end="url(#arrow-fix)" />` +
        `<text x="${(x1 + x2) / 2}" y="${cy - 2}" text-anchor="middle" font-size="10.5" font-weight="600" fill="#3fb950">fixes</text>`
      );
    }
  }

  const taskSvg = taskNodes.map(t => `
    <g transform="translate(${t.x},${t.y})">
      <rect width="${taskW}" height="${taskH}" rx="9" fill="${t.tc.bg}" stroke="${t.tc.stroke}" stroke-width="1.8" />
      <text x="12" y="27" fill="${t.tc.text}" font-size="13" font-weight="700">📌 ${esc(clip(t.tid, 15))}</text>
      <text x="12" y="48" fill="#8b949e" font-size="11">${t.count} 次协作提交</text>
    </g>
  `).join("");

  const nodesSvg = [...pos.values()].map(({ x, y, c }) => {
    const stroke = c.status === "merged" ? "#3fb950" : c.status === "discarded" ? "#f85149" : "#d29922";
    const dash = c.status === "discarded" ? 'stroke-dasharray="4,2"' : "";
    const dimmed = activeAgent && c.agent_id !== activeAgent ? "dimmed" : "";
    const fileLabel = c.files.length === 0
      ? "无文件记录"
      : c.files.length === 1
        ? `📄 ${clip(c.files[0], 22)}`
        : `📄 ${clip(c.files[0], 16)} +${c.files.length - 1}`;
    return `
      <g class="node ${dimmed}" data-sha="${esc(c.sha)}" transform="translate(${x},${y})">
        <rect class="card-box" width="${nodeW}" height="${nodeH}" rx="8" fill="#0d1117" stroke="${stroke}" stroke-width="1.8" ${dash} />
        <text x="11" y="21" fill="#d2a8ff" font-size="12" font-weight="700">@${esc(clip(c.agent_id, 15))}</text>
        <text x="${nodeW - 11}" y="21" text-anchor="end" fill="#58a6ff" font-size="11" font-family="ui-monospace,Consolas,monospace">${esc(c.short_sha)}</text>
        <text x="11" y="42" fill="#e6edf3" font-size="11.5">${esc(fileLabel)}</text>
        <text x="11" y="61" fill="#8b949e" font-size="11">${esc(clip(c.message, 25))}</text>
      </g>`;
  }).join("");

  const height = Math.max(144, curY + 8);
  container.innerHTML = `
    <svg class="graph" width="${maxRight}" height="${height}">
      <defs>
        <marker id="arrow-main" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#6e7681" />
        </marker>
        <marker id="arrow-fix" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#3fb950" />
        </marker>
        <marker id="arrow-alt" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#d29922" />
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
          rows.push({ type: "hunk", text: `定位：旧第 ${oldLn} 行 → 新第 ${newLn} 行${ctx ? " · " + ctx : ""}` });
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
        <span class="diff-file-title">📄 ${esc(f.filePath)} <span class="badge candidate" style="font-weight:500">${esc(f.kind)}</span></span>
        <span class="diff-file-counts">
          <span class="cnt-add">+${f.adds}</span>
          <span class="cnt-del">-${f.dels}</span>
        </span>
      </summary>
      <table class="diff-table">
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
    container.innerHTML = `<div class="empty">没有匹配的提交记录（试试切回“全部”或清空搜索词）。</div>`;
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
      <details class="task-group" open>
        <summary>
          <span><span class="task-dot" style="background:${tc.stroke}"></span>${esc(tid)}</span>
          <span style="font-size:12px;color:var(--muted)">${list.length} 次提交</span>
        </summary>
        <div class="task-body">
          ${list.map(c => `
            <article class="commit-card ${esc(c.status)}" data-sha="${esc(c.sha)}">
              <div class="commit-head">
                <div class="commit-left">
                  <span class="sha">${esc(c.short_sha)}</span>
                  <span class="badge ${esc(c.status)}">${esc(c.status)}</span>
                  <span class="badge agent">@${esc(c.agent_id)}</span>
                  ${c.fixes ? `<span class="badge rel" data-jump-sha="${esc(c.fixes)}">fixes ${esc(c.fixes.slice(0,8))}</span>` : ""}
                  ${c.alternative_to ? `<span class="badge rel" data-jump-sha="${esc(c.alternative_to)}">alt of ${esc(c.alternative_to.slice(0,8))}</span>` : ""}
                </div>
                <span style="font-size:12px;color:var(--muted)">${esc(c.time)}</span>
              </div>
              <div class="commit-msg">${esc(c.message)}</div>
              <div class="files-row">${c.files.map(f => `<span class="file-chip">${esc(f)}</span>`).join("")}</div>
              ${(c.patch || c.diff_error) ? `
                <details class="diff-details">
                  <summary>查看代码变更 Diff（${c.files.length} 个文件）</summary>
                  <div class="diff-files-wrap">
                    ${c.diff_error ? `<div class="trunc-tip">${esc(c.diff_error)}</div>` : ""}
                    ${renderDiffFilesHtml(c.patch)}
                    ${c.truncated ? `<div class="trunc-tip">⚠ Diff 内容较长已截断，完整补丁请在终端运行 git show ${esc(c.short_sha)}</div>` : ""}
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
  renderAgentPills(base);
  renderStats(filtered);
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
