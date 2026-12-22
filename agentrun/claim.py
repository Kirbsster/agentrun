"""Reserve an approved job and reconcile its Git and GitHub claim."""

import fcntl
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from functools import cache
from pathlib import Path, PurePosixPath

from . import processes, project


def invoke(argv, cwd, *, answer=False, pass_fds=()):
    completed = processes.run(argv, cwd=cwd, pass_fds=pass_fds)
    if completed.returncode:
        # Remote diagnostics can contain credential-bearing URLs.
        operation = " ".join(argv[:3])
        error = completed.stderr.lower()
        reason = next((message for phrase, message in (
            (b"permission denied", "permission denied"),
            (b"authentication failed", "authentication failed"),
            (b"gh auth login", "GitHub CLI authentication required"),
            (b"no commits between", "GitHub rejected the empty claim branch"),
        ) if phrase in error), None)
        detail = f" ({reason})" if reason else ""
        raise ValueError(f"{operation} exited with status {completed.returncode}{detail}")
    return json.loads(completed.stdout) if answer else completed.stdout.decode().strip()


def git(repo, *args):
    return invoke(["git", *args], repo)


GITHUB_ORIGIN_ERROR = "Code claims require origin to be a GitHub.com repository"


def ssh_hostname(host, *, run=None):
    if run is None:
        run = subprocess.run
    try:
        result = run(["ssh", "-G", host], capture_output=True, text=True, timeout=2, check=True)
    except OSError as exc:
        raise ValueError(f"{GITHUB_ORIGIN_ERROR} (could not run ssh for alias {host!r})") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{GITHUB_ORIGIN_ERROR} (ssh timed out for alias {host!r})") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"{GITHUB_ORIGIN_ERROR} (ssh failed for alias {host!r})") from exc
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "hostname":
            return fields[1]
    raise ValueError(f"{GITHUB_ORIGIN_ERROR} (ssh returned no hostname for alias {host!r})")


def _github_repo(origin, resolve_ssh):
    # Explicit GitHub target prevents gh from selecting a fork or unrelated remote.
    literal = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)(.*)", origin)
    if literal:
        path = literal[1].removesuffix("/")
    else:
        if "://" in origin:
            remote = re.fullmatch(r"ssh://(?:[^@/:\s]+@)?([^@/:]*)(?::[0-9]+)?/(.*)", origin)
        else:
            remote = re.fullmatch(r"(?:[^@/:\s]+@)?([^@/:]*):(.*)", origin)
        if not remote:
            return None
        host, path = remote.groups()
        if host.lower() == "github.com":
            return None
        if host.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_.-]+", host):
            raise ValueError(f"{GITHUB_ORIGIN_ERROR} (invalid SSH alias {host!r})")
        if resolve_ssh(host).lower() != "github.com":
            return None
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", path)
    if not match or any(group in (".", "..") for group in match.groups()):
        raise ValueError(GITHUB_ORIGIN_ERROR)
    return "/".join(match.groups())


def github_repo(origin, *, resolve_ssh=ssh_hostname):
    target = _github_repo(origin, resolve_ssh)
    if target is None:
        raise ValueError(GITHUB_ORIGIN_ERROR)
    return target


def publication_target(repo, *, resolve_ssh=ssh_hostname):
    configured = git(repo, "config", "--get-all", "remote.origin.url").splitlines()
    fetch = git(repo, "remote", "get-url", "--all", "origin").splitlines()
    push = git(repo, "remote", "get-url", "--all", "--push", "origin").splitlines()
    if len(configured) != 1 or len(fetch) != 1 or len(push) != 1:
        raise ValueError("Code claims require a single origin fetch and push target")
    resolve_ssh = cache(resolve_ssh)
    target = github_repo(configured[0], resolve_ssh=resolve_ssh)
    fetch_target = _github_repo(fetch[0], resolve_ssh)
    push_target = fetch_target if fetch == push else _github_repo(push[0], resolve_ssh)
    if fetch != push and (fetch_target != target or push_target != target):
        raise ValueError("Origin fetch and push targets must use the same GitHub repository")
    if fetch_target is not None and fetch_target != target:
        raise ValueError("An origin URL rewrite targets a different GitHub repository")
    digest = hashlib.sha256("\0".join(configured + fetch + push).encode()).hexdigest()
    return target, digest


