#!/usr/bin/env python3
"""The GPLv3 source of a released version: record it, pack it, publish it.

  resolve   which commits a language pair's package was built from (the pair's own
            repo and the single-language dictionaries). Run by
            android/native/prep-pair.sh when it fetches a package, because the
            build logs and package index it reads describe only the newest builds.
            Writes <pkg>.sources.json next to the pair's JAR.
  natives   after native/build.sh: pack every cloned upstream at the commit that
            was compiled. The result travels in the same cache entry as the
            compiled tools.
  check     fail unless a src-archive directory is complete.
  assemble  one archive per app version: app code, build scripts and build steps,
            the packed upstreams, the dictionaries. Libraries pinned to a version
            (third_party/pinned.tsv) are listed in it and stored once, separately.
  publish   upload the archive, and any pinned library not there yet, to the
            public bucket and add the version to the list that
            https://www.qvyshift.com/translate-source shows.

Standard library only; needs git, and for publish an authenticated gcloud.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import email.utils
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APT = "https://apertium.projectjj.com/apt"
BUCKET = "qvyshift-translate-source"
PUBLIC = f"https://storage.googleapis.com/{BUCKET}"
PAGE = "https://www.qvyshift.com/translate-source"

APPS = {
    "android": "Translate for Android",
    "ios": "Translate for iPhone and iPad",
    "sardu": "Sardinian Italian Translator for Android",
}
PINNED = {
    "android": ["openfst", "boost-1.86.0", "boost-1.65.1", "icu", "pcre2", "libxml2"],
    "ios": ["openfst", "boost-1.86.0", "icu", "pcre2", "libxml2"],
}
PINNED["sardu"] = PINNED["android"]
NATIVE_DIR = {"android": "android/native", "ios": "ios/native", "sardu": "android/native"}
# Every upstream native/build.sh clones. A build that used another set must not pass.
UPSTREAMS = {
    "apertium", "apertium-anaphora", "apertium-lex-tools", "apertium-recursive",
    "apertium-separable", "cg3", "hfst", "lttoolbox", "deps/rapidjson", "deps/utfcpp",
}

# What of this repo goes in. An allow list, so a new file stays out until someone
# adds it: no store listings, screenshots, publishing scripts, signing files.
COMMON_FILES = [
    r"COPYING", r"LICENSE", r"AUTHORS", r"CHANGELOG", r"\.gitignore",
    r"third_party/(fetch\.sh|pinned\.tsv)",
    r"android/native/.+",
    r"scripts/(source_archive|pair-inventory|check-pair-tools|_pair_catalog)\.py",
]
APP_FILES = {
    "android": COMMON_FILES + [
        r"android/(app|gradle)/.+",
        r"android/(build\.gradle|settings\.gradle|gradle\.properties|gradlew|gradlew\.bat)",
        r"android/pair_[a-z_]+/(build\.gradle|src/main/AndroidManifest\.xml)",
        r"scripts/(list-enabled-pairs|install-natives-android|stage-pair-packs)\.sh",
    ],
    "ios": COMMON_FILES + [
        r"ios/(Translate|TranslateTests|native)/.+",
        r"ios/(project\.yml|Translate\.storekit)",
        r"scripts/(ci-select-xcode|stage-pair-odrs|list-enabled-pairs)\.sh",
    ],
    "sardu": COMMON_FILES + [
        r"sardu/app/(?!src/main/assets/pair/).+", r"sardu/gradle/.+",
        r"sardu/(build\.gradle|settings\.gradle|gradle\.properties|gradlew|gradlew\.bat)",
        r"sardu/pair-sources\.json",
        r"sardu/scripts/(install-natives-unstripped|device-apertium|verify-phrases)\.sh",
    ],
}
NEVER = re.compile(r"\.(keystore|jks|p8|p12|pem|key|mobileprovision|env|aab|apk|ipa)$|(^|/)local\.properties$")
WORKFLOW = {"android": ".github/workflows/release-android.yml", "ios": ".github/workflows/release-ios.yml"}
WORKFLOW["sardu"] = WORKFLOW["android"]
BUILD_STEPS_END = "  # END OF BUILD STEPS"


def die(msg: str):
    print(f"::error::source_archive.py: {msg}" if os.environ.get("GITHUB_ACTIONS")
          else f"source_archive.py: {msg}", file=sys.stderr)
    sys.exit(1)


def run(*cmd, **kw) -> str:
    return subprocess.run([str(c) for c in cmd], check=True, stdout=subprocess.PIPE, text=True, **kw).stdout


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# resolve
# ---------------------------------------------------------------------------

def fetch(url: str, method: str = "GET", missing_ok: bool = False):
    """(body, headers) of a URL; None for a 404 when missing_ok. Retries the rest."""
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "source-archive"})
    token = os.environ.get("GH_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        req.add_header("Authorization", f"Bearer {token}")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read(), r.headers
        except urllib.error.HTTPError as e:
            if e.code == 404 and missing_ok:
                return None
            if e.code in (404, 422) or attempt == 4:
                die(f"{url}: HTTP {e.code}")
        except OSError as e:
            if attempt == 4:
                die(f"{url}: {e}")
        time.sleep(3 * (attempt + 1))


def github_repo(pkg: str) -> str:
    """The GitHub repo of a package in the nightly archive."""
    if pkg == "giella-core":
        return "giellalt/giella-core"
    if m := re.fullmatch(r"giella-shared-(\w+)", pkg):
        return f"giellalt/shared-{m[1]}"
    if m := re.fullmatch(r"giella-([a-z]{3})", pkg):
        return f"giellalt/lang-{m[1]}"
    if re.fullmatch(r"apertium-[a-z_]+(-[a-z_]+)?", pkg):
        return f"apertium/{pkg}"
    die(f"don't know the repo of {pkg}")


# A giella package is built from these besides its own repo (its packaging bundles
# them, so its build log names no versions). From giella-sme's build log, 2027-01-01.
GIELLA_BUILT_FROM = {
    "giella-sme": ["giella-core", "giella-shared-mul", "giella-shared-smi", "giella-sma", "giella-smj"],
}


class Resolver:
    def __init__(self, index_text: str):
        self.index = {}
        for block in index_text.split("\n\n"):
            fields = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", block, re.M))
            if "Package" in fields:
                self.index[fields["Package"]] = fields

    def commit(self, pkg: str, ref: str) -> dict:
        body, _ = fetch(f"https://api.github.com/repos/{github_repo(pkg)}/commits/{ref}")
        c = json.loads(body)
        return {"sha": c["sha"], "date": c["commit"]["committer"]["date"]}

    def version_commit(self, pkg: str, version: str) -> dict:
        m = re.search(r"~([0-9a-f]{7,40})-", version)
        if not m:
            die(f"no commit in the version of {pkg}: {version}")
        return self.commit(pkg, m[1])

    def built(self, pkg: str) -> datetime.datetime:
        """When the package file in the index was built (its time on the server)."""
        _, headers = fetch(f"{APT}/nightly/{self.index[pkg]['Filename']}", "HEAD")
        return email.utils.parsedate_to_datetime(headers["Last-Modified"])

    def log_versions(self, pkg: str, version: str) -> dict:
        """Packages installed for the build, if the public log is of this version."""
        got = fetch(f"{APT}/logs/{pkg}/build.log", missing_ok=True)
        log = got[0].decode("utf-8", "replace") if got else ""
        if f"{version}" not in log:
            return {}
        seen = {}
        for m in re.finditer(r"Setting up (\S+) \((\S+?)\)|(\S+) is already the newest version \((\S+?)\)", log):
            seen[(m[1] or m[3]).split(":")[0]] = m[2] or m[4]
        return seen

    def source(self, pkg: str, parent_built: datetime.datetime, logged: dict) -> dict:
        """The commit of pkg that a package built at parent_built was built with."""
        entry = {"name": pkg, "repo": f"https://github.com/{github_repo(pkg)}"}
        if pkg in logged:
            entry |= {"version": logged[pkg], "commit": self.version_commit(pkg, logged[pkg])["sha"],
                      "how": "installed version in the build log"}
        elif pkg in self.index and self.built(pkg) <= parent_built:
            version = self.index[pkg]["Version"]
            entry |= {"version": version, "commit": self.version_commit(pkg, version)["sha"],
                      "how": "newest package when it was built, and still the newest"}
        else:
            until = parent_built.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            body, _ = fetch(f"https://api.github.com/repos/{github_repo(pkg)}/commits?until={until}&per_page=1")
            commits = json.loads(body)
            if not commits:
                die(f"{pkg} has no commit before {until}")
            entry |= {"commit": commits[0]["sha"], "how": f"last commit before the build of {until}"}
        return entry

    def pair(self, pkg: str, version: str) -> dict:
        if self.index.get(pkg, {}).get("Version") != version:
            die(f"{pkg} {version} is not the version in the package index")
        built = self.built(pkg)
        logged = self.log_versions(pkg, version)
        own = {"name": pkg, "repo": f"https://github.com/{github_repo(pkg)}", "version": version,
               "commit": self.version_commit(pkg, version)["sha"], "how": "package version"}
        body, _ = fetch(f"https://raw.githubusercontent.com/{github_repo(pkg)}/{own['commit']}/configure.ac")
        config = re.sub(r"^\s*(dnl|#).*$", "", body.decode("utf-8", "replace"), flags=re.M)
        sources = [own]
        for dep in re.findall(r"AP_CHECK_LING\(\s*\[?\w+\]?\s*,\s*\[?([\w-]+)", config):
            entry = self.source(dep, built, logged)
            sources.append(entry)
            if dep.startswith("giella-"):
                if dep not in GIELLA_BUILT_FROM:
                    die(f"{pkg} is built from {dep}; add what that is built from to GIELLA_BUILT_FROM")
                if self.index.get(dep, {}).get("Version") == entry.get("version"):
                    dep_built = self.built(dep)
                else:
                    dep_built = datetime.datetime.fromisoformat(
                        self.commit(dep, entry["commit"])["date"].replace("Z", "+00:00"))
                sources += [self.source(d, dep_built, {}) for d in GIELLA_BUILT_FROM[dep]]
        return {"package": pkg, "version": version,
                "built": built.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sources": sources}


def cmd_resolve(a):
    text = Path(a.index).read_text() if a.index else \
        fetch(f"{APT}/nightly/dists/bookworm/main/binary-amd64/Packages")[0].decode()
    got = Resolver(text).pair(a.package, a.version)
    Path(a.out).write_text(json.dumps(got, indent=2) + "\n")
    for s in got["sources"]:
        print(f"SOURCE {s['repo']} {s['commit']} ({s['how']})")


# ---------------------------------------------------------------------------
# natives
# ---------------------------------------------------------------------------

def pristine(clone: Path, dest: Path):
    """The committed files of a clone's HEAD, whatever a build changed in it."""
    dest.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_INDEX_FILE": str(dest.parent / f".{dest.name}.index")}
    run("git", "-C", clone, "read-tree", "HEAD", env=env)
    r = subprocess.run(["git", "-C", str(clone), "checkout-index", "-a", f"--prefix={dest.resolve()}/"], env=env)
    if r.returncode:
        die(f"could not write out {dest.name}; some upstreams have file names that differ only in case, "
            "so on a Mac --out has to be on a case-sensitive disk image")
    os.unlink(env["GIT_INDEX_FILE"])


