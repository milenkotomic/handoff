#!/usr/bin/env python3
"""Store, scrub and find session handoffs. Python 3 standard library only.

Handoffs live outside the repo, under ~/.claude/handoffs/<project-key>/, where
<project-key> is the main repository's folder (or the current directory) with
"/" turned into "-", the same encoding Claude Code uses for its project
folders. Inside a git worktree the key is that of the repository the worktree
belongs to, so every worktree of a project shares one store.

Subcommands:
  context            print where handoffs go, the git state to record and the
                     files other skills stored for this project
  artifacts          print only those files
  save FILE [--slug S]
                     scrub secrets from FILE, store it, print the stored path
  latest [--slug S]  print the newest handoff (path on line 1, then contents)
  list [--all]       list handoffs for this project (or every project)
  scrub FILE         print FILE with secrets redacted (dry run, stores nothing)

Override the root with HANDOFF_HOME.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("HANDOFF_HOME", Path.home() / ".claude" / "handoffs"))
# Unscrubbed drafts go in the owner-only store folder, never a shared /tmp.
# Not .md, so latest/list never pick one up.
DRAFT = "draft.tmp"

# Each pattern is redacted to [REDACTED:<label>]. Order matters: the specific
# token shapes run before the generic key=value rule. A group named "keep" is
# the part of the match that stays (a header name, a user name, a URL prefix).
SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----", re.S)),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("gitlab-token", re.compile(r"\bgl(?:pat|dt|rt|cbt|ptt)-[A-Za-z0-9_\-]{20,}")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
    ("huggingface-token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("slack-token", re.compile(r"\b(?:xox[abposre]|xapp)-[A-Za-z0-9\-]{10,}")),
    ("webhook-url", re.compile(r"(?P<keep>https://(?:hooks\.slack\.com/services|(?:discord|discordapp)\.com/api/webhooks)/)[A-Za-z0-9/_\-]+")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("google-oauth-token", re.compile(r"\bya29\.[A-Za-z0-9_\-.]{20,}")),
    ("sendgrid-key", re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}")),
    ("stripe-key", re.compile(r"\b(?:[rs]k_(?:live|test)|whsec)_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}=*")),
    ("basic-auth", re.compile(r"(?i)(?P<keep>\bauthorization[\"']?\s*[:=]\s*[\"']?basic\s+)[A-Za-z0-9+/]{8,}={0,2}")),
    ("url-credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    # curl -u user:pass (but not docker -u 1000:1000)
    ("cli-credentials", re.compile(r"(?P<keep>(?<![\w\-])(?:-u|--user)[\s=]+[\"']?[^\s:\"']+:)(?!\d+(?![^\s\"']))[^\s\"']+")),
    # mysql -pSECRET
    ("cli-password", re.compile(r"(?P<keep>\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n|;&]*?\s-p)[^\s\-]\S*")),
]
# key = value / key: value / "key": "value" / "the password is value", where
# the key name looks secret. The key is matched from the keyword on (no leading
# wildcard) and its tail is bounded, so a long unbroken token stays linear.
GENERIC = re.compile(
    r"""(?ix)
    (?P<key>(?:(?<!1)password|passwd|pwd|passphrase|secret|token|api[_\-]?key|apikey
        |access[_\-]?key|private[_\-]?key|credentials?|cookie|session[_\-]?id
        |auth(?!or(?!i[sz])))[\w.\-]{0,40}["']?)
    (?P<sep>\s*[:=]\s*|\s+(?:is|was)\s+)
    (?P<val>"[^"\n]{4,}"|'[^'\n]{4,}'|[^\s"'`,;]{6,})
    """
)
# Values that are plainly not secrets: literals and references to a secret
# that lives somewhere else.
LITERALS = {"true", "false", "none", "null", "nil", "undefined", "required", "optional"}
REFERENCE = re.compile(r"(?i)(?:\$|<|\{\{|os\.environ|os\.getenv|process\.env|env\.|ENV\[|System\.getenv|secrets\.|vault:)")
CONFIG_LINE = re.compile(r"\s*(?:export\s+)?[\"']?[\w.\-]*")


def scrub(text):
    """Return (scrubbed_text, {label: count})."""
    counts = {}

    def sub(label, pattern, s):
        def repl(m):
            counts[label] = counts.get(label, 0) + 1
            keep = m.groupdict().get("keep") or ""
            return f"{keep}[REDACTED:{label}]"
        return pattern.sub(repl, s)

    for label, pattern in SECRET_PATTERNS:
        text = sub(label, pattern, text)

    def generic_repl(m):
        key, sep, val = m.group("key").lower(), m.group("sep"), m.group("val")
        quoted = val[0] in "\"'"
        bare = val.strip("\"'")
        if bare.startswith("[REDACTED") or bare.lower() in LITERALS or REFERENCE.match(bare):
            return m.group(0)
        if bare.isdigit() and "token" in key:
            return m.group(0)  # max_tokens: 4096 is a count
        has_digit = any(c.isdigit() for c in bare)
        if sep.strip() not in (":", "="):
            # prose ("the password is ..."): only values that look generated
            if len(bare) < 8 or not has_digit or not any(c.isalpha() for c in bare):
                return m.group(0)
        elif not quoted and ":" in sep and bare.rstrip(".").isalpha():
            # "auth: session cookies" in a sentence is prose; "password: swordfish"
            # at the start of a line is config
            line_start = m.string.rfind("\n", 0, m.start()) + 1
            if not CONFIG_LINE.fullmatch(m.string, line_start, m.start()):
                return m.group(0)
        counts["secret-value"] = counts.get("secret-value", 0) + 1
        return f"{m.group('key')}{sep}[REDACTED:secret-value]"

    text = GENERIC.sub(generic_repl, text)
    return text, counts


def git(*args, cwd=None):
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def project_root():
    """The working tree this session is in: where the git state is read."""
    top = git("rev-parse", "--show-toplevel")
    return Path(top) if top else Path.cwd()


def main_root():
    """The repository a worktree belongs to: what the store is named after."""
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and Path(common).name == ".git":
        return Path(common).parent
    return project_root()  # not git, a bare repository or a submodule


def project_key(root):
    return str(root.resolve()).replace("/", "-")


def project_dir(root=None):
    root = root or main_root()
    store = ROOT.expanduser().resolve()
    if "HANDOFF_HOME" in os.environ:
        # A repo that manages to set HANDOFF_HOME must not be able to pull the
        # store inside itself: it could then plant the handoff a session
        # resumes from, and saved handoffs would land in commits.
        for proj in {root.resolve(), project_root().resolve()}:
            if store == proj or proj in store.parents:
                sys.exit(f"refusing HANDOFF_HOME={store}: it is inside the project ({proj}); handoffs must live outside the repo")
    return store / project_key(root)


def project_handoffs(slug=None):
    """This project's handoffs, newest first. Handoffs saved from a worktree
    before the store was shared sit under the worktree's own key: include them."""
    files = handoffs(project_dir(), slug)
    old = project_dir(project_root())
    if old != project_dir():
        files = sorted(files + handoffs(old, slug), key=lambda f: f.name, reverse=True)
    return files


def ensure_store(d):
    """Create the store root and the project folder, both owner-only."""
    for p in (d.parent, d):
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, 0o700)


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:50] or "task"


