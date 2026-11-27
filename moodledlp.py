#!/usr/bin/env python3
"""Download your Moodle course files, assignment briefs and course-page text.

Usage examples:
  moodledlp moodle.myuni.edu --init   # one-time: log in, pick folder and courses
  moodledlp --dry-run                 # what changed in your courses?
  moodledlp                           # download/update your selected courses
  moodledlp --list                    # all your courses
  moodledlp --select                  # change which courses are downloaded
  moodledlp --course 1234             # just this course, this time

Settings are saved in $XDG_CONFIG_HOME/moodledlp/config.json (default ~/.config/...).
Run --init again to change the folder or log in again.

Changed files are re-downloaded; if you edited your copy, Moodle's version is saved next to
it as <name>.moodle-new.<ext>. Nothing local is deleted; files no longer on Moodle are listed
in <course>/stale_or_local_only.txt.
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlencode, urljoin, urlsplit, urlunsplit

__version__ = "1.1.0"
APP = "moodledlp"
OLD_APP = "moodle-dl"
MARKER = ".moodle_course_id"
MANIFEST = ".moodle_manifest.json"
STALE_FILE = "stale_or_local_only.txt"
LINKS_FILE = "links.md"
DEADLINES_FILE = "deadlines.md"
IGNORE = {MARKER, MANIFEST, LINKS_FILE, STALE_FILE, DEADLINES_FILE, ".DS_Store"}
NEW_TAG = ".moodle-new"
MAX_NAME = 120


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def safe(name, fallback="untitled"):
    """Make a string safe as a file name; long names are shortened but keep their extension."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .") or fallback
    if len(name) > MAX_NAME:
        stem, ext = os.path.splitext(name)
        if not 1 < len(ext) <= 10:
            stem, ext = name, ""
        name = stem[: MAX_NAME - len(ext)].rstrip(" .") + ext
    return name


def redact(text, token):
    """Hide the token in printed text."""
    text = str(text)
    return text.replace(token, "***") if token else text


def normalize_url(url):
    """'moodle.myuni.edu/' -> 'https://moodle.myuni.edu' (scheme and host lowercased)."""
    url = url.strip().rstrip("/")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    p = urlsplit(url)
    if not p.netloc:
        die(f"not a valid site address: {url}")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", ""))


# ---- saved settings ----------------------------------------------------------------------

def config_path(app=APP):
    root = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(root) / app / "config.json"


def migrate_old_config():
    """Move config from the old moodle-dl location."""
    old, new = config_path(OLD_APP), config_path()
    if new.exists() or not old.exists():
        return
    new.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(new.parent, 0o700)
    os.replace(old, new)
    try:
        old.parent.rmdir()
    except OSError:
        pass
    print(f"note: moved your saved settings from {old} to {new}", file=sys.stderr)


def load_config():
    migrate_old_config()
    p = config_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        die(f"cannot read {p}: {e}")
    return d if isinstance(d, dict) else {}


def save_config(cfg):
    """Write the config, readable by you only."""
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


# ---- --init ------------------------------------------------------------------------------

def ask(prompt, hidden=False):
    try:
        return (getpass.getpass(prompt) if hidden else input(prompt)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        die("cancelled")


def yes(prompt):
    return ask(f"{prompt} [y/N] ").lower() in ("y", "yes")


def http_open(url, data=None, headers=None, timeout=60):
    """Open a URL (POST when data is given); HTTP and network errors raise OSError."""
    headers = {"User-Agent": f"{APP}/{__version__}", **(headers or {})}
    try:
        return urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as e:
        e.close()
        raise OSError(f"HTTP {e.code} {e.reason}") from None


def post_form(url, fields, timeout=60):
    with http_open(url, urlencode(fields).encode(), timeout=timeout) as r:
        return json.load(r)


def public_config(base):
    """Site login settings (no login needed), or None."""
    try:
        body = json.dumps([{"index": 0, "methodname": "tool_mobile_get_public_config", "args": {}}])
        with http_open(f"{base}/lib/ajax/service.php?info=tool_mobile_get_public_config",
                       body.encode(), {"Content-Type": "application/json"}, timeout=30) as r:
            d = json.load(r)[0]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    if not isinstance(d, dict) or d.get("error") or not isinstance(d.get("data"), dict):
        return None
    return d["data"]


def copy_to_clipboard(text):
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), check=True, timeout=5)
                return True
            except (OSError, subprocess.SubprocessError):
                pass
    return False