def cmd_natives(a):
    native, out = Path(a.native), Path(a.out)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    clones = sorted(p.parent for g in ("*/.git", "deps/*/.git") for p in native.glob(g))
    manifest = []
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        for c in clones:
            path = c.relative_to(native).as_posix()
            pristine(c, Path(tmp) / path)
            patched = run("git", "-C", c, "diff", "--name-only", "HEAD").split()
            manifest.append({
                "path": path, "repo": run("git", "-C", c, "remote", "get-url", "origin").strip().removesuffix(".git"),
                "commit": run("git", "-C", c, "rev-parse", "HEAD").strip(),
                "date": run("git", "-C", c, "log", "-1", "--format=%cI").strip(),
                "changed_by_build": patched,
            })
        write_tar(out / "sources.tar.gz", Path(tmp), "", "gz")
    (out / "manifest.json").write_text(json.dumps({"label": a.label, "sources": manifest}, indent=2) + "\n")
    check_natives(out)
    for s in manifest:
        print(f"SOURCE {s['repo']} {s['commit']}")


def check_natives(d: Path) -> dict:
    if not (d / "manifest.json").exists() or not (d / "sources.tar.gz").exists():
        die(f"{d} has no packed source: the compiled tools and their source must come from the same build")
    m = json.loads((d / "manifest.json").read_text())
    got = {s["path"] for s in m["sources"]}
    if got != UPSTREAMS:
        die(f"{d}: packed upstreams differ from the expected set: {sorted(got ^ UPSTREAMS)}")
    return m


