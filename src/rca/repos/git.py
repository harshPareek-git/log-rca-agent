"""Thin, safe wrappers around the git CLI for cloning and updating repo checkouts.

Safety rules, since URLs and refs come from API callers:
- git never prompts (GIT_TERMINAL_PROMPT=0) and every call has a timeout;
- only https, ssh and local (file) transports are allowed (GIT_ALLOW_PROTOCOL), so no ext::;
- arguments are passed as a list (no shell), and "--" separates refs/urls from options;
- an access token goes to git through GIT_CONFIG_* environment variables as an HTTP header,
  never in argv, the remote URL, .git/config, or our logs.
"""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

GIT_TIMEOUT = 600  # seconds; a first clone of a big repo can take minutes
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
# Folders that tools write inside a checkout and that must survive `git clean`.
LOCAL_EXCLUDES = (".code-review-graph/",)


class GitError(Exception):
    """A git command failed. The message is safe to store and show (no token in it)."""


def _env(token: str | None) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https:ssh:file",
        "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -o BatchMode=yes"),
        "LC_ALL": "C",  # English error messages
    }
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
    return env


def run_git(*args: str, cwd: Path | None = None, token: str | None = None, timeout: float = GIT_TIMEOUT,
            strip: bool = True) -> str:
    """Run git and return stdout (stripped unless strip=False). Raises GitError with git's own message."""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, env=_env(token), capture_output=True, text=True, timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout:.0f}s") from None
    if proc.returncode != 0:
        message = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        if token:
            message = message.replace(token, "***")
        raise GitError(f"git {args[0]} failed: {message[-2000:]}")
    return proc.stdout.strip() if strip else proc.stdout


def remote_head(url: str, ref: str, token: str | None = None) -> str:
    """The commit `ref` (a branch, a tag, or a full sha) points to on the remote, without cloning."""
    if SHA_RE.match(ref):
        return ref
    # "<ref>^{}" makes git also list the commit an annotated tag points to.
    out = run_git("ls-remote", "--", url, ref, f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}",
                  token=token, timeout=120)
    refs: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        refs[name] = sha
    # Prefer a branch, then a peeled annotated tag (^{} is the commit it points to), then the tag.
    for name in (f"refs/heads/{ref}", f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", ref):
        if name in refs:
            return refs[name]
    raise GitError(f"ref {ref!r} not found in remote")


def sync_checkout(url: str, dest: Path, ref: str, token: str | None = None) -> str:
    """Clone `url` into `dest` (or fetch if it is already there) and check out `ref` detached.
    Returns the commit sha now checked out."""
    if not (dest / ".git").is_dir():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".partial")
        if tmp.exists():
            shutil.rmtree(tmp)  # left over from an interrupted clone
        # Full clone (not shallow): diffs between releases need the history. --no-checkout:
        # we check out the exact commit below.
        run_git("clone", "--no-checkout", "--quiet", "--", url, str(tmp), token=token)
        tmp.rename(dest)  # only a finished clone appears under its real name
        exclude = dest / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a") as f:
            f.write("\n" + "\n".join(LOCAL_EXCLUDES) + "\n")
    else:
        run_git("remote", "set-url", "origin", "--", url, cwd=dest)
        run_git("fetch", "--quiet", "--prune", "--tags", "--force", "origin", cwd=dest, token=token)

    sha = resolve(dest, ref)
    checkout(dest, sha)
    return sha


def checkout(dest: Path, sha: str) -> None:
    """Put the working tree exactly at `sha` (detached), removing untracked files."""
    run_git("checkout", "--quiet", "--detach", "--force", sha, cwd=dest)
    run_git("clean", "-fdq", cwd=dest)  # not -x: keeps ignored tool folders like .code-review-graph


MAX_RELEASE_TAGS = 50


def remote_tags(url: str, pattern: str, token: str | None = None) -> dict[str, str]:
    """{tag: commit sha} for the remote's tags matching a glob like "shop-v*" (newest names last,
    at most MAX_RELEASE_TAGS). Annotated tags are peeled to the commit they point to."""
    out = run_git("ls-remote", "--tags", "--", url, pattern, token=token, timeout=120)
    tags: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        tag = name.removeprefix("refs/tags/")
        if tag.endswith("^{}"):
            tags[tag[:-3]] = sha  # the peeled commit wins over the tag object
        else:
            tags.setdefault(tag, sha)
    ordered = sorted(tags.items(), key=lambda kv: _version_key(kv[0]))
    return dict(ordered[-MAX_RELEASE_TAGS:])


def _version_key(tag: str) -> list[tuple[int, int | str]]:
    """Sort "v2" < "v10": numbers compare as numbers."""
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", tag) if part]


def resolve(checkout: Path, ref: str) -> str:
    """Commit sha for a branch (origin's copy), tag or sha in a local checkout."""
    for candidate in (f"refs/remotes/origin/{ref}", f"refs/tags/{ref}", ref):
        try:
            return run_git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{candidate}^{{commit}}",
                           cwd=checkout, timeout=30)
        except GitError:
            continue
    raise GitError(f"ref {ref!r} not found in checkout")


def head(checkout: Path) -> str:
    return run_git("rev-parse", "HEAD", cwd=checkout, timeout=30)


def changed_files(checkout: Path, base: str, sha: str, subdir: str | None = None) -> list[str]:
    """Paths (relative to the repo root) added, modified or deleted between two commits, limited
    to `subdir`. Renames count as a delete plus an add."""
    out = run_git("diff", "--name-only", "--no-renames", "-z", base, sha, "--", subdir or ".", cwd=checkout,
                  timeout=120)
    return sorted(p for p in out.split("\0") if p)