def parse_launch_token(text, passport, site_urls):
    """Return (token, message) from a pasted moodlemobile://token=... value or plain token."""
    text = text.strip().strip("'\"")
    if "token=" in text:
        text = text.split("token=", 1)[1]
    text = text.split()[0] if text.split() else ""
    if re.fullmatch(r"[0-9a-fA-F]{32}", text):
        return text, None
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        raw = ""
    parts = raw.split(":::")
    if len(parts) < 2 or not re.fullmatch(r"[0-9A-Za-z]+", parts[1]):
        return None, ("That doesn't look like the Location value. It should start with "
                      "moodlemobile://token=")
    # base64 of "signature:::token:::privatetoken", signature = md5(site url + passport)
    expected = {hashlib.md5(f"{u}{passport}".encode()).hexdigest() for u in site_urls}
    note = None
    if parts[0] not in expected:
        note = ("note: this value wasn't made for this --init run (another site, or an earlier "
                "attempt). Checking it anyway.")
    return parts[1], note  # privatetoken not kept


def sso_token(base, pc, service):
    passport = str(secrets.randbelow(10**9))
    launch = (pc or {}).get("launchurl") or f"{base}/admin/tool/mobile/launch.php"
    url = f"{launch}?service={service}&passport={passport}&urlscheme=moodlemobile"
    copied = copy_to_clipboard(url)
    print(f"""
Your site uses single sign-on, so the token has to come from your browser:

  1. Log in to {base} in your browser.
  2. Open the developer tools (Cmd+Option+I on a Mac), go to the Network tab and turn on
     "Preserve log" (Chrome, Edge, Brave) or "Persist Logs" (Firefox).
  3. In that same tab, go to this address{" (it's already on your clipboard)" if copied else ""}:

       {url}

     The page will show an error such as "address wasn't understood". That's expected.
  4. In the Network list, click the launch.php row, open Headers, and copy the value of
     the "Location" response header. It starts with moodlemobile://token=
""")
    site_urls = {base}
    if pc:
        site_urls |= {(pc.get(k) or "").rstrip("/") for k in ("wwwroot", "httpswwwroot")} - {""}
    for _ in range(3):
        token, msg = parse_launch_token(ask("Paste it here (input is hidden): ", hidden=True),
                                        passport, site_urls)
        if msg:
            print(msg)
        if not token:
            continue
        try:
            return token, Moodle(base, token).call("core_webservice_get_site_info")
        except RuntimeError as e:
            print(f"Moodle didn't accept that token: {e}")
    die(f"no working token after 3 tries. Run {APP} {base} --init to start over.")


def password_token(base, user, service):
    user = user or ask("Moodle username: ")
    token = get_token(base, user, ask("Moodle password (hidden): ", hidden=True), service)
    try:
        return token, Moodle(base, token).call("core_webservice_get_site_info")
    except RuntimeError as e:
        die(f"got a token, but it doesn't work: {e}")


def init(base, user, service):
    if not sys.stdin.isatty():
        die("--init asks you questions, so run it in a terminal.")
    print(f"Setting up {APP} for {base}")
    pc = public_config(base)
    if pc is None:
        print("note: couldn't read this site's login settings. Is it a Moodle site? Continuing anyway.")
    else:
        if pc.get("enablewebservices") == 0 or pc.get("enablemobilewebservice") == 0:
            die(f"this Moodle has the mobile app service turned off, so {APP} can't log in. "
                "Ask the site's IT desk.")
        site = normalize_url(pc.get("httpswwwroot") or pc.get("wwwroot") or base)
        if site != base:
            print(f"note: the site calls itself {site}; using that.")
            base = site
        print(f"Found: {pc.get('sitename') or base}")

    cfg = load_config()
    site = cfg.setdefault("sites", {}).setdefault(base, {})
    token, info = site.get("token"), None
    if token:
        try:
            info = Moodle(base, token).call("core_webservice_get_site_info")
            print(f"You already have a working token for this site (as {info.get('fullname')}).")
            if yes("Replace it with a new one?"):
                info = None
        except RuntimeError:
            print("Your saved token for this site doesn't work any more. Let's get a new one.")

    if info is None:
        # typeoflogin 2/3 = SSO
        if pc and pc.get("typeoflogin") in (2, 3):
            sso = True
        else:
            idps = ", ".join(p.get("name") or "?" for p in (pc or {}).get("identityproviders") or [])
            print("\nHow do you log in to this Moodle?")
            print("  1) With a username and password typed on the Moodle login page")
            print(f"  2) With a button that sends you elsewhere ({idps or 'Microsoft, Google, SURFconext, ...'})")
            sso = ask("Choose 1 or 2: ") == "2"
        token, info = sso_token(base, pc, service) if sso else password_token(base, user, service)
        site.update(token=token, fullname=info.get("fullname"), saved=time.strftime("%Y-%m-%d"))
        cfg["default_site"] = base
        save_config(cfg)
        print(f"\nLogged in as {info.get('fullname')} on {info.get('sitename')}.")
        print(f"Token saved to {config_path()} (readable by you only).")

    cfg["default_site"] = base
    setup_downloads(base, token, info, site)
    save_config(cfg)