def cmd_check(a):
    for d in a.dirs:
        m = check_natives(Path(d))
        print(f"{d}: {len(m['sources'])} upstreams")
        for s in m["sources"]:
            print(f"  {s['path']} {s['commit']} {s['date']}")


# ---------------------------------------------------------------------------
# assemble
# ---------------------------------------------------------------------------

def write_tar(target: Path, root: Path, prefix: str, compression: str):
    """Deterministic tar: sorted names, no owners, fixed times."""
    def clean(info: tarfile.TarInfo):
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 315532800
        info.mode = 0o755 if info.isdir() or info.mode & 0o100 else 0o644
        return info
    paths = sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())
    raw = target.with_suffix(".partial")
    with tarfile.open(raw, "w:gz" if compression == "gz" else "w", format=tarfile.PAX_FORMAT) as tar:
        for p in paths:
            tar.add(p, prefix + p.relative_to(root).as_posix(), recursive=False, filter=clean)
    if compression == "xz":
        with open(target, "wb") as f:
            subprocess.run(["xz", "-T0", "-6", "-c", str(raw)], check=True, stdout=f)
        raw.unlink()
    else:
        raw.replace(target)


def app_files(platform: str, dest: Path) -> int:
    allowed = re.compile("|".join(f"(?:{p})" for p in APP_FILES[platform]))
    tracked = run("git", "-C", REPO, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0")
    files = [f for f in tracked if f and allowed.fullmatch(f)]
    if bad := [f for f in files if NEVER.search(f)]:
        die(f"refusing to pack {bad}")
    if not files:
        die("no app files matched")
    tar = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "HEAD", "--", *files],
                         check=True, stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        t.extractall(dest, filter="tar")
    return len(files)