def handoffs(directory, slug=None):
    if not directory.is_dir():
        return []
    files = sorted(directory.glob("*.md"), reverse=True)
    if slug:
        files = [f for f in files if f.stem.split("_", 1)[-1] == slugify(slug)]
    return files


def age(path):
    stamp = path.stem.split("_", 1)[0]
    try:
        then = dt.datetime.strptime(stamp, "%Y-%m-%d-%H%M")
    except ValueError:
        return "unknown age"
    delta = dt.datetime.now() - then
    if delta.days >= 1:
        return f"{delta.days}d old"
    hours = delta.seconds // 3600
    return f"{hours}h old" if hours else f"{delta.seconds // 60}m old"


SAFE_NAME = re.compile(r"[\w][\w.+-]{0,150}")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build", "target", "vendor"}
REVIEW_META = re.compile(r'<script type="application/json" id="review-map-meta">(.*?)</script>', re.S)


def repo_names(main):
    """Names other skills file this project under: the folder name, as is and
    as a slug, and owner/name from the origin remote (review-map uses that)."""
    names = {main.name, re.sub(r"[^a-z0-9]+", "-", main.name.lower()).strip("-")}
    url = (git("remote", "get-url", "origin", cwd=main) or "").rstrip("/").removesuffix(".git")
    m = re.search(r"[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)$", url)
    if m:
        names.add(m.group(1))
    return {n for n in names if n}