@contextmanager
def repository_lock(common):
    directory = Path(common) / "agentrun-claims"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Repository claim directory must not be a symlink")
    fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def store_record(path, record):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as file:
        tmp = Path(file.name)
        try:
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
            tmp.replace(path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            tmp.unlink(missing_ok=True)


def path_prefix(pattern):
    parts = []
    for part in PurePosixPath(pattern).parts:
        if any(c in part for c in "*?["):
            break
        parts.append(part)
    return tuple(parts)


def _has_glob(pattern):
    return any(c in pattern for c in "*?[")


def _pattern_intersects(left, right):
    left = left.rstrip("/")
    right = right.rstrip("/")
    if not _has_glob(left) and not _has_glob(right):
        a, b = PurePosixPath(left).parts, PurePosixPath(right).parts
        length = min(len(a), len(b))
        return a[:length] == b[:length]
    if _has_glob(left) != _has_glob(right):
        glob_pat, literal = (left, right) if _has_glob(left) else (right, left)
        if fnmatch.fnmatchcase(literal, glob_pat):
            return True
        lit_parts = PurePosixPath(literal).parts
        glob_prefix = path_prefix(glob_pat)
        if len(lit_parts) <= len(glob_prefix) and glob_prefix[:len(lit_parts)] == lit_parts:
            return True
        for i in range(1, len(lit_parts)):
            if fnmatch.fnmatchcase("/".join(lit_parts[:i]), glob_pat):
                return True
        if "**" in glob_pat:
            length = min(len(lit_parts), len(glob_prefix))
            return lit_parts[:length] == glob_prefix[:length]
        return False
    a, b = path_prefix(left), path_prefix(right)
    length = min(len(a), len(b))
    if a[:length] != b[:length]:
        return False
    if a == b and "**" not in left and "**" not in right:
        prefix_str = "/".join(a)
        rem_a = left[len(prefix_str):].lstrip("/")
        rem_b = right[len(prefix_str):].lstrip("/")
        if "/" not in rem_a and "/" not in rem_b:
            sa = rem_a.rsplit("*", 1)[-1] if "*" in rem_a and "?" not in rem_a and "[" not in rem_a else ""
            sb = rem_b.rsplit("*", 1)[-1] if "*" in rem_b and "?" not in rem_b and "[" not in rem_b else ""
            if sa and sb and not sa.endswith(sb) and not sb.endswith(sa):
                return False
    return True


def scopes_intersect(left, right):
    return any(_pattern_intersects(a, b) for a in left for b in right)


def worktrees(repo):
    fields = git(repo, "worktree", "list", "--porcelain", "-z")
    return {
        Path(lines[0].removeprefix("worktree ")): set(lines[1:])
        for entry in fields.split("\0\0") if entry
        for lines in [entry.strip("\0").split("\0")]
        if lines[0].startswith("worktree ")
    }


def ref_exists(repo, ref):
    result = processes.run(["git", "show-ref", "--exists", ref], cwd=repo)
    if result.returncode not in (0, 2):
        raise ValueError("Unable to check whether the claim branch exists")
    return result.returncode == 0


def record_path(repo, directory, job):
    key = hashlib.sha256(os.fsencode(repo) + b"\0" + job.encode()).hexdigest()
    return directory / f"{key}.json"


def amend_scope(repo, job_id, may_touch):
    """Update a claimed job's reserved paths, refusing overlap with other active claims."""
    repo = Path(repo)
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with repository_lock(common) as directory:
        mine = record_path(repo, directory, job_id)
        if not mine.exists() or mine.is_symlink():
            return
        for path in directory.glob("*.json"):
            if path == mine or path.is_symlink():
                continue
            other = json.loads(path.read_text(encoding="utf-8"))
            if other.get("branch") and scopes_intersect(may_touch, other["may_touch"]):
                raise ValueError(f"Amended scope conflicts with active code claim {other['job']}")
        record = json.loads(mine.read_text(encoding="utf-8"))
        record["may_touch"] = list(may_touch)
        temporary = mine.with_suffix(".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        os.replace(temporary, mine)


def reserve(repo, directory, job_id, row, spec):
    reservation = record_path(repo, directory, job_id)
    if reservation.exists():
        if reservation.is_symlink():
            raise ValueError("Claim record must not be a symlink")
        record = json.loads(reservation.read_text(encoding="utf-8"))
        if record["job"] != job_id or record["repo"] != str(repo):
            raise ValueError("Existing claim does not match the current job")
        return reservation, record

    branch = f"agentrun/{job_id}" if spec["type"] == "code" else None
    for path in directory.glob("*.json"):
        if path.is_symlink():
            raise ValueError("Unexpected symlink in the claim registry")
        other = json.loads(path.read_text(encoding="utf-8"))
        if branch and (other["branch"] == branch or scopes_intersect(spec["may_touch"], other["may_touch"])):
            raise ValueError(f"Job {job_id} conflicts with active code claim {other['job']}")

    destination = repo.parent / f"{repo.name}-agentrun"
    if destination.is_symlink():
        raise ValueError("Worktree parent must not be a symlink")
    destination.mkdir(mode=0o700, exist_ok=True)
    worktree = destination / f"agentrun-{job_id}-{reservation.stem[:10]}"
    if worktree.exists() or worktree.is_symlink() or worktree in worktrees(repo):
        raise ValueError("Claim worktree already exists without a runner reservation")
    if branch and ref_exists(repo, f"refs/heads/{branch}"):
        raise ValueError("Claim branch already exists without a runner reservation")

    target, origin_digest = publication_target(repo) if branch else (None, None)
    git(repo, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    base = git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    record = {
        "job": job_id, "repo": str(repo), "token": uuid.uuid4().hex, "worktree": str(worktree),
        "branch": branch, "base": base, "may_touch": spec["may_touch"] if branch else [],
        "github_repo": target, "origin_digest": origin_digest,
        "spec_digest": hashlib.sha256(row["spec"].encode()).hexdigest(),
    }
    store_record(reservation, record)
    return reservation, record


def prepare_worktree(repo, record):
    path = Path(record["worktree"])
    branch = record["branch"]
    ref = f"refs/heads/{branch}" if branch else None
    registrations = worktrees(repo)
    registration = registrations.get(path)
    if registration is None:
        if path.exists() or path.is_symlink() or (ref and ref_exists(repo, ref)):
            raise ValueError("An unrecognized worktree or branch is blocking claim recovery")
        mode = ("-b", branch) if branch else ("--detach",)
        git(repo, "worktree", "add", *mode, str(path), record["base"])
        registration = worktrees(repo).get(path)
    expected = f"branch {ref}" if branch else "detached"
    if not registration or expected not in registration or path.is_symlink():
        raise ValueError("Claim worktree does not match its reservation")
    if git(path, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Claim worktree contains changes. Preserving it for inspection.")

    head = git(path, "rev-parse", "HEAD")
    base = record["base"]
    if not branch:
        if head != base:
            raise ValueError("Report worktree no longer matches its reserved snapshot")
        return head
    marker = f"Agent-Runner-Claim: {record['token']}"
    if head == base:
        git(path, "commit", "--allow-empty", "-m", f"{record['job']}: claim", "-m", marker)
        head = git(path, "rev-parse", "HEAD")
    parents = git(path, "show", "-s", "--format=%P", head)
    message = git(path, "show", "-s", "--format=%B", head)
    if parents != base or marker not in message.splitlines() or git(path, "diff", "--name-only", base, head):
        raise ValueError("Unexpected commits on the claim branch. Preserving it for inspection.")
    return head


def find_pr(repo, record, head):
    branch = record["branch"]
    marker = f"<!-- agentrun-claim:{record['token']} -->"
    matches = invoke([
        "gh", "pr", "list", "--repo", record["github_repo"], "--head", branch,
        "--base", "main", "--state", "all",
        "--json", "number,url,body,state,isDraft,headRefOid,isCrossRepository",
    ], repo, answer=True)
    if not matches:
        return None
    owned = [item for item in matches if marker in (item.get("body") or "")
             and item.get("state") == "OPEN" and item.get("isDraft") is True
             and item.get("headRefOid") == head and item.get("isCrossRepository") is False]
    if len(owned) == len(matches) == 1:
        return {"number": owned[0]["number"], "url": owned[0]["url"]}
    raise ValueError("An existing PR does not match the claim reservation")


def publish(repo, record, head, title):
    target, digest = publication_target(repo)
    if target != record["github_repo"] or digest != record["origin_digest"]:
        raise ValueError("Origin changed since this claim was reserved")
    existing = find_pr(repo, record, head)
    if existing is not None:
        return existing

    branch = record["branch"]
    ref = f"refs/heads/{branch}"
    remote = git(repo, "ls-remote", "--heads", "origin", ref)
    if remote and remote != f"{head}\t{ref}":
        raise ValueError("The remote claim branch already exists at an unexpected commit")
    if not remote:
        # Empty lease permits creation only. It cannot update an existing branch.
        git(repo, "push", f"--force-with-lease={ref}:", "origin", f"{ref}:{ref}")
    marker = f"<!-- agentrun-claim:{record['token']} -->"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body:
        body.write(f"Agent Runner claim for {record['job']}.\n\n{marker}\n")
        body.flush()
        invoke([
            "gh", "pr", "create", "--repo", record["github_repo"],
            "--draft", "--base", "main", "--head", branch,
            "--title", f"{record['job']}: {title}", "--body-file", body.name,
        ], repo)
    found = find_pr(repo, record, head)
    if found is None:
        raise ValueError("Draft creation returned but the claim PR is not visible yet. Retry claim to reconcile.")
    return found


def check_dependencies(db, spec):
    for dependency in spec["depends_on"]:
        dep = project.get_job(db, dependency)
        required = "merged" if json.loads(dep["spec"])["type"] == "code" else "accepted"
        if dep["state"] != required:
            raise ValueError(f"Dependency {dependency} must be {required} first")


def claim(db, repo, job_id):
    repo = Path(repo).resolve()
    if Path(git(repo, "rev-parse", "--show-toplevel")) != repo:
        raise ValueError("Claim must run from the project repository root")
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with repository_lock(common) as directory:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = project.get_job(db, job_id)
            if row["state"] not in ("briefed", "claiming", "claimed"):
                raise ValueError("Job must be briefed before it can be claimed")
            spec = json.loads(row["spec"])
            check_dependencies(db, spec)
            if row["state"] == "briefed":
                db.execute("UPDATE jobs SET state = 'claiming' WHERE id = ?", (job_id,))

        try:
            record_path, record = reserve(repo, directory, job_id, row, spec)
        except (OSError, ValueError):
            with db:
                db.execute("UPDATE jobs SET state = 'briefed' WHERE id = ? AND state = 'claiming'", (job_id,))
            raise
        if record["spec_digest"] != hashlib.sha256(row["spec"].encode()).hexdigest():
            raise ValueError("The current job differs from the recorded claim reservation")
        if "head" not in record:
            head = prepare_worktree(repo, record)
            pr = publish(repo, record, head, spec["title"]) if record["branch"] else None
            record.update(head=head, pr=pr)
            store_record(record_path, record)
        result = {key: record[key] for key in ("job", "worktree", "branch", "base", "head", "pr")}
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS job_claims (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), details TEXT NOT NULL
                )
            """)
            db.execute("""
                INSERT INTO job_claims VALUES (?, ?)
                ON CONFLICT(job_id) DO UPDATE SET details = excluded.details
            """, (job_id, project.json_text(result)))
            db.execute("UPDATE jobs SET state = 'claimed' WHERE id = ?", (job_id,))
    return result | {"state": "claimed"}
