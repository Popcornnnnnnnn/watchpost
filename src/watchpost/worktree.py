"""Managed linked checkouts for writable channel turns."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from watchpost.security import kill_process_tree, redact_secrets


class GateError(RuntimeError):
    """An owner-visible failure which must not fall back to the main checkout."""


async def run(cwd: Path, *args: str, timeout: int = 60, label: str = "", env: dict[str, str] | None = None) -> str:
    name = label or " ".join(arg for arg in args[:3] if arg != "--no-replace-objects")
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=os.name == "posix",
            env=env if env is not None else {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "WATCHPOST_"))},
        )
    except OSError as exc:
        raise GateError(f"{name}: {exc.strerror}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError as exc:
        await kill_process_tree(proc)
        raise GateError(f"{name} timed out") from exc
    except BaseException:
        await kill_process_tree(proc)
        raise
    if proc.returncode:
        detail = "" if label else redact_secrets((err or out).decode(errors="replace").strip())[:240]
        raise GateError(f"{name} exited {proc.returncode} {detail}".strip())
    return os.fsdecode(out).rstrip("\n")


async def git(cwd: Path, *args: str) -> str:
    return await run(cwd, "git", "--no-replace-objects", *args)


async def remote_base(repo: Path, target: str) -> str:
    """Fetch without moving local branches or overwriting the owner's FETCH_HEAD."""
    ref = f"refs/remotes/origin/{target}"
    await git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", f"refs/heads/{target}:{ref}")
    return await git(repo, "rev-parse", "--verify", ref)


@dataclass(frozen=True)
class Worktree:
    repo: Path
    path: Path
    cwd: Path
    branch: str

    async def primary_state(self, target: str) -> tuple[str, ...]:
        """Sample checkout and target while the host holds a shared workspace lock."""
        return (
            await git(self.repo, "rev-parse", "HEAD"),
            await git(self.repo, "branch", "--show-current"),
            await git(self.repo, "rev-parse", "--verify", f"refs/heads/{target}") if target else "",
            await git(self.repo, "status", "--porcelain", "-z", "--untracked-files=all"),
        )

    async def check(self) -> str:
        if self.path.resolve() != self.path or self.cwd.resolve() != self.cwd:
            raise GateError("Worktree path redirected")
        if not (self.path / ".git").is_file():
            raise GateError("Expected a linked worktree")
        if await git(self.path, "rev-parse", "--show-toplevel") != str(self.path):
            raise GateError("Wrong worktree root")
        for root in (self.repo, self.path):
            common = await git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if root == self.repo:
                expected = common
            elif common != expected:
                raise GateError("Worktree belongs to another repository")
        if await git(self.path, "branch", "--show-current") != self.branch:
            raise GateError("Worker changed branch")
        return await git(self.path, "rev-parse", "HEAD")

    async def remove(self, expected_head: str) -> None:
        if await self.check() != expected_head:
            raise GateError("Worker HEAD moved before cleanup")
        await git(self.repo, "worktree", "remove", str(self.path))
        await git(self.repo, "update-ref", "-d", f"refs/heads/{self.branch}", expected_head)


async def prepare(
    cwd: Path, state: Path, channel_id: str, thread_id: str, *, target: str = "", remote: bool = False,
) -> Worktree | None:
    cwd = cwd.expanduser().resolve()
    # A broken repository must fail closed, not silently become a shared write.
    if not any(os.path.lexists(parent / ".git") for parent in (cwd, *cwd.parents)):
        return None
    repo = Path(await git(cwd, "rev-parse", "--show-toplevel"))
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", thread_id):
        raise GateError("Unsafe thread ID")
    if target:
        await git(repo, "check-ref-format", f"refs/heads/{target}")
        if target.startswith(("watchpost/", "-")):
            raise GateError("Invalid merge target")
    bucket = hashlib.sha256(channel_id.encode()).hexdigest()[:20]
    path = state.resolve() / "worktrees" / bucket / thread_id
    if path.resolve() != path or path.is_relative_to(repo):
        raise GateError("Use a state directory outside the repository without redirected worktrees")
    tree = Worktree(repo, path, path / cwd.relative_to(repo), f"watchpost/{thread_id}")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        base = f"refs/heads/{target}" if target else "HEAD"
        if remote:
            base = await remote_base(repo, target)
        await git(repo, "worktree", "add", "-b", tree.branch, str(path), base)
    await tree.check()
    return tree
