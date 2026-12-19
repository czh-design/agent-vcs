"""Agent-VCS 免安装绿包（PyInstaller --onedir）一键构建与冒烟验收脚本"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import pkgutil
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"

# 动态探测的 MCP 生态包：存在则收集元数据/子模块，不存在自动跳过，兼容 mcp 1.x/2.x
MCP_CANDIDATE_PACKAGES = (
    "mcp",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "anyio",
    "httpx",
    "httpx_sse",
    "starlette",
    "sse_starlette",
    "uvicorn",
    "jsonschema",
    "certifi",
    "typing_extensions",
    "sniffio",
    "idna",
)


def _platform_tag() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if sys_name == "windows":
        arch = "win64" if "64" in machine or "amd64" in machine else "win32"
        return arch
    if sys_name == "darwin":
        return f"macos-{machine}"
    return f"{sys_name}-{machine}"


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _has_dist(name: str) -> bool:
    try:
        importlib.metadata.version(name)
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def _write_portable_readme(bundle_dir: Path, version: str, with_mcp: bool) -> None:
    exe_name = "agent-vcs.exe" if platform.system().lower() == "windows" else "agent-vcs"
    mcp_note = (
        f"3. 生成 AI 客户端 MCP 配置（内置完整 MCP Server，无需安装 Python）：\n"
        f"   {exe_name} mcp-config\n"
        f"   将输出的 JSON 粘贴到 Cursor / Claude Desktop / Gemini CLI 配置中即可。\n"
        if with_mcp
        else "3. 当前为轻量纯 CLI 绿包（不含 MCP Server）。如需 MCP 请使用完整绿包或 pip 安装。\n"
    )
    content = (
        f"Agent-VCS v{version} 免安装便携版（Portable Bundle）\n"
        f"================================================\n\n"
        f"前置要求：仅需本机已安装 Git（无需安装 Python）。\n\n"
        f"快速使用：\n"
        f"1. 将整个解压后的文件夹放到固定目录（请勿把 {exe_name} 单独挪出 _internal 旁）。\n"
        f"2. 可选：把该目录加入系统 PATH，之后在任意 Git 仓库里即可直接敲 agent-vcs。\n"
        f"   测试运行：{exe_name} --help\n"
        f"{mcp_note}"
    )
    (bundle_dir / "README_PORTABLE.txt").write_text(content, encoding="utf-8")


def _smoke_test_exe(exe_path: Path, version: str, with_mcp: bool) -> None:
    print("\n=== 开始脱离源码目录的独立冒烟测试 ===")
    with tempfile.TemporaryDirectory(prefix="agent_vcs_smoke_") as tmp:
        tmp_path = Path(tmp)

        # 1. --version
        r_ver = subprocess.run(
            [str(exe_path), "--version"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        assert r_ver.returncode == 0 and version in r_ver.stdout, f"--version 失败: {r_ver.stdout} {r_ver.stderr}"
        print(f"  [PASS] --version -> {r_ver.stdout.strip()}")

        # 2. --help
        r_help = subprocess.run(
            [str(exe_path), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        assert r_help.returncode == 0 and "review-html" in r_help.stdout, f"--help 失败: {r_help.stderr}"
        print("  [PASS] --help 正常输出全部子命令")

        # 3. inspect（验证动态导入 ast_analyzer）
        sample_hpp = tmp_path / "smoke_actor.hpp"
        sample_hpp.write_text("class ASmoke { public: ASmoke(int hp); void Fire(int dmg); };\n", encoding="utf-8")
        r_ins = subprocess.run(
            [str(exe_path), "inspect", str(sample_hpp)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        assert r_ins.returncode == 0 and "ASmoke::Fire" in r_ins.stdout, f"inspect 失败: {r_ins.stdout} {r_ins.stderr}"
        print("  [PASS] inspect 动态加载 ast_analyzer 并正确提取 C++ 符号")

        # 4. mcp-config（验证冻结态输出 exe + ["mcp"]）
        r_cfg = subprocess.run(
            [str(exe_path), "mcp-config"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        assert r_cfg.returncode == 0, f"mcp-config 失败: {r_cfg.stderr}"
        cfg = json.loads(r_cfg.stdout)
        entry = cfg["mcpServers"]["agent-vcs"]
        assert entry["args"] == ["mcp"], f"冻结态 mcp-config args 异常: {entry}"
        assert Path(entry["command"]).resolve() == exe_path.resolve(), f"冻结态 command 路径异常: {entry}"
        print(f"  [PASS] mcp-config -> command={entry['command']}, args={entry['args']}")

        # 5. MCP stdio 真实 JSON-RPC initialize 握手测试
        if with_mcp:
            init_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "release-smoke", "version": "1.0"},
                    },
                }
            ) + "\n"
            proc = subprocess.Popen(
                [str(exe_path), "mcp"],
                cwd=tmp_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(init_req)
                proc.stdin.flush()
                proc.stdin.close()
                out, err = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                raise RuntimeError(f"MCP stdio 握手超时！stderr:\n{err}")

            json_lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("{")]
            if not json_lines:
                raise RuntimeError(f"MCP 服务未返回 JSON-RPC 响应！returncode={proc.returncode}\nstdout:\n{out}\nstderr:\n{err}")
            resp = json.loads(json_lines[0])
            assert resp.get("id") == 1 and "result" in resp, f"MCP initialize 响应异常: {resp}"
            server_info = resp["result"].get("serverInfo", {})
            print(f"  [PASS] MCP stdio 握手成功 -> serverInfo={server_info}")


def _zip_directory(src_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(src_dir.name) / file_path.relative_to(src_dir)
                zf.write(file_path, arcname=str(arcname))


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Agent-VCS 免安装绿包（PyInstaller --onedir）")
    parser.add_argument("--no-mcp", action="store_true", help="构建轻量纯 CLI 绿包（不包含 mcp 依赖）")
    parser.add_argument("--skip-smoke", action="store_true", help="跳过打包后独立冒烟测试")
    args = parser.parse_args()

    if not _has_module("PyInstaller"):
        print("[错误] 未检测到 PyInstaller，请先运行：python -m pip install pyinstaller")
        return 1

    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(meta["project"]["version"])
    py_modules = list(meta["tool"]["setuptools"]["py-modules"])

    with_mcp = not args.no_mcp
    if with_mcp and not _has_module("mcp"):
        print('[错误] 未检测到 mcp 依赖。请运行 python -m pip install -e ".[mcp]"，或加 --no-mcp 打轻量版。')
        return 1

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir",
        "--console",
        "--clean",
        "--noconfirm",
        "--name",
        "agent-vcs",
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(BUILD_DIR),
        "--specpath",
        str(BUILD_DIR),
    ]

    for mod in py_modules:
        if not with_mcp and mod == "mcp_server":
            continue
        cmd.extend(["--hidden-import", mod])

    if _has_dist("agent-vcs"):
        cmd.extend(["--copy-metadata", "agent-vcs"])

    if with_mcp:
        for pkg in MCP_CANDIDATE_PACKAGES:
            if _has_dist(pkg):
                cmd.extend(["--copy-metadata", pkg])
        # mcp.cli 在未装 mcp[cli]（typer）时会直接 sys.exit(1) 炸翻 PyInstaller，显式排除并收集其余 mcp 子包
        cmd.extend(["--exclude-module", "mcp.cli", "--hidden-import", "mcp"])
        mcp_spec = importlib.util.find_spec("mcp")
        if mcp_spec and mcp_spec.submodule_search_locations:
            for mod_info in pkgutil.iter_modules(mcp_spec.submodule_search_locations):
                if mod_info.name == "cli":
                    continue
                full_name = f"mcp.{mod_info.name}"
                if mod_info.ispkg:
                    cmd.extend(["--collect-submodules", full_name])
                else:
                    cmd.extend(["--hidden-import", full_name])

        for sub_pkg in ("pydantic", "pydantic_core", "anyio", "uvicorn", "starlette"):
            if _has_module(sub_pkg):
                cmd.extend(["--collect-submodules", sub_pkg])
        for data_pkg in ("mcp", "certifi"):
            if _has_module(data_pkg):
                cmd.extend(["--collect-data", data_pkg])

    cmd.append(str(ROOT / "agent_vcs_cli.py"))

    print(f"=== 开始构建 Agent-VCS v{version} {'全功能(含MCP)' if with_mcp else '轻量纯CLI'} 免安装绿包 ===")
    res = subprocess.run(cmd, cwd=ROOT)
    if res.returncode != 0:
        print(f"[错误] PyInstaller 构建失败，退出码：{res.returncode}")
        return res.returncode

    bundle_dir = DIST_DIR / "agent-vcs"
    exe_name = "agent-vcs.exe" if platform.system().lower() == "windows" else "agent-vcs"
    exe_path = bundle_dir / exe_name
    if not exe_path.is_file():
        print(f"[错误] 未找到构建产物：{exe_path}")
        return 1

    _write_portable_readme(bundle_dir, version, with_mcp)

    if not args.skip_smoke:
        _smoke_test_exe(exe_path, version, with_mcp)

    flavor = "" if with_mcp else "-cli-only"
    zip_name = f"agent-vcs-v{version}-{_platform_tag()}{flavor}.zip"
    zip_path = DIST_DIR / zip_name
    _zip_directory(bundle_dir, zip_path)

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"\n[大功告成] 绿包已生成：{zip_path} ({size_mb:.2f} MB)")
    print(f"解压目录试跑：{exe_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