def setup_downloads(base, token, info, site):
    try:
        courses = Moodle(base, token).call("core_enrol_get_users_courses", userid=info["userid"])
    except RuntimeError as e:
        die(f"couldn't read your courses: {e}")

    default_out = site.get("out") or str(Path("moodle_download").resolve())
    out = Path(os.path.expanduser(ask(f"\nDownload folder [{default_out}]: ") or default_out)).resolve()
    site["out"] = str(out)

    dirs = existing_course_dirs(out, courses) if out.is_dir() else {}
    picked = choose_courses(courses, site, dirs)
    print(f"\n{len(picked)} course(s) selected, downloading to {out}")
    print(f"Run  {APP}  to download them, or  {APP} --dry-run  to see what it would fetch.")


def choose_courses(courses, site, dirs):
    """Ask which courses to download and store the choice in site."""
    ids = [c["id"] for c in courses]
    picked = (set(site.get("courses") or []) & set(ids)) or {
        c["id"] for c in courses if is_current(c) or c["id"] in dirs
    }
    print("\nYour courses ([x] = selected):")
    for n, c in enumerate(courses, 1):
        notes = [w for w, on in (("current", is_current(c)), ("downloaded", c["id"] in dirs)) if on]
        extra = f", {', '.join(notes)}" if notes else ""
        print(f"  {n:>2}. [{'x' if c['id'] in picked else ' '}] {c.get('fullname')}  ({c['id']}{extra})")
    while True:
        ans = ask("Which courses? Numbers or IDs (e.g. 1 3 4), 'all', or Enter to keep [x]: ").lower()
        if not ans:
            break
        if ans == "all":
            picked = set(ids)
            break
        chosen, bad = set(), []
        for tok in filter(None, re.split(r"[,\s]+", ans)):
            if tok.isdigit() and 1 <= int(tok) <= len(courses):
                chosen.add(courses[int(tok) - 1]["id"])
            elif tok.isdigit() and int(tok) in ids:
                chosen.add(int(tok))
            else:
                bad.append(tok)
        if bad:
            print(f"Not a course number or ID: {', '.join(bad)}")
        elif chosen:
            picked = chosen
            break

    site["courses"] = sorted(picked)
    site["courses_seen"] = sorted(ids)
    return picked


def get_token(base, user, password, service):
    if not base.lower().startswith("https://"):
        die("password login needs an https:// URL, otherwise your password is sent unencrypted.")
    try:
        d = post_form(f"{base}/login/token.php",
                      {"username": user, "password": password, "service": service})
    except OSError as e:
        die(f"could not reach {base}: {e}")
    except ValueError:
        die("login/token.php did not return JSON. Check the site URL.")
    if "token" not in d:
        die(
            f"could not get a token: {d.get('error') or d}\n"
            "If your university uses single sign-on (Microsoft/Google/SURFconext login), password "
            f"login won't work. Run  {APP} {base} --init  again and choose option 2."
        )
    return d["token"]


def moodle_error(data):
    """Moodle's error message if data is a Moodle error response, else None."""
    try:
        d = json.loads(data)
    except ValueError:
        return None
    if isinstance(d, dict) and "errorcode" in d:
        return f"{d['errorcode']} - {d.get('error') or d.get('message') or ''}".strip(" -")
    return None


