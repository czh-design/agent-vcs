import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

import history_manager
import inbox_manager
import lock_manager
import workspace_manager

SCRIPT_DIR = Path(__file__).resolve().parent
HAS_MCP = importlib.util.find_spec("mcp") is not None


def _init_temp_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    (repo_dir / "weapon.py").write_text(
        "class Weapon:\n    def fire(self, damage: int = 10) -> str:\n        return f'hit {damage}'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


class AgentVcsIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = Path.cwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self._tmp.name)
        _init_temp_repo(self.repo_dir)
        os.chdir(self.repo_dir)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmp.cleanup()

    def _unread_messages(self, agent_id: str) -> list[tuple]:
        conn = inbox_manager.get_conn()
        try:
            return conn.execute(
                "SELECT sender, resource, summary FROM inbox WHERE recipient = ? AND read = 0 ORDER BY id",
                (agent_id,),
            ).fetchall()
        finally:
            conn.close()

    def _watcher_count(self, agent_id: str) -> int:
        conn = inbox_manager.get_conn()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM watchers WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()[0]
        finally:
            conn.close()

    def test_signature_change_notifies_watcher_and_clears_sender_watch(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_A", ["weapon.py"]))
        self.assertTrue(inbox_manager.watch("agent_B", ["weapon.py"]))

        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        wt_file = self.repo_dir / ".worktrees" / "agent_A" / "weapon.py"
        wt_file.write_text(
            "class Weapon:\n    def fire(self, damage: int = 10, crit: bool = False) -> str:\n        return 'crit'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_A", "feat: add crit param"))

        self.assertEqual(self._unread_messages("agent_A"), [])
        msgs_b = self._unread_messages("agent_B")
        self.assertEqual(len(msgs_b), 1)
        self.assertEqual(msgs_b[0][0], "agent_A")
        self.assertIn("Weapon.fire", msgs_b[0][2])

        self.assertEqual(self._watcher_count("agent_A"), 0)
        self.assertEqual(self._watcher_count("agent_B"), 1)

    def test_internal_only_change_skips_notification(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_B", ["weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))

        wt_file = self.repo_dir / ".worktrees" / "agent_A" / "weapon.py"
        wt_file.write_text(
            "# comment\nclass Weapon:\n    def fire(self, damage: int = 10) -> str:\n        return f'boom {damage * 2}'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_A", "refactor: internal calc"))
        self.assertEqual(self._unread_messages("agent_B"), [])

    def test_added_and_deleted_python_files(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_B", ["brand_new.py", "weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_A", ["brand_new.py", "weapon.py"]))

        wt_dir = self.repo_dir / ".worktrees" / "agent_A"
        (wt_dir / "brand_new.py").write_text("def hello() -> None:\n    pass\n", encoding="utf-8")
        (wt_dir / "weapon.py").unlink()

        self.assertTrue(workspace_manager.finish("agent_A", "feat: add brand_new and remove weapon"))
        msgs = self._unread_messages("agent_B")
        self.assertEqual(len(msgs), 2)
        summaries = "\n".join(m[2] for m in msgs)
        self.assertIn("+ 新增 hello", summaries)
        self.assertIn("- 删除 Weapon.fire", summaries)

    def test_abort_cleans_watches_and_locks(self) -> None:
        self.assertTrue(inbox_manager.watch("agent_C", ["weapon.py"]))
        self.assertTrue(workspace_manager.spawn("agent_C", ["weapon.py"]))
        self.assertEqual(self._watcher_count("agent_C"), 1)

        self.assertTrue(workspace_manager.abort("agent_C"))
        self.assertEqual(self._watcher_count("agent_C"), 0)
        self.assertEqual(lock_manager.get_agent_locks("agent_C"), set())

    def test_unauthorized_file_blocks_finish(self) -> None:
        """回归【P3】：越界拦截输出必须包含可直接复制的 vcs_lock / CLI 补锁与 abort 指令"""
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        wt_dir = self.repo_dir / ".worktrees" / "agent_A"
        (wt_dir / "hack.py").write_text("x = 1\n", encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = workspace_manager.finish("agent_A", "bad commit")
        out = buf.getvalue()
        self.assertFalse(ok)
        self.assertIn('vcs_lock(agent_id="agent_A", resources=["hack.py"])', out)
        self.assertIn("python lock_manager.py lock agent_A hack.py", out)
        self.assertIn('vcs_abort(agent_id="agent_A")', out)
        self.assertTrue(workspace_manager.abort("agent_A"))

    def test_spawn_auto_watches_local_python_dependencies(self) -> None:
        """spawn 锁定 .py 文件时，应自动订阅其导入的本地模块，无需手动 watch"""
        pkg_dir = self.repo_dir / "pkg"
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "helper.py").write_text("def boost(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        (pkg_dir / "player.py").write_text(
            "import json\nfrom weapon import Weapon\nfrom . import helper\n\ndef shoot():\n    return Weapon().fire(helper.boost(5))\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add pkg"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(workspace_manager.spawn("agent_B", ["pkg/player.py"]))
        self.assertEqual(self._watcher_count("agent_B"), 2)

        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 10, crit: bool = False) -> str:\n        return 'ok'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_A", "feat: add crit"))

        msgs = self._unread_messages("agent_B")
        self.assertEqual(len(msgs), 1)
        self.assertIn("Weapon.fire", msgs[0][2])
        self.assertTrue(workspace_manager.abort("agent_B"))

    def test_reap_respects_grace_and_protects_dirty_unmerged_and_live(self) -> None:
        """reap 只回收超过宽限期的空僵尸隔间；保护活跃、宽限期内、有未提交改动及有未合并提交的隔间"""
        for name in ("a.py", "b.py", "c.py", "d.py", "e.py"):
            (self.repo_dir / name).write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add files"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(workspace_manager.spawn("dead_clean_old", ["a.py"], ttl=300))
        self.assertTrue(workspace_manager.spawn("dead_clean_grace", ["b.py"], ttl=300))
        self.assertTrue(workspace_manager.spawn("dead_dirty_old", ["c.py"], ttl=300))
        self.assertTrue(workspace_manager.spawn("dead_committed_old", ["d.py"], ttl=300))
        self.assertTrue(workspace_manager.spawn("alive_worker", ["e.py"], ttl=300))

        # dead_dirty_old 留下未提交改动
        (self.repo_dir / ".worktrees" / "dead_dirty_old" / "c.py").write_text("x = 999\n", encoding="utf-8")
        # dead_committed_old 留下未合并提交
        dc_wt = self.repo_dir / ".worktrees" / "dead_committed_old"
        (dc_wt / "d.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "d.py"], cwd=dc_wt, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "unmerged work"], cwd=dc_wt, check=True, capture_output=True)

        now = time.time()
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'dead_clean_grace'",
                (now - 30,),
            )
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id IN ('dead_clean_old', 'dead_dirty_old', 'dead_committed_old')",
                (now - 700,),
            )
        finally:
            conn.close()

        # 默认 reap（grace=600, force=False）：仅清理已过宽限期且干净的 dead_clean_old
        reaped = workspace_manager.reap(dry_run=False, force=False)
        self.assertEqual(reaped, ["dead_clean_old"])
        self.assertFalse((self.repo_dir / ".worktrees" / "dead_clean_old").exists())
        self.assertTrue((self.repo_dir / ".worktrees" / "dead_clean_grace").exists())
        self.assertTrue((self.repo_dir / ".worktrees" / "dead_dirty_old").exists())
        self.assertTrue((self.repo_dir / ".worktrees" / "dead_committed_old").exists())
        self.assertTrue((self.repo_dir / ".worktrees" / "alive_worker").exists())

        # force=True 时清理所有已过期隔间，但仍不碰活跃的 alive_worker
        reaped_force = workspace_manager.reap(dry_run=False, force=True)
        self.assertEqual(
            sorted(reaped_force),
            ["dead_clean_grace", "dead_committed_old", "dead_dirty_old"],
        )
        self.assertTrue((self.repo_dir / ".worktrees" / "alive_worker").exists())
        self.assertTrue(workspace_manager.abort("alive_worker"))

    def test_reap_must_not_destroy_uncommitted_work_on_unrelated_spawn(self) -> None:
        """回归【12-1】：其他 Agent 常规 spawn 以及默认 reap 绝不得删除已过期隔间的未提交成果"""
        (self.repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo_dir / "b.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add ab"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(workspace_manager.spawn("victim", ["a.py"], ttl=300))
        victim_file = self.repo_dir / ".worktrees" / "victim" / "a.py"
        victim_file.write_text("x = 999  # important uncommitted work\n", encoding="utf-8")

        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'victim'",
                (time.time() - 700,),
            )
        finally:
            conn.close()

        # 另一个无关 Agent 执行 spawn，不得删除 victim
        self.assertTrue(workspace_manager.spawn("newbie", ["b.py"], ttl=300))
        self.assertTrue(victim_file.is_file(), "无关 spawn 绝不得删除 victim 的隔间")
        self.assertIn("x = 999", victim_file.read_text(encoding="utf-8"))

        # 显式非强制 reap 同样必须保护未提交成果
        self.assertEqual(workspace_manager.reap(dry_run=False, force=False), [])
        self.assertTrue(victim_file.is_file(), "非强制 reap 绝不得删除含未提交改动的隔间")

        self.assertTrue(workspace_manager.abort("newbie"))
        self.assertTrue(workspace_manager.abort("victim"))

    def test_grace_period_survives_other_agent_lock_gc(self) -> None:
        """回归【13-1】：A 锁刚过期后，其他 Agent 加锁触发 GC 不得架空 A 的 600s 宽限期，且保留行不误拦抢锁"""
        (self.repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo_dir / "b.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add ab"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(workspace_manager.spawn("agent_A", ["a.py"], ttl=300))
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'agent_A'",
                (time.time() - 10,),
            )
        finally:
            conn.close()

        # 另一 Agent 执行 spawn（内部触发 declare_lock GC），不得清掉 agent_A 的近期过期行
        self.assertTrue(workspace_manager.spawn("agent_B", ["b.py"], ttl=300))

        self.assertEqual(workspace_manager.reap(dry_run=True, force=False), [])
        self.assertEqual(workspace_manager.reap(dry_run=False, force=False), [])
        self.assertTrue((self.repo_dir / ".worktrees" / "agent_A").exists())

        # agent_A 已过期的 a.py 仍可被其他 Agent 正常抢锁接管，保留行不会误报冲突
        self.assertTrue(lock_manager.declare_lock("agent_B", ["a.py"], ttl=300))

        self.assertTrue(workspace_manager.abort("agent_B"))
        self.assertTrue(workspace_manager.abort("agent_A"))

    def test_reap_cleans_unregistered_ghost_shell(self) -> None:
        """回归【13-4】：空目录与失效 gitfile 空壳应可被 reap 回收，非空非 Git 目录维持保护"""
        wt_root = self.repo_dir / ".worktrees"
        ghost_empty = wt_root / "ghost_empty"
        ghost_dangling = wt_root / "ghost_dangling"
        ghost_with_files = wt_root / "ghost_with_files"
        ghost_empty.mkdir(parents=True)
        ghost_dangling.mkdir(parents=True)
        ghost_with_files.mkdir(parents=True)
        (ghost_dangling / ".git").write_text("gitdir: /nonexistent/worktree\n", encoding="utf-8")
        (ghost_with_files / "notes.txt").write_text("keep me\n", encoding="utf-8")

        candidates = workspace_manager.reap(dry_run=True, force=False)
        self.assertEqual(sorted(candidates), ["ghost_dangling", "ghost_empty"])

        cleaned = workspace_manager.reap(dry_run=False, force=False)
        self.assertEqual(sorted(cleaned), ["ghost_dangling", "ghost_empty"])
        self.assertFalse(ghost_empty.exists())
        self.assertFalse(ghost_dangling.exists())
        self.assertTrue(ghost_with_files.exists())

    def test_reap_and_abort_protect_foreign_git_repo(self) -> None:
        """回归【14-1】：.worktrees 下独立 Git 仓库（.git 为目录）绝不得被默认 reap 或直接 abort 误删"""
        foreign_dir = self.repo_dir / ".worktrees" / "foreign"
        foreign_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", str(self.repo_dir), str(foreign_dir)],
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
        )
        self.assertTrue((foreign_dir / ".git").is_dir())

        # 默认 reap（dry_run / 实跑）均应跳过外来仓库
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(workspace_manager.reap(dry_run=True, force=False), [])
            self.assertEqual(workspace_manager.reap(dry_run=False, force=False), [])
        self.assertIn("外来 Git 仓库", buf.getvalue())
        self.assertTrue(foreign_dir.exists())

        # 绕过 reap 直接调用 abort 同样拒绝删除外来仓库并返回 False
        self.assertFalse(workspace_manager.abort("foreign"))
        self.assertTrue(foreign_dir.exists())

        # 显式 force=True 才允许强制清理外来仓库
        self.assertEqual(workspace_manager.reap(dry_run=False, force=True), ["foreign"])
        self.assertFalse(foreign_dir.exists())

    def test_reap_large_grace_falls_back_to_mtime_after_gc(self) -> None:
        """回归【14-2】：锁行超出保留窗被 GC 后，传入大于保留窗的 grace_seconds 仍应按 mtime 保护"""
        (self.repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo_dir / "b.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add ab"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(workspace_manager.spawn("agent_A", ["a.py"], ttl=300))
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'agent_A'",
                (time.time() - 4000,),
            )
        finally:
            conn.close()

        # B spawn 触发 GC，清除超过 3600s 保留窗的 agent_A 过期锁行
        self.assertTrue(workspace_manager.spawn("agent_B", ["b.py"], ttl=300))

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            candidates = workspace_manager.reap(dry_run=True, force=False, grace_seconds=7200)
        self.assertEqual(candidates, [])
        self.assertIn("超过过期锁保留窗", buf.getvalue())

        self.assertTrue(workspace_manager.abort("agent_B"))
        self.assertTrue(workspace_manager.abort("agent_A"))

    def test_reap_does_not_report_failed_abort_as_reaped(self) -> None:
        """回归【14-3】：当 abort 返回 False 时，reap 不得把失败的清理计入返回列表"""
        self.assertTrue(workspace_manager.spawn("stuck_agent", ["weapon.py"], ttl=300))
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'stuck_agent'",
                (time.time() - 700,),
            )
        finally:
            conn.close()

        with mock.patch.object(workspace_manager, "abort", return_value=False):
            reaped = workspace_manager.reap(dry_run=False, force=False)
        self.assertEqual(reaped, [])

        self.assertTrue(workspace_manager.abort("stuck_agent"))

    def test_reap_recheck_skips_if_agent_renews_before_delete(self) -> None:
        """回归【14-4】：快照后、删除前若 Agent 刚刚续约，二次复查必须取消回收"""
        self.assertTrue(workspace_manager.spawn("renewed_agent", ["weapon.py"], ttl=300))
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'renewed_agent'",
                (time.time() - 700,),
            )
        finally:
            conn.close()

        with mock.patch.object(lock_manager, "get_agent_locks", return_value={"weapon.py"}):
            reaped = workspace_manager.reap(dry_run=False, force=False)
        self.assertEqual(reaped, [])
        self.assertTrue((self.repo_dir / ".worktrees" / "renewed_agent").exists())

        self.assertTrue(workspace_manager.abort("renewed_agent"))

    def test_status_separates_active_locks_from_retained_expired_locks(self) -> None:
        """回归【14-5】【14-6-2】：status 仅在活跃锁列表展示有效锁，仅有过期行时不报「完全空闲」"""
        (self.repo_dir / "other.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.py"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add other"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(lock_manager.declare_lock("agent_live", ["weapon.py"], ttl=300))
        self.assertTrue(lock_manager.declare_lock("agent_old", ["other.py"], ttl=300))
        conn = lock_manager.get_conn()
        try:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'agent_old'",
                (time.time() - 30,),
            )
        finally:
            conn.close()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lock_manager.status()
        out = buf.getvalue()
        self.assertIn("weapon.py -> agent_live", out)
        self.assertNotIn("other.py -> agent_old", out)
        self.assertIn("过期待清理：1 条（保留窗内）", out)

        # 释放活跃锁后，仅剩保留窗内过期行：不得再说「完全空闲，无锁」
        lock_manager.unlock("agent_live")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            lock_manager.status()
        out2 = buf2.getvalue()
        self.assertIn("无活跃锁", out2)
        self.assertNotIn("完全空闲", out2)
        self.assertIn("过期待清理：1 条（保留窗内）", out2)

        lock_manager.unlock("agent_old")


