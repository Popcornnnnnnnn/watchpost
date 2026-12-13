"""Real local Git integration. No remote, device or model access."""

import asyncio
import subprocess
import sys

import pytest

from watchpost.assessor import Verdict
from watchpost.backends.cli_agent import CLIAgentBackend
from watchpost.backends.fallback import FallbackBackend
from watchpost.engine import WatchpostEngine
from watchpost.merge_gate import merge
from watchpost.models import (
    AgentResult, AutonomyMode, ChannelConfig, MergePolicy, NormalizedMessage, ThreadStatus, TriageMode,
)
from watchpost.store import WatchpostStore
from watchpost.worktree import GateError, prepare


def git(path, *cmd):
    return subprocess.check_output(["git", *cmd], cwd=path, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "source"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Watchpost Test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    commit(path, "app", "original\n")
    return path.resolve()


def commit(path, name, text):
    (path / name).write_text(text)
    git(path, "add", "--", name)
    git(path, "commit", "-qm", "fix")


def config(path, **kwargs):
    return ChannelConfig(**{
        "id": "station", "adapter": "feishu", "external_chat_id": "room", "name": "Ops",
        "chat_type": "group", "autonomy_mode": "auto_merge", "workspace_dir": str(path), **kwargs,
    })


def message(n):
    return NormalizedMessage(message_id=f"m{n}", sender_id=f"eng{n}", clean_text="bug", position=n)


class Worker:
    name = "test"

    def __init__(self, parallel=False):
        self.paths = []
        self.barrier = asyncio.Barrier(2) if parallel else None
        self.notifications = []

    async def assess(self, ch, msg):
        return Verdict(category="actionable_issue", reason="incident")

    async def notify_start(self, *args, **kwargs):
        return []

    async def notify_completion(self, ch, th, bubbles):
        self.notifications.extend(bubbles)
        return []

    async def start_thread(self, title, prompt, *, cwd, channel):
        self.paths.append(cwd)
        if not channel.autonomy_mode.writable:
            return "ref", AgentResult(raw_text="diagnosed", triage_mode=TriageMode.mode_4_bug, needs_attention="go")
        assert channel._isolated_cwd == cwd and str(cwd) in prompt
        if self.barrier:
            await asyncio.wait_for(self.barrier.wait(), timeout=5)
        commit(cwd, cwd.name, "fix\n")
        return "ref", AgentResult(raw_text="done")

    async def steer_thread(self, ref, title, message, *, cwd, channel, approved_go):
        self.paths.append(cwd)
        assert channel._isolated_cwd == cwd
        (cwd / "pending").write_text("pending")
        return AgentResult(raw_text="waiting")


def engine_for(tmp_path, ch, worker):
    store = WatchpostStore(tmp_path / "state/db")
    store.upsert_channel(ch)
    return WatchpostEngine(store, worker, assessor=worker, notifiers=[worker])


def test_parallel_writes_serial_merges_and_receipts(tmp_path, repo, monkeypatch):
    checking = False

    async def checked_merge(*args, **kwargs):
        nonlocal checking
        assert not checking, "two workers entered the target gate"
        checking = True
        try:
            return await merge(*args, **kwargs)
        finally:
            checking = False

    monkeypatch.setattr("watchpost.engine.merge", checked_merge)

    async def run():
        worker = Worker(parallel=True)
        ch = config(repo, merge_policy={"verify_cmd": [sys.executable, "-c", "assert open('app').read().strip()=='original'"]})
        engine = engine_for(tmp_path, ch, worker)
        results = await asyncio.gather(*(engine.ingest_messages(ch.id, [message(i)]) for i in (1, 2)))
        assert len(set(worker.paths)) == 2
        for (thread,) in results:
            events = engine.store.list_thread_events(thread.id)
            assert thread.status == ThreadStatus.completed, events
            receipt, = [e.raw_text for e in events if e.kind == "merge"]
            assert any(receipt in bubble for bubble in worker.notifications)
            assert (repo / thread.id).read_text() == "fix\n"
        assert all(not path.exists() for path in worker.paths)
        assert not git(repo, "branch", "--list", "watchpost/*")
        assert not git(repo, "status", "--porcelain")
        assert git(repo, "rev-list", "--count", "--merges", "HEAD") == "2"

    asyncio.run(run())


def test_diagnosis_shared_go_isolated_reuse_and_error(tmp_path, repo):
    async def run():
        worker = Worker()
        ch = config(repo, autonomy_mode="diagnose_only", worker_privilege="high")
        engine = engine_for(tmp_path, ch, worker)
        thread, = await engine.ingest_messages(ch.id, [message(1)])
        assert worker.paths == [repo] and thread.pending_go
        assert not (tmp_path / "state/worktrees").exists()
        await engine.steer_from_owner(thread.id, "go", approved_go=True)
        path = worker.paths[1]
        assert path != repo and not (repo / "pending").exists()
        assert git(path, "branch", "--show-current") == f"watchpost/{thread.id}"
        reused = await prepare(repo, tmp_path / "state", ch.id, thread.id)
        assert reused.cwd == path
        assert (path / "pending").read_text() == "pending"

    asyncio.run(run())


def test_gate_failure_notifies_and_retains(tmp_path, repo):
    worker = Worker()
    ch = config(repo, merge_policy={"max_changed_lines": 0})
    engine = engine_for(tmp_path, ch, worker)
    thread, = asyncio.run(engine.ingest_messages(ch.id, [message(1)]))
    assert thread.status == ThreadStatus.error
    assert any("exceed limit" in note for note in worker.notifications)
    assert git(worker.paths[0], "branch", "--show-current") == f"watchpost/{thread.id}"
    assert not (repo / thread.id).exists()


@pytest.mark.parametrize(("case", "error"), [
    ("empty", "No commits"), ("dirty", "Dirty checkout"), ("dirty_target", "Dirty checkout"),
    ("conflict", "Cannot merge cleanly"), ("forbidden", "Forbidden path"),
    ("binary", "Binary diff"), ("oversize", "exceed limit"), ("verify", "verify_cmd exited 7"),
    ("rename", "Forbidden path"), ("moved", "Worker changed branch"),
])
def test_gate_closed(repo, tmp_path, case, error):
    async def run():
        tree = await prepare(repo, tmp_path / "state", "unsafe/../../id", "th_1", target="main")
        assert tree.path.is_relative_to((tmp_path / "state/worktrees").resolve())
        policy = MergePolicy(max_changed_lines=2, forbidden_paths=[".github", "protected"])
        if case == "binary":
            commit(tree.path, "app", "x\0y")
        elif case == "forbidden":
            (tree.path / ".github").mkdir()
            commit(tree.path, ".github/test\nfile", "x")
        elif case == "rename":
            commit(tree.path, "protected", "original\n")
            git(tree.path, "mv", "app", "other")
            git(tree.path, "commit", "-qm", "rename")
            policy.forbidden_paths = ["app"]
        elif case != "empty":
            commit(tree.path, "app", "change\n")
        if case == "dirty":
            (tree.path / "extra").touch()
        elif case == "dirty_target":
            (repo / "extra").touch()
        elif case == "conflict":
            commit(repo, "app", "other\n")
        elif case == "oversize":
            policy.max_changed_lines = 1
        elif case == "verify":
            policy.verify_cmd = [sys.executable, "-c", "raise SystemExit(7)"]
        elif case == "moved":
            git(tree.path, "switch", "-q", "--detach")
        before = git(repo, "rev-parse", "HEAD")
        with pytest.raises(GateError, match=error):
            await merge(tree, policy)
        assert git(repo, "rev-parse", "HEAD") == before
        assert tree.path.exists() and git(repo, "branch", "--list", tree.branch)
        assert not (repo / ".git/MERGE_HEAD").exists()

    asyncio.run(run())


@pytest.mark.parametrize(("preset", "high", "standard", "readonly"), [
    ("codex", "danger-full-access", "workspace-write", "read-only"),
    ("claude_code", "bypassPermissions", "acceptEdits", "plan"),
    ("gemini_cli", "yolo", "auto_edit", "plan"),
    ("antigravity_cli", "--dangerously-skip-permissions", "--dangerously-skip-permissions", "--sandbox"),
])
def test_privilege_requires_writable_isolation(tmp_path, repo, preset, high, standard, readonly):
    tree = asyncio.run(prepare(repo, tmp_path / "state", "group", "th_1"))
    ch = config(repo)
    backend = CLIAgentBackend(preset)

    def flags(cwd, go=False):
        return " ".join(backend._apply_preset_flags(
            backend._steer_cmd if go else backend._start_cmd, is_steer=go,
            approved_go=go, channel=ch, cwd=cwd,
        ))

    assert standard in flags(repo)
    ch._isolated_cwd = tree.cwd
    assert high in flags(tree.cwd)
    assert standard in flags(repo)
    assert "--sandbox" not in flags(tree.cwd) or preset == "codex"
    ch.autonomy_mode = AutonomyMode.diagnose_only
    ch.worker_privilege = "high"
    assert readonly in flags(tree.cwd)
    assert high in flags(tree.cwd, go=True)
    ch.worker_privilege = "standard"
    assert standard in flags(tree.cwd, go=True)


def test_no_shared_high_or_duplicate_fallback(tmp_path):
    worker = Worker()
    engine = engine_for(tmp_path, config(tmp_path), worker)
    result, = asyncio.run(engine.ingest_messages("station", [message(1)]))
    assert result.status == ThreadStatus.error and not worker.paths

    class Failed(Worker):
        async def start_thread(self, *args, **kwargs):
            return "", AgentResult(raw_text="fail", error="fail")

    backend = FallbackBackend(Failed(), worker)
    _, result = asyncio.run(backend.start_thread("t", "p", cwd=tmp_path, channel=config(tmp_path)))
    assert result.error and not worker.paths


@pytest.mark.parametrize("case", ["successive", "changed_parent", "changed_tree", "pending", "stale"])
def test_gh_strategy_checks_remote_base_and_actual_result(tmp_path, repo, monkeypatch, case):
    import json
    from watchpost import merge_gate

    # A local bare fixture stands in for origin. No git push or real gh process.
    origin = tmp_path / "origin.git"
    git(repo, "clone", "--bare", "--quiet", str(repo), str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(origin, "--git-dir=.", "config", "user.name", "Test")
    git(origin, "--git-dir=.", "config", "user.email", "test@example.invalid")
    original = git(repo, "rev-parse", "HEAD")
    commit(repo, "private", "unpublished")
    local = git(repo, "rev-parse", "HEAD")
    policy = MergePolicy(strategy="gh_pr_merge")

    async def run(n):
        base = git(origin, "--git-dir=.", "rev-parse", "main")
        tree = await prepare(repo, tmp_path / "state", "group", f"th_{n}", target="main", remote=True)
        assert git(tree.path, "rev-parse", "HEAD") == base
        assert not (tree.path / "private").exists()
        commit(tree.path, "app", f"updated {n}")
        head = git(tree.path, "rev-parse", "HEAD")
        calls = []
        sha = ""

        async def fake_git(cwd, *args):
            if args[0] == "ls-remote" and case == "stale":
                return "stale\trefs/heads/main"
            if args[0] == "push":
                calls.append(args)
                assert args == ("push", "origin", f"{head}:refs/heads/watchpost/th_{n}")
                git(origin, "--git-dir=.", "fetch", "--no-tags", str(repo), head)
                return ""
            return await real_git(cwd, *args)

        async def fake_gh(cwd, *args):
            nonlocal sha
            assert args[:2] == ("gh", "pr")
            calls.append(args)
            if args[2] == "create":
                return "https://example.invalid/pull/1"
            if args[2] == "merge":
                assert args[-2:] == ("--match-head-commit", head)
                if case != "pending":
                    parent = base
                    if case == "changed_parent":
                        parent = git(origin, "--git-dir=.", "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "concurrent")
                    source = base if case == "changed_tree" else head
                    sha = git(origin, "--git-dir=.", "commit-tree", f"{source}^{{tree}}", "-p", parent, "-p", head, "-m", "merged")
                    git(origin, "--git-dir=.", "update-ref", "refs/heads/main", sha, base)
                return ""
            return json.dumps({"baseRefOid": base, "baseRefName": "main", "headRefOid": head,
                               "state": "MERGED" if sha else "OPEN", "mergeCommit": {"oid": sha}})

        monkeypatch.setattr(merge_gate, "git", fake_git)
        monkeypatch.setattr(merge_gate, "run", fake_gh)
        if case == "successive":
            receipt, _ = await merge(tree, policy)
            assert receipt == f"https://example.invalid/pull/1 {sha}"
            assert git(repo, "rev-parse", "origin/main") == sha
            assert git(repo, "rev-parse", "main") == local
            assert (n == 1) == (base == original)
        else:
            pattern = {"pending": "not confirmed", "stale": "Remote target"}.get(case, "ALERT")
            with pytest.raises(GateError, match=pattern):
                await merge(tree, policy)
            assert tree.path.exists()
            if case == "stale":
                assert not calls

    real_git = merge_gate.git
    asyncio.run(run(1))
    if case == "successive":
        asyncio.run(run(2))


@pytest.mark.parametrize(("preset", "flag"), [
    ("codex", "--sandbox=danger-full-access"), ("codex", "--yolo"),
    ("claude_code", "--dangerously-skip-permissions"), ("gemini_cli", "--approval-mode=yolo"),
    ("antigravity_cli", "--sandbox=false"),
])
def test_preset_permission_override_rejected(tmp_path, preset, flag):
    with pytest.raises(ValueError, match="permissions"):
        CLIAgentBackend(preset)._apply_preset_flags(
            [preset, flag], is_steer=False, channel=config(tmp_path, autonomy_mode="diagnose_only"),
            approved_go=False,
        )


def test_policy_revoked_during_verification(repo, tmp_path, monkeypatch):
    worker = Worker()
    engine = engine_for(tmp_path, config(repo), worker)

    async def revoke(*args):
        engine.store.update_channel_settings("station", autonomy_mode=AutonomyMode.observe)

    monkeypatch.setattr("watchpost.merge_gate._verify", revoke)
    thread, = asyncio.run(engine.ingest_messages("station", [message(1)]))
    assert thread.status == ThreadStatus.error
    assert not (repo / thread.id).exists()
    assert worker.paths[0].exists()


def test_explicit_auto_fix_merge_and_empty_checkout_cleanup(repo, tmp_path):
    worker = Worker()
    ch = config(repo, autonomy_mode="auto_fix", merge_policy={"enabled": True})
    engine = engine_for(tmp_path, ch, worker)
    thread, = asyncio.run(engine.ingest_messages(ch.id, [message(1)]))
    assert (repo / thread.id).read_text() == "fix\n"
    assert not worker.paths[0].exists()

    class NoChange(Worker):
        async def start_thread(self, title, prompt, *, cwd, channel):
            self.paths.append(cwd)
            return "ref", AgentResult(raw_text="already fixed")

    worker = NoChange()
    ch = config(repo, autonomy_mode="auto_fix", id="second")
    engine = engine_for(tmp_path, ch, worker)
    thread, = asyncio.run(engine.ingest_messages(ch.id, [message(2)]))
    assert thread.status == ThreadStatus.completed
    assert not worker.paths[0].exists()


def test_symlink_redirect_is_not_adopted(repo, tmp_path):
    path = tmp_path / "state"
    path.mkdir()
    (path / "worktrees").symlink_to(repo)
    with pytest.raises(GateError, match="redirected"):
        asyncio.run(prepare(repo, path, "station", "th_safe"))
    assert not git(repo, "status", "--porcelain")


@pytest.mark.parametrize("name", [".env", "transient"])
def test_reverted_changes_still_count(tmp_path, repo, name):
    tree = asyncio.run(prepare(repo, tmp_path / "state", "group", "th_hidden", target="main"))
    commit(tree.path, name, "temporary\n" * 2)
    git(tree.path, "rm", "-q", name)
    commit(tree.path, "extra", "kept\n")
    error = "Forbidden path" if name == ".env" else "Changed lines 5 exceed limit"
    with pytest.raises(GateError, match=error):
        asyncio.run(merge(tree, MergePolicy(max_changed_lines=4)))
    assert not (repo / "extra").exists()


def test_primary_modified_during_worker_stops_merge(repo, tmp_path):
    class Drift(Worker):
        async def start_thread(self, *args, **kwargs):
            result = await super().start_thread(*args, **kwargs)
            commit(repo, "unrelated", "external writer")
            return result

    worker = Drift()
    engine = engine_for(tmp_path, config(repo), worker)
    thread, = asyncio.run(engine.ingest_messages("station", [message(1)]))
    assert thread.status == ThreadStatus.error
    assert any("ALERT" in note for note in worker.notifications)
    assert not (repo / thread.id).exists() and (repo / "unrelated").exists()
    assert any(e.kind == "worker_result" and e.raw_text == "done" for e in engine.store.list_thread_events(thread.id))


@pytest.mark.parametrize("enabled", [True, False])
def test_opt_in_host_commit_for_standard_workers(tmp_path, repo, enabled):
    class Standard(Worker):
        async def start_thread(self, title, prompt, *, cwd, channel):
            assert not channel.high_privilege
            (cwd / "app").write_text("new")
            return "ref", AgentResult(raw_text="edits ready")

    ch = config(repo, worker_privilege="standard", merge_policy={"commit_standard_changes": enabled})
    engine = engine_for(tmp_path, ch, Standard())
    thread, = asyncio.run(engine.ingest_messages("station", [message(1)]))
    assert (thread.status == ThreadStatus.completed) == enabled
    assert (repo / "app").read_text() == ("new" if enabled else "original\n")


def test_verification_cannot_read_host_files_or_env_or_write_primary(repo, tmp_path, monkeypatch):
    from watchpost.verification import verify_command
    monkeypatch.setenv("SYNTHETIC_PRIVATE_VALUE", "not-for-tests")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    candidate = tmp_path / "verify"
    candidate.mkdir()
    check = """
from pathlib import Path
import os, sys
assert 'SYNTHETIC_PRIVATE_VALUE' not in os.environ
Path("local").touch()
for action in (lambda: Path(sys.argv[1]).read_text(), lambda: Path(sys.argv[2]).touch()):
    try:
        action()
    except (PermissionError, FileNotFoundError):
        continue
    raise AssertionError("escaped verification")
"""
    asyncio.run(verify_command(candidate, scratch, [sys.executable, "-c", check, str(repo / "app"), str(repo / "other")]))
    assert (candidate / "local").exists() and not (repo / "other").exists()


def test_integration_waits_for_other_worker_snapshot(tmp_path, repo):
    async def run():
        release = asyncio.Event()

        class Staggered(Worker):
            async def start_thread(self, title, prompt, *, cwd, channel):
                first = not self.paths
                result = await super().start_thread(title, prompt, cwd=cwd, channel=channel)
                if not first:
                    await release.wait()
                return result

        worker = Staggered(parallel=True)
        engine = engine_for(tmp_path, config(repo), worker)
        target = engine._workspace_lock(repo)
        tasks = [asyncio.create_task(engine.ingest_messages("station", [message(n)])) for n in (1, 2)]
        try:
            async with asyncio.timeout(8):
                async with target._cond:
                    while not target._waiting_writers:
                        # Waiting writers do not notify readers, so yield the condition.
                        try:
                            await asyncio.wait_for(target._cond.wait(), timeout=0.05)
                        except TimeoutError:
                            pass
                    assert target._readers == 1 and not target._writer_active
                    assert git(repo, "rev-list", "--count", "--merges", "HEAD") == "0"
        finally:
            release.set()
            results = await asyncio.gather(*tasks)
        assert all(thread.status == ThreadStatus.completed for (thread,) in results)

    asyncio.run(run())
