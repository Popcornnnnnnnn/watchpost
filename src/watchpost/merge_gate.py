"""Pin and verify a prospective merge before updating a target branch."""

from __future__ import annotations

import fnmatch
import json
import tempfile
from collections.abc import Callable
from pathlib import Path

from watchpost.models import MergePolicy
from watchpost.worktree import GateError, Worktree, git, run


async def clean(path: Path) -> None:
    if await git(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise GateError(f"Dirty checkout: {path.name}")


async def check_diff(repo: Path, base: str, tip: str, policy: MergePolicy) -> None:
    # Disable rename detection to check both paths, including deletions. NUL
    # separation keeps tabs, newlines and non-ASCII filenames unambiguous.
    diff = await git(repo, "diff", "--no-ext-diff", "--no-renames", "--numstat", "-z", base, tip, "--")
    if not diff:
        raise GateError("No changes to merge")
    lines = 0
    for entry in diff.rstrip("\0").split("\0"):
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


async def _verify(tree: Worktree, candidate: str, command: list[str]) -> None:
    if not command:
        return
    # Test the exact prospective merge, not a stale worker checkout.
    with tempfile.TemporaryDirectory(dir=tree.path.parent) as tmp:
        path = Path(tmp) / "candidate"
        await git(tree.repo, "worktree", "add", "--detach", str(path), candidate)
        try:
            await run(path, *command, timeout=600, label="verify_cmd")
            if await git(path, "rev-parse", "HEAD") != candidate:
                raise GateError("verify_cmd changed HEAD")
            await clean(path)
        finally:
            await git(tree.repo, "worktree", "remove", "--force", str(path))


async def _github(
    tree: Worktree, target: str, base: str, head: str, check_policy: Callable[[], None] | None,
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
        return f"{url} {info['mergeCommit']['oid']}"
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
    base = await git(repo, "rev-parse", "--verify", ref)
    fork = await git(repo, "merge-base", base, head)
    if head == fork:
        raise GateError("No commits ahead of target")
    await check_diff(repo, fork, head, policy)
    try:
        merged_tree = await git(repo, "merge-tree", "--write-tree", base, head)
    except GateError as exc:
        raise GateError(f"Cannot merge cleanly: {exc}") from exc
    candidate = await git(repo, "commit-tree", merged_tree, "-p", base, "-p", head, "-m", f"Merge {tree.branch}")
    await check_diff(repo, base, candidate, policy)
    await _verify(tree, candidate, policy.verify_cmd)
    if await tree.check() != head or await git(repo, "rev-parse", ref) != base:
        raise GateError("Worker or target moved during verification")
    await clean(tree.path)
    if policy.strategy == "gh_pr_merge":
        return await _github(tree, target, base, head, check_policy), head

    if await git(repo, "symbolic-ref", "HEAD") != ref:
        raise GateError(f"Check out {target} in the configured workspace first")
    await clean(repo)
    if check_policy:
        check_policy()
    await git(repo, "merge", "--ff-only", "--no-autostash", candidate)
    if await git(repo, "rev-parse", ref) != candidate:
        raise GateError("Target update not confirmed")
    return candidate, head