class HistorianTests(unittest.TestCase):
    """阶段四史官测试：Task ID 归组、语义边、淘汰过滤、防注入转义与安全导出"""

    def setUp(self) -> None:
        self._orig_cwd = Path.cwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self._tmp.name)
        _init_temp_repo(self.repo_dir)
        os.chdir(self.repo_dir)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmp.cleanup()

    def test_finish_records_task_metadata_and_renders_collapsible_view(self) -> None:
        """finish 应自动归档 task_id / fixes，并生成含 Mermaid 图和 <details> 的 Markdown 视图"""
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 20) -> str:\n        return f'hit {damage}'\n",
            encoding="utf-8",
        )
        self.assertTrue(
            workspace_manager.finish("agent_A", 'feat: "crit" damage v1', task_id="TASK-01")
        )
        first_sha = workspace_manager.run_git(["rev-parse", "HEAD"], cwd=self.repo_dir).stdout.strip()

        self.assertTrue(workspace_manager.spawn("agent_B", ["weapon.py"]))
        (self.repo_dir / ".worktrees" / "agent_B" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 25) -> str:\n        return f'hit {damage}'\n",
            encoding="utf-8",
        )
        self.assertTrue(
            workspace_manager.finish(
                "agent_B",
                "fix: cap damage overflow",
                task_id="TASK-01",
                fixes=first_sha[:8],
            )
        )

        commits = history_manager.fetch_commits(task_id="TASK-01")
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0]["commit_sha"], first_sha)
        self.assertEqual(commits[1]["fixes"], first_sha[:8])

        md = history_manager.render_markdown_view(task_id="TASK-01")
        self.assertIn("```mermaid", md)
        self.assertIn("flowchart TD", md)
        self.assertIn("-.->|fixes|", md)
        self.assertIn("<details>", md)
        self.assertIn("Task: TASK-01", md)
        self.assertNotIn('""crit""', md)

    def test_alternative_candidates_discarded_filtering_and_exact_prefix_mark(self) -> None:
        """平行探索支持标记 discarded，默认视图隐藏淘汰方案，前缀匹配不受 SQL 通配符影响"""
        self.assertTrue(
            history_manager.record_commit(
                commit_sha="aaaa1111aaaa1111",
                agent_id="agent_1",
                message="approach A: greedy",
                files=["algo.py"],
                task_id="TASK-02",
                status="merged",
            )
        )
        self.assertTrue(
            history_manager.record_commit(
                commit_sha="bbbb2222bbbb2222",
                agent_id="agent_2",
                message="approach B: dp",
                files=["algo.py"],
                task_id="TASK-02",
                alternative_to="aaaa1111",
                status="candidate",
            )
        )
        # 通配符字符必须被拒绝，不会误命中任意记录
        self.assertFalse(history_manager.mark_status("____", "discarded"))
        self.assertTrue(history_manager.mark_status("bbbb2222", "discarded"))

        default_md = history_manager.render_markdown_view(
            task_id="TASK-02", include_discarded=False, include_diff_stats=False
        )
        self.assertIn("approach A: greedy", default_md)
        self.assertNotIn("approach B: dp", default_md)

        full_md = history_manager.render_markdown_view(
            task_id="TASK-02", include_discarded=True, include_diff_stats=False
        )
        self.assertIn("approach B: dp", full_md)
        self.assertIn("-.->|alternative_to|", full_md)
        self.assertIn("classDef discarded", full_md)

    def test_markdown_view_escapes_html_fences_and_mermaid_backslash(self) -> None:
        """回归【15-1】【15-2】【16-1】【16-2】【16-5】【17-3】：结构防注入、围栏正文不二次转义、Mermaid 无反斜杠"""
        history_manager.record_commit(
            commit_sha="1111aaaa1111aaaa",
            agent_id="agent_A",
            message="feat: close card </details> here",
            files=["evil</details>.py", "bad`file.py"],
            task_id="TASK-INJ",
        )
        history_manager.record_commit(
            commit_sha="2222bbbb2222bbbb",
            agent_id="agent_B",
            message="feat: multiline\n<div class='x'>body</div>\n````nested",
            files=["weapon.py"],
            task_id="TASK-INJ",
        )
        history_manager.record_commit(
            commit_sha="3333cccc3333cccc",
            agent_id="agent_C",
            message="feat: ``` evil fence and path ends with backslash\\",
            files=["weapon.py"],
            task_id="TASK-INJ-2",
        )

        md = history_manager.render_markdown_view(include_diff_stats=False)

        # 逐行拆出围栏外文本与围栏内代码块，并验证全部围栏严格闭合
        outside_lines: list[str] = []
        fenced_blocks: list[tuple[str, str]] = []
        in_fence_len = 0
        cur_lang = ""
        cur_lines: list[str] = []
        for line in md.splitlines():
            stripped = line.lstrip()
            if in_fence_len == 0:
                if stripped.startswith("```"):
                    run = len(stripped) - len(stripped.lstrip("`"))
                    in_fence_len = run
                    cur_lang = stripped[run:].strip()
                    cur_lines = []
                    continue
                outside_lines.append(line)
            else:
                if stripped.startswith("`" * in_fence_len) and stripped.strip("`") == "":
                    fenced_blocks.append((cur_lang, "\n".join(cur_lines)))
                    in_fence_len = 0
                    continue
                cur_lines.append(line)

        self.assertEqual(in_fence_len, 0, "存在未闭合的代码围栏")
        outside_md = "\n".join(outside_lines)

        # 1. 围栏外 HTML 结构严格配对，标题与文件名均不含裸反引号
        self.assertEqual(outside_md.count("<details>"), 2)
        self.assertEqual(outside_md.count("</details>"), 2)
        self.assertEqual(outside_md.count("<summary>"), 2)
        self.assertEqual(outside_md.count("</summary>"), 2)
        self.assertIn("**补充说明：**", outside_md)
        self.assertNotIn("- 补充说明：", outside_md)
        for line in outside_lines:
            if line.startswith("### "):
                self.assertNotIn("`", line, f"标题行不应含裸反引号：{line}")
        self.assertIn("bad" + history_manager.BACKTICK_HTML_ENTITY + "file.py", outside_md)

        # 2. Mermaid 区块完全不含反斜杠
        mermaid_blocks = [body for lang, body in fenced_blocks if lang == "mermaid"]
        self.assertEqual(len(mermaid_blocks), 1)
        self.assertNotIn("\\", mermaid_blocks[0])

        # 3. 围栏正文保留原始 HTML，不二次转义为实体
        text_blocks = [body for lang, body in fenced_blocks if lang == "text"]
        self.assertEqual(len(text_blocks), 1)
        self.assertIn("<div class='x'>body</div>", text_blocks[0])
        self.assertIn("````nested", text_blocks[0])
        self.assertNotIn("&" + "lt;", text_blocks[0])

    def test_export_view_blocks_nested_internal_dirs_directories_and_overwrite(self) -> None:
        """回归【15-3】：拦截仓库外、嵌套 .git/.worktrees、已存在目录及非本工具产物覆盖"""
        history_manager.record_commit(
            commit_sha="cccc3333cccc3333",
            agent_id="agent_1",
            message="init task",
            files=["weapon.py"],
            task_id="TASK-03",
        )
        # 首次导出到新文件，及后续覆盖本工具生成的 REVIEW.md 均应成功
        history_manager.export_view(
            output_path="docs/REVIEW.md",
            task_id="TASK-03",
            include_diff_stats=False,
        )
        exported = self.repo_dir / "docs" / "REVIEW.md"
        self.assertTrue(exported.is_file())
        self.assertIn("Task: TASK-03", exported.read_text(encoding="utf-8"))
        history_manager.export_view(
            output_path="docs/REVIEW.md",
            task_id="TASK-03",
            include_diff_stats=False,
        )

        # 仓库外、顶层/嵌套 .git 与 .worktrees、以及已存在目录全部拒绝
        for bad_path in (
            "../escape.md",
            ".git/REVIEW.md",
            ".worktrees/REVIEW.md",
            "sub/.git/config.md",
            "sub/.worktrees/x.md",
            "docs",
        ):
            with self.assertRaises(ValueError, msg=f"应拒绝路径：{bad_path}"):
                history_manager.export_view(output_path=bad_path, include_diff_stats=False)

        # 已存在的源码文件 weapon.py 默认拒绝覆盖，force=True 才放行
        orig_weapon = (self.repo_dir / "weapon.py").read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            history_manager.export_view(output_path="weapon.py", include_diff_stats=False)
        self.assertEqual((self.repo_dir / "weapon.py").read_text(encoding="utf-8"), orig_weapon)

        history_manager.export_view(output_path="weapon.py", include_diff_stats=False, force=True)
        self.assertIn(history_manager.VIEW_MARKER, (self.repo_dir / "weapon.py").read_text(encoding="utf-8"))

    def test_record_commit_preserves_manual_status_on_conflict(self) -> None:
        """回归【15-5】：同一 SHA 重新登记且未显式传 status 时，不得冲掉人工 mark 的状态"""
        history_manager.record_commit(
            commit_sha="dddd4444dddd4444",
            agent_id="agent_1",
            message="v1",
            files=["weapon.py"],
            task_id="TASK-05",
        )
        self.assertTrue(history_manager.mark_status("dddd4444", "discarded"))

        # 重新登记不传 status：保留 discarded
        self.assertTrue(
            history_manager.record_commit(
                commit_sha="dddd4444dddd4444",
                agent_id="agent_1",
                message="v1 updated",
                files=["weapon.py"],
                task_id="TASK-05",
            )
        )
        rows = history_manager.fetch_commits(task_id="TASK-05", include_discarded=True)
        self.assertEqual(rows[0]["status"], "discarded")
        self.assertEqual(rows[0]["message"], "v1 updated")

        # 显式传入 status="merged" 时才更新状态
        self.assertTrue(
            history_manager.record_commit(
                commit_sha="dddd4444dddd4444",
                agent_id="agent_1",
                message="v1 restored",
                files=["weapon.py"],
                task_id="TASK-05",
                status="merged",
            )
        )
        rows2 = history_manager.fetch_commits(task_id="TASK-05", include_discarded=True)
        self.assertEqual(rows2[0]["status"], "merged")

    def test_task_id_rejects_slashes_and_dotdot_and_schema_version_recorded(self) -> None:
        """回归【15-7】：task_id 拒绝 '/' 与 '..'，并写入 history_schema_version"""
        self.assertFalse(history_manager.validate_task_id("team/task-1"))
        self.assertFalse(history_manager.validate_task_id("task..1"))
        self.assertTrue(history_manager.validate_task_id("TASK-01.2"))

        conn = history_manager.get_conn()
        try:
            ver = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'history_schema_version'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(ver)
        self.assertEqual(int(ver[0]), history_manager.HISTORY_SCHEMA_VERSION)

    def test_finish_warns_clearly_when_history_recording_fails(self) -> None:
        """回归【15-4】【16-4】【17-1】：史官归档抛错时输出跨 shell 无引号的 --from-git 补录命令，且实跑可无损恢复"""
        self.assertTrue(workspace_manager.spawn("agent_A", ["weapon.py"]))
        (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 30) -> str:\n        return 'ok'\n",
            encoding="utf-8",
        )
        tricky_msg = 'feat: "quoted"\nline2 with $var and `tick`'
        buf = io.StringIO()
        with mock.patch.object(history_manager, "record_commit", side_effect=RuntimeError("disk full")):
            with contextlib.redirect_stdout(buf):
                ok = workspace_manager.finish("agent_A", tricky_msg, task_id="TASK-ERR")
        self.assertTrue(ok)
        out = buf.getvalue()
        self.assertIn("已合并但未归档", out)

        retry_lines = [line for line in out.splitlines() if "history_manager.py record" in line]
        self.assertEqual(len(retry_lines), 1)
        retry_cmd = retry_lines[0].split("：", 1)[1].strip()
        # 补录命令不含任何引号或反斜杠，PowerShell 与 POSIX shell 均可直接粘贴
        self.assertIn("--from-git", retry_cmd)
        self.assertNotIn('"', retry_cmd)
        self.assertNotIn("\\", retry_cmd)

        # 直接运行打印出的补录参数，验证可无损还原完整提交说明与改动文件
        tokens = retry_cmd.split()
        res = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT_DIR / "history_manager.py"), *tokens[2:]],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = history_manager.fetch_commits(task_id="TASK-ERR")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message"], tricky_msg)
        self.assertEqual(rows[0]["files"], ["weapon.py"])

    def test_record_cli_message_file_supports_quotes_and_newlines(self) -> None:
        """回归【17-1】：CLI record --message-file 支持跨 shell 写入含引号与换行的说明"""
        msg_file = self.repo_dir / "commit_msg.txt"
        content = 'feat: "alpha"\nline2: $env:PATH & `backtick`'
        msg_file.write_text(content, encoding="utf-8")

        res = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(SCRIPT_DIR / "history_manager.py"),
                "record",
                "eeee5555eeee5555",
                "agent_F",
                "--message-file",
                str(msg_file),
                "--task",
                "TASK-FILE",
                "--files",
                "weapon.py",
            ],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = history_manager.fetch_commits(task_id="TASK-FILE")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message"], content)