def newest(paths, limit=3):
    names = sorted((p.name for p in paths if SAFE_NAME.fullmatch(p.name)), reverse=True)
    more = f", and {len(names) - limit} older" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def artifacts(main, tree):
    """One line per store that holds something for this project. Names only:
    nothing is read except the small meta block of a review map."""
    home, names, lines = Path.home(), repo_names(main), []
    stores = [("design docs", home / ".claude" / "design-docs", "*.md"),
              ("prototypes", home / ".claude" / "prototypes", "*.html"),
              ("architecture reviews", home / ".claude" / "architecture-reviews", "*.html"),
              ("system maps", home / ".claude" / "system-maps", "*.json")]
    for label, base, pattern in stores:
        for name in sorted(n for n in names if "/" not in n):
            d = base / name
            files = [f for f in d.glob(pattern)] if d.is_dir() else []
            if files:
                lines.append(f"{label}: {len(files)} in {d} ({newest(files)})")
            if label == "architecture reviews" and (d / "decided.md").is_file():
                lines.append(f"refactor decisions: {d / 'decided.md'}")
    reports = Path(os.environ.get("REVIEW_MAP_HOME") or home / ".review-map").expanduser() / "reports"
    if reports.is_dir():
        mine = []
        for f in sorted(reports.glob("*.html"), reverse=True)[:300]:
            try:
                m = REVIEW_META.search(f.read_text(encoding="utf-8", errors="replace"))
                repo = json.loads(m.group(1)).get("repo") if m else None
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(repo, str) and repo.strip() in names:
                mine.append(f)
        if mine:
            lines.append(f"review maps: {len(mine)} in {reports} ({newest(mine)})")
    boards = []
    for base, dirs, files in os.walk(tree):
        depth = len(Path(base).relative_to(tree).parts)
        dirs[:] = [] if depth >= 5 else sorted(x for x in dirs if x not in SKIP_DIRS)
        boards += [Path(base) / f for f in files if f.endswith(".tickets.json")]
    if boards:
        shown = ", ".join(str(b.relative_to(tree)) for b in sorted(boards)[:5] if SAFE_NAME.fullmatch(b.name))
        lines.append(f"ticket boards: {len(boards)} in the repo ({shown})")
    return lines


def print_artifacts(main, tree):
    lines = artifacts(main, tree)
    print("other skills' files for this project" + (" (names only; link them, and read one before relying on it):" if lines else ": none found"))
    for line in lines:
        print(f"  {line}")


def cmd_artifacts(_args):
    print_artifacts(main_root(), project_root())


