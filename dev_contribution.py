"""
DevContribution - GitHub Developer Contribution Analytics
Every Commit Counts. Every Contribution Matters.

Window:        python dev_contribution.py
Command line:  python dev_contribution.py owner/repo [--branch NAME] [--include-generated] [--existing-by-developer] [--protect] [--out FOLDER]

Needs Python 3.9+ and Git. No pip packages.

On Windows it runs only as administrator: the window asks for permission (UAC) when it starts, and the
command line must be started from an administrator terminal.

Private repositories: Git's own sign-in popup is used first (Git Credential Manager, part of
Git for Windows). If that does not give access, the window asks for a GitHub access token. The
token is used for that one download and is never written to disk or put on a command line.

The repository is downloaded to a temporary folder, which is deleted when the report is done.
"""
import argparse
import base64
import csv
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE.parent / "DevContribution_Reports"  # beside the app folder
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Files a tool writes, not a person. Matched against the lower-case path.
GENERATED = re.compile(
    r"(^|/)(node_modules|bin|obj|dist|vendor|packages|migrations)/"
    r"|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|composer\.lock|poetry\.lock|cargo\.lock)$"
    r"|\.(designer|generated|g)\.cs$|modelsnapshot\.cs$|\.min\.(js|css)$|\.(map|log)$"
)
# The titles that GitHub and Git give to a merge commit.
PULL = re.compile(r"Merge pull request #(\d+) from (?:[^/\s]+/)?(\S+)")
BRANCH = re.compile(r"Merge (?:remote-tracking )?branch(?:es)? '(?:origin/)?([^']+)'")
# Names too generic to prove that two e-mail addresses are the same person.
GENERIC_NAMES = {"", "root", "user", "admin", "administrator", "unknown", "developer", "dev", "github", "ubuntu"}


class ReportError(Exception):
    """A problem to show to the user as it is."""


class AuthError(ReportError):
    """The repository could not be opened with the current sign-in."""


class BranchError(ReportError):
    """The repository has no branch with that name."""


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ repository address

def parse_repo(text):
    """Return (source, display name, is_local) for what the user typed."""
    text = text.strip().strip('"')
    if not text:
        raise ReportError("Type a repository, for example owner/repository.")
    if Path(text).is_dir():
        path = Path(text).resolve()
        return str(path), path.name, True
    if re.fullmatch(r"[A-Za-z0-9][\w.-]*/[\w.-]+", text):
        text = "https://github.com/" + text
    elif text.lower().startswith(("github.com/", "www.github.com/")):
        text = "https://" + text
    ssh = re.fullmatch(r"(?:ssh://)?git@([\w.-]+)[:/](.+)", text)
    if ssh:
        text = f"https://{ssh.group(1)}/{ssh.group(2)}"
    # Any user:password@ part is dropped, so that a secret cannot end up in the report.
    match = re.fullmatch(r"https://(?:[^/@]*@)?([\w.-]+(?::\d+)?)/([^?#\s]+)", text, re.I)
    if not match:
        raise ReportError("That is not a repository address.\nUse owner/repository, an https:// link, or a local folder.")
    host, path = match.group(1).lower(), match.group(2).strip("/")
    if host in ("github.com", "www.github.com"):
        host = "github.com"
        path = "/".join(path.split("/")[:2])  # a link to a page inside the repository also works
    if path.endswith(".git"):
        path = path[:-4]
    if "/" not in path:
        raise ReportError("The address needs both an owner and a repository name.")
    return f"https://{host}/{path}.git", path, False


# ------------------------------------------------------------------ running git