class ConcurrencyTests(unittest.TestCase):
    """进程级并发测试：验证 SQLite 串行化与主工作区合并互斥。"""

    AGENTS = 4

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-b", "main")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Tester")
        (self.repo / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
        for i in range(1, self.AGENTS + 1):
            (self.repo / f"f{i}.py").write_text(
                f"def fn{i}(x):\n    return x\n", encoding="utf-8"
            )
        self._git("add", ".")
        self._git("commit", "-m", "init")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def _cmd(self, script: str, *args: str) -> list[str]:
        return [sys.executable, "-X", "utf8", str(SCRIPT_DIR / script), *args]

    def _run(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._cmd(script, *args),
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _popen(self, script: str, *args: str) -> subprocess.Popen:
        return subprocess.Popen(
            self._cmd(script, *args),
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _db(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.repo / ".git" / "repo.db"))

    def test_concurrent_notify_no_message_loss(self) -> None:
        """8 个进程同时向同一 watcher 投递，消息一条都不能丢"""
        self._run("inbox_manager.py", "watch", "watcher", "f1.py")

        procs = [
            self._popen("inbox_manager.py", "notify", f"sender_{i}", "f1.py", f"msg{i}")
            for i in range(8)
        ]
        for p in procs:
            p.communicate()

        with self._db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM inbox WHERE recipient='watcher'"
            ).fetchone()[0]
        self.assertEqual(n, 8)

    def test_concurrent_watch_no_subscription_loss(self) -> None:
        """8 个进程同时关注不同文件，订阅一条都不能丢"""
        targets = [f"m{i}.py" for i in range(8)]
        procs = [
            self._popen("inbox_manager.py", "watch", "watcher2", t) for t in targets
        ]
        for p in procs:
            p.communicate()

        with self._db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM watchers WHERE agent_id='watcher2'"
            ).fetchone()[0]
        self.assertEqual(n, 8)

    def test_concurrent_spawn_single_winner(self) -> None:
        """多个进程抢同一文件，只能有一个拿到锁"""
        procs = [
            self._popen("workspace_manager.py", "spawn", f"r{i}", "f1.py")
            for i in range(4)
        ]
        winners = 0
        outputs = []
        for p in procs:
            out, _ = p.communicate()
            outputs.append((p.returncode, out.strip()))
            if p.returncode == 0 and "开房成功" in out:
                winners += 1

        self.assertEqual(winners, 1, f"outputs={outputs}")
        with self._db() as conn:
            holders = conn.execute(
                "SELECT agent_id FROM locks WHERE resource='f1.py'"
            ).fetchall()
        self.assertEqual(len(holders), 1)

    def test_concurrent_finish_all_succeed(self) -> None:
        """4 个进程同时 finish 应当全部成功合并、史官零丢失归档、清理隔间并释放锁"""
        for i in range(1, self.AGENTS + 1):
            agent = f"agent_{i}"
            self.assertEqual(
                self._run("workspace_manager.py", "spawn", agent, f"f{i}.py").returncode,
                0,
            )
            (self.repo / ".worktrees" / agent / f"f{i}.py").write_text(
                f"def fn{i}(x, y):\n    return x + y\n", encoding="utf-8"
            )

        procs = [
            self._popen(
                "workspace_manager.py", "finish", f"agent_{i}", f"feat: {i}", "--task", "TASK-CONC"
            )
            for i in range(1, self.AGENTS + 1)
        ]
        failures = []
        for i, p in enumerate(procs, start=1):
            out, _ = p.communicate()
            if p.returncode != 0:
                failures.append((i, out.strip()))

        self.assertEqual(failures, [], f"并发 finish 存在失败：{failures}")

        with self._db() as conn:
            remaining_locks = conn.execute("SELECT COUNT(*) FROM locks").fetchone()[0]
            remaining_mutex = conn.execute("SELECT COUNT(*) FROM merge_mutex").fetchone()[0]
            recorded_commits = conn.execute(
                "SELECT COUNT(*) FROM task_commits WHERE task_id='TASK-CONC'"
            ).fetchone()[0]
        self.assertEqual(remaining_locks, 0)
        self.assertEqual(remaining_mutex, 0)
        self.assertEqual(recorded_commits, self.AGENTS)