def cmd_context(_args):
    root = project_root()
    main = main_root()
    d = project_dir(main)
    ensure_store(d)
    print(f"project: {root}")
    if main.resolve() != root.resolve():
        print(f"worktree of: {main} (the store is shared with it)")
    print(f"store:   {d}")
    print(f"draft:   {d / DRAFT}")
    if (d / DRAFT).exists():
        print("stale draft: an unscrubbed draft from an interrupted save is at the draft path; overwrite or delete it")
    branch = git("branch", "--show-current", cwd=root)
    if branch is None and git("rev-parse", "--git-dir", cwd=root) is None:
        print("git:     not a git repository")
    else:
        head = git("log", "-1", "--format=%h %s", cwd=root)
        status = git("status", "--porcelain", cwd=root) or ""
        upstream = git("rev-parse", "--abbrev-ref", "@{u}", cwd=root)
        print(f"branch:  {branch or '(detached)'}")
        print(f"head:    {head or '(no commits)'}")
        print(f"dirty:   {len(status.splitlines())} changed or untracked paths")
        if upstream:
            ahead = git("rev-list", "--count", f"{upstream}..HEAD", cwd=root)
            print(f"upstream: {upstream} (ahead {ahead})")
    existing = project_handoffs()
    print(f"existing handoffs: {len(existing)}" + (f", newest {existing[0].name} ({age(existing[0])})" if existing else ""))
    print_artifacts(main, root)


def cmd_save(args):
    src = Path(args.file)
    text = src.read_text(encoding="utf-8")
    clean, counts = scrub(text)
    slug = args.slug
    if not slug:
        m = re.search(r"^#\s*Handoff:\s*(.+)$", clean, re.M)
        slug = m.group(1) if m else "task"
    d = project_dir()
    ensure_store(d)
    stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M")
    out = d / f"{stamp}_{slugify(slug)}.md"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # never world-readable, even briefly
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(clean)
    os.chmod(out, 0o600)
    # Delete only our own draft. Any other path is the caller's file.
    if src.resolve() == (d / DRAFT).resolve():
        src.unlink()  # the unscrubbed draft must not linger
    else:
        print(f"note: {src} is not the draft path, so it was left in place (it is unscrubbed)", file=sys.stderr)
    print(out)
    if counts:
        print("redacted: " + ", ".join(f"{k} x{v}" for k, v in sorted(counts.items())))
    else:
        print("redacted: nothing")


def cmd_latest(args):
    files = project_handoffs(args.slug)
    if not files:
        print("no handoffs for this project", file=sys.stderr)
        sys.exit(1)
    newest = files[0]
    print(f"{newest} ({age(newest)})")
    others = sorted({f.stem.split("_", 1)[-1] for f in files[1:]} - {newest.stem.split("_", 1)[-1]})
    if others and not args.slug:
        print("other tasks in this project: " + ", ".join(others))
    print("---")
    print(newest.read_text(encoding="utf-8"))


def cmd_list(args):
    if args.all:
        files = [f for d in sorted(p for p in ROOT.iterdir() if p.is_dir()) for f in handoffs(d)] if ROOT.is_dir() else []
    else:
        files = project_handoffs()
    found = bool(files)
    for f in files:
        label = f"{f.parent.name}/" if args.all else ""
        print(f"{label}{f.name}  ({age(f)})")
    if not found:
        print("no handoffs")


def cmd_scrub(args):
    clean, counts = scrub(Path(args.file).read_text(encoding="utf-8"))
    sys.stdout.write(clean)
    print("\nredacted: " + (", ".join(f"{k} x{v}" for k, v in sorted(counts.items())) or "nothing"), file=sys.stderr)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("context").set_defaults(fn=cmd_context)
    sub.add_parser("artifacts").set_defaults(fn=cmd_artifacts)
    s = sub.add_parser("save")
    s.add_argument("file")
    s.add_argument("--slug")
    s.set_defaults(fn=cmd_save)
    l = sub.add_parser("latest")
    l.add_argument("--slug")
    l.set_defaults(fn=cmd_latest)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.set_defaults(fn=cmd_list)
    sc = sub.add_parser("scrub")
    sc.add_argument("file")
    sc.set_defaults(fn=cmd_scrub)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
