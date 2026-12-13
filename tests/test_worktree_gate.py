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


def test_gh_strategy_requires_remote_base_and_confirmed_merge(tmp_path, repo, monkeypatch):
    from watchpost import merge_gate

    async def run():
        tree = await prepare(repo, tmp_path / "state", "group", "th_1", target="main")
        commit(tree.path, "app", "updated")
        head = git(tree.path, "rev-parse", "HEAD")
        base = git(repo, "rev-parse", "HEAD")
        policy = MergePolicy(strategy="gh_pr_merge")
        remote = "stale"
        state = "OPEN"
        calls = []

        async def fake_git(cwd, *args):
            if args[0] == "ls-remote":
                return remote + "\trefs/heads/main"
            if args[0] == "push":
                calls.append(args)
                assert args == ("push", "origin", f"{head}:refs/heads/watchpost/th_1")
                return ""
            return await real_git(cwd, *args)

        async def fake_gh(cwd, *args):
            assert args[:2] == ("gh", "pr")
            calls.append(args)
            if args[2] == "create":
                return "https://example.invalid/pull/1"
            if args[2] == "merge":
                assert args[-2:] == ("--match-head-commit", head)
                return ""
            import json
            return json.dumps({"baseRefOid": base, "baseRefName": "main", "headRefOid": head,
                               "state": state, "mergeCommit": {"oid": "merged-sha"}})

        real_git = merge_gate.git
        monkeypatch.setattr(merge_gate, "git", fake_git)
        monkeypatch.setattr(merge_gate, "run", fake_gh)
        with pytest.raises(GateError, match="Remote target"):
            await merge(tree, policy)
        assert not calls
        remote = base
        with pytest.raises(GateError, match="not confirmed"):
            await merge(tree, policy)
        assert tree.path.exists()
        state = "MERGED"
        receipt, _ = await merge(tree, policy)
        assert receipt == "https://example.invalid/pull/1 merged-sha"

    asyncio.run(run())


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