def stamp_version(platform: str, dest: Path, version: str, build: str):
    """Write the released version into the copies, as the build job does."""
    path, subs = {
        "android": ("android/app/src/main/AndroidManifest.xml",
                    [(r'android:versionCode="\d+"', f'android:versionCode="{build}"'),
                     (r'android:versionName="[^"]*"', f'android:versionName="{version}"')]),
        "ios": ("ios/project.yml",
                [(r'CFBundleShortVersionString: "[^"]*"', f'CFBundleShortVersionString: "{version}"'),
                 (r'CFBundleVersion: "\d+"', f'CFBundleVersion: "{build}"')]),
        "sardu": ("sardu/app/build.gradle", []),
    }[platform]
    text = (dest / path).read_text()
    for pattern, new in subs:
        text, n = re.subn(pattern, new, text)
        if not n:
            die(f"{path}: nothing matches {pattern}")
    if platform == "sardu":
        for field, value in (("versionCode", build), ("versionName", f'["\']{re.escape(version)}["\']')):
            if not re.search(rf"{field}\s*=?\s*{value}", text):
                die(f"{path} does not say {field} {value}")
    (dest / path).write_text(text)


def pinned_table() -> dict:
    rows = (l.split("\t") for l in (REPO / "third_party/pinned.tsv").read_text().splitlines()
            if l and not l.startswith("#"))
    return {name: {"name": name, "file": f, "sha256": sha, "upstream": url} for name, f, sha, url in rows}


def fetch_commit(entry: dict, dest: Path):
    """The files of one commit. GitHub serves any commit by its full hash."""
    with tempfile.TemporaryDirectory() as tmp:
        run("git", "init", "-q", tmp, stderr=subprocess.DEVNULL)
        for attempt in range(4):
            r = subprocess.run(["git", "-C", tmp, "fetch", "-q", "--depth", "1", entry["repo"], entry["commit"]])
            if r.returncode == 0:
                break
            time.sleep(5 * (attempt + 1))
        else:
            die(f"could not fetch {entry['repo']} {entry['commit']}")
        run("git", "-C", tmp, "update-ref", "HEAD", "FETCH_HEAD")
        got = run("git", "-C", tmp, "rev-parse", "HEAD").strip()
        if got != entry["commit"]:
            die(f"{entry['repo']}: asked for {entry['commit']}, got {got}")
        pristine(Path(tmp), dest)


