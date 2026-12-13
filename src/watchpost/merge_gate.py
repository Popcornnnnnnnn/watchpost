"""Pin and verify a prospective merge before updating a target branch."""

from __future__ import annotations

import fnmatch
import json
import tempfile
from collections.abc import Callable
from pathlib import Path

from watchpost.models import MergePolicy
from watchpost.verification import verify_command
from watchpost.worktree import GateError, Worktree, git, remote_base, run


async def clean(path: Path) -> None:
    if await git(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise GateError(f"Dirty checkout: {path.name}")


async def check_diff(
    repo: Path, base: str, tip: str, policy: MergePolicy, *, cumulative: int = 0, allow_empty: bool = False,
) -> int:
    # Disable rename detection to check both paths, including deletions. NUL
    # separation keeps tabs, newlines and non-ASCII filenames unambiguous.
    diff = await git(repo, "diff", "--no-ext-diff", "--no-renames", "--numstat", "-z", base, tip, "--")
    if not diff and not allow_empty:
        raise GateError("No changes to merge")
    lines = cumulative
    for entry in diff.split("\0")[:-1]:
        added, removed, path = entry.split("\t", 2)
        parts = (path, *map(str, Path(path).parents), *Path(path).parts)
        for pattern in policy.forbidden_paths:
            pattern = pattern.rstrip("/").casefold()
            if any(fnmatch.fnmatchcase(part.casefold(), pattern) for part in parts):
                raise GateError(f"Forbidden path: {path!r}")
        if "-" in (added, removed):
            raise GateError(f"Binary diff cannot be counted: {path!r}")
        lines += int(added) + int(removed)
    if lines > policy.max_changed_lines:
        raise GateError(f"Changed lines {lines} exceed limit {policy.max_changed_lines}")
    return lines


async def check_history(repo: Path, base: str, head: str, policy: MergePolicy) -> None:
    """Review every commit that would become reachable, including reverted edits."""
    history = await git(repo, "rev-list", "--parents", "--reverse", f"{base}..{head}")
    if not history:
        raise GateError("No commits ahead of target")
    lines = 0
    for entry in history.splitlines():
        sha, *parents = entry.split()
        if len(parents) != 1:
            raise GateError("Automatic integration requires linear worker history")
        lines = await check_diff(repo, parents[0], sha, policy, cumulative=lines, allow_empty=True)


async def _verify(tree: Worktree, candidate: str, command: list[str]) -> None:
    if not command:
        return
    # Test the exact prospective merge, not a stale worker checkout.
    with tempfile.TemporaryDirectory(dir=tree.path.parent) as tmp:
        path = Path(tmp) / "candidate"
        await git(tree.repo, "worktree", "add", "--detach", str(path), candidate)
        try:
            scratch = Path(tmp) / "scratch"
            scratch.mkdir(mode=0o700)
            await verify_command(path, scratch, command)
            if await git(path, "rev-parse", "HEAD") != candidate:
                raise GateError("verify_cmd changed HEAD")
            await clean(path)
        finally:
            await git(tree.repo, "worktree", "remove", "--force", str(path))


async def _github(
    tree: Worktree, target: str, base: str, head: str, merged_tree: str, check_policy: Callable[[], None] | None,
) -> str:
    repo = tree.repo
    ref = f"refs/heads/{target}"
    remote = await git(repo, "ls-remote", "--exit-code", "origin", ref)
    if remote.split("\t")[0] != base:
        raise GateError("Remote target differs from verified base")
    if check_policy:
        check_policy()
    await git(repo, "push", "origin", f"{head}:refs/heads/{tree.branch}")
    url = await run(repo, "gh", "pr", "create", "--head", tree.branch, "--base", target, "--fill")
    try:
        info = json.loads(await run(repo, "gh", "pr", "view", url, "--json", "baseRefOid,headRefOid,baseRefName"))
        if (info["baseRefOid"], info["headRefOid"], info["baseRefName"]) != (base, head, target):
            raise GateError("PR base or head moved")
        if check_policy:
            check_policy()
        await run(repo, "gh", "pr", "merge", url, "--merge", "--match-head-commit", head)
        info = json.loads(await run(repo, "gh", "pr", "view", url, "--json", "state,mergeCommit"))
        if info["state"] != "MERGED":
            raise GateError("PR merge not confirmed")
        sha = info["mergeCommit"]["oid"]
        # The PR API only pins the head. Check actual parents and tree
        # before recording success or discarding the worker checkout.
        tip = await remote_base(repo, target)
        if not isinstance(sha, str) or not sha.isalnum() or len(sha) != len(head):
            raise GateError("Invalid GitHub merge SHA")
        actual = await git(repo, "show", "-s", "--format=%P %T", sha)
        if actual != f"{base} {head} {merged_tree}":
            raise GateError(f"ALERT: GitHub merged {sha} with unverified parents or tree")
        await git(repo, "merge-base", "--is-ancestor", sha, tip)
        return f"{url} {sha}"
    except (GateError, ValueError, KeyError, TypeError) as exc:
        raise GateError(f"Check {url} before retrying: {exc}") from exc


async def merge(
    tree: Worktree, policy: MergePolicy, *, check_policy: Callable[[], None] | None = None,
) -> tuple[str, str]:
    """Caller holds the target workspace write lock. Return receipt and pinned worker SHA."""
    repo = tree.repo
    target = policy.target_branch
    ref = f"refs/heads/{target}"
    head = await tree.check()
    await clean(tree.path)
    github = policy.strategy == "gh_pr_merge"
    base = await remote_base(repo, target) if github else await git(repo, "rev-parse", "--verify", ref)
    await check_history(repo, base, head, policy)
    try:
        merged_tree = await git(repo, "merge-tree", "--write-tree", base, head)
    except GateError as exc:
        raise GateError(f"Cannot merge cleanly: {exc}") from exc
    candidate = await git(repo, "commit-tree", merged_tree, "-p", base, "-p", head, "-m", f"Merge {tree.branch}")
    await check_diff(repo, base, candidate, policy)
    await _verify(tree, candidate, policy.verify_cmd)
    if await tree.check() != head or (not github and await git(repo, "rev-parse", ref) != base):
        raise GateError("Worker or target moved during verification")
    await clean(tree.path)
    if github:
        return await _github(tree, target, base, head, merged_tree, check_policy), head

    if await git(repo, "symbolic-ref", "HEAD") != ref:
        raise GateError(f"Check out {target} in the configured workspace first")
    await clean(repo)
    if check_policy:
        check_policy()
    await git(repo, "merge", "--ff-only", "--no-autostash", candidate)
    if await git(repo, "rev-parse", ref) != candidate:
        raise GateError("Target update not confirmed")
    return candidate, head