class Git:
    def __init__(self, progress=lambda text: None):
        self.progress = progress
        self.running = set()
        self.lock = threading.Lock()
        self.cancelled = False

    def cancel(self):
        with self.lock:
            self.cancelled = True
            running = [p for p in self.running if p.poll() is None]
        for process in running:
            if os.name == "nt":  # also ends the helpers that git started
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
            else:
                process.kill()

    def _start(self, args, env=None, **pipes):
        with self.lock:
            if self.cancelled:
                raise Cancelled()
            try:
                process = subprocess.Popen(["git", *args], env=env, stdin=subprocess.DEVNULL,
                                           creationflags=NO_WINDOW, **pipes)
            except FileNotFoundError:
                raise ReportError("Git is not installed. Get it from https://git-scm.com and try again.") from None
            self.running = {p for p in self.running if p.poll() is None} | {process}
        return process

    def clone(self, url, target, branch="", token=None):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        if token:
            secret = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            host = re.match(r"https://[^/]+/", url).group(0)
            settings = {f"http.{host}.extraHeader": f"Authorization: Basic {secret}", "credential.helper": ""}
            env["GIT_CONFIG_COUNT"] = str(len(settings))
            for i, (key, value) in enumerate(settings.items()):
                env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
        choice = [f"--branch={branch}"] if branch else []  # without it, git takes the default branch
        process = self._start(["clone", "--bare", "--single-branch", "--no-tags", *choice, "--progress", "--",
                               url, str(target)], env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        tail, line = [], bytearray()
        while True:
            char = process.stderr.read(1)
            if char in (b"\r", b"\n", b""):
                text = line.decode("utf-8", "replace").strip()
                line.clear()
                if text:
                    tail = (tail + [text])[-15:]
                    if "%" in text:
                        self.progress(re.sub(r"^remote:\s*", "", text))
                if not char:
                    break
            else:
                line += char
        code = process.wait()
        if self.cancelled:
            raise Cancelled()
        if code:
            message = "\n".join(t for t in tail if "%" not in t)
            if re.search(r"remote branch .* not found", message, re.I):
                raise BranchError(f"There is no branch named '{branch}' in this repository.")
            if re.search(r"authentication|could not read|not found|403|401|denied|terminal prompts|cancel", message, re.I):
                raise AuthError(message)
            raise ReportError("Git could not download the repository:\n" + message)

    def lines(self, args, env=None):
        """Yield output lines one by one, so that a big history does not fill the memory."""
        with tempfile.TemporaryFile() as errors:
            process = self._start(args, env, stdout=subprocess.PIPE, stderr=errors)
            with process.stdout:
                for raw in process.stdout:
                    yield raw.decode("utf-8", "replace").rstrip("\r\n")
            code = process.wait()
            if self.cancelled:
                raise Cancelled()
            if code:
                errors.seek(0)
                raise ReportError("Git reported a problem:\n" + errors.read().decode("utf-8", "replace").strip())


    def answer(self, *args):
        """The first output line of a short git command, or "" if it failed."""
        try:
            return next(iter(list(self.lines(args))), "")
        except ReportError:
            return ""


def find_branch(git, folder, wanted=""):
    """Return (branch name, revision) in a local folder; with no name, its main branch."""
    if wanted and wanted != "main":
        names = [wanted]
    else:
        default = git.answer("-C", folder, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        names = [wanted, default.removeprefix("origin/"), "main", "master"]  # not every repository has a "main"
    for name in filter(None, names):
        for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
            if git.answer("-C", folder, "rev-parse", "--verify", "--quiet", ref + "^{commit}"):
                return name, ref
    if wanted and wanted != "main":
        raise BranchError(f"There is no branch named '{wanted}' in this folder.")
    return git.answer("-C", folder, "symbolic-ref", "--short", "HEAD") or "current commit", "HEAD"


# ------------------------------------------------------------------ who is who

def simple(name):
    return re.sub(r"[\W_]+", "", name.lower())


def load_aliases():
    """aliases.txt lines look like:  Main Name = other name, other@example.com"""
    path, result = HERE / "aliases.txt", []
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                main, others = line.split("=", 1)
                result.append((main.strip(), [o.strip() for o in others.split(",") if o.strip()]))
    return result


class People:
    """Joins the names and e-mail addresses that belong to one developer."""

    def __init__(self):
        self.parent = {}

    def find(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def join(self, a, b):
        self.parent[self.find(b)] = self.find(a)

    @staticmethod
    def key(text):
        return "mail:" + text.lower() if "@" in text else "name:" + simple(text)

    def add(self, name, email):
        own = self.key(email) if "@" in email else "raw:" + email.lower() + "|" + name.lower()
        self.find(own)
        if simple(name) not in GENERIC_NAMES:
            self.join(own, self.key(name))
        login = re.fullmatch(r"(?:\d+\+)?(.+)@users\.noreply\.github\.com", email, re.I)
        if login:
            self.join(own, self.key(login.group(1)))
        return own


# ------------------------------------------------------------------ reading the history

def new_path(path):
    """The path after a rename, from git's 'a/{b => c}/d' notation."""
    path = re.sub(r"\{.* => (.*)\}", r"\1", path)
    return path.split(" => ")[-1].replace("//", "/").strip('"')


def count_existing(git, folder, revision, skip_generated):
    """{file: lines} as the files are now: the difference between nothing and the newest commit."""
    git.progress("Counting the lines that exist now...")
    nothing = git.answer("-C", folder, "hash-object", "-t", "tree", "--stdin")
    files = {}
    for line in git.lines(["-C", folder, "-c", "core.quotepath=false", "diff", "--numstat", "--no-renames",
                           "--no-ext-diff", "--no-textconv", nothing, revision, "--"]):
        added, _, path = line.split("\t", 2)
        if path.startswith('"'):  # git quotes names that contain quotes or backslashes
            path = re.sub(r"\\(.)", r"\1", path[1:-1])
        if added not in ("-", "0") and not (skip_generated and GENERATED.search(path.lower())):
            files[path] = int(added)
    return files


def count_merged(git, folder, sha, skip_generated):
    """[added, deleted] - what a merge commit brought into the branch it was made on."""
    added = deleted = 0
    for line in git.lines(["-C", folder, "-c", "core.quotepath=false", "diff", "--numstat", "-M", "--no-ext-diff",
                           "--no-textconv", sha + "^1", sha, "--"]):
        plus, minus, path = line.split("\t", 2)
        if plus != "-" and not (skip_generated and GENERATED.search(new_path(path).lower())):
            added, deleted = added + int(plus), deleted + int(minus)
    return [added, deleted]


def merge_source(title, sender):
    """Where a merge commit came from, for example 'pull request #12, new-page, by Ann'; "" if its title does not say."""
    pull, branch = PULL.match(title), BRANCH.match(title)
    if pull:
        return f"pull request #{pull.group(1)}, {pull.group(2)}" + (f", by {sender}" if sender else "")
    return f"branch {branch.group(1)}" if branch else ""


def count_owners(git, folder, revision, files):
    """{commit: lines} - which commit last wrote each existing line. Slow: git checks every file."""
    def one(path):
        found = Counter()
        for line in git.lines(["-C", folder, "-c", "blame.ignoreRevsFile=", "blame", "--incremental", revision, "--", path]):
            match = re.fullmatch(r"([0-9a-f]{40,64}) \d+ \d+ (\d+)", line)
            if match:
                found[match.group(1)] += int(match.group(2))
        return found

    owners = Counter()
    # Half of the processor at most, so that the computer stays usable.
    with ThreadPoolExecutor(max(1, min(8, (os.cpu_count() or 2) // 2))) as pool:
        jobs = [pool.submit(one, path) for path in files]
        try:
            for done, job in enumerate(as_completed(jobs), 1):
                owners.update(job.result())
                if done % 25 == 0 or done == len(jobs):
                    git.progress(f"Finding who wrote the existing lines... {done:,} of {len(jobs):,} files")
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return owners


def analyse(git, folder, name, branch, revision, skip_generated=True, by_developer=False):
    git.progress("Reading the history...")
    command = ["-C", folder, "-c", "core.quotepath=false", "-c", "log.showSignature=false", "log", revision,
               "--no-diff-merges", "-M", "--numstat", "--date=format:%Y-%m-%d",
               "--pretty=format:%x1e%H%x1f%aN%x1f%aE%x1f%ad%x1f%P%x1f%s", "--"]
    people, commits, commit = People(), [], None
    skipped = 0
    for line in git.lines(command):
        if line.startswith("\x1e"):
            sha, author, email, day, parents, title = line[1:].split("\x1f", 5)
            commit = {"sha": sha, "key": people.add(author, email), "name": author, "email": email, "day": day,
                      "merge": " " in parents, "parents": parents.split(), "title": title, "added": 0, "deleted": 0, "areas": Counter()}
            commits.append(commit)
            if len(commits) % 500 == 0:
                git.progress(f"Reading the history... {len(commits):,} commits")
        elif line and commit:
            added, deleted, path = line.split("\t", 2)
            if added == "-":  # binary file
                continue
            added, deleted, path = int(added), int(deleted), new_path(path)
            if skip_generated and GENERATED.search(path.lower()):
                skipped += added + deleted
                continue
            commit["added"] += added
            commit["deleted"] += deleted
            commit["areas"][path.split("/")[0] if "/" in path else "(top folder)"] += added + deleted
    if not commits:
        raise ReportError("This repository has no commits.")

    main_names = {}
    for main, others in load_aliases():
        for other in others:
            people.join(people.key(main), people.key(other))
        main_names[people.key(main)] = main
    main_names = {people.find(key): main for key, main in main_names.items()}

    groups = defaultdict(list)
    for commit in commits:
        groups[people.find(commit["key"])].append(commit)

    files = count_existing(git, folder, revision, skip_generated)
    owners = count_owners(git, folder, revision, files) if by_developer else {}
    developers, last_merges = [], []
    owner = {c["sha"]: root for root, items in groups.items() for c in items}
    for root, items in groups.items():
        work = [c for c in items if not c["merge"]]
        merges = [c for c in items if c["merge"]]
        # Git lists the newest first, and max() keeps the first of several commits on the same day.
        last_work, last_merge = (max(group, key=lambda c: c["day"], default=None) for group in (work, merges))
        last_merges.append(last_merge)
        areas, months = Counter(), Counter()
        for c in work:
            areas.update(c["areas"])
            months[c["day"][:7]] += 1
        names = Counter(c["name"] for c in items)
        developers.append({
            "name": main_names.get(root) or names.most_common(1)[0][0],
            "names": sorted(names), "emails": sorted({c["email"].lower() for c in items}),
            "commits": len(work), "merges": len(items) - len(work),
            "added": sum(c["added"] for c in work), "deleted": sum(c["deleted"] for c in work),
            "existing": sum(owners.get(c["sha"], 0) for c in items),
            "days": len({c["day"] for c in work}),
            "first": min(c["day"] for c in items), "last": max(c["day"] for c in items),
            "lastWork": last_work and [last_work["day"], last_work["added"], last_work["deleted"]],
            "lastMerge": last_merge and [last_merge["day"], *count_merged(git, folder, last_merge["sha"], skip_generated)],
            "months": dict(months), "areas": [[a, n] for a, n in areas.most_common(3) if n],
        })
    name_of = {root: d["name"] for root, d in zip(groups, developers)}
    for d, merge in zip(developers, last_merges):
        if merge:  # its second parent is the newest commit of the branch that was merged
            d["lastMerge"].append(merge_source(merge["title"], name_of.get(owner.get(merge["parents"][1]))))
    total = {key: sum(d[key] for d in developers) for key in ("commits", "merges", "added", "deleted")}
    total["modified"] = total["added"] + total["deleted"]
    total["existing"] = sum(files.values())
    for d in developers:
        d["modified"] = d["added"] + d["deleted"]
        d["net"] = d["added"] - d["deleted"]
        for key in ("commits", "merges", "added", "deleted", "modified", "existing"):
            d[key + "Pct"] = round(100 * d[key] / total[key], 2) if total[key] else 0
    developers.sort(key=lambda d: (-d["commits"], -d["modified"], d["name"].lower()))

    first, last = min(d["first"] for d in developers), max(d["last"] for d in developers)
    months, year, month = [], int(first[:4]), int(first[5:7])
    while f"{year:04}-{month:02}" <= last[:7]:
        months.append(f"{year:04}-{month:02}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return {"repo": name, "created": datetime.now().strftime("%d %b %Y, %H:%M"),
            "branch": branch, "byDeveloper": by_developer,
            "skipGenerated": skip_generated, "skipped": skipped, "total": total,
            "first": first, "last": last, "months": months, "developers": developers}


# ------------------------------------------------------------------ writing the report

def write_csv(path, header, rows):
    def safe(value):  # a name must not be able to run as an Excel formula
        return "'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") else value
    with open(path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows([safe(v) for v in row] for row in rows)


def write_excel(path, sheets):
    """Write [(sheet name, header, rows)] as a plain .xlsx file, without needing a package."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/"
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    top = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

    def cell(column, row, value, header):
        letters, n = "", column + 1
        while n:
            n, rest = divmod(n - 1, 26)
            letters = chr(65 + rest) + letters
        if isinstance(value, (int, float)):
            return f'<c r="{letters}{row}" s="{3 if isinstance(value, float) else 2}"><v>{value}</v></c>'
        text = escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", str(value)))
        return f'<c r="{letters}{row}" t="inlineStr" s="{int(header)}"><is><t xml:space="preserve">{text}</t></is></c>'

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as file:
        numbers = range(1, len(sheets) + 1)
        file.writestr("[Content_Types].xml", top + f'<Types xmlns="{package}content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      f'<Override PartName="/xl/workbook.xml" ContentType="{kind}sheet.main+xml"/>'
                      f'<Override PartName="/xl/styles.xml" ContentType="{kind}styles+xml"/>'
                      + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{kind}worksheet+xml"/>'
                                for i in numbers) + "</Types>")
        file.writestr("_rels/.rels", top + f'<Relationships xmlns="{package}relationships"><Relationship Id="rId1" '
                      f'Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        file.writestr("xl/_rels/workbook.xml.rels", top + f'<Relationships xmlns="{package}relationships">'
                      + "".join(f'<Relationship Id="rId{i}" Type="{rel}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                                for i in numbers)
                      + f'<Relationship Id="rId0" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
        file.writestr("xl/workbook.xml", top + f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                      + "".join(f'<sheet name="{escape(sheets[i - 1][0])}" sheetId="{i}" r:id="rId{i}"/>' for i in numbers)
                      + "</sheets></workbook>")
        # Styles: 0 text, 1 header, 2 whole number, 3 percentage points with two decimals
        file.writestr("xl/styles.xml", top + f'<styleSheet xmlns="{main}">'
                      '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                      '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                      '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
                      '<fill><patternFill patternType="solid"><fgColor rgb="FFE4E4E2"/></patternFill></fill></fills>'
                      '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="4">'
                      '<xf/><xf fontId="1" fillId="2" applyFont="1" applyFill="1"/>'
                      '<xf numFmtId="3" applyNumberFormat="1"/><xf numFmtId="4" applyNumberFormat="1"/></cellXfs></styleSheet>')
        for i, (_, header, rows) in zip(numbers, sheets):
            table = [header, *rows]
            widths = [min(60, max(len(str(row[c])) for row in table) + 3) for c in range(len(header))]
            file.writestr(f"xl/worksheets/sheet{i}.xml", top + f'<worksheet xmlns="{main}"><sheetViews><sheetView '
                          'workbookViewId="0"><pane xSplit="1" ySplit="1" topLeftCell="B2" activePane="bottomRight" '
                          'state="frozen"/></sheetView></sheetViews><cols>'
                          + "".join(f'<col min="{c}" max="{c}" width="{w}" customWidth="1"/>' for c, w in enumerate(widths, 1))
                          + "</cols><sheetData>"
                          + "".join(f'<row r="{r}">' + "".join(cell(c, r, v, r == 1) for c, v in enumerate(row)) + "</row>"
                                    for r, row in enumerate(table, 1))
                          + "</sheetData></worksheet>")


def write_report(data, out_root):
    folder_name = re.sub(r"[^\w.-]+", "_", data["repo"]) + datetime.now().strftime("_%Y-%m-%d_%H%M%S")
    folder = Path(out_root) / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    total, developers = data["total"], data["developers"]
    extra = data["byDeveloper"]  # the optional column with existing lines per developer
    totals = ("Summary", ["Statistic", "Value"], [
        ["Repository", data["repo"]], ["Branch", data["branch"]], ["Codebase commits", total["commits"]],
        ["Merge commits", total["merges"]],
        ["Total commits", total["commits"] + total["merges"]], ["Lines added", total["added"]], ["Lines deleted", total["deleted"]],
        ["Lines modified (added + deleted)", total["modified"]],
        ["Lines existing now", total["existing"]], ["Developers", len(developers)],
        ["First commit", data["first"]], ["Last commit", data["last"]],
        ["Generated-file lines left out", data["skipped"]]])
    contributions = ("Developers",
              ["Developer", "Emails", "Codebase commits", "Merge commits", "Total commits", "Lines added", "Lines deleted", "Lines modified",
               "Net lines (added - deleted)", "Active days", "First commit", "Last commit",
               *(["Lines existing now"] if extra else [])],
              [[d["name"], "; ".join(d["emails"]), d["commits"], d["merges"], d["commits"] + d["merges"], d["added"], d["deleted"],
                d["modified"], d["net"], d["days"], d["first"], d["last"],
                *([d["existing"]] if extra else [])] for d in developers])
    percentages = ("Contribution %",
              ["Developer", "Codebase commits %", "Merge commits %", "Lines added %", "Lines deleted %", "Lines modified %",
               *(["Lines existing now %"] if extra else [])],
              [[d["name"], d["commitsPct"], d["mergesPct"], d["addedPct"], d["deletedPct"], d["modifiedPct"],
                *([d["existingPct"]] if extra else [])] for d in developers])
    activity = ("Codebase commits per month", ["Developer", *data["months"]],
                [[d["name"], *(d["months"].get(m, 0) for m in data["months"])] for d in developers])
    for file, (_, header, rows) in (("total_repository_statistics.csv", totals),
                                    ("developer_contributions.csv", contributions),
                                    ("contribution_percentage.csv", percentages)):
        write_csv(folder / file, header, rows)
    write_excel(folder / "DevContribution.xlsx", [totals, contributions, percentages, activity])
    template = (HERE / "report_template.html").read_text(encoding="utf-8")
    safe_json = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    report = folder / "report.html"
    report.write_text(template.replace("/*DATA*/null", safe_json), encoding="utf-8")
    return report


def pdf_of(report):
    """{repo}_{date and time}_Report.pdf, beside report.html (the folder already has that name)."""
    return report.with_name(report.parent.name + "_Report.pdf")


def find_browser():
    """Microsoft Edge (part of Windows) or Google Chrome: they turn the report page into a PDF."""
    for base in filter(None, map(os.environ.get, ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"))):
        for program in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            if (Path(base) / program).exists():
                return str(Path(base) / program)
    return next(filter(None, map(shutil.which, ("google-chrome", "chromium", "chromium-browser", "msedge"))), None)


def make_pdf(report, pdf):
    """True if the PDF was made. The other files do not depend on it."""
    browser = find_browser()
    if not browser:
        return False
    profile = tempfile.mkdtemp(prefix="repo-report-pdf-")  # apart from the user's own browser and its sign-ins
    try:
        subprocess.run([browser, "--headless", "--disable-gpu", "--no-first-run", "--disable-extensions",
                        "--do-not-de-elevate",  # as administrator, the browser would otherwise restart itself
                        f"--user-data-dir={profile}", "--no-pdf-header-footer", f"--print-to-pdf={pdf.resolve()}",
                        report.resolve().as_uri()],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=90, creationflags=NO_WINDOW)
        for _ in range(20):  # the file can appear a moment after the browser has ended
            if pdf.exists() and pdf.stat().st_size:
                return True
            time.sleep(0.25)
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        remove_folder(profile)
    return False


SETTINGS = HERE / "settings.json"
PASSWORDS = HERE / "passwords.json"  # encrypted by Windows, and never uploaded (.gitignore)
PROTECTED_MARK = "<p>This report is protected.</p>"  # how to recognise our own page
MIN_PASSWORD = 12  # the page is public, so anyone can keep guessing: short passwords would be found


def new_password():
    letters = "abcdefghjkmnpqrstuvwxyz23456789"  # without look-alikes such as l and 1
    return "-".join("".join(secrets.choice(letters) for _ in range(5)) for _ in range(4))


def encrypt(key, nonce, text):
    """AES-256-GCM by Windows itself (CNG), so that no Python package is needed. Returns data + tag."""
    if os.name != "nt":
        raise ReportError("The protected page can only be made on Windows.")
    import ctypes
    from ctypes import wintypes

    class Mode(ctypes.Structure):  # BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO
        _fields_ = [("cbSize", wintypes.ULONG), ("dwInfoVersion", wintypes.ULONG),
                    ("pbNonce", ctypes.c_void_p), ("cbNonce", wintypes.ULONG),
                    ("pbAuthData", ctypes.c_void_p), ("cbAuthData", wintypes.ULONG),
                    ("pbTag", ctypes.c_void_p), ("cbTag", wintypes.ULONG),
                    ("pbMacContext", ctypes.c_void_p), ("cbMacContext", wintypes.ULONG),
                    ("cbAAD", wintypes.ULONG), ("cbData", ctypes.c_ulonglong), ("dwFlags", wintypes.ULONG)]

    def check(status):
        if status:
            raise ReportError(f"Windows could not encrypt the page (0x{status & 0xFFFFFFFF:08X}).")
    dll, pointer = ctypes.WinDLL("bcrypt"), ctypes.c_void_p
    ulong = wintypes.ULONG
    dll.BCryptOpenAlgorithmProvider.argtypes = [pointer, wintypes.LPCWSTR, wintypes.LPCWSTR, ulong]
    dll.BCryptSetProperty.argtypes = [pointer, wintypes.LPCWSTR, pointer, ulong, ulong]
    dll.BCryptGenerateSymmetricKey.argtypes = [pointer, pointer, pointer, ulong, pointer, ulong, ulong]
    dll.BCryptEncrypt.argtypes = [pointer, pointer, ulong, pointer, pointer, ulong, pointer, ulong, pointer, ulong]
    dll.BCryptDestroyKey.argtypes = [pointer]
    dll.BCryptCloseAlgorithmProvider.argtypes = [pointer, ulong]
    algorithm, handle, written = pointer(), pointer(), ulong()
    check(dll.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "AES", None, 0))
    try:
        chaining = ctypes.create_unicode_buffer("ChainingModeGCM")
        check(dll.BCryptSetProperty(algorithm, "ChainingMode", chaining, ctypes.sizeof(chaining), 0))
        check(dll.BCryptGenerateSymmetricKey(algorithm, ctypes.byref(handle), None, 0, key, len(key), 0))
        try:
            nonce_buffer, tag = ctypes.create_string_buffer(nonce, len(nonce)), ctypes.create_string_buffer(16)
            output = ctypes.create_string_buffer(len(text))
            mode = Mode(cbSize=ctypes.sizeof(Mode), dwInfoVersion=1, pbNonce=ctypes.addressof(nonce_buffer),
                        cbNonce=len(nonce), pbTag=ctypes.addressof(tag), cbTag=16)
            check(dll.BCryptEncrypt(handle, text, len(text), ctypes.byref(mode), None, 0, output, len(text),
                                    ctypes.byref(written), 0))
            return output.raw + tag.raw
        finally:
            dll.BCryptDestroyKey(handle)
    finally:
        dll.BCryptCloseAlgorithmProvider(algorithm, 0)


def protect(report, password):
    """Encrypt report.html into Protected_Page/index.html, which is safe to put on a public website."""
    password = unicodedata.normalize("NFC", password.strip())
    if len(password) < MIN_PASSWORD:
        raise ReportError(f"Use a password of at least {MIN_PASSWORD} characters.")
    salt, nonce, rounds = secrets.token_bytes(16), secrets.token_bytes(12), 600_000
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds, 32)
    box = {"rounds": rounds}
    for name, value in (("salt", salt), ("iv", nonce), ("data", encrypt(key, nonce, report.read_bytes()))):
        box[name] = base64.b64encode(value).decode()
    page = report.parent / "Protected_Page" / "index.html"
    page.parent.mkdir(exist_ok=True)
    template = (HERE / "protected_template.html").read_text(encoding="utf-8")
    page.write_text(template.replace("/*BOX*/null", json.dumps(box)), encoding="utf-8")
    return page


def windows_secret(data, lock):
    """Encrypt (lock) or decrypt with the key of this Windows account (DPAPI)."""
    if os.name != "nt":
        raise ReportError("Passwords can only be saved on Windows.")
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]
    crypt, kernel = ctypes.WinDLL("crypt32"), ctypes.WinDLL("kernel32")
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    call = crypt.CryptProtectData if lock else crypt.CryptUnprotectData
    call.argtypes = [ctypes.c_void_p] * 5 + [wintypes.DWORD, ctypes.c_void_p]
    buffer = ctypes.create_string_buffer(data, len(data))
    source, result = Blob(len(data), ctypes.addressof(buffer)), Blob()
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):  # 1: never show a popup
        raise ReportError("Windows could not open the saved passwords. They belong to the Windows account that saved them.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def load_passwords():
    """[{date, repo, link, salt, password}], the newest first."""
    if not PASSWORDS.exists():
        return []
    try:
        return json.loads(windows_secret(base64.b64decode(json.loads(PASSWORDS.read_text(encoding="utf-8"))["box"]), False))
    except (ValueError, KeyError, TypeError):
        raise ReportError(f"The saved passwords cannot be read:\n{PASSWORDS}") from None


def store_passwords(items):
    box = base64.b64encode(windows_secret(json.dumps(items).encode(), True)).decode()
    draft = PASSWORDS.with_suffix(".tmp")  # replaced in one step, so that a crash cannot damage the old file
    draft.write_text(json.dumps({"box": box}), encoding="utf-8")
    os.replace(draft, PASSWORDS)


def remember(password, page_text, report_text, link):
    """Keep the password of a protected page, so that it can be looked up later."""
    salt, repo = read_box(page_text)["salt"], re.search(r'const D = \{"repo": ("(?:[^"\\]|\\.)*")', report_text)
    item = {"date": datetime.now().strftime("%Y-%m-%d %H:%M"), "repo": json.loads(repo.group(1)) if repo else "report",
            "link": link, "salt": salt, "password": password.strip()}
    store_passwords([item] + [old for old in load_passwords() if old["salt"] != salt])


def read_box(page_text):
    """The encrypted part of a protected page."""
    match = re.search(r"const box = (\{.*?\});", page_text)
    if not match:
        raise ReportError("That address does not have a protected report.")
    return json.loads(match.group(1))


def unlock(page_text, password):
    """The report inside a protected page, or None if the password is not right."""
    box = read_box(page_text)
    salt, nonce, data = (base64.b64decode(box[name]) for name in ("salt", "iv", "data"))
    key = hashlib.pbkdf2_hmac("sha256", unicodedata.normalize("NFC", password.strip()).encode(), salt, box["rounds"], 32)
    # In GCM, encrypting twice gives the text back. The tag at the end only fits with the right key.
    text = encrypt(key, nonce, data[:-16])[:-16]
    return text.decode("utf-8") if secrets.compare_digest(encrypt(key, nonce, text), data) else None


def online_page(link):
    try:
        request = urllib.request.Request(f"{link}?v={int(time.time())}", headers={"User-Agent": "DevContribution"})
        with urllib.request.urlopen(request, timeout=20) as reply:
            return reply.read().decode("utf-8", "replace")
    except OSError as error:
        raise ReportError(f"The online page could not be opened:\n{link}\n{error}") from None


def load_settings():
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def publish_target(text):
    """Return (upload address, owner, website address) for a GitHub repository."""
    source, path, is_local = parse_repo(text)
    if is_local or not source.startswith("https://github.com/"):
        raise ReportError("The page can only be uploaded to a GitHub repository, for example owner/repository.")
    owner, name = path.split("/")
    site = f"https://{owner.lower()}.github.io/"
    return source, owner, site if name.lower() == site[8:-1] else f"{site}{name}/"


def publish(git, page, address, owner):
    """Put the protected page into the repository as index.html. Its other files are left alone.

    GitHub decides who may do this: only the owner and collaborators with write access.
    """
    accounts = []
    try:
        accounts = [a.strip().lower() for a in git.lines(["credential-manager", "github", "list"])]
    except ReportError:
        pass  # another sign-in helper: git asks by itself
    if owner.lower() in accounts:  # with several accounts signed in, the owner's is the right one
        address = address.replace("https://", f"https://{owner}@", 1)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    work = tempfile.mkdtemp(prefix="repo-report-web-")
    site = Path(work) / "site"

    def run(*args):
        return list(git.lines(["-C", str(site), *args], env))
    try:
        git.progress("Connecting to GitHub... sign in if a popup appears.")
        list(git.lines(["clone", "--quiet", "--depth", "1", "--", address, str(site)], env))
        target = site / "index.html"
        if target.exists() and PROTECTED_MARK not in target.read_text(encoding="utf-8", errors="replace"):
            raise ReportError("That repository already has another index.html, so nothing was uploaded.")
        if not git.answer("-C", str(site), "rev-parse", "--verify", "--quiet", "HEAD"):
            run("symbolic-ref", "HEAD", "refs/heads/main")  # an empty repository
        shutil.copyfile(page, target)
        git.progress("Uploading the protected page...")
        run("-c", "core.autocrlf=false", "add", "--", "index.html")
        # The commit is public, so it must not show the e-mail address of whoever uploads.
        run("-c", "user.name=DevContribution", "-c", "user.email=noreply@devcontribution.invalid",
            "commit", "--quiet", "-m", "Update report")
        run("push", "--quiet", "origin", "HEAD")
    except ReportError as error:
        if re.search(r"denied|\b40[13]\b|not found|authentication|could not read|cancel", str(error), re.I):
            who = re.search(r"denied to ([\w-]+)", str(error))
            raise AuthError((f"The GitHub account '{who.group(1)}' has" if who else "Check the repository name. If it is right, you have") +
                            " no permission to upload to this repository.\n\nSign in with an account that has write "
                            f"access, or ask {owner} to add you: Settings > Collaborators > Add people.") from None
        raise
    finally:
        remove_folder(work)


def remove_folder(folder):
    for base, _, files in os.walk(folder):  # git marks its files read-only, which blocks deletion on Windows
        for file in files:
            try:
                os.chmod(os.path.join(base, file), stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
    shutil.rmtree(folder, ignore_errors=True)


def build(repo, git, ask_token, out_root=DEFAULT_OUT, branch="", skip_generated=True, by_developer=False):
    source, name, is_local = parse_repo(repo)
    branch = branch.strip()

    def save(data):
        report = write_report(data, out_root)
        git.progress("Creating the PDF...")
        make_pdf(report, pdf_of(report))
        return report

    if is_local:
        return save(analyse(git, source, name, *find_branch(git, source, branch), skip_generated, by_developer))
    work = tempfile.mkdtemp(prefix="repo-report-")
    try:
        token, attempt = None, 0
        while True:
            target = Path(work) / f"clone{attempt}"
            git.progress("Connecting... sign in if a popup appears.")
            try:
                git.clone(source, target, branch, token)
                break
            except BranchError:
                if branch != "main":
                    raise
                branch = ""  # "main" is filled in by default, but this repository calls its main branch something else
            except AuthError as error:
                token, attempt = ask_token(name, str(error), attempt), attempt + 1
                if not token:
                    raise Cancelled() from None
        branch = branch or git.answer("-C", str(target), "symbolic-ref", "--short", "HEAD") or "default"
        return save(analyse(git, str(target), name, branch, "HEAD", skip_generated, by_developer))
    finally:
        remove_folder(work)


# ------------------------------------------------------------------ the window

def draw_logo(tk, size, background, ink="#191919"):
    """The branch symbol, drawn with soft edges at any size."""
    from math import hypot
    mix = [[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in (background, ink)]
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            x, y = (px + .5) * 24 / size, (py + .5) * 24 / size
            away = min(hypot(x - 6, y - min(max(y, 3), 15)),           # the trunk
                       abs(hypot(x - 18, y - 6) - 3), abs(hypot(x - 6, y - 18) - 3),  # the two commits
                       abs(hypot(x - 9, y - 9) - 9) if x >= 9 and y >= 9 else 99)     # the branch
            cover = min(1, max(0, (1 - away) * size / 24 + .5))
            row.append("#%02x%02x%02x" % tuple(round(a + (b - a) * cover) for a, b in zip(*mix)))
        rows.append("{" + " ".join(row) + "}")
    image = tk.PhotoImage(width=size, height=size)
    image.put(" ".join(rows))
    return image


def run_window():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DevContribution")  # own taskbar icon
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled screens
        except (AttributeError, OSError):
            pass

    root = tk.Tk()
    root.title("DevContribution")
    root.resizable(False, False)
    events, state = queue.Queue(), {"git": None, "report": None}
    repo, status = tk.StringVar(), tk.StringVar(value="Ready.")
    branch, skip_generated = tk.StringVar(value="main"), tk.BooleanVar(value=True)
    by_developer = tk.BooleanVar(value=False)

    icon, logo = draw_logo(tk, 32, "#f2f2f2"), draw_logo(tk, 40, "#f2f2f2")
    root.iconphoto(True, icon)
    brand = ttk.Frame(root, padding=(20, 18, 20, 0))
    brand.grid(row=0, column=0)
    tk.Label(brand, image=logo, background="#f2f2f2", padx=12, pady=12).grid(row=0, column=0)
    ttk.Label(brand, text="DevContribution", font=("Segoe UI", 18, "bold")).grid(row=1, column=0, pady=(6, 0))
    ttk.Label(brand, text="GitHub Developer Contribution Analytics", foreground="#666666").grid(row=2, column=0)
    ttk.Label(brand, text="Every Commit Counts. Every Contribution Matters.",
              font=("Segoe UI", 10, "italic")).grid(row=3, column=0, pady=(6, 0))
    frame = ttk.Frame(root, padding=20)
    frame.grid(row=1, column=0)
    ttk.Label(frame, text="GitHub repository", font=("Segoe UI", 11, "bold")).grid(row=0, column=0, sticky="w")
    entry = ttk.Entry(frame, textvariable=repo, width=58, font=("Segoe UI", 11))
    entry.grid(row=1, column=0, sticky="ew", pady=(6, 2))
    browse = ttk.Button(frame, text="Local folder...", command=lambda: repo.set(filedialog.askdirectory() or repo.get()))
    browse.grid(row=1, column=1, padx=(8, 0), pady=(6, 2))
    ttk.Label(frame, text="owner/repository or the full link. For a private one, a sign-in popup opens.",
              foreground="#666666").grid(row=2, column=0, columnspan=2, sticky="w")
    branch_row = ttk.Frame(frame)
    branch_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(14, 0))
    ttk.Label(branch_row, text="Branch").grid(row=0, column=0, padx=(0, 8))
    branch_entry = ttk.Entry(branch_row, textvariable=branch, width=30)
    branch_entry.grid(row=0, column=1, padx=(0, 8))
    ttk.Label(branch_row, text="Type another name to check that branch.", foreground="#666666").grid(row=0, column=2)
    options = [branch_entry,
               ttk.Checkbutton(frame, text="Leave out generated files (migrations, lock files, build output)",
                               variable=skip_generated),
               ttk.Checkbutton(frame, text="Also count the existing lines of each developer (slower)", variable=by_developer)]
    options[1].grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))
    options[2].grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
    buttons = ttk.Frame(frame)
    buttons.grid(row=6, column=0, columnspan=2, sticky="w", pady=(16, 10))
    create = ttk.Button(buttons, text="Create report")
    cancel = ttk.Button(buttons, text="Cancel", state="disabled")
    show = ttk.Button(buttons, text="Open report", state="disabled",
                      command=lambda: webbrowser.open(state["report"].as_uri()))
    show_pdf = ttk.Button(buttons, text="Open PDF", state="disabled",
                          command=lambda: webbrowser.open(pdf_of(state["report"]).as_uri()))
    where = ttk.Button(buttons, text="Open folder (Excel, CSV)", state="disabled",
                       command=lambda: webbrowser.open(state["report"].parent.as_uri()))
    web = ttk.Button(buttons, text="Protected page...", state="disabled", command=lambda: protect_popup())
    saved = ttk.Button(buttons, text="Saved passwords...", command=lambda: passwords_popup())
    for i, button in enumerate((create, cancel, show, show_pdf, where, web)):
        button.grid(row=0, column=i, padx=(0, 8))
    saved.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
    bar = ttk.Progressbar(frame, mode="indeterminate")
    bar.grid(row=7, column=0, columnspan=2, sticky="ew")
    ttk.Label(frame, textvariable=status, wraplength=620).grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 0))

    def token_popup(name, error, attempt):
        window, result, value = tk.Toplevel(root), {"token": None}, tk.StringVar()
        window.title("Sign in to GitHub")
        window.resizable(False, False)
        window.transient(root)
        box = ttk.Frame(window, padding=20)
        box.grid()
        text = ("That token did not give access to " if attempt else "Your current sign-in cannot open ") + name + "."
        text += ("\n\nCheck the repository name. If it is right and private, paste a GitHub access token that can "
                 "read it. The token is used once and is not saved.")
        ttk.Label(box, text=text, wraplength=440).grid(row=0, column=0, columnspan=3, sticky="w")
        field = ttk.Entry(box, textvariable=value, show="\u2022", width=56)
        field.grid(row=1, column=0, columnspan=3, sticky="ew", pady=12)

        def accept(_=None):
            result["token"] = value.get().strip() or None
            window.destroy()
        ttk.Button(box, text="Create a token on GitHub", command=lambda: webbrowser.open(
            "https://github.com/settings/personal-access-tokens/new")).grid(row=2, column=0, sticky="w")
        ttk.Button(box, text="Cancel", command=window.destroy).grid(row=2, column=1, sticky="e", padx=8)
        ttk.Button(box, text="Sign in", command=accept).grid(row=2, column=2, sticky="e")
        window.bind("<Return>", accept)
        window.bind("<Escape>", lambda _: window.destroy())
        window.grab_set()
        field.focus_set()
        root.wait_window(window)
        return result["token"]

    def upload(page, address, owner, link):
        state["git"] = git = Git(lambda text: events.put(("status", text)))
        busy(True)

        def work():
            try:
                publish(git, page, address, owner)
                events.put(("uploaded", link))
            except Cancelled:
                events.put(("stopped", None))
            except Exception as error:  # shown, not swallowed
                events.put(("not uploaded", f"The protected page is saved on this computer, but was not uploaded.\n\n"
                                            f"{error}\n\n{page}"))
        threading.Thread(target=work, daemon=True).start()

    def protect_popup():
        window, value = tk.Toplevel(root), tk.StringVar(value=new_password())
        target = tk.StringVar(value=load_settings().get("publish_repo", ""))
        window.title("Protected web page")
        window.resizable(False, False)
        window.transient(root)
        box = ttk.Frame(window, padding=20)
        box.grid()
        ttk.Label(box, wraplength=440, text="This makes an encrypted copy of the HTML report and uploads it to the "
                  "GitHub repository below. You need write access to that repository. Only people with the password can read it.\n\nThe password is saved on "
                  "this computer, encrypted for your Windows account. To see it again, use Saved passwords.").grid(row=0, column=0, columnspan=3, sticky="w")
        field = ttk.Entry(box, textvariable=value, width=44, font=("Consolas", 11))
        field.grid(row=1, column=0, columnspan=3, sticky="ew", pady=12)
        ttk.Label(box, text="Upload to (leave empty to only save it on this computer)").grid(
            row=2, column=0, columnspan=3, sticky="w")
        ttk.Entry(box, textvariable=target, width=44).grid(row=3, column=0, columnspan=3, sticky="ew", pady=(4, 14))

        def copy():
            root.clipboard_clear()
            root.clipboard_append(value.get().strip())

        def accept(_=None):
            try:
                repository = target.get().strip()
                place = publish_target(repository) if repository else None
                page = protect(state["report"], value.get())
                remember(value.get(), page.read_text(encoding="utf-8"), state["report"].read_text(encoding="utf-8"),
                         place[2] if place else "")
                if repository != load_settings().get("publish_repo", ""):
                    SETTINGS.write_text(json.dumps({**load_settings(), "publish_repo": repository}, indent=2),
                                        encoding="utf-8")
            except (ReportError, OSError) as error:
                messagebox.showerror("DevContribution", str(error), parent=window)
                return
            window.destroy()
            if place:
                upload(page, *place)
            else:
                status.set(f"Protected page saved: {page}")
                webbrowser.open(page.parent.as_uri())
        ttk.Button(box, text="Copy password", command=copy).grid(row=4, column=0, sticky="w")
        ttk.Button(box, text="Cancel", command=window.destroy).grid(row=4, column=1, sticky="e", padx=8)
        ttk.Button(box, text="Create page", command=accept).grid(row=4, column=2, sticky="e")
        window.bind("<Return>", accept)
        window.bind("<Escape>", lambda _: window.destroy())
        window.grab_set()
        field.focus_set()

    def passwords_popup():
        try:
            items = load_passwords()
        except (ReportError, OSError) as error:
            messagebox.showerror("DevContribution", str(error))
            return
        window, typed, answer = tk.Toplevel(root), tk.StringVar(), tk.StringVar()
        window.title("Saved passwords")
        window.resizable(False, False)
        window.transient(root)
        box = ttk.Frame(window, padding=20)
        box.grid()
        ttk.Label(box, text="Every upload has its own password. Only the one marked \"Online now\" opens the online page.").grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))
        table = ttk.Treeview(box, columns=("date", "repo", "state", "password"), show="headings", height=7, selectmode="browse")
        for name, title, width in (("date", "Created", 150), ("repo", "Report", 290), ("state", "Page", 150),
                                   ("password", "Password", 230)):
            table.heading(name, text=title, anchor="w")
            table.column(name, width=width, anchor="w")
        table.grid(row=1, column=0, columnspan=4, sticky="ew")
        shown, online = set(), {}  # online: {link: salt of the page that is there now, or None if it did not open}

        def fill():
            chosen = table.selection()
            table.delete(*table.get_children())
            for item in items:
                page = ("Not uploaded" if not item["link"] else "Checking..." if item["link"] not in online else
                        "Unknown (offline?)" if online[item["link"]] is None else
                        "Online now" if online[item["link"]] == item["salt"] else "Not online")
                table.insert("", "end", iid=item["salt"], values=(
                    item["date"], item["repo"], page, item["password"] if item["salt"] in shown else "\u2022" * 12))
            keep = [i for i in chosen if table.exists(i)] or [i["salt"] for i in items[:1]]
            table.selection_set(keep)

        def later(action):  # a worker may not touch the window itself
            events.put(("call", lambda: action() if window.winfo_exists() else None))

        def look():
            for link in {item["link"] for item in items if item["link"]}:
                try:
                    salt = read_box(online_page(link))["salt"]
                except ReportError:
                    salt = None
                later(lambda link=link, salt=salt: (online.update({link: salt}), fill()))

        def selected():
            return next((item for item in items if item["salt"] in table.selection()), None)

        def show_one():
            if selected():
                shown.symmetric_difference_update({selected()["salt"]})
                fill()

        def copy_one():
            if selected():
                root.clipboard_clear()
                root.clipboard_append(selected()["password"])
                answer.set("Copied.")

        def check(_=None):
            password, repository = typed.get().strip(), load_settings().get("publish_repo", "")
            if not password or str(check_button.cget("state")) == "disabled":
                return
            if not repository:
                answer.set("No page has been uploaded yet.")
                return
            answer.set("Checking the online page...")
            check_button.configure(state="disabled")

            def work():
                try:
                    link = publish_target(repository)[2]
                    page = online_page(link)
                    report, salt = unlock(page, password), read_box(page)["salt"]
                    text = "That password is not right for the page that is online now."
                    if report is not None:
                        text = "Right. This password opens the page that is online now."
                        if all(item["salt"] != salt for item in load_passwords()):
                            remember(password, page, report, link)
                            text += " It is now saved in the list."
                except Exception as error:  # shown, not swallowed
                    text, report = str(error), None

                def finish_check():
                    answer.set(text)
                    check_button.configure(state="normal")
                    if report is not None:
                        items[:] = load_passwords()
                        online[link] = salt
                        fill()
                later(finish_check)
            threading.Thread(target=work, daemon=True).start()
        ttk.Button(box, text="Show or hide", command=show_one).grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Button(box, text="Copy password", command=copy_one).grid(row=2, column=1, sticky="w", padx=8, pady=(10, 0))
        ttk.Label(box, text="Check a password against the online page").grid(row=3, column=0, columnspan=4, sticky="w", pady=(20, 4))
        field = ttk.Entry(box, textvariable=typed, width=44, font=("Consolas", 11))
        field.grid(row=4, column=0, columnspan=3, sticky="w")
        check_button = ttk.Button(box, text="Check", command=check)
        check_button.grid(row=4, column=3, sticky="w", padx=8)
        ttk.Label(box, textvariable=answer, wraplength=700).grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Button(box, text="Close", command=window.destroy).grid(row=6, column=3, sticky="e", pady=(10, 0))
        box.columnconfigure(3, weight=1)
        field.bind("<Return>", check)
        window.bind("<Escape>", lambda _: window.destroy())
        fill()
        window.grab_set()
        field.focus_set()
        threading.Thread(target=look, daemon=True).start()

    def ask_token(name, error, attempt):  # runs in the worker; the popup itself opens in the window's thread
        answer = queue.Queue()
        events.put(("token", (name, error, attempt, answer)))
        return answer.get()

    def busy(on):
        for widget in (create, entry, browse, *options):
            widget.configure(state="disabled" if on else "normal")
        cancel.configure(state="normal" if on else "disabled")
        for widget in (show, where, web):
            widget.configure(state="normal" if state["report"] and not on else "disabled")
        ready = state["report"] and not on and pdf_of(state["report"]).exists()
        show_pdf.configure(state="normal" if ready else "disabled")
        bar.start(12) if on else bar.stop()

    def start(_=None):
        if state["git"]:
            return
        state["git"] = git = Git(lambda text: events.put(("status", text)))
        state["report"] = None
        values = (repo.get(), branch.get(), skip_generated.get(), by_developer.get())
        busy(True)

        def work():
            try:
                events.put(("done", build(values[0], git, ask_token, DEFAULT_OUT, *values[1:])))
            except Cancelled:
                events.put(("stopped", None))
            except ReportError as error:
                events.put(("error", str(error)))
            except Exception as error:  # shown, not swallowed
                events.put(("error", f"Unexpected problem: {type(error).__name__}: {error}"))
        threading.Thread(target=work, daemon=True).start()

    def finish(text):
        state["git"] = None
        busy(False)
        status.set(text)

    def poll():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "status":
                    status.set(value)
                elif kind == "call":
                    value()
                elif kind == "token":
                    name, error, attempt, answer = value
                    answer.put(token_popup(name, error, attempt))
                elif kind == "done":
                    state["report"] = value
                    finish(f"Done. Saved in {value.parent}" + ("" if pdf_of(value).exists() else
                           "\nThe PDF could not be created. It needs Microsoft Edge or Google Chrome."))
                elif kind == "uploaded":
                    finish(f"Uploaded. It can take a minute or two to appear at {value}")
                    messagebox.showinfo("DevContribution", f"The protected page is uploaded.\n\n{value}\n\nIt can take a "
                                        "minute or two to appear. The first time, turn on GitHub Pages in the "
                                        "repository: Settings > Pages > main > Save.")
                elif kind == "not uploaded":
                    finish("The protected page was not uploaded.")
                    messagebox.showerror("DevContribution", value)
                elif kind == "stopped":
                    finish("Cancelled.")
                elif kind == "error":
                    finish("The report was not created.")
                    messagebox.showerror("DevContribution", value)
        except queue.Empty:
            pass
        root.after(100, poll)

    def close():
        if state["git"]:
            state["git"].cancel()
        root.destroy()

    create.configure(command=start)
    cancel.configure(command=lambda: state["git"] and state["git"].cancel())
    entry.bind("<Return>", start)
    branch_entry.bind("<Return>", start)
    root.protocol("WM_DELETE_WINDOW", close)
    entry.focus_set()
    poll()
    root.mainloop()


# ------------------------------------------------------------------ administrator mode

def is_admin():
    if os.name != "nt":
        return True  # the rule is for Windows only
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def restart_as_admin():
    """Ask Windows (UAC) to start the window again as administrator. False if that was declined."""
    import ctypes
    windowed = Path(sys.executable).with_name("pythonw.exe")  # no extra console window
    program = str(windowed if windowed.exists() else sys.executable)
    script = subprocess.list2cmdline([str(Path(__file__).resolve())])
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", program, script, str(HERE), 1) > 32


def main():
    parser = argparse.ArgumentParser(description="Developer-wise contribution report for a Git repository.")
    parser.add_argument("repo", nargs="?", help="owner/repository, a link, or a local folder; leave out for the window")
    parser.add_argument("--branch", default="", help="branch to count (default: the main branch)")
    parser.add_argument("--include-generated", action="store_true", help="also count generated files")
    parser.add_argument("--existing-by-developer", action="store_true",
                        help="also count the existing lines of each developer (slower)")
    parser.add_argument("--protect", action="store_true",
                        help="also make a password-protected page that can be put on a public website")
    parser.add_argument("--out", default=DEFAULT_OUT, help=f"where to save (default: {DEFAULT_OUT})")
    args = parser.parse_args()
    if not is_admin():
        if args.repo:
            sys.exit("Administrator mode is required. Open the terminal with 'Run as administrator' and try again.")
        if "debugpy" in sys.modules:  # restarting would leave the debugger behind
            sys.exit("\nDevContribution did not open: VS Code is not running as administrator.\n"
                     "Close every VS Code window, right-click Visual Studio Code in the Start menu, choose\n"
                     "'Run as administrator', open this folder and press F5 again.\n")
        if not restart_as_admin():
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, "This app runs only as administrator.\n\nStart it again and choose Yes.",
                                             "DevContribution", 0x30)
        return None
    if not args.repo:
        return run_window()

    def ask_token(name, error, attempt):
        import getpass
        print(f"No access to {name}:\n{error}")
        return getpass.getpass("GitHub access token (empty to stop): ").strip() or None
    try:
        report = build(args.repo, Git(), ask_token, args.out, args.branch, not args.include_generated,
                       args.existing_by_developer)
    except Cancelled:
        sys.exit("Cancelled.")
    except ReportError as error:
        sys.exit(str(error))
    with open(report.parent / "total_repository_statistics.csv", encoding="utf-8-sig", newline="") as file:
        for name, value in list(csv.reader(file))[1:]:
            print(f"{name:<34}{int(value):>14,}" if value.isdigit() else f"{name:<34}{value:>14}")
    print(f"\nReport: {report}")
    print(f"PDF:    {pdf_of(report)}" if pdf_of(report).exists() else
          "The PDF could not be created. It needs Microsoft Edge or Google Chrome.")
    if args.protect:
        import getpass
        password = getpass.getpass("Password for the protected page (empty to make one): ").strip()
        if not password:
            password = new_password()
            print(f"Password: {password}")
        try:
            page = protect(report, password)
            print(f"Protected page: {page}")
            remember(password, page.read_text(encoding="utf-8"), report.read_text(encoding="utf-8"), "")
            print("The password is saved. To see it again, open the window and click Saved passwords.")
        except (ReportError, OSError) as error:
            sys.exit(str(error))


if __name__ == "__main__":
    main()
