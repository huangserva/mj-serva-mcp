"""Local macOS stdio MCP server for one private Midjourney folder in a Chromium browser."""

from dataclasses import dataclass
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
from typing import Mapping
from urllib.parse import parse_qs, urlsplit

import AppKit as AK
import ApplicationServices as AX
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("mj-serva")

ROOT = Path(__file__).resolve().parent
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
BROWSER_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

KNOWN_BROWSERS: dict[str, str] = {
    "comet": "ai.perplexity.comet",
    "google chrome": "com.google.Chrome",
    "chrome": "com.google.Chrome",
    "arc": "company.thebrowser.Browser",
    "brave browser": "com.brave.Browser",
    "brave": "com.brave.Browser",
    "microsoft edge": "com.microsoft.edgemac",
    "edge": "com.microsoft.edgemac",
    "chromium": "org.chromium.Chromium",
    "vivaldi": "com.vivaldi.Vivaldi",
}


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    folder_id: str
    folder_name: str
    owner: str
    browser_app: str
    browser_bundle_id: str | None
    output_dir: Path
    state_dir: Path
    browser_downloads_dir: Path

    @property
    def folder_url(self) -> str:
        return f"https://www.midjourney.com/folders/{self.folder_id}"


_CONFIG: Config | None = None


def _resolve_path(raw: str, base: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def load_config(
    env: Mapping[str, str] | None = None, root: Path | None = None
) -> Config:
    environ = os.environ if env is None else env
    base = ROOT if root is None else root.resolve()

    file_data: dict[str, str] = {}
    config_env = environ.get("MJ_CONFIG_FILE", "").strip()
    if config_env:
        cfg_path = _resolve_path(config_env, base)
        if not cfg_path.is_file():
            raise ConfigError(f"MJ_CONFIG_FILE does not exist: {cfg_path}")
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConfigError(f"Failed to parse config file {cfg_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"Config file must contain a JSON object: {cfg_path}")
        file_data = {str(k): "" if v is None else str(v) for k, v in loaded.items()}
    else:
        default_cfg = base / "config.json"
        if default_cfg.is_file():
            try:
                loaded = json.loads(default_cfg.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ConfigError(
                    f"Failed to parse config file {default_cfg}: {exc}"
                ) from exc
            if not isinstance(loaded, dict):
                raise ConfigError(
                    f"Config file must contain a JSON object: {default_cfg}"
                )
            file_data = {str(k): "" if v is None else str(v) for k, v in loaded.items()}

    def pick(env_key: str, json_key: str, default: str = "") -> str:
        val = environ.get(env_key, "")
        if val.strip():
            return val.strip()
        fval = file_data.get(json_key, "")
        if fval.strip():
            return fval.strip()
        return default

    errors: list[str] = []

    folder_id_raw = pick("MJ_FOLDER_ID", "folder_id")
    if not folder_id_raw:
        errors.append("Missing required setting: MJ_FOLDER_ID (config key: folder_id)")
        folder_id = ""
    elif not UUID_RE.fullmatch(folder_id_raw):
        errors.append("Invalid MJ_FOLDER_ID: must be a 36-character UUID")
        folder_id = ""
    else:
        folder_id = folder_id_raw.lower()

    folder_name = pick("MJ_FOLDER_NAME", "folder_name")
    if not folder_name:
        errors.append(
            "Missing required setting: MJ_FOLDER_NAME (config key: folder_name)"
        )
    elif len(folder_name) > 128 or any(c in folder_name for c in ("\n", "\r", "\0")):
        errors.append("Invalid MJ_FOLDER_NAME: must be 1..128 single-line characters")

    owner = pick("MJ_OWNER", "owner")
    if not owner:
        errors.append("Missing required setting: MJ_OWNER (config key: owner)")
    elif len(owner) > 128 or any(c in owner for c in ("/", "\\", "\n", "\r", "\0")):
        errors.append(
            "Invalid MJ_OWNER: must be 1..128 characters without path separators or control chars"
        )

    browser_app = pick("MJ_BROWSER_APP", "browser_app", "Comet")
    if not BROWSER_APP_RE.fullmatch(browser_app):
        errors.append(
            "Invalid MJ_BROWSER_APP: only letters, digits, spaces, '.', '_', '-' allowed"
        )

    bundle_override = pick("MJ_BROWSER_BUNDLE_ID", "browser_bundle_id")
    if bundle_override:
        if not BUNDLE_ID_RE.fullmatch(bundle_override):
            errors.append(
                "Invalid MJ_BROWSER_BUNDLE_ID: only letters, digits, '.', '_', '-' allowed"
            )
            browser_bundle_id = None
        else:
            browser_bundle_id = bundle_override
    else:
        browser_bundle_id = KNOWN_BROWSERS.get(browser_app.lower())

    output_raw = pick("MJ_OUTPUT_DIR", "output_dir", str(base / "downloads"))
    state_raw = pick("MJ_STATE_DIR", "state_dir", str(base / ".state"))
    browser_dl_raw = pick(
        "MJ_BROWSER_DOWNLOADS_DIR", "browser_downloads_dir", "~/Downloads"
    )

    if errors:
        detail = "\n".join(f"- {e}" for e in errors)
        raise ConfigError(
            "Configuration error:\n"
            f"{detail}\n\n"
            "Set these environment variables or copy config.example.json to config.json."
        )

    return Config(
        folder_id=folder_id,
        folder_name=folder_name,
        owner=owner,
        browser_app=browser_app,
        browser_bundle_id=browser_bundle_id,
        output_dir=_resolve_path(output_raw, base),
        state_dir=_resolve_path(state_raw, base),
        browser_downloads_dir=_resolve_path(browser_dl_raw, base),
    )


def get_config() -> Config:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def set_config(cfg: Config | None) -> None:
    global _CONFIG
    _CONFIG = cfg


def a(e, key):
    if e is None:
        return None
    code, val = AX.AXUIElementCopyAttributeValue(e, "AX" + key, None)
    return val if code == 0 else None


def walk(e, depth=0):
    if not e or depth > 28:
        return
    yield e
    for c in a(e, "Children") or []:
        yield from walk(c, depth + 1)


def role(e):
    return a(e, "Role")


def title(e):
    return a(e, "Title") or a(e, "Description") or ""


def url(e):
    return str(a(e, "URL") or "")


def window():
    cfg = get_config()
    if not AX.AXIsProcessTrusted():
        raise ValueError(
            "macOS Accessibility permission is unavailable to this MCP host"
        )
    if cfg.browser_bundle_id:
        apps = AK.NSRunningApplication.runningApplicationsWithBundleIdentifier_(
            cfg.browser_bundle_id
        )
    else:
        apps = [
            app
            for app in AK.NSWorkspace.sharedWorkspace().runningApplications()
            if app.localizedName() == cfg.browser_app
        ]
    if len(apps) != 1:
        raise ValueError(f"{cfg.browser_app} unavailable")
    app = AX.AXUIElementCreateApplication(apps[0].processIdentifier())
    w = a(app, "FocusedWindow") or a(app, "MainWindow")
    if not w:
        raise ValueError("No window")
    return w


def one(nodes, kind, label):
    xs = [e for e in nodes if role(e) == kind and title(e) == label]
    if len(xs) != 1:
        raise ValueError(f"{label} count={len(xs)}")
    return xs[0]


def press(e):
    if AX.AXUIElementPerformAction(e, "AXPress") != 0:
        raise ValueError("No AXPress")


def page():
    cfg = get_config()
    w = window()
    web = next((e for e in walk(w) if role(e) == "AXWebArea"), None)
    if web is None:
        raise ValueError(f"No active {cfg.browser_app} web page")
    return web


def view():
    cfg = get_config()
    web = page()
    if url(web) != cfg.folder_url:
        raise ValueError(f"Please open {cfg.folder_url} in {cfg.browser_app}")
    return web


def wait_for(check, seconds=8):
    cfg = get_config()
    end = time.monotonic() + seconds
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() > end:
            raise ValueError(f"{cfg.browser_app} page not ready")
        time.sleep(0.3)


def _matches_folder_link(label: str, folder_name: str) -> bool:
    return (
        label == folder_name
        or label.startswith(folder_name + ",")
        or label.startswith(folder_name + " ")
    )


def auth():
    cfg = get_config()
    w = view()
    nodes = list(walk(w))
    if not any(
        role(e) == "AXLink"
        and _matches_folder_link(title(e), cfg.folder_name)
        and url(e) == cfg.folder_url
        for e in nodes
    ):
        raise ValueError("wrong folder label")
    press(one(nodes, "AXButton", "Share"))

    def panel():
        nodes = list(walk(view()))
        if any(
            role(e) == "AXHeading" and f"Share “{cfg.folder_name}”" == title(e)
            for e in nodes
        ):
            return nodes

    shown = wait_for(panel)
    try:
        verified = False
        for e in shown:
            if role(e) == "AXList":
                labels = [a(n, "Value") for n in walk(e) if role(n) == "AXStaticText"]
                if labels == [cfg.owner, "you", "Owner"]:
                    verified = True
        if not verified or not any(
            role(e) == "AXButton" and title(e).startswith("GENERAL ACCESS Private ")
            for e in shown
        ):
            raise ValueError(
                f"Cannot verify {cfg.owner} as sole owner of private {cfg.folder_name}"
            )
    finally:
        press(one(shown, "AXButton", "Close"))
    time.sleep(0.35)
    return list(walk(view()))


def fresh():
    cfg = get_config()
    if cfg.browser_bundle_id:
        target = f'application id "{cfg.browser_bundle_id}"'
    else:
        target = f'application "{cfg.browser_app}"'
    src = f"""on run args
tell {target}
if (count of windows) is 0 then error "Open {cfg.browser_app}"
tell front window
set newPage to make new tab with properties {{URL:item 1 of args}}
set active tab index to count of tabs
end tell
end tell
end run"""
    r = subprocess.run(
        ["/usr/bin/osascript", "-e", src, cfg.folder_url],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if r.returncode:
        raise RuntimeError(r.stderr[:280])

    def ready():
        try:
            return any(
                role(e) == "AXButton" and title(e) == "Share" for e in walk(view())
            )
        except ValueError:
            return False

    wait_for(ready, 20)
    time.sleep(0.8)


def jobs(nodes):
    found = {}
    for e in nodes:
        if role(e) != "AXLink":
            continue
        m = re.fullmatch(
            r"https://www\.midjourney\.com/jobs/([a-f0-9-]{36})\?index=([0-3])", url(e)
        )
        if m:
            found.setdefault(m[1], {})[int(m[2])] = e
    return found


def locked(fn):
    @functools.wraps(fn)
    def once(*args, **kwargs):
        state_dir = get_config().state_dir
        state_dir.mkdir(exist_ok=True, parents=True)
        with (state_dir / "session.lock").open("a") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fn(*args, **kwargs)

    return once


@mcp.tool()
@locked
def status(open_folder: bool = False) -> dict:
    """Verify the real owner and list jobs in the configured private folder. open_folder opens a new browser tab."""
    cfg = get_config()
    if open_folder:
        fresh()
    nodes = auth()
    values = opts(nodes)
    draft = a(one(nodes, "AXTextArea", "Prompt"), "Value")
    return {
        "owner": cfg.owner,
        "folder": cfg.folder_url,
        "folder_name": cfg.folder_name,
        "browser": cfg.browser_app,
        "jobs": list(jobs(nodes)),
        "options": values,
        "prompt_empty": draft == "",
        "input_blockers": input_blockers(draft, values),
    }


def detail(job, i):
    cfg = get_config()
    web = page()
    current = urlsplit(url(web))
    if (
        current.scheme != "https"
        or current.netloc != "www.midjourney.com"
        or current.path != "/jobs/" + job
        or parse_qs(current.query).get("index") != [str(i)]
    ):
        return None
    nodes = list(walk(web))
    if not any(
        role(e) == "AXLink" and title(e) == cfg.folder_name and url(e) == cfg.folder_url
        for e in nodes
    ):
        return None
    if any(role(e) == "AXButton" and title(e) == "Download image" for e in nodes):
        return nodes


def pnginfo(p):
    if p.is_symlink() or not p.is_file() or p.stat().st_size < 10000:
        return None
    b = p.read_bytes()
    if not b.startswith(b"\x89PNG\r\n\x1a\n") or b[-8:-4] != b"IEND":
        return None
    width, height = struct.unpack(">II", b[16:24])
    return {
        "path": str(p),
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(b).hexdigest(),
    }


def get_image(job, i, refresh=False):
    cfg = get_config()
    nodes = list(walk(view()))
    el = jobs(nodes).get(job, {}).get(i)
    if not el:
        raise ValueError(f"This job or index is not in {cfg.folder_name}")
    out = cfg.output_dir / job / f"{i + 1:02}.png"
    if not refresh and (cached := pnginfo(out)):
        return cached
    out.parent.mkdir(exist_ok=True, parents=True)
    press(el)
    try:
        onscreen = wait_for(lambda: detail(job, i), 15)
        start = time.time() - 1
        press(one(onscreen, "AXButton", "Download image"))
        name_re = re.compile(
            re.escape(cfg.owner)
            + r"_.*_"
            + re.escape(job)
            + "_"
            + str(i)
            + r"(?: \(\d+\))?\.png"
        )

        def newfile():
            paths = cfg.browser_downloads_dir.glob(f"*_{job}_{i}*.png")
            for p in paths:
                if (
                    name_re.fullmatch(p.name)
                    and p.stat().st_mtime >= start
                    and pnginfo(p)
                ):
                    return p

        p = wait_for(newfile, 25)
        if out.is_symlink():
            raise ValueError("Unsafe output")
        if out.exists() and pnginfo(out) != dict(pnginfo(p), path=str(out)):
            raise ValueError("Refusing to overwrite different file")
        if not out.exists():
            tmp = out.with_suffix(".part")
            if tmp.is_symlink():
                raise ValueError("Unsafe staging file")
            shutil.copyfile(p, tmp)
            if not pnginfo(tmp):
                raise ValueError("Invalid download")
            tmp.replace(out)
        return pnginfo(out)
    finally:
        same = detail(job, i)
        if same:
            press(one(same, "AXButton", "Close"))
            wait_for(lambda: url(page()) == cfg.folder_url)
            time.sleep(0.4)


@mcp.tool()
@locked
def download(job: str, index: int = 0) -> dict:
    """Save original PNGs from a recorded job visible in the configured private folder. index 1..4 or 0 for all."""
    cfg = get_config()
    nodes = auth()
    if job not in jobs(nodes) or index not in range(5):
        raise ValueError("Job or index outside scope")
    known = {
        json.loads(p.read_text()).get("job")
        for p in cfg.state_dir.glob("*.json")
        if p.is_file()
    }
    known.discard(None)
    if job not in known:
        raise ValueError("Unrecognized job, no action taken")
    return {
        "job": job,
        "images": [get_image(job, k) for k in ([index - 1] if index else range(4))],
    }


def opts(nodes):
    return [title(e) for e in nodes if role(e) == "AXPopUpButton"]


def set_prompt(el, s):
    if AX.AXUIElementSetAttributeValue(el, "AXFocused", True) != 0:
        raise ValueError("Cannot focus prompt")
    if AX.AXUIElementSetAttributeValue(el, "AXValue", s) != 0:
        raise ValueError("Prompt not writable")
    time.sleep(0.55)


ALLOWED_ASPECTS = ("4:5", "3:4", "2:3", "1:1", "3:2", "16:9", "9:16", "21:9")
ALLOWED_VERSIONS = ("9", "8.2")
FORBIDDEN_FRAGMENTS = ("{", "}", "://", "\n", "\r", "\t", "\0", "—", "–")
CODE_WEIGHT_RE = re.compile(
    r"^(?P<code>[A-Za-z0-9][A-Za-z0-9_-]{0,63})(?:::(?P<weight>[0-9]+(?:\.[0-9]+)?))?$"
)
INT_RE = re.compile(r"^[0-9]+$")
FORBIDDEN_SPEED_RE = re.compile(r"\b(?:fast|turbo|draft|stealth)\b", re.IGNORECASE)
MAX_MULTI_CODES = 10
FLAG_CANONICAL = {
    "--p": "profile",
    "--profile": "profile",
    "--sref": "sref",
    "--s": "stylize",
    "--stylize": "stylize",
    "--raw": "raw",
    "--ar": "ar",
    "--exp": "exp",
    "--v": "v",
    "--relax": "relax",
}


def _validate_weighted_codes(flag: str, values: list[str]) -> list[str]:
    if not 1 <= len(values) <= MAX_MULTI_CODES:
        raise ValueError(f"{flag} requires 1..{MAX_MULTI_CODES} code(s)")
    cleaned = []
    for raw in values:
        if "--" in raw:
            raise ValueError(f"Invalid value for {flag}: {raw}")
        m = CODE_WEIGHT_RE.fullmatch(raw)
        if not m:
            raise ValueError(f"Invalid value for {flag}: {raw}")
        weight = m.group("weight")
        if weight is not None and not (0 < float(weight) <= 1000):
            raise ValueError(f"Weight out of range for {flag}: {raw}")
        cleaned.append(raw)
    return cleaned


def _validate_int_range(flag: str, values: list[str], lo: int, hi: int) -> str:
    if len(values) != 1 or not INT_RE.fullmatch(values[0]):
        raise ValueError(f"{flag} requires an integer in {lo}..{hi}")
    n = int(values[0])
    if not lo <= n <= hi:
        raise ValueError(f"{flag} out of range ({lo}..{hi}): {values[0]}")
    return str(n)


def parse_prompt(text: str, aspect: str) -> dict:
    if not isinstance(text, str) or any(x in text for x in FORBIDDEN_FRAGMENTS):
        raise ValueError(
            "Use plain text with whitelisted parameters only; no URLs or control chars"
        )
    if aspect not in ALLOWED_ASPECTS:
        raise ValueError("Invalid aspect")
    stripped = text.strip()
    if not stripped or len(stripped) > 2000:
        raise ValueError("Prompt length must be 10..2000 characters")

    idx = stripped.find("--")
    if idx == -1:
        body = stripped
        flags_part = ""
    else:
        if idx == 0 or not stripped[idx - 1].isspace():
            raise ValueError(
                "Parameters must follow prompt text separated by whitespace"
            )
        body = stripped[:idx].strip()
        flags_part = stripped[idx:].strip()

    if not 10 <= len(body) <= 2000:
        raise ValueError("Prompt text before parameters must be 10..2000 characters")

    effective_aspect = aspect
    used: set[str] = set()
    extra_parts: list[str] = []

    if flags_part:
        tokens = flags_part.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not tok.startswith("--") or tok.startswith("---"):
                raise ValueError(f"Unexpected token in parameters: {tok}")
            canonical = FLAG_CANONICAL.get(tok)
            if canonical is None:
                raise ValueError(f"Disallowed parameter: {tok}")
            if canonical in used:
                raise ValueError(f"Duplicate parameter: {tok}")
            used.add(canonical)
            i += 1
            vals: list[str] = []
            while i < len(tokens) and not tokens[i].startswith("--"):
                vals.append(tokens[i])
                i += 1

            if canonical in ("profile", "sref"):
                checked = _validate_weighted_codes(tok, vals)
                extra_parts.extend([tok, *checked])
            elif canonical == "stylize":
                val = _validate_int_range(tok, vals, 0, 1000)
                extra_parts.extend([tok, val])
            elif canonical == "exp":
                val = _validate_int_range(tok, vals, 0, 100)
                extra_parts.extend([tok, val])
            elif canonical == "v":
                if len(vals) != 1 or vals[0] not in ALLOWED_VERSIONS:
                    raise ValueError(
                        f"Invalid --v value (allowed: {', '.join(ALLOWED_VERSIONS)})"
                    )
                extra_parts.extend([tok, vals[0]])
            elif canonical == "ar":
                if len(vals) != 1 or vals[0] not in ALLOWED_ASPECTS:
                    raise ValueError("Invalid aspect")
                effective_aspect = vals[0]
            elif canonical in ("raw", "relax"):
                if vals:
                    raise ValueError(f"{tok} does not take a value")

    parts = [body, *extra_parts, "--ar", effective_aspect, "--raw", "--relax"]
    return {
        "body": body,
        "aspect": effective_aspect,
        "used": frozenset(used),
        "line": " ".join(parts),
    }


def build(text, aspect):
    return parse_prompt(text, aspect)["line"]


def verify_post_fill(values: list[str], parsed: dict) -> bool:
    used = parsed["used"]
    effective_aspect = parsed["aspect"]

    def group(name: str) -> list[str]:
        return [v for v in values if v == name or v.startswith(name + " ·")]

    if group("Image") != [f"Image · {effective_aspect}"]:
        return False
    if group("Attachments") != ["Attachments"]:
        return False

    styles = group("Styles")
    if len(styles) != 1:
        return False
    if styles[0] != "Styles" and not (
        ({"sref", "profile"} & used) and styles[0].startswith("Styles · ")
    ):
        return False

    pers = group("Personalization")
    if len(pers) != 1:
        return False
    if pers[0] != "Personalization" and not (
        ({"profile", "stylize"} & used) and pers[0].startswith("Personalization · ")
    ):
        return False

    settings = group("Settings")
    if len(settings) != 1:
        return False
    if not ({"stylize", "exp", "v"} & used):
        if settings[0] != "Settings · raw · Relax":
            return False
    else:
        parts = [p.strip() for p in settings[0].split(" · ")]
        items = parts[1:]
        if (
            parts[0] != "Settings"
            or "raw" not in items
            or "Relax" not in items
            or any(FORBIDDEN_SPEED_RE.search(item) for item in items)
        ):
            return False

    return True


def input_blockers(draft, values):
    """An explicit Relax-only speed is compatible with our per-job --relax."""
    problems = []
    if draft != "":
        problems.append("Prompt unreadable" if draft is None else "Prompt not empty")
    for name in ("Image", "Attachments", "Styles", "Personalization", "Settings"):
        labels = [v for v in values if v == name or v.startswith(name + " ·")]
        if labels == [name] or (name == "Settings" and labels == ["Settings · Relax"]):
            continue
        problems.append(
            labels[0] if len(labels) == 1 else f"{name} count={len(labels)}"
        )
    return problems


def prepare(text, aspect):
    line = build(text, aspect)
    nodes = auth()
    el = one(nodes, "AXTextArea", "Prompt")
    blockers = input_blockers(a(el, "Value"), opts(nodes))
    if blockers:
        raise ValueError("Preserve user draft. Input blocked by " + ", ".join(blockers))
    set_prompt(el, line)
    now = list(walk(view()))
    return line, now


@mcp.tool()
@locked
def imagine(
    text: str, request_id: str, aspect: str = "4:5", submit: bool = False
) -> dict:
    """Preflight a text-to-image prompt in the private folder (supports whitelisted --p/--profile/--sref/--s/--stylize/--raw/--ar/--exp/--v 9|8.2; aspect includes 21:9). submit=true sends ONE Relax job. Reuse request_id for safe retries."""
    cfg = get_config()
    path = ledger(request_id)
    parsed = parse_prompt(text, aspect)
    line = parsed["line"]
    effective_aspect = parsed["aspect"]
    digest = hashlib.sha256(line.encode()).hexdigest()
    if path.exists():
        rec = json.loads(path.read_text())
        if rec["digest"] != digest:
            raise ValueError("Request ID already used for different prompt")
        return dict(summary(rec), duplicate=True, submitted=False)
    line, now = prepare(text, aspect)
    field = one(now, "AXTextArea", "Prompt")
    armed = False
    try:
        values = opts(now)
        if not verify_post_fill(values, parsed):
            raise ValueError(
                "Could not verify image mode, Raw, aspect, Relax and clean input"
            )
        upto = now.index(one(now, "AXPopUpButton", "Image · " + effective_aspect))
        send = one(now[now.index(field) + 1 : upto], "AXButton", "")
        if not a(send, "Enabled") or "group-button" not in (
            a(send, "DOMClassList") or []
        ):
            raise ValueError("Send control not recognized")
        if not submit:
            return {
                "ready": a(field, "Value") == line,
                "owner": cfg.owner,
                "folder": cfg.folder_url,
                "settings": values,
                "submitted": False,
            }
        rec = {
            "request": request_id,
            "digest": digest,
            "status": "pending",
            "previous": list(jobs(now)),
            "prefix": parsed["body"][:72],
            "created": time.time(),
            "aspect": effective_aspect,
        }
        if any(
            json.loads(p.read_text())["status"] == "pending"
            for p in cfg.state_dir.glob("*.json")
            if p.is_file()
        ):
            raise ValueError("A pending task needs poll before a new submission")
        if (
            a(field, "Value") != line
            or url(view()) != cfg.folder_url
            or not a(field, "Focused")
        ):
            raise ValueError(f"{cfg.browser_app} prompt changed or focus lost")
        armed = True
        cfg.state_dir.mkdir(exist_ok=True, parents=True)
        with path.open("x") as f:
            json.dump(rec, f)
        press(send)
        time.sleep(1.4)
        return dict(observe(rec), submitted=True)
    finally:
        if not armed and a(field, "Value") == line and url(page()) == cfg.folder_url:
            set_prompt(field, "")


def ledger(req):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", req):
        raise ValueError("Invalid request_id")
    return get_config().state_dir / (req + ".json")


def _read_ledger(req: str) -> tuple[Path, dict]:
    path = ledger(req)
    if not path.is_file():
        raise ValueError(f"Unknown request_id: {req}")
    return path, json.loads(path.read_text())


def summary(rec):
    return {k: rec[k] for k in ("request", "status", "job", "aspect") if k in rec}


def norm_prefix(s):
    return " ".join(s.replace("：", ":").split())


def observe(rec):
    cfg = get_config()
    nodes = list(walk(view()))
    found = jobs(nodes)
    if "job" in rec and rec["job"] not in found:
        return dict(summary(rec), status="not_visible")
    matching = [
        job
        for job, links in found.items()
        if job not in rec["previous"]
        and rec.get("job", job) == job
        and len(links) == 4
        and all(
            norm_prefix(title(e)).startswith(norm_prefix(rec["prefix"]))
            for e in links.values()
        )
    ]
    if len(matching) == 1:
        ident = matching[0]
        parent = found[ident][0]
        for _ in range(3):
            parent = a(parent, "Parent")
        group = list(walk(parent))
        notices = [
            str(a(e, "Value"))
            for e in group
            if role(e) == "AXStaticText"
            and re.search(
                r"^(Starting|Submitting|Generating|Queued|Waiting|[0-9]+%)",
                str(a(e, "Value")),
            )
        ]
        counts = [
            re.search(r"(\d+) of (\d+) jobs finished", title(e))
            for e in nodes
            if role(e) == "AXLink" and url(e) == cfg.folder_url
        ]
        busy = any(m and m[1] != m[2] for m in counts) or any(
            "100% Complete" not in n for n in notices
        )
        ready = any(
            role(e) == "AXButton" and title(e) == "Rerun" and a(e, "Enabled")
            for e in group
        )
        rec.update(status="pending" if busy or not ready else "complete", job=ident)
        path = ledger(rec["request"])
        path.parent.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(rec))
        temp.replace(path)
    elif len(matching) > 1:
        raise ValueError("More than one match; no download")
    else:
        progress = [
            str(a(e, "Value"))[:75]
            for e in nodes
            if role(e) == "AXStaticText"
            and re.search(
                r"^([0-9]+%|Starting|Submitting|Waiting|Queued|Failed|Error|Invalid|Sorry|Job queued|Blocked|Your prompt)",
                str(a(e, "Value")),
                re.IGNORECASE,
            )
        ]
        return dict(
            summary(rec),
            status="pending",
            page_status=progress[:5],
            new_jobs=len(set(found) - set(rec["previous"])),
        )
    return summary(rec)


@mcp.tool()
@locked
def poll(request_id: str, wait_seconds: int = 0, save: bool = False) -> dict:
    """Check an existing job, optionally download all four PNGs on completion. Never resubmits. Wait 0 to 40 seconds."""
    _, rec = _read_ledger(request_id)
    if rec["status"] == "closed":
        return summary(rec)
    auth()
    end = time.monotonic() + min(max(wait_seconds, 0), 40)
    while True:
        result = observe(rec)
        if result["status"] == "complete":
            if save:
                result["images"] = [get_image(rec["job"], i) for i in range(4)]
            return result
        if time.monotonic() >= end:
            return result
        time.sleep(3)


@mcp.tool()
@locked
def restore(request_id: str, index: int = 1) -> dict:
    """Return from an interrupted download of a recorded task to the configured folder."""
    cfg = get_config()
    _, rec = _read_ledger(request_id)
    job = rec.get("job")
    if not job:
        raise ValueError("Request has no recorded job")
    web = page()
    if index not in (1, 2, 3, 4):
        raise ValueError("Index must be 1..4")
    if not url(web).startswith(
        f"https://www.midjourney.com/jobs/{job}?index={index - 1}&"
    ):
        raise ValueError("Unexpected detail")
    nodes = list(walk(web))
    if not any(role(e) == "AXLink" and url(e) == cfg.folder_url for e in nodes):
        raise ValueError("Wrong folder")
    press(one(nodes, "AXButton", "Close"))
    wait_for(lambda: url(page()) == cfg.folder_url)
    time.sleep(0.4)
    nodes = auth()
    return {"restored": job in jobs(nodes), "folder": cfg.folder_url}


@mcp.tool()
@locked
def release_pending(request_id: str, confirm_not_submitted: bool = False) -> dict:
    """Only after manual verification of a failed task. Never cancels or resends any job."""
    path, rec = _read_ledger(request_id)
    if not confirm_not_submitted or rec["status"] != "pending" or rec.get("job"):
        raise ValueError("Not an unbound pending request")
    auth()
    result = observe(rec)
    if result.get("job") or result.get("page_status") or result.get("new_jobs"):
        raise ValueError("Verify pending tasks first")
    rec["status"] = "closed"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(rec))
    temp.replace(path)
    return summary(rec)


def main() -> None:
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    set_config(cfg)
    cfg.state_dir.mkdir(exist_ok=True, parents=True)
    mcp.run()


if __name__ == "__main__":
    main()