README = """\
Source of {app}, version {version} ({build})
{rule}

This program is free software under the GNU General Public License, version 3
(see COPYING). This archive is the source the released version was built from.
All versions: {page}

What is here
  {native}/        cross-compile script, and in its subdirectories every
                   upstream it compiles, at the commit that was compiled
{extra}  dictionaries/    the language data: each pair, and the single-language
                   dictionaries it was built from, as <name>-<commit>
  build-steps.yml  the steps the release was built with (GitHub Actions)
  SOURCES.json     repository and commit of everything above, and for each
                   dictionary how the commit was determined
  the rest         the app and its build scripts

Libraries of a fixed version are stored once for all releases. To build, put
these files into third_party/ (third_party/fetch.sh downloads them if they are
not there, and checks the sha256 either way):
{pinned}

Building
  1. Compiled tools: {compile}
     Needs {needs}.
  2. Language data: in each directory under dictionaries/, first the
     single-language ones, run ./autogen.sh && make (needs the Apertium tools:
     lttoolbox, apertium, apertium-lex-tools, apertium-recursive,
     apertium-separable, cg3 and for Northern Sami hfst). Released builds take the
     packages of {apt}/nightly, which are built from these
     commits: android/native/prep-pair.sh.
  3. The app: the remaining steps of build-steps.yml. Without a signing key of
     ours the build is signed with your own.

Our own changes to upstream code are in {native}/build.sh, which applies them to
the files here before compiling.
"""


def cmd_assemble(a):
    platform, native = a.platform, NATIVE_DIR[a.platform]
    name = f"translate-{platform}-{a.version}-{a.build}"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="source-archive-", dir=out))
    root = work / name
    root.mkdir()

    print(f"{app_files(platform, root)} files of this repo")
    stamp_version(platform, root, a.version, a.build)
    workflow = (REPO / WORKFLOW[platform]).read_text()
    if workflow.count(BUILD_STEPS_END) != 1:
        die(f"{WORKFLOW[platform]} must have one line starting '{BUILD_STEPS_END}'")
    steps = workflow[: workflow.index(BUILD_STEPS_END)]
    if "PLAY_SERVICE_ACCOUNT_JSON" in steps or "APP_STORE_CONNECT" in steps:
        die("a publishing step stands before the end-of-build-steps line")
    (root / "build-steps.yml").write_text(steps)

    # Upstreams. Both Android ABIs normally clone the same commits; when they don't
    # (one came from an older cache entry), the second one's differing trees go
    # into <native>-<label>/.
    sources = {"app": APPS[platform], "version": a.version, "build": a.build, "upstreams": [], "dictionaries": []}
    sources["repository_commit"] = run("git", "-C", REPO, "rev-parse", "HEAD").strip()
    placed = {}
    extra = ""
    for d in map(Path, a.natives):
        m = check_natives(d)
        todo = {}
        for s in m["sources"]:
            first = placed.get(s["path"])
            if first and first["commit"] == s["commit"]:
                first["compiled_for"].append(m["label"])
                continue
            top = native if not first else f"{native}-{m['label']}"
            placed.setdefault(s["path"], s)
            s["compiled_for"] = [m["label"]]
            sources["upstreams"].append({**s, "path": f"{top}/{s['path']}", "compiled_for": s["compiled_for"]})
            todo[s["path"]] = top
        if any(t != native for t in todo.values()):
            extra += f"  {native}-{m['label']}/  upstreams that were newer or older for {m['label']};\n" \
                     f"                   move them into {native}/ to build it\n"
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            with tarfile.open(d / "sources.tar.gz") as t:
                t.extractall(tmp, filter="tar")
            for path, top in todo.items():
                (root / top / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(tmp) / path).rename(root / top / path)

    # Dictionaries.
    wanted = {}
    for f in a.pairs:
        p = json.loads(Path(f).read_text())
        for s in p["sources"]:
            key = (s["repo"], s["commit"])
            e = wanted.setdefault(key, {**s, "used_by": []})
            e["used_by"].append({"package": p["package"], "version": p["version"], "how": s["how"]})
    if a.inventory:
        released = {e["pair"]: e.get("version") for e in json.loads(Path(a.inventory).read_text())}
        recorded = {p["package"]: p["version"] for p in (json.loads(Path(f).read_text()) for f in a.pairs)}
        if released != recorded:
            die(f"pairs in the release and recorded sources differ: {sorted(set(released.items()) ^ set(recorded.items()))}")
    for e in wanted.values():
        e.pop("how")
        e["path"] = f"dictionaries/{e['repo'].rsplit('/', 1)[1]}-{e['commit'][:12]}"
    entries = sorted(wanted.values(), key=lambda e: e["path"])
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda e: fetch_commit(e, root / e["path"]), entries))
    sources["dictionaries"] = entries
    print(f"{len(a.pairs)} pairs, {len(entries)} dictionary repositories")

    pinned = [pinned_table()[n] | {"download": f"{PUBLIC}/shared/{pinned_table()[n]['file']}"} for n in PINNED[platform]]
    sources["pinned_libraries"] = pinned
    (root / "SOURCES.json").write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n")
    ios = platform == "ios"
    (root / "README-SOURCE.txt").write_text(README.format(
        app=APPS[platform], version=a.version, build=a.build, rule="=" * 60, page=PAGE, native=native, apt=APT,
        extra=extra, pinned="\n".join(f"  {p['download']}" for p in pinned),
        compile="cd ios/native && ./build.sh all && ./build.sh wrappers" if ios
        else "cd android/native && NDK=<path> ABI=arm64-v8a ./build.sh all",
        needs="Xcode and autoconf automake libtool pkg-config cmake ninja bison" if ios
        else "NDK 28.2.13676358 and CMake 3.22.1 of the Android SDK,\n     autoconf automake libtool pkg-config patchelf bison"))

    if bad := [p for p in root.rglob("*") if NEVER.search(p.relative_to(root).as_posix())
               and not p.relative_to(root).as_posix().startswith(("dictionaries/", f"{native}"))]:
        die(f"refusing to pack {bad}")
    archive = out / f"{name}-source.tar.xz"
    write_tar(archive, root, f"{name}/", "xz")
    entry = {
        "app": platform, "name": APPS[platform], "version": a.version, "build": a.build,
        "date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
        "file": f"{platform}/{archive.name}", "bytes": archive.stat().st_size, "sha256": sha256(archive),
        "shared": [f"shared/{p['file']}" for p in pinned],
    }
    (out / "release.json").write_text(json.dumps(entry, indent=2) + "\n")
    shutil.copy(root / "SOURCES.json", out / "SOURCES.json")
    shutil.rmtree(work)
    print(f"{archive.name}: {entry['bytes'] / 1e6:.0f} MB, sha256 {entry['sha256']}")


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------