@unittest.skipUnless(HAS_MCP, "mcp package not installed")
class McpServerTests(unittest.TestCase):
    """MCP Server 封装、无阻塞线程路由、限长安全点注入、显式心跳、史官视图与 stdio JSON-RPC 测试"""

    def setUp(self) -> None:
        self._orig_cwd = Path.cwd()
        self._orig_env = os.environ.get("AGENT_VCS_REPO")
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self._tmp.name)
        _init_temp_repo(self.repo_dir)
        os.environ["AGENT_VCS_REPO"] = str(self.repo_dir)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        if self._orig_env is None:
            os.environ.pop("AGENT_VCS_REPO", None)
        else:
            os.environ["AGENT_VCS_REPO"] = self._orig_env
        self._tmp.cleanup()

    def test_mcp_tools_stdout_isolated_workflow(self) -> None:
        import mcp_server

        leaked_stdout = io.StringIO()
        with contextlib.redirect_stdout(leaked_stdout):
            watch_out = mcp_server.vcs_watch("agent_B", ["weapon.py"])
            spawn_out = mcp_server.vcs_spawn("agent_A", ["weapon.py"])
            (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
                "class Weapon:\n    def fire(self, damage: int = 10, crit: bool = True) -> str:\n        return 'ok'\n",
                encoding="utf-8",
            )
            finish_out = mcp_server.vcs_finish("agent_A", "feat: mcp finish", task_id="TASK-MCP")
            inbox_out = mcp_server.vcs_inbox("agent_B")
            ack_out = mcp_server.vcs_ack("agent_B", ack_all=True)

        self.assertEqual(leaked_stdout.getvalue(), "", "MCP 工具调用不应向真实 stdout 打印任何内容")
        self.assertIn("已关注", watch_out)
        self.assertIn("开房成功", spawn_out)
        self.assertIn("交货成功", finish_out)
        self.assertIn("Weapon.fire", inbox_out)
        self.assertIn("已确认 1 条消息", ack_out)

    def test_mcp_historian_tools_workflow(self) -> None:
        """通过 MCP vcs_finish / vcs_history / vcs_review_view / vcs_mark_commit 端到端归档并导出视图"""
        import mcp_server

        mcp_server.vcs_spawn("agent_A", ["weapon.py"])
        (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 42) -> str:\n        return 'ok'\n",
            encoding="utf-8",
        )
        finish_out = mcp_server.vcs_finish("agent_A", "feat: boost weapon", task_id="TASK-99")
        self.assertIn("TASK-99", finish_out)

        hist_out = mcp_server.vcs_history(task_id="TASK-99")
        self.assertIn("任务 TASK-99", hist_out)
        self.assertIn("feat: boost weapon", hist_out)

        inline_md = mcp_server.vcs_review_view(task_id="TASK-99")
        self.assertIn("```mermaid", inline_md)
        self.assertIn("Task: TASK-99", inline_md)

        view_out = mcp_server.vcs_review_view(task_id="TASK-99", output_path="REVIEW.md")
        self.assertIn("已导出任务审查视图", view_out)
        review_file = self.repo_dir / "REVIEW.md"
        self.assertTrue(review_file.is_file())
        self.assertIn("Task: TASK-99", review_file.read_text(encoding="utf-8"))

        sha = workspace_manager.run_git(["rev-parse", "HEAD"], cwd=self.repo_dir).stdout.strip()
        mark_out = mcp_server.vcs_mark_commit(sha[:8], "candidate")
        self.assertIn("candidate", mark_out)

    def test_mcp_review_view_bounds_large_inline_output(self) -> None:
        """回归【15-6】：提交数超过 MCP 内联阈值时自动降级为任务摘要并提示落盘"""
        import mcp_server

        os.chdir(self.repo_dir)
        for i in range(25):
            history_manager.record_commit(
                commit_sha=f"aa{i:06d}bbbbcccc",
                agent_id="agent_A",
                message=f"commit #{i}",
                files=["weapon.py"],
                task_id="TASK-BIG",
            )

        out = mcp_server.vcs_review_view()
        self.assertIn("超过 MCP 内联阈值", out)
        self.assertIn('output_path="REVIEW.md"', out)
        self.assertNotIn("```mermaid", out)

    def test_mcp_concurrent_calls_no_stdout_crosstalk(self) -> None:
        """回归【9-1】：8 个线程并发调用 vcs_inspect，结果不得串台或丢失"""
        import mcp_server

        (self.repo_dir / "mod_a.py").write_text("def alpha(x: int) -> int:\n    return x\n", encoding="utf-8")
        (self.repo_dir / "mod_b.py").write_text("def beta(y: str) -> str:\n    return y\n", encoding="utf-8")

        def _invoke(idx: int) -> tuple[int, str, str]:
            kind = "A" if idx % 2 == 0 else "B"
            target = "mod_a.py" if kind == "A" else "mod_b.py"
            return idx, kind, mcp_server.vcs_inspect(target)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_invoke, range(8)))

        for idx, kind, out in results:
            if kind == "A":
                self.assertIn("alpha", out, f"线程 {idx} 丢失 alpha：{out}")
                self.assertNotIn("beta", out, f"线程 {idx} 串台到 beta：{out}")
            else:
                self.assertIn("beta", out, f"线程 {idx} 丢失 beta：{out}")
                self.assertNotIn("alpha", out, f"线程 {idx} 串台到 alpha：{out}")

    def test_mcp_concurrent_calls_do_not_block_each_other(self) -> None:
        """回归【10-1】：慢任务不得阻塞并发的快速工具调用，且输出彼此完全隔离"""
        import mcp_server

        started = threading.Event()
        slow_out: list[str] = []

        def _slow_job() -> None:
            print("slow_begin")
            started.set()
            time.sleep(0.45)
            print("slow_end")

        t = threading.Thread(
            target=lambda: slow_out.append(mcp_server._capture_call(_slow_job))
        )
        t.start()
        self.assertTrue(started.wait(timeout=2.0))

        t0 = time.monotonic()
        fast_out = mcp_server._capture_call(lambda: print("fast_only"))
        fast_elapsed = time.monotonic() - t0
        t.join(timeout=3.0)

        self.assertLess(fast_elapsed, 0.25, f"快速调用被慢调用串行阻塞了：{fast_elapsed:.3f}s")
        self.assertEqual(fast_out, "fast_only")
        self.assertEqual(slow_out[0], "slow_begin\nslow_end")

    def test_mcp_safepoint_injection_and_folding(self) -> None:
        """回归【10-3】：安全点置顶注入且超限时仅展开最新 2 条并折叠其余"""
        import mcp_server

        mcp_server.vcs_watch("agent_B", ["weapon.py"])
        for i in range(1, 7):
            inbox_manager.notify_watchers("agent_A", "weapon.py", f"change_{i}")

        injected = mcp_server.vcs_heartbeat("agent_B")
        self.assertIn("[安全点提醒]", injected)
        self.assertIn("有 6 条未读上游变更", injected)
        self.assertIn("change_6", injected)
        self.assertIn("change_5", injected)
        self.assertNotIn("change_1", injected)
        self.assertIn("另有 4 条较早变更", injected)
        self.assertLess(injected.index("[安全点提醒]"), injected.index("[心跳]"))

        mcp_server.vcs_ack("agent_B", ack_all=True)
        clean = mcp_server.vcs_heartbeat("agent_B")
        self.assertNotIn("[安全点提醒]", clean)

    def test_mcp_heartbeat_extends_without_shortening_and_other_tools_never_renew(self) -> None:
        """回归【10-2】【10-4】【12-3】：仅显式心跳续约且只延不缩；只读及 inbox/ack 绝不续约"""
        import mcp_server

        (self.repo_dir / "other.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.py"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add other"], cwd=self.repo_dir, check=True, capture_output=True)

        mcp_server.vcs_spawn("agent_short", ["weapon.py"], ttl=5)
        mcp_server.vcs_spawn("agent_long", ["other.py"], ttl=1000)

        mcp_server.vcs_status()
        mcp_server.vcs_inspect("weapon.py")
        mcp_server.vcs_inbox("agent_short")
        mcp_server.vcs_ack("agent_short", ack_all=True)
        with closing(sqlite3.connect(self.repo_dir / ".git" / "repo.db")) as conn:
            before_beat = conn.execute(
                "SELECT expires_at FROM locks WHERE agent_id = 'agent_short'"
            ).fetchone()[0]
        self.assertLess(before_beat - time.time(), 10, "只读、inbox、ack 工具均不应触发自动续约")

        mcp_server.vcs_heartbeat("agent_short", ttl=300)
        mcp_server.vcs_heartbeat("agent_long", ttl=300)

        now = time.time()
        with closing(sqlite3.connect(self.repo_dir / ".git" / "repo.db")) as conn:
            short_exp = conn.execute(
                "SELECT expires_at FROM locks WHERE agent_id = 'agent_short'"
            ).fetchone()[0]
            long_exp = conn.execute(
                "SELECT expires_at FROM locks WHERE agent_id = 'agent_long'"
            ).fetchone()[0]

        self.assertGreater(short_exp - now, 200, "短租约应被心跳续期至至少 300s")
        self.assertGreater(long_exp - now, 900, "长租约不应被心跳缩短")

        mcp_server.vcs_abort("agent_short")
        mcp_server.vcs_abort("agent_long")

    def test_mcp_reap_respects_grace_and_recovers_expired_clean_workspace(self) -> None:
        """通过 MCP vcs_reap 验证宽限期保护，并在超过宽限期后回收空僵尸隔间"""
        import mcp_server

        mcp_server.vcs_spawn("ghost_agent", ["weapon.py"], ttl=300)
        with closing(sqlite3.connect(self.repo_dir / ".git" / "repo.db")) as conn:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'ghost_agent'",
                (time.time() - 10,),
            )
            conn.commit()

        # 刚过期 10 秒，未满默认 600 秒宽限期 -> 应跳过保护
        in_grace = mcp_server.vcs_reap()
        self.assertIn("宽限期", in_grace)
        self.assertTrue((self.repo_dir / ".worktrees" / "ghost_agent").exists())

        # 超过宽限期后 -> 正常回收
        with closing(sqlite3.connect(self.repo_dir / ".git" / "repo.db")) as conn:
            conn.execute(
                "UPDATE locks SET expires_at = ? WHERE agent_id = 'ghost_agent'",
                (time.time() - 700,),
            )
            conn.commit()

        out = mcp_server.vcs_reap()
        self.assertIn("ghost_agent", out)
        self.assertFalse((self.repo_dir / ".worktrees" / "ghost_agent").exists())

    def test_mcp_heartbeat_warns_when_worktree_behind_main(self) -> None:
        """回归【P1】【18-1】【18-2】【19-1】：上游合并后仅显式心跳出 [同步提醒]（含 stash 提示），非心跳工具不重复提醒"""
        import mcp_server

        (self.repo_dir / "other.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.py"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add other"], cwd=self.repo_dir, check=True, capture_output=True)

        mcp_server.vcs_watch("agent_B", ["weapon.py"])
        mcp_server.vcs_spawn("agent_B", ["other.py"])
        mcp_server.vcs_spawn("agent_A", ["weapon.py"])
        (self.repo_dir / ".worktrees" / "agent_A" / "weapon.py").write_text(
            "class Weapon:\n    def fire(self, damage: int = 99) -> str:\n        return 'ok'\n",
            encoding="utf-8",
        )
        mcp_server.vcs_finish("agent_A", "feat: bump damage")

        # 回归【18-2】【19-1】：未 ack 时调用非心跳工具只出 [安全点提醒]，不得重复出 [同步提醒]
        lock_out = mcp_server.vcs_lock("agent_B", ["other.py"])
        self.assertIn("[安全点提醒]", lock_out)
        self.assertNotIn("[同步提醒]", lock_out)

        # 显式心跳同时给出 [安全点提醒] + [同步提醒]（含脏隔间 stash 提示）
        beat_out = mcp_server.vcs_heartbeat("agent_B")
        self.assertIn("[安全点提醒]", beat_out)
        self.assertIn("[同步提醒]", beat_out)
        self.assertIn('git -C ".worktrees/agent_B" merge main', beat_out)
        self.assertIn("git stash", beat_out)
        mcp_server.vcs_abort("agent_B")

    def test_mcp_failed_tool_sets_is_error(self) -> None:
        """回归【P2】：底层返回 False 时，MCP 工具必须抛 ToolError 并在 stdio 协议层置 isError=true"""
        import mcp_server

        with self.assertRaises(mcp_server.ToolError) as ctx:
            mcp_server.vcs_finish("ghost_no_such_agent", "should fail")
        self.assertIn("找不到 ghost_no_such_agent 的工作区", str(ctx.exception))

        env = os.environ.copy()
        env["AGENT_VCS_REPO"] = str(self.repo_dir)
        env["PYTHONUTF8"] = "1"
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(SCRIPT_DIR / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "unittest", "version": "1.0"},
                },
            }) + "\n")
            proc.stdin.flush()
            proc.stdout.readline()

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "vcs_finish",
                    "arguments": {"agent_id": "ghost_no_such_agent", "message": "should fail"},
                },
            }) + "\n")
            proc.stdin.flush()

            resp = None
            for _ in range(10):
                line = proc.stdout.readline()
                if not line:
                    break
                parsed = json.loads(line)
                if parsed.get("id") == 2:
                    resp = parsed
                    break
            self.assertIsNotNone(resp)
            self.assertTrue(resp.get("result", {}).get("isError"), f"期望 isError=True，实际：{resp}")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.terminate()
            proc.wait(timeout=5)

    def test_mcp_stdio_jsonrpc_handshake(self) -> None:
        env = os.environ.copy()
        env["AGENT_VCS_REPO"] = str(self.repo_dir)
        env["PYTHONUTF8"] = "1"

        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(SCRIPT_DIR / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "unittest", "version": "1.0"},
                },
            }
            proc.stdin.write(json.dumps(init_req) + "\n")
            proc.stdin.flush()

            init_line = proc.stdout.readline()
            init_resp = json.loads(init_line)
            self.assertEqual(init_resp.get("id"), 1)
            self.assertIn("result", init_resp)

            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            )
            call_req = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "vcs_status", "arguments": {}},
            }
            proc.stdin.write(json.dumps(call_req) + "\n")
            proc.stdin.flush()

            call_resp = None
            for _ in range(10):
                line = proc.stdout.readline()
                self.assertTrue(line, "MCP Server 提前关闭了 stdout")
                parsed = json.loads(line)
                if parsed.get("id") == 2:
                    call_resp = parsed
                    break

            self.assertIsNotNone(call_resp)
            self.assertIn("repo.db", json.dumps(call_resp, ensure_ascii=False))
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.terminate()
            proc.wait(timeout=5)