class Moodle:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def redact(self, text):
        return redact(text, self.token)

    def call(self, fn, **params):
        """Call a web service function; failures raise RuntimeError."""
        try:
            data = post_form(
                f"{self.base}/webservice/rest/server.php",
                {"wstoken": self.token, "wsfunction": fn, "moodlewsrestformat": "json", **params},
            )
        except (OSError, ValueError) as e:
            raise RuntimeError(f"{fn}: {self.redact(e)}") from None
        if isinstance(data, dict) and "exception" in data:
            raise RuntimeError(f"{fn}: {data.get('errorcode')} - {data.get('message')}")
        return data

    def fetch(self, url, dest, mtime=None):
        """Download via a .part file."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        sep = "&" if "?" in url else "?"
        tmp = dest.with_name(dest.name + ".part")
        try:
            with http_open(f"{url}{sep}token={self.token}", timeout=120) as r:
                head = b""
                if "json" in r.headers.get("Content-Type", ""):  # .json/.ipynb files, or a Moodle error
                    head = r.read(1 << 16)
                    err = moodle_error(head)
                    if err:
                        raise RuntimeError(f"Moodle refused the file: {self.redact(err)}")
                with open(tmp, "wb") as f:
                    f.write(head)
                    shutil.copyfileobj(r, f, 1 << 16)
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if mtime:
            os.utime(dest, (mtime, mtime))


# ---- change detection: manifest keeps Moodle's size/time (msize/mmtime) and the local file's (lsize/lmtime)

def matches(path, size, mtime):
    """Compare size/mtime; unknown values are ignored."""
    st = path.stat()
    return (not size or st.st_size == size) and (not mtime or abs(st.st_mtime - mtime) < 2)


def snapshot(path, size, mtime):
    st = path.stat()
    return {"msize": size, "mmtime": mtime, "lsize": st.st_size, "lmtime": st.st_mtime}


def locally_edited(path, entry):
    if entry.get("lsize") is None:  # unknown: assume edited
        return True
    st = path.stat()
    return st.st_size != entry["lsize"] or abs(st.st_mtime - entry["lmtime"]) >= 2


def side_path(dest):
    return dest.with_name(dest.stem + NEW_TAG + dest.suffix)


def decide(dest, size, mtime, entry):
    """Return (status, target, manifest entry); status is new/updated/conflict/skipped."""
    if not dest.exists():
        return "new", dest, None
    if entry and (entry.get("msize"), entry.get("mmtime")) == (size, mtime):
        return "skipped", None, None  # Moodle unchanged
    if matches(dest, size, mtime):
        return "skipped", None, snapshot(dest, size, mtime)  # in sync
    if entry and not locally_edited(dest, entry):
        return "updated", dest, None
    # changed on both sides, or no record
    return "conflict", side_path(dest), None


# ---- generated files (about.md, assignment.md, deadlines.md): manifest keeps their hash

def text_hash(data):
    return hashlib.sha256(data).hexdigest()


def decide_text(path, content, entry):
    """Like decide(), for generated files."""
    new = text_hash(content.encode("utf-8"))
    if not path.exists():
        return "new", path, new
    cur = text_hash(path.read_bytes())
    if cur == new:
        return "skipped", None, new
    if entry and entry.get("sha") == new:
        return "skipped", None, None  # your edit
    if entry and entry.get("sha") == cur:
        return "updated", path, new
    return "conflict", side_path(path), new


# ---- course-page text --------------------------------------------------------------------

def md_escape(s):
    return re.sub(r"([\[\]\\|])", r"\\\1", s or "")


class _Markdown(HTMLParser):
    """Minimal HTML to Markdown for course-page text."""
    BLOCK = {"p", "div", "section", "article", "blockquote", "pre", "table", "tr", "figure"}

    def __init__(self, resolve):
        super().__init__(convert_charrefs=True)
        self.resolve = resolve
        self.out, self.lists, self.skip, self.link = [], [], 0, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag in self.BLOCK:
            self.out.append("\n\n")
        elif re.fullmatch(r"h[1-6]", tag):
            self.out.append("\n\n" + "#" * min(int(tag[1]) + 2, 6) + " ")
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 0])
            self.out.append("\n")
        elif tag == "li":
            kind = self.lists[-1] if self.lists else ["ul", 0]
            kind[1] += 1
            bullet = f"{kind[1]}." if kind[0] == "ol" else "-"
            self.out.append("\n" + "  " * max(len(self.lists) - 1, 0) + bullet + " ")
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag in ("em", "i"):
            self.out.append("*")
        elif tag in ("td", "th"):
            self.out.append(" ")
        elif tag == "a" and a.get("href"):
            self.link = (a["href"], len(self.out))
        elif tag == "img" and a.get("src"):
            alt = a.get("alt") or a.get("title") or "image"
            self.out.append(f"![{md_escape(alt)}](<{self.resolve(a['src'], alt)}>)")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(self.skip - 1, 0)
        elif tag in self.BLOCK or re.fullmatch(r"h[1-6]", tag):
            self.out.append("\n\n")
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self.out.append("\n")
        elif tag in ("strong", "b", "em", "i"):
            mark = "**" if tag in ("strong", "b") else "*"
            if self.out and self.out[-1] == mark:
                self.out.pop()  # empty
            elif len(self.out) > 1 and self.out[-2] == mark and not self.out[-1].strip():
                del self.out[-2]  # only whitespace
            else:
                self.out.append(mark)
        elif tag == "a" and self.link:
            href, start = self.link
            self.link = None
            label = "".join(self.out[start:]).strip()
            del self.out[start:]
            plain = re.sub(r"!\[([^\]]*)\]\(<[^>]*>\)", r"\1", label)  # label without images
            self.out.append(f"[{label or md_escape(href)}](<{self.resolve(href, plain)}>)")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_md(html, resolve=lambda url, label: url):
    p = _Markdown(resolve)
    p.feed(html or "")
    p.close()
    text = "".join(p.out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"(?m)^ +(\S.*)$",  # drop stray indent, keep nested list indent
                  lambda m: m.group(0) if re.match(r"(-|\d+\.) ", m.group(1)) else m.group(1), text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def rel(path, start):
    return Path(os.path.relpath(path, start)).as_posix()


def fmt_time(ts):
    return time.strftime("%a %d %b %Y %H:%M", time.localtime(ts)) if ts else ""


def is_current(course):
    end = course.get("enddate") or 0
    return end == 0 or end > time.time()


# ---- course layout ---------------------------------------------------------------------

def md_link(name, url):
    return f"- [{md_escape(name or 'link')}](<{url}>)"


def fetch_assignments(m, course_id):
    """Map course-module id -> assignment."""
    data = m.call("mod_assign_get_assignments", **{"courseids[0]": course_id})
    if not isinstance(data, dict):
        return {}
    return {
        a["cmid"]: a
        for c in data.get("courses") or []
        for a in c.get("assignments") or []
        if a.get("cmid")
    }


def layout(sections, cdir, section_dirs, base="", assigns=None):
    """Map course contents to files, links, generated text and deadlines."""
    assigns = assigns or {}
    host = urlsplit(base).netloc.lower()
    # Moodle 4.5+ subsections are extra sections; nested under the module pointing at them
    delegated = {
        s["itemid"]: s
        for s in sections
        if s.get("component") == "mod_subsection" and s.get("itemid")
    }
    seen, used = set(), set()
    files, links, text_links, generated, deadlines = [], [], [], [], []
    linked, text_urls = {}, set()

    def claim(parent, name, mod_id):
        # case-insensitive, like macOS
        dest, n = parent / name, 1
        while str(dest).casefold() in used:
            dest = parent / safe(f"{mod_id}_{name}" if n == 1 else f"{mod_id}_{n}_{name}")
            n += 1
        used.add(str(dest).casefold())
        return dest

    def place(parent, ct, mod):
        subpath = [p for p in (ct.get("filepath") or "/").split("/") if p]
        # folders and sub-path files (book chapters) get their own folder
        if mod.get("modname") == "folder" or subpath:
            parent = parent / safe(mod.get("name"), f"module_{mod.get('id')}")
            for part in subpath:
                parent = parent / safe(part)
        files.append((ct, claim(parent, safe(ct.get("filename"), "file"), mod.get("id"))))

    def resolver(folder):
        """Moodle files in text go to <folder>/files/; external links also to links.md."""
        def resolve(url, label):
            full = urljoin(base + "/", url.strip())
            p = urlsplit(full)
            if p.scheme not in ("http", "https"):
                return url
            if p.netloc.lower() != host:
                if full not in text_urls:
                    text_urls.add(full)
                    text_links.append(md_link(label or full, full))
                return full
            i = p.path.find("/pluginfile.php/")
            if i < 0:
                return full
            pre = p.path[:i]
            if pre.endswith("/webservice"):
                pre = pre[: -len("/webservice")]
            rest = p.path[i + len("/pluginfile.php/"):]
            ws = urlunsplit((p.scheme, p.netloc, f"{pre}/webservice/pluginfile.php/{rest}", p.query, ""))
            if ws not in linked:
                name = safe(unquote(p.path.rsplit("/", 1)[-1]), "file")
                linked[ws] = claim(folder / "files", name, "file")
                files.append(({"fileurl": ws}, linked[ws]))
            return rel(linked[ws], folder)
        return resolve

    def text(html, folder):
        return html_to_md(html, resolver(folder)) if html and html.strip() else ""

    def assignment(mod, a, sdir):
        name = a.get("name") or mod.get("name") or "Assignment"
        adir = sdir / safe(mod.get("name") or name, f"assignment_{mod.get('id')}")
        md = claim(adir, "assignment.md", "moodledlp")
        attached = []
        for ct in a.get("introattachments") or []:
            parent = adir
            for part in (ct.get("filepath") or "/").split("/"):
                if part:
                    parent = parent / safe(part)
            dest = claim(parent, safe(ct.get("filename"), "file"), mod.get("id"))
            files.append((ct, dest))
            attached.append(dest)
        lines = [f"# {name}", ""]
        for label, key in (("Opens", "allowsubmissionsfromdate"), ("Due", "duedate"),
                           ("Cut-off", "cutoffdate")):
            if a.get(key):
                lines.append(f"- **{label}:** {fmt_time(a[key])}")
        if mod.get("url"):
            lines.append(f"- **On Moodle:** <{mod['url']}>")
        if attached:
            lines += ["", "## Attachments", ""]
            lines += [f"- [{md_escape(d.name)}](<{rel(d, adir)}>)" for d in attached]
        desc = text(a.get("intro") or mod.get("description"), adir)
        if desc:
            lines += ["", "## Description", "", desc]
        generated.append((md, "\n".join(lines) + "\n"))
        deadlines.append({"name": name, "due": a.get("duedate") or 0,
                          "cutoff": a.get("cutoffdate") or 0, "path": md})
        return md

    def walk(sec, sdir, title):
        parts = []
        summary = text(sec.get("summary"), sdir)
        if summary:
            parts.append(summary)
        for mod in sec.get("modules", []):
            kind = mod.get("modname")
            if kind == "subsection":
                sub = delegated.get(mod.get("instance"))
                if sub is None or sub["itemid"] in seen:
                    sub = next(
                        (s for k, s in delegated.items()
                         if k not in seen and s.get("name") == mod.get("name")),
                        None,
                    )
                if sub is not None:
                    seen.add(sub["itemid"])
                    sname = mod.get("name") or sub.get("name")
                    walk(sub, sdir / safe(sname, "Subsection"), sname or "Subsection")
                continue
            if kind == "assign" and mod.get("id") in assigns:
                a = assigns[mod["id"]]
                md = assignment(mod, a, sdir)
                due = f", due {fmt_time(a['duedate'])}" if a.get("duedate") else ""
                parts.append(f"### {mod.get('name')}\n\nAssignment{due}: "
                             f"[{rel(md, sdir)}](<{rel(md, sdir)}>)")
                continue
            desc = text(mod.get("description"), sdir)
            if desc:
                parts.append(desc if kind == "label" else f"### {mod.get('name')}\n\n{desc}")
            if kind == "url":
                for ct in mod.get("contents", []):
                    links.append(md_link(mod.get("name"), ct.get("fileurl")))
                continue
            for ct in mod.get("contents", []):
                if ct.get("type") == "file":
                    place(sdir, ct, mod)
        if parts:
            generated.append((claim(sdir, "about.md", "moodledlp"),
                              f"# {title}\n\n" + "\n\n".join(parts) + "\n"))

    # known sections keep their folder, so inserted sections don't renumber others
    taken = {v.casefold() for v in section_dirs.values()}
    for i, sec in enumerate(sections):
        if sec.get("component") == "mod_subsection" and sec.get("itemid"):
            continue
        sid = sec.get("id")
        name = section_dirs.get(str(sid)) if sid is not None else None
        if not name:
            name = f"{i:02d} {safe(sec.get('name'), 'Section')}"
            if name.casefold() in taken:
                name = f"{name} ({sid})"
            taken.add(name.casefold())
            if sid is not None:
                section_dirs[str(sid)] = name
        walk(sec, cdir / name, sec.get("name") or "Section")
    # subsections without a parent module
    for k, sub in delegated.items():
        if k not in seen:
            walk(sub, cdir / "_unmatched subsections" / safe(sub.get("name"), "Subsection"),
                 sub.get("name") or "Subsection")
    return SimpleNamespace(files=files, links=links, text_links=text_links,
                           generated=generated, deadlines=deadlines)


def deadlines_md(items, cdir, now):
    if not items:
        return ""

    def row(d):
        link = f"[{md_escape(d['name'])}](<{rel(d['path'], cdir)}>)"
        return f"| {fmt_time(d['due']) or '-'} | {fmt_time(d['cutoff']) or '-'} | {link} |"

    head = ["| Due | Cut-off | Assignment |", "|---|---|---|"]
    coming = sorted((d for d in items if not d["due"] or d["due"] >= now),
                    key=lambda d: d["due"] or float("inf"))
    past = sorted((d for d in items if d["due"] and d["due"] < now),
                  key=lambda d: d["due"], reverse=True)
    out = ["# Deadlines", ""]
    if coming:
        out += ["## Coming up", ""] + head + [row(d) for d in coming] + [""]
    if past:
        out += ["## Past", ""] + head + [row(d) for d in past] + [""]
    return "\n".join(out)


def existing_course_dirs(out, courses):
    """Map course id -> existing folder (marker file or name)."""
    found = {}
    for marker in out.glob(f"*/{MARKER}"):
        try:
            found[int(marker.read_text().strip())] = marker.parent
        except ValueError:
            pass
    for c in courses:
        d = out / safe(c.get("fullname") or c.get("shortname"), f"course_{c['id']}")
        if c["id"] not in found and d.is_dir():
            found[c["id"]] = d
    return found


def load_manifest(cdir):
    try:
        d = json.loads((cdir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    return d.get("files") or {}, d.get("sections") or {}


def save_manifest(cdir, files, sections):
    files = {k: v for k, v in files.items() if (cdir / k).is_file()}
    (cdir / MANIFEST).write_text(
        json.dumps({"files": files, "sections": sections}, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def write_or_remove(path, text):
    """Write, or remove when empty."""
    if text:
        path.write_text(text, encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url", nargs="?",
                    help="Moodle site, e.g. moodle.myuni.edu (optional once you've run --init)")
    ap.add_argument("--init", action="store_true",
                    help="log in, pick a download folder and courses, and save them")
    ap.add_argument("--user", help="username for password login")
    ap.add_argument("--token", default=os.environ.get("MOODLE_TOKEN"),
                    help="use this token instead of the saved one (or set MOODLE_TOKEN)")
    ap.add_argument("--service", default="moodle_mobile_app")
    ap.add_argument("--out", help="download folder (default: the one saved by --init)")
    ap.add_argument("--course", type=int, action="append", help="only this course id (repeatable)")
    ap.add_argument("--all", action="store_true", help="every course you're enrolled in")
    ap.add_argument("--refresh", action="store_true", help="only courses already downloaded in --out")
    ap.add_argument("--dry-run", action="store_true", help="show new/updated files, download nothing")
    ap.add_argument("--list", action="store_true", help="list courses and exit")
    ap.add_argument("--select", action="store_true", help="choose which courses to download")
    ap.add_argument("--delay", type=float, default=0.2, help="seconds between downloads")
    ap.add_argument("--version", action="version", version=f"{APP} {__version__}")
    a = ap.parse_args()

    cfg = load_config()
    if a.url:
        base = normalize_url(a.url)
    elif cfg.get("default_site"):
        base = cfg["default_site"]
    elif a.init:
        base = normalize_url(ask("Moodle site address (e.g. moodle.myuni.edu): ") or die("no address given"))
    else:
        die(f"no Moodle site set up yet. Run:  {APP} moodle.myuni.edu --init")
    if a.init:
        init(base, a.user, a.service)
        return

    site = cfg.setdefault("sites", {}).setdefault(base, {})
    token = a.token or site.get("token")
    if not token:
        if not a.user:
            die(f"no saved token for {base}. Run:  {APP} {base} --init")
        token = get_token(base, a.user, getpass.getpass("Moodle password: "), a.service)
    if not base.lower().startswith("https://"):
        print("warning: not an https:// URL, your token is sent unencrypted.", file=sys.stderr)

    m = Moodle(base, token)
    try:
        info = m.call("core_webservice_get_site_info")
        courses = m.call("core_enrol_get_users_courses", userid=info["userid"])
    except RuntimeError as e:
        if "invalidtoken" in str(e) or "accessexception" in str(e):
            die(f"{e}\nYour token is no longer valid (expired, reset, or you were logged out). "
                f"Get a new one with:  {APP} {base} --init")
        die(f"{e}\n(Check your connection. The site may also have web services or the "
            "mobile service disabled.)")

    print(f"Logged in as {info.get('fullname')} on {info.get('sitename')}; {len(courses)} courses.")
    if a.out:
        out = Path(os.path.expanduser(a.out))
    elif site.get("out"):
        out = Path(site["out"])
    else:
        out = Path("moodle_download")
    dirs = existing_course_dirs(out, courses) if out.is_dir() else {}
    selected = set(site.get("courses") or [])

    if a.select:
        if not sys.stdin.isatty():
            die("--select asks you questions, so run it in a terminal.")
        picked = choose_courses(courses, site, dirs)
        save_config(cfg)
        print(f"\n{len(picked)} course(s) selected. Run  {APP}  to download them.")
        return
    if a.list:
        for c in courses:
            flags = [f for f, on in (("selected", c["id"] in selected), ("downloaded", c["id"] in dirs)) if on]
            print(f"{c['id']:>7}  {c.get('fullname')}" + "".join(f"  [{f}]" for f in flags))
        return

    enrolled = courses
    if a.course:
        known = {c["id"] for c in courses}
        missing = [str(i) for i in a.course if i not in known]
        if missing:
            print(f"warning: not in your course list, skipped: {', '.join(missing)} (see --list)",
                  file=sys.stderr)
        courses = [c for c in courses if c["id"] in a.course]
        if not courses:
            die("none of the --course ids are in your course list (see --list)")
    elif not a.all and not a.refresh:
        if selected:
            courses = [c for c in courses if c["id"] in selected]
            if not courses:
                die(f"none of your selected courses are in your course list any more. "
                    f"Pick again with:  {APP} --select")
            seen = set(site.get("courses_seen") or []) | selected
            new = [c for c in enrolled if c["id"] not in seen and c["id"] not in dirs and is_current(c)]
            if new:
                print(f"note: new course(s) not selected: {', '.join(c.get('fullname') or str(c['id']) for c in new)}."
                      f" Add them with:  {APP} --select")
        elif dirs:
            print(f"No courses selected yet (pick them with  {APP} --select); "
                  f"updating the course folders in {out.resolve()}.")
            courses = [c for c in courses if c["id"] in dirs]
        else:
            die(f"no courses selected. Pick them with  {APP} --select , or use --course ID or --all.")
    if a.refresh:
        courses = [c for c in courses if c["id"] in dirs]
        if not courses:
            die(f"no already-downloaded courses found in {out.resolve()}")
        print("Refreshing: " + ", ".join(str(c["id"]) for c in courses))
    if a.dry_run:
        print("(dry run: nothing will be downloaded)")

    stats = {"new": 0, "updated": 0, "conflict": 0, "skipped": 0, "failed": 0}
    waiting, upcoming, now = 0, [], time.time()

    def report(status, dest, target):
        if status == "conflict":
            verb = "would be saved" if a.dry_run else "saved"
            print(f"  * changed on Moodle and locally: yours kept, Moodle's {verb} as "
                  f"{target.relative_to(out)}")
        else:
            print(f"  {'+' if status == 'new' else '~'} {status}: {dest.relative_to(out)}")

    for c in courses:
        cname = safe(c.get("fullname") or c.get("shortname"), f"course_{c['id']}")
        print(f"\n== {cname}")
        try:
            sections = m.call("core_course_get_contents", courseid=c["id"])
        except RuntimeError as e:
            print(f"  ! cannot read course: {e}")
            continue
        try:
            assigns = fetch_assignments(m, c["id"])
        except RuntimeError as e:
            print(f"  ! couldn't read assignments, their files are downloaded as before: {e}")
            assigns = {}
        cdir = dirs.get(c["id"], out / cname)
        manifest, section_dirs = load_manifest(cdir)
        lay = layout(sections, cdir, section_dirs, base, assigns)

        for ct, dest in lay.files:
            key = rel(dest, cdir)
            size, mtime = ct.get("filesize"), ct.get("timemodified")
            try:
                status, target, entry = decide(dest, size, mtime, manifest.get(key))
                if entry:
                    manifest[key] = entry
                if status == "skipped":
                    stats["skipped"] += 1
                    continue
                if not a.dry_run:
                    m.fetch(ct["fileurl"], target, mtime)
                    if status == "conflict":
                        # keep the old local baseline
                        old = manifest.get(key) or {}
                        manifest[key] = {"msize": size, "mmtime": mtime,
                                         "lsize": old.get("lsize"), "lmtime": old.get("lmtime")}
                    else:
                        manifest[key] = snapshot(dest, size, mtime)
                stats[status] += 1
                report(status, dest, target)
                if not a.dry_run:
                    time.sleep(a.delay)
            except Exception as e:  # keep going
                stats["failed"] += 1
                print(f"  ! {dest.name}: {m.redact(e)}")

        generated = list(lay.generated)
        dl = deadlines_md(lay.deadlines, cdir, now)
        if dl:
            generated.append((cdir / DEADLINES_FILE, dl))
        for path, content in generated:
            key = rel(path, cdir)
            try:
                status, target, sha = decide_text(path, content, manifest.get(key))
                if status == "skipped":
                    if sha:
                        manifest[key] = {"sha": sha}
                    stats["skipped"] += 1
                    continue
                if not a.dry_run:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    manifest[key] = {"sha": sha}
                stats[status] += 1
                report(status, path, target)
            except OSError as e:
                stats["failed"] += 1
                print(f"  ! {path.name}: {e}")
        upcoming += [(c, d) for d in lay.deadlines if now <= d["due"] <= now + 14 * 86400]

        expected = {str(d).casefold() for _, d in lay.files} | {str(p).casefold() for p, _ in generated}
        stale, sides = [], []
        if cdir.is_dir():
            for p in sorted(cdir.rglob("*")):
                if (not p.is_file() or str(p).casefold() in expected or p.name in IGNORE
                        or p.name.endswith(".part")):
                    continue
                (sides if NEW_TAG in p.name else stale).append(p.relative_to(cdir))
        if stale:
            print(f"  ? {len(stale)} local file(s) are not on Moodle in this layout "
                  f"(moved, removed, or your own notes)")
        if sides:
            waiting += len(sides)
            print(f"  * {len(sides)} newer Moodle version(s) saved as *{NEW_TAG}.* next to your "
                  "edited copies; merge and delete them when done")
        if not a.dry_run:
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / MARKER).write_text(str(c["id"]) + "\n")
            save_manifest(cdir, manifest, section_dirs)
            parts = []
            if lay.links:
                parts.append("\n".join(lay.links))
            if lay.text_links:
                parts.append("## Links in course text\n\n" + "\n".join(lay.text_links))
            write_or_remove(cdir / LINKS_FILE, "\n\n".join(parts) + "\n" if parts else "")
            write_or_remove(
                cdir / STALE_FILE,
                "Files here that are not on Moodle in its current layout.\n"
                "They may be old copies after Moodle was reorganised, or your own notes.\n"
                "Nothing was deleted. Review and remove what you don't need.\n\n"
                + "\n".join(str(p) for p in stale) + "\n" if stale else "",
            )

    verb = "would be" if a.dry_run else "were"
    print(
        f"\nDone: {stats['new']} new and {stats['updated']} updated files {verb} downloaded, "
        f"{stats['conflict']} {verb} saved as {NEW_TAG} copies because you edited yours, "
        f"{stats['skipped']} unchanged, {stats['failed']} failed."
    )
    if waiting:
        print(f"{waiting} {NEW_TAG} file(s) are waiting for you to review.")
    if upcoming:
        print("\nDue in the next 14 days:")
        for c, d in sorted(upcoming, key=lambda x: x[1]["due"]):
            print(f"  {fmt_time(d['due'])}  {c.get('shortname') or c.get('fullname')}: {d['name']}")
    print(f"Files are in: {out.resolve()}")


if __name__ == "__main__":
    main()