def gcloud(*args, ok=True):
    # One plain upload per file: a composite upload needs to delete its parts, and
    # the workflow's key may not delete anything but the version list.
    env = {**os.environ, "CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_ENABLED": "False"}
    r = subprocess.run(["gcloud", "storage", *map(str, args)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if ok and r.returncode:
        die(f"gcloud storage {args[0]} failed: {r.stderr.strip()[-600:]}")
    return r


def remote(url: str) -> dict | None:
    r = gcloud("objects", "describe", url, "--format=json", ok=False)
    if r.returncode == 0:
        return json.loads(r.stdout)
    if "404" in r.stderr or "not found" in r.stderr.lower():
        return None
    die(f"could not look up {url}: {r.stderr.strip()[-600:]}")


def put_once(path: Path, url: str, digest: str):
    """Upload a file that must never change. Already there with the same hash: done."""
    there = remote(url)
    if not there:
        gcloud("cp", path, url, "--if-generation-match=0", f"--custom-metadata=sha256={digest}",
               "--cache-control=public, max-age=31536000, immutable")
        there = remote(url)
    fields = there.get("custom_fields") or there.get("metadata") or {}
    if fields.get("sha256") != digest or int(there["size"]) != path.stat().st_size:
        die(f"{url} exists with other contents; a published archive is never replaced")
    print(f"stored: {url}")


def plain_list(releases: list) -> str:
    """The list without scripts, for browsers (and people) that don't run them."""
    rows = "\n".join(
        f'<li>{html.escape(r["name"])} {html.escape(r["version"])} ({html.escape(r["build"])}, {r["date"]}): '
        f'<a href="{PUBLIC}/{r["file"]}">{html.escape(r["file"].split("/")[-1])}</a>, {r["bytes"] / 1e6:.0f} MB</li>'
        for r in releases)
    shared = "\n".join(f'<li><a href="{PUBLIC}/{s}">{s.split("/")[-1]}</a></li>'
                       for s in sorted({s for r in releases for s in r["shared"]}))
    return ('<!DOCTYPE html><html lang="en"><meta charset="utf-8"><title>Translate source code</title>'
            f'<h1>Translate source code</h1><p>GNU GPL v3. <a href="{PAGE}">{PAGE}</a></p><ul>\n{rows}\n</ul>'
            f"<h2>Libraries used by these versions</h2><ul>\n{shared}\n</ul></html>\n")


def cmd_publish(a):
    out = Path(a.dir)
    entry = json.loads((out / "release.json").read_text())
    archive = out / Path(entry["file"]).name
    if sha256(archive) != entry["sha256"]:
        die(f"{archive} changed since it was packed")
    base = f"gs://{a.bucket}"
    table = {p["file"]: p for p in pinned_table().values()}
    for s in entry["shared"]:
        p = table[Path(s).name]
        if not remote(f"{base}/{s}"):
            local = run("bash", REPO / "third_party/fetch.sh", p["name"]).strip()
            put_once(Path(local), f"{base}/{s}", p["sha256"])
    put_once(archive, f"{base}/{entry['file']}", entry["sha256"])

    for attempt in range(6):
        there = remote(f"{base}/releases.json")
        releases = json.loads(gcloud("cat", f"{base}/releases.json").stdout)["releases"] if there else []
        releases = [r for r in releases if r["file"] != entry["file"]] + [entry]
        releases.sort(key=lambda r: (r["date"], r["build"]), reverse=True)
        tmp = out / "releases.json.new"
        tmp.write_text(json.dumps({"releases": releases}, indent=1) + "\n")
        r = gcloud("cp", tmp, f"{base}/releases.json", f"--if-generation-match={there['generation'] if there else 0}",
                   "--cache-control=no-cache", "--content-type=application/json", ok=False)
        if r.returncode == 0:
            break
        # Somebody else added a version in between (HTTP 412): read the list again.
        print(f"list changed or upload failed, trying again: {r.stderr.strip()[-200:]}")
        time.sleep(2 * (attempt + 1))
    else:
        die("could not add the version to releases.json")
    (out / "releases.html").write_text(plain_list(releases))
    gcloud("cp", out / "releases.html", f"{base}/releases.html", "--cache-control=no-cache",
           "--content-type=text/html; charset=utf-8")

    # What the public gets, not what the upload said.
    public = f"https://storage.googleapis.com/{a.bucket}"
    for path, size in [(entry["file"], entry["bytes"])] + [(s, None) for s in entry["shared"]]:
        _, headers = fetch(f"{public}/{path}", "HEAD")
        if size is not None and int(headers["Content-Length"]) != size:
            die(f"{public}/{path} has {headers['Content-Length']} bytes, expected {size}")
    listed = json.loads(fetch(f"{public}/releases.json?{int(time.time())}")[0])["releases"]
    if entry["file"] not in [r["file"] for r in listed]:
        die("the public list does not show the new version")
    print(f"public: {public}/{entry['file']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("resolve")
    p.add_argument("package")
    p.add_argument("version")
    p.add_argument("out")
    p.add_argument("--index", help="a downloaded Packages file (default: fetch it)")
    p.set_defaults(fn=cmd_resolve)
    p = sub.add_parser("natives")
    p.add_argument("--native", required=True, help="android/native or ios/native, after build.sh")
    p.add_argument("--label", required=True, help="what was compiled, e.g. arm64-v8a")
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_natives)
    p = sub.add_parser("check")
    p.add_argument("dirs", nargs="+")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("assemble")
    p.add_argument("platform", choices=APPS)
    p.add_argument("--version", required=True)
    p.add_argument("--build", required=True, help="versionCode / CFBundleVersion")
    p.add_argument("--natives", nargs="+", required=True, help="output directories of 'natives'")
    p.add_argument("--pairs", nargs="+", required=True, help="the <pkg>.sources.json files")
    p.add_argument("--inventory", help="pair-inventory.json of the release, to compare with")
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_assemble)
    p = sub.add_parser("publish")
    p.add_argument("dir", help="output directory of 'assemble'")
    p.add_argument("--bucket", default=BUCKET)
    p.set_defaults(fn=cmd_publish)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