class V11FeatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = Path.cwd()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self._tmp.name)
        _init_temp_repo(self.repo_dir)
        os.chdir(self.repo_dir)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmp.cleanup()

    def test_spawn_task_id_inheritance_override_and_cleanup(self) -> None:
        # 1. 非法 task_id 提前拦截，不占锁也不建 worktree
        self.assertFalse(
            workspace_manager.spawn("agent_bad", ["weapon.py"], task_id="bad/task")
        )
        self.assertEqual(lock_manager.get_agent_locks("agent_bad"), set())
        self.assertFalse((self.repo_dir / ".worktrees" / "agent_bad").exists())

        # 2. spawn 绑定 task_id，finish 不传参自动继承，完工后自动清理绑定
        self.assertTrue(
            workspace_manager.spawn("agent_a", ["weapon.py"], task_id="TASK-INHERIT", auto_watch=False)
        )
        self.assertEqual(history_manager.get_agent_task("agent_a"), "TASK-INHERIT")
        wt_a = self.repo_dir / ".worktrees" / "agent_a"
        (wt_a / "weapon.py").write_text("class Weapon:\n    pass\n", encoding="utf-8")
        self.assertTrue(workspace_manager.finish("agent_a", "feat: inherit task id"))
        self.assertIsNone(history_manager.get_agent_task("agent_a"))
        rows = history_manager.fetch_commits(task_id="TASK-INHERIT")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["agent_id"], "agent_a")

        # 3. finish 显式传 task_id 覆盖开工绑定
        self.assertTrue(
            workspace_manager.spawn("agent_b", ["weapon.py"], task_id="TASK-OLD", auto_watch=False)
        )
        wt_b = self.repo_dir / ".worktrees" / "agent_b"
        (wt_b / "weapon.py").write_text("class Weapon:\n    power = 99\n", encoding="utf-8")
        self.assertTrue(workspace_manager.finish("agent_b", "feat: override task", task_id="TASK-NEW"))
        self.assertIsNone(history_manager.get_agent_task("agent_b"))
        self.assertEqual(len(history_manager.fetch_commits(task_id="TASK-NEW")), 1)
        self.assertEqual(len(history_manager.fetch_commits(task_id="TASK-OLD")), 0)

        # 4. abort 时自动清理任务绑定
        self.assertTrue(
            workspace_manager.spawn("agent_c", ["weapon.py"], task_id="TASK-ABORT", auto_watch=False)
        )
        self.assertEqual(history_manager.get_agent_task("agent_c"), "TASK-ABORT")
        self.assertTrue(workspace_manager.abort("agent_c"))
        self.assertIsNone(history_manager.get_agent_task("agent_c"))

    def test_review_html_dual_view_xss_and_path_safety(self) -> None:
        import review_html

        self.assertTrue(
            workspace_manager.spawn("agent_x", ["weapon.py"], task_id="TASK-HTML", auto_watch=False)
        )
        wt_x = self.repo_dir / ".worktrees" / "agent_x"
        (wt_x / "weapon.py").write_text(
            "class Weapon:\n    def fire(self):\n        return '</script>boom'\n",
            encoding="utf-8",
        )
        self.assertTrue(workspace_manager.finish("agent_x", "fix: guard </script> tag"))

        out = review_html.export_html_view("REVIEW.html")
        self.assertEqual(out.resolve(), (self.repo_dir / "REVIEW.html").resolve())
        content = out.read_text(encoding="utf-8")
        self.assertIn(review_html.HTML_MARKER, content)
        self.assertIn("main_timeline", content)
        self.assertIn("TASK-HTML", content)
        # 确认 </script> 已被转义，不会提前闭合 JSON script 标签
        payload_start = content.index('<script id="review-data" type="application/json">')
        payload_end = content.index("</script>", payload_start)
        payload_raw = content[
            payload_start + len('<script id="review-data" type="application/json">') : payload_end
        ]
        parsed = json.loads(payload_raw)
        self.assertEqual(len(parsed["commits"]), 1)
        self.assertIn("weapon.py", parsed["commits"][0]["patch"])
        self.assertGreaterEqual(len(parsed["main_timeline"]), 2)

        # 允许覆盖自身生成的 REVIEW.html
        review_html.export_html_view("REVIEW.html")

        # 拒绝覆盖非本工具生成文件，force=True 时放行
        manual = self.repo_dir / "manual.html"
        manual.write_text("<html><body>handwritten</body></html>", encoding="utf-8")
        with self.assertRaises(ValueError):
            review_html.export_html_view("manual.html")
        review_html.export_html_view("manual.html", force=True)

        # 拒绝仓库外路径与受保护内部目录
        with self.assertRaises(ValueError):
            review_html.export_html_view("../escape.html")
        with self.assertRaises(ValueError):
            review_html.export_html_view(".git/evil.html")
        with self.assertRaises(ValueError):
            review_html.export_html_view(".worktrees/evil.html")

    def test_cli_and_mcp_html_review_view(self) -> None:
        self.assertTrue(
            workspace_manager.spawn("agent_cli", ["weapon.py"], task_id="TASK-CLI", auto_watch=False)
        )
        wt = self.repo_dir / ".worktrees" / "agent_cli"
        (wt / "weapon.py").write_text("class Weapon:\n    cli = True\n", encoding="utf-8")
        self.assertTrue(workspace_manager.finish("agent_cli", "feat: cli html export"))

        res = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "history_manager.py"), "view", "--format", "html", "-o", "cli_review.html"],
            cwd=self.repo_dir,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertTrue((self.repo_dir / "cli_review.html").exists())

        if HAS_MCP:
            import mcp_server

            ok_msg = mcp_server.vcs_review_view(format="html", output_path="mcp_review.html")
            self.assertIn("mcp_review.html", ok_msg)
            self.assertTrue((self.repo_dir / "mcp_review.html").exists())

            with self.assertRaises(Exception):
                mcp_server.vcs_review_view(format="pdf")


    def test_review_html_non_ff_merge_commit_has_diff(self) -> None:
        """回归【21-2】：多 Agent 并发导致的非快进 merge commit 在 HTML 视图中必须正常输出 Diff"""
        import review_html

        (self.repo_dir / "other.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.py"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "chore: add other"], cwd=self.repo_dir, check=True, capture_output=True)

        # 两个 Agent 同时基于同一基线开工，先后 finish 触发第 2 次非快进 merge commit
        self.assertTrue(workspace_manager.spawn("agent_m1", ["weapon.py"], task_id="TASK-MERGE", auto_watch=False))
        self.assertTrue(workspace_manager.spawn("agent_m2", ["other.py"], task_id="TASK-MERGE", auto_watch=False))

        (self.repo_dir / ".worktrees" / "agent_m1" / "weapon.py").write_text("class Weapon:\n    v = 1\n", encoding="utf-8")
        self.assertTrue(workspace_manager.finish("agent_m1", "feat: update weapon"))

        (self.repo_dir / ".worktrees" / "agent_m2" / "other.py").write_text("x = 2\n", encoding="utf-8")
        self.assertTrue(workspace_manager.finish("agent_m2", "feat: update other (non-ff merge)"))

        rows = history_manager.fetch_commits(task_id="TASK-MERGE")
        self.assertEqual(len(rows), 2)
        merge_sha = rows[1]["commit_sha"]
        parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", merge_sha],
            cwd=self.repo_dir,
            encoding="utf-8",
            capture_output=True,
            check=True,
        ).stdout.strip().split()
        self.assertGreaterEqual(len(parents), 3, "预期第二条提交为非快进 merge commit")

        html_text = review_html.render_html_view(task_id="TASK-MERGE")
        start = html_text.index('<script id="review-data" type="application/json">')
        end = html_text.index("</script>", start)
        payload = json.loads(
            html_text[start + len('<script id="review-data" type="application/json">') : end]
        )
        merge_commit = next(c for c in payload["commits"] if c["sha"] == merge_sha)
        self.assertIn("other.py", merge_commit["patch"])
        self.assertIn("+x = 2", merge_commit["patch"])


    def test_multilang_cpp_and_verilog_interface_diff_and_notifications(self) -> None:
        """验证 C/C++ 与 Verilog 接口签名提取、注释不污染行号及内部改动跳过通知"""
        import ast_analyzer

        cpp_old = (
            "// 头部注释含 { 符号\n"
            "class Blaster {\n"
            "public:\n"
            "    int Fire(int power) const { return power; }\n"
            "};\n"
        )
        # 仅修改注释与函数体内部实现，对外接口不变
        cpp_same_iface = (
            "// 修改后的注释 /* 花括号 } */\n"
            "class Blaster {\n"
            "public:\n"
            "    int Fire(int power) const { int bonus = 1; return power + bonus; }\n"
            "};\n"
        )
        diff_same = ast_analyzer.diff_sources(cpp_old, cpp_same_iface, file_path="blaster.cpp")
        self.assertFalse(diff_same["has_changes"])

        # 修改函数签名（新增参数）
        cpp_new_iface = (
            "class Blaster {\n"
            "public:\n"
            "    int Fire(int power, bool crit) const { return power; }\n"
            "};\n"
        )
        diff_mod = ast_analyzer.diff_sources(cpp_old, cpp_new_iface, file_path="blaster.cpp")
        self.assertTrue(diff_mod["has_changes"])
        self.assertEqual(len(diff_mod["modified"]), 1)

        # Verilog 端口不变仅改内部赋值 -> 无接口变动；改端口 -> 有接口变动
        v_old = "module alu_top(input wire [7:0] a, output wire [7:0] y);\nassign y = a;\nendmodule\n"
        v_same = "module alu_top(input wire [7:0] a, output wire [7:0] y);\n// 内部逻辑微调\nwire [7:0] tmp = a;\nassign y = tmp;\nendmodule\n"
        self.assertFalse(ast_analyzer.diff_sources(v_old, v_same, file_path="alu_top.v")["has_changes"])

        v_changed = "module alu_top(input wire [7:0] a, input wire en, output wire [7:0] y);\nassign y = en ? a : 8'd0;\nendmodule\n"
        self.assertTrue(ast_analyzer.diff_sources(v_old, v_changed, file_path="alu_top.v")["has_changes"])

        # 端到端验证 _notify_merged_changes 对 .cpp 内部改动跳过通知、签名改动投递通知
        (self.repo_dir / "blaster.cpp").write_text(cpp_old, encoding="utf-8")
        subprocess.run(["git", "add", "blaster.cpp"], cwd=self.repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "chore: add blaster.cpp"], cwd=self.repo_dir, check=True, capture_output=True)

        self.assertTrue(inbox_manager.watch("observer", ["blaster.cpp"]))
        self.assertTrue(workspace_manager.spawn("worker_c", ["blaster.cpp"], task_id="TASK-CPP", auto_watch=False))
        (self.repo_dir / ".worktrees" / "worker_c" / "blaster.cpp").write_text(cpp_same_iface, encoding="utf-8")
        self.assertTrue(workspace_manager.finish("worker_c", "refactor: internal only"))

        buf_empty = io.StringIO()
        with contextlib.redirect_stdout(buf_empty):
            inbox_manager.check_inbox("observer")
        self.assertNotIn("blaster.cpp", buf_empty.getvalue())
        self.assertNotIn("Fire", buf_empty.getvalue())

        self.assertTrue(workspace_manager.spawn("worker_c2", ["blaster.cpp"], task_id="TASK-CPP", auto_watch=False))
        (self.repo_dir / ".worktrees" / "worker_c2" / "blaster.cpp").write_text(cpp_new_iface, encoding="utf-8")
        self.assertTrue(workspace_manager.finish("worker_c2", "feat: add crit param"))

        buf_notified = io.StringIO()
        with contextlib.redirect_stdout(buf_notified):
            inbox_manager.check_inbox("observer")
        out_notified = buf_notified.getvalue()
        self.assertIn("blaster.cpp", out_notified)
        self.assertIn("Fire", out_notified)


    def test_multilang_cpp_ctors_operators_defaults_and_verilog_functions(self) -> None:
        """回归【22-1】【22-2】【22-3】【22-4】：C++ 构造/运算符/字符串默认参数/类型行号，以及 Verilog function 与进制字面量"""
        import ast_analyzer

        # 22-1: C++ 构造函数（含单行类与成员初始化列表）与运算符重载
        ctor_old = "class Token { public: Token(int x); Token& operator=(const Token& rhs); bool operator==(const Token& o) const; };\n"
        ctor_new_param = "class Token { public: Token(int x, int y); Token& operator=(const Token& rhs); bool operator==(const Token& o) const; };\n"
        ctor_new_op = "class Token { public: Token(int x); Token& operator=(Token&& rhs) noexcept; bool operator==(const Token& o) const; };\n"
        diff_ctor = ast_analyzer.diff_sources(ctor_old, ctor_new_param, file_path="token.hpp")
        self.assertTrue(diff_ctor["has_changes"], "构造函数改参必须被检出")
        self.assertIn("Token::Token", {m["symbol"] for m in diff_ctor["modified"]})

        diff_op = ast_analyzer.diff_sources(ctor_old, ctor_new_op, file_path="token.hpp")
        self.assertTrue(diff_op["has_changes"], "operator= 签名变更必须被检出")
        self.assertIn("Token::operator=", {m["symbol"] for m in diff_op["modified"]})

        # 构造函数成员初始化列表改动不影响对外签名
        init_old = "class Box { public: Box(int x) : m_x(x), m_y{0} { m_x++; } };\n"
        init_same = "class Box { public: Box(int x) : m_x(x + 1), m_y{2} { m_x += 2; } };\n"
        self.assertFalse(ast_analyzer.diff_sources(init_old, init_same, file_path="box.hpp")["has_changes"])

        # 22-3: 字符串默认参数改动必须被检出
        self.assertTrue(
            ast_analyzer.diff_sources(
                'void WithDefault(const char* s = "abc");\n',
                'void WithDefault(const char* s = "xyz");\n',
                file_path="cfg.hpp",
            )["has_changes"]
        )

        # 22-4: 前置注释与空行不得带偏 class start_line
        syms_line = ast_analyzer.extract_cpp_symbols("// comment\n\nclass A {\n    int f();\n};\n")
        type_a = next(s for s in syms_line if s["kind"] == "type" and s["name"] == "A")
        self.assertEqual(type_a["start_line"], 3)
        self.assertEqual(type_a["end_line"], 5)

        # 22-2: Verilog function（含 automatic / 位宽 / 返回类型 / 单行 / 进制字面量后继续解析）
        v_fn_old = (
            "module m(input [7:0] a, output [7:0] y);\n"
            "  assign y = en ? a : 8'd0;\n"
            "  function automatic [7:0] add_one; input [7:0] x; begin add_one = x + 1; end endfunction\n"
            "  function automatic integer f2; input integer k; begin f2 = k; end endfunction\n"
            "  function void f3(); endfunction\n"
            "  function [7:0] add_two(input [7:0] x); add_two = x + 2; endfunction\n"
            "endmodule\n"
        )
        v_syms = {s["name"]: s for s in ast_analyzer.extract_verilog_symbols(v_fn_old)}
        self.assertIn("m", v_syms)
        self.assertIn("add_one", v_syms)
        self.assertIn("f2", v_syms)
        self.assertIn("f3", v_syms)
        self.assertIn("add_two", v_syms)
        self.assertNotIn("automatic", v_syms)
        self.assertNotIn("integer", v_syms)
        self.assertNotIn("void", v_syms)

        v_fn_changed = v_fn_old.replace("function automatic [7:0] add_one;", "function automatic [15:0] add_one;")
        diff_vfn = ast_analyzer.diff_sources(v_fn_old, v_fn_changed, file_path="calc.sv")
        self.assertTrue(diff_vfn["has_changes"])
        self.assertIn("add_one", {m["symbol"] for m in diff_vfn["modified"]})


    def test_multilang_ue5_macros_skipped_and_signature_detected(self) -> None:
        """回归【22-7】【22-8】：UE5 宏（UCLASS/GENERATED_BODY/UPROPERTY/UFUNCTION）不生成伪符号，且正确检出类与方法签名变更"""
        import ast_analyzer

        ue_old = (
            "UCLASS()\n"
            "class BATTLEBLASTER_API AMyActor : public AActor {\n"
            "    GENERATED_BODY()\n"
            "public:\n"
            "    UPROPERTY(EditAnywhere)\n"
            "    int32 BaseDamage = 10;\n"
            "\n"
            "    UFUNCTION(BlueprintCallable, Category=\"Combat\")\n"
            "    void Fire(int power);\n"
            "};\n"
        )
        syms = ast_analyzer.extract_cpp_symbols(ue_old)
        names = [s["name"] for s in syms]
        self.assertEqual(names, ["AMyActor", "AMyActor::Fire"])

        sym_map = {s["name"]: s for s in syms}
        self.assertEqual(sym_map["AMyActor"]["start_line"], 2)
        self.assertEqual(sym_map["AMyActor"]["end_line"], 10)
        self.assertEqual(sym_map["AMyActor::Fire"]["start_line"], 9)
        self.assertEqual(sym_map["AMyActor::Fire"]["end_line"], 9)

        ue_changed = ue_old.replace("void Fire(int power);", "void Fire(int power, bool bCrit);")
        diff_ue = ast_analyzer.diff_sources(ue_old, ue_changed, file_path="MyActor.h")
        self.assertTrue(diff_ue["has_changes"])
        self.assertEqual([m["symbol"] for m in diff_ue["modified"]], ["AMyActor::Fire"])


    def test_packaging_pyproject_and_unified_cli(self) -> None:
        """验证 pyproject.toml 元数据、模块完整性以及 agent-vcs 统一 CLI 分发与 MCP 配置生成"""
        import json
        import tomllib
        import agent_vcs_cli
        import review_html

        project_root = Path(__file__).resolve().parent
        pyproject_path = project_root / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "缺少 pyproject.toml")

        meta = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["project"]["name"], "agent-vcs")
        self.assertEqual(meta["project"]["scripts"]["agent-vcs"], "agent_vcs_cli:main")
        self.assertEqual(meta["project"]["scripts"]["agent-vcs-mcp"], "mcp_server:main")
        for mod in meta["tool"]["setuptools"]["py-modules"]:
            self.assertTrue((project_root / f"{mod}.py").is_file(), f"缺少声明模块 {mod}.py")

        # --help 与 --version
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = agent_vcs_cli.main(["--help"])
        self.assertEqual(rc, 0)
        for token in ("spawn", "status", "watch", "view", "review-html", "inspect", "mcp-config"):
            self.assertIn(token, buf.getvalue())

        buf_ver = io.StringIO()
        with contextlib.redirect_stdout(buf_ver):
            self.assertEqual(agent_vcs_cli.main(["--version"]), 0)
        self.assertIn("agent-vcs", buf_ver.getvalue())

        # 未知命令返回非零
        buf_err = io.StringIO()
        with contextlib.redirect_stderr(buf_err):
            self.assertEqual(agent_vcs_cli.main(["not-a-real-cmd"]), 2)

        # 透传 status / inspect / review-html / mcp-config
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(agent_vcs_cli.main(["status"]), 0)

        sample_cpp = self.repo_dir / "demo_cli.hpp"
        sample_cpp.write_text("int Calc(int a);\n", encoding="utf-8")
        buf_ins = io.StringIO()
        with contextlib.redirect_stdout(buf_ins):
            self.assertEqual(agent_vcs_cli.main(["inspect", str(sample_cpp)]), 0)
        self.assertIn("Calc", buf_ins.getvalue())

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(agent_vcs_cli.main(["review-html", "-o", "cli_review.html"]), 0)
        out_html = self.repo_dir / "cli_review.html"
        self.assertTrue(out_html.is_file())
        self.assertIn(review_html.HTML_MARKER, out_html.read_text(encoding="utf-8"))

        buf_cfg = io.StringIO()
        with contextlib.redirect_stdout(buf_cfg):
            self.assertEqual(agent_vcs_cli.main(["mcp-config"]), 0)
        cfg = json.loads(buf_cfg.getvalue())
        self.assertIn("agent-vcs", cfg["mcpServers"])
        self.assertEqual(cfg["mcpServers"]["agent-vcs"]["args"], ["-m", "mcp_server"])

        # 模拟 PyInstaller 冻结态（sys.frozen = True）下的 mcp-config 输出
        fake_exe = self.repo_dir / "agent-vcs.exe"
        buf_frozen = io.StringIO()
        with unittest.mock.patch.object(sys, "frozen", True, create=True),              unittest.mock.patch.object(sys, "executable", str(fake_exe)),              contextlib.redirect_stdout(buf_frozen):
            self.assertEqual(agent_vcs_cli.main(["mcp-config"]), 0)
        cfg_frozen = json.loads(buf_frozen.getvalue())
        self.assertEqual(cfg_frozen["mcpServers"]["agent-vcs"]["args"], ["mcp"])
        self.assertEqual(Path(cfg_frozen["mcpServers"]["agent-vcs"]["command"]).resolve(), fake_exe.resolve())


if __name__ == "__main__":
    unittest.main()
