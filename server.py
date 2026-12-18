"""Local macOS stdio MCP server for one private Midjourney folder in Safari or Chromium browsers."""

from dataclasses import dataclass
import fcntl
import functools
import hashlib
import itertools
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
    "safari": "com.apple.Safari",
    "safari technology preview": "com.apple.SafariTechnologyPreview",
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

SAFARI_BUNDLE_IDS: frozenset[str] = frozenset(
    {
        "com.apple.safari",
        "com.apple.safaritechnologypreview",
    }
)
SAFARI_APP_NAMES: frozenset[str] = frozenset(
    {
        "safari",
        "safari technology preview",
    }
)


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
    auto_allow_safari_downloads: bool = False

    @property
    def folder_url(self) -> str:
        return f"https://www.midjourney.com/folders/{self.folder_id}"

    @property
    def is_safari(self) -> bool:
        if self.browser_bundle_id:
            return self.browser_bundle_id.lower() in SAFARI_BUNDLE_IDS
        return self.browser_app.lower() in SAFARI_APP_NAMES

    @property
    def browser_engine(self) -> str:
        return "safari" if self.is_safari else "chromium"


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
    has_config_env = "MJ_CONFIG_FILE" in environ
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
    elif not has_config_env:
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

    auto_allow_raw = pick(
        "MJ_AUTO_ALLOW_SAFARI_DOWNLOADS", "auto_allow_safari_downloads", "false"
    ).lower()
    if auto_allow_raw in ("true", "1", "yes"):
        auto_allow_safari_downloads = True
    elif auto_allow_raw in ("false", "0", "no"):
        auto_allow_safari_downloads = False
    else:
        errors.append(
            "Invalid MJ_AUTO_ALLOW_SAFARI_DOWNLOADS: must be a boolean (true or false)"
        )
        auto_allow_safari_downloads = False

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
        auto_allow_safari_downloads=auto_allow_safari_downloads,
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
    if not e or depth > 36:
        return
    yield e
    for c in a(e, "Children") or []:
        yield from walk(c, depth + 1)


def role(e):
    return a(e, "Role")


_TEXT_FALLBACK_ROLES: frozenset[str] = frozenset(
    {"AXLink", "AXHeading", "AXButton", "AXPopUpButton"}
)
_NO_SPACE_AFTER = ("“", '"', "'", "(", "[")
_NO_SPACE_BEFORE = ("”", ",", ".", ";", ":", ")", "]", "!", "?")


def _join_text_chunks(chunks: list[str]) -> str:
    out = ""
    for raw in chunks:
        if not isinstance(raw, str):
            continue
        part = " ".join(raw.split())
        if not part:
            continue
        if not out:
            out = part
        elif out.endswith(_NO_SPACE_AFTER) or part.startswith(_NO_SPACE_BEFORE):
            out += part
        else:
            out += " " + part
    return out


def _collect_static_texts(e, depth=0) -> list[str]:
    if not e or depth > 8:
        return []
    if role(e) == "AXStaticText":
        val = a(e, "Value")
        return [str(val)] if val is not None else []
    texts: list[str] = []
    for child in a(e, "Children") or []:
        texts.extend(_collect_static_texts(child, depth + 1))
    return texts


def title(e):
    direct = a(e, "Title") or a(e, "Description")
    if direct:
        return str(direct)
    kind = role(e)
    if kind == "AXTextArea":
        label_el = a(e, "TitleUIElement")
        if label_el is not None:
            return str(a(label_el, "Value") or a(label_el, "Title") or "")
        return ""
    if kind == "AXPopUpButton":
        val = a(e, "Value")
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())
    if kind in _TEXT_FALLBACK_ROLES:
        return _join_text_chunks(_collect_static_texts(e))
    return ""


def _stringify_url(val) -> str:
    if not val:
        return ""
    abs_fn = getattr(val, "absoluteString", None)
    if callable(abs_fn):
        val = abs_fn()
    return str(val or "")


def url(e):
    return _stringify_url(a(e, "URL"))


def _applescript_target(cfg: Config) -> str:
    if not BROWSER_APP_RE.fullmatch(cfg.browser_app):
        raise ValueError("Invalid browser_app")
    if cfg.browser_bundle_id:
        if not BUNDLE_ID_RE.fullmatch(cfg.browser_bundle_id):
            raise ValueError("Invalid browser_bundle_id")
        return f'application id "{cfg.browser_bundle_id}"'
    return f'application "{cfg.browser_app}"'


def build_get_url_applescript(cfg: Config) -> str:
    target = _applescript_target(cfg)
    if cfg.is_safari:
        return f"""tell {target}
set targetWindow to missing value
repeat with w in windows
try
if (exists document of w) and (exists current tab of w) then
set targetWindow to w
exit repeat
end if
end try
end repeat
if targetWindow is missing value then error "Open {cfg.browser_app}"
return URL of current tab of targetWindow
end tell"""
    return f"""tell {target}
if (count of windows) is 0 then error "Open {cfg.browser_app}"
return URL of active tab of front window
end tell"""


def build_get_tab_identity_applescript(cfg: Config) -> str:
    target = _applescript_target(cfg)
    if not cfg.is_safari:
        raise ValueError("Tab identity AppleScript is Safari-only")
    return f"""tell {target}
set docWindows to {{}}
repeat with w in windows
try
if (exists document of w) and (exists current tab of w) then
set end of docWindows to w
end if
end try
end repeat
if (count of docWindows) is 0 then error "Open {cfg.browser_app}"
set targetWindow to item 1 of docWindows
set winName to name of targetWindow
set tabName to name of current tab of targetWindow
set tabURL to URL of current tab of targetWindow
set sep to character id 31
return ((count of docWindows) as text) & sep & winName & sep & tabName & sep & tabURL
end tell"""


def build_open_tab_applescript(cfg: Config) -> str:
    target = _applescript_target(cfg)
    if cfg.is_safari:
        return f"""on run args
tell {target}
set targetWindow to missing value
repeat with w in windows
try
if (exists document of w) and (exists current tab of w) then
set targetWindow to w
exit repeat
end if
end try
end repeat
if targetWindow is missing value then
make new document with properties {{URL:item 1 of args}}
else
tell targetWindow
set current tab to (make new tab with properties {{URL:item 1 of args}})
end tell
end if
end tell
end run"""
    return f"""on run args
tell {target}
if (count of windows) is 0 then error "Open {cfg.browser_app}"
tell front window
set newPage to make new tab with properties {{URL:item 1 of args}}
set active tab index to count of tabs
end tell
end tell
end run"""


def get_current_tab_url(cfg: Config | None = None) -> str:
    active_cfg = get_config() if cfg is None else cfg
    src = build_get_url_applescript(active_cfg)
    r = subprocess.run(
        ["/usr/bin/osascript", "-e", src],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if r.returncode:
        raise RuntimeError(r.stderr[:280])
    return r.stdout.strip()


def get_current_tab_identity(cfg: Config | None = None) -> tuple[int, str, str, str]:
    active_cfg = get_config() if cfg is None else cfg
    src = build_get_tab_identity_applescript(active_cfg)
    r = subprocess.run(
        ["/usr/bin/osascript", "-e", src],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if r.returncode:
        raise RuntimeError(r.stderr[:280])
    raw = r.stdout.rstrip("\r\n")
    parts = raw.split("\x1f")
    if len(parts) != 4:
        raise RuntimeError("Malformed Safari tab identity response")
    try:
        doc_count = int(parts[0].strip())
    except ValueError as exc:
        raise RuntimeError("Invalid Safari window count") from exc
    return doc_count, parts[1].strip(), parts[2].strip(), parts[3].strip()


def _enclosing_window(e):
    cur = a(e, "Parent")
    for _ in range(28):
        if cur is None:
            return None
        if role(cur) == "AXWindow":
            return cur
        cur = a(cur, "Parent")
    return None


def _can_use_safari_applescript_url_fallback(web) -> tuple[bool, object]:
    win = _enclosing_window(web)
    if win is None or a(win, "Subrole") != "AXStandardWindow":
        return False, None
    win_app = a(win, "Parent")
    if win_app is None or role(win_app) != "AXApplication":
        return False, None
    focused = a(win_app, "FocusedWindow")
    main_win = a(win_app, "MainWindow")
    if focused is not None:
        if focused != win:
            return False, None
    elif main_win != win:
        return False, None
    std_wins = [
        w
        for w in (a(win_app, "Windows") or [])
        if role(w) == "AXWindow" and a(w, "Subrole") == "AXStandardWindow"
    ]
    if len(std_wins) > 1 or (std_wins and std_wins[0] != win):
        return False, None
    non_ext = [w for w in _iter_web_areas(win) if not _is_extension_web_area(w)]
    if len(non_ext) != 1 or non_ext[0] != web:
        return False, None
    return True, win


def page_url(web) -> str:
    current = url(web)
    if current:
        return current
    cfg = get_config()
    if cfg.is_safari:
        doc = _stringify_url(a(web, "Document"))
        if doc:
            return doc
        ok, win = _can_use_safari_applescript_url_fallback(web)
        if not ok or win is None:
            return ""
        ax_win_title = str(a(win, "Title") or "").strip()
        if not ax_win_title:
            return ""
        try:
            doc_count, win_name, tab_name, tab_url = get_current_tab_identity(cfg)
        except (RuntimeError, subprocess.SubprocessError, OSError):
            return ""
        if doc_count != 1 or not win_name or ax_win_title != win_name:
            return ""
        ax_web_title = str(a(web, "Title") or "").strip()
        if ax_web_title and tab_name and ax_web_title != tab_name:
            return ""
        return tab_url
    return ""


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
    focused = a(app, "FocusedWindow")
    main_win = a(app, "MainWindow")
    if cfg.is_safari:
        candidates = [w for w in (focused, main_win) if w is not None]
        w = next(
            (win for win in candidates if a(win, "Subrole") in (None, "AXStandardWindow")),
            None,
        )
        if not w:
            wins = a(app, "Windows") or []
            w = next(
                (
                    win
                    for win in wins
                    if role(win) == "AXWindow"
                    and a(win, "Subrole") == "AXStandardWindow"
                ),
                None,
            ) or next((win for win in wins if role(win) == "AXWindow"), None)
        if not w:
            w = focused or main_win
    else:
        w = focused or main_win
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


def _iter_web_areas(e, depth=0):
    if not e or depth > 24:
        return
    if role(e) == "AXWebArea":
        yield e
        return
    for c in a(e, "Children") or []:
        yield from _iter_web_areas(c, depth + 1)


_NON_WEB_URL_PREFIXES = (
    "safari-web-extension://",
    "safari-extension://",
    "chrome-extension://",
    "webkit-masked-url://",
    "favorites://",
    "bookmarks://",
    "history://",
    "topsites://",
)


def _ax_web_area_url(web) -> str:
    return url(web) or _stringify_url(a(web, "Document"))


def _is_extension_web_area(web) -> bool:
    return _ax_web_area_url(web).lower().startswith(_NON_WEB_URL_PREFIXES)


def _select_web_area(candidates, cfg: Config):
    filtered = [web for web in candidates if not _is_extension_web_area(web)]
    if not filtered:
        return None
    if len(filtered) == 1:
        return filtered[0]
    exact = [web for web in filtered if _ax_web_area_url(web) == cfg.folder_url]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    mj_pages = [
        web
        for web in filtered
        if _ax_web_area_url(web).startswith("https://www.midjourney.com/")
    ]
    if len(mj_pages) == 1:
        return mj_pages[0]
    if len(mj_pages) > 1:
        return None
    http_pages = [
        web
        for web in filtered
        if _ax_web_area_url(web).startswith(("https://", "http://"))
    ]
    if len(http_pages) == 1:
        return http_pages[0]
    return None


_SAFARI_MJ_DOWNLOAD_DIALOG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'^do you want to allow downloads on [“"\']www\.midjourney\.com[”"\']\?$',
        re.IGNORECASE,
    ),
    re.compile(
        r'^(?:你)?要允许[“"\'「]www\.midjourney\.com[”"\'」]上的下载(?:项目)?吗[？?]$',
        re.IGNORECASE,
    ),
    re.compile(
        r'^(?:你)?要允許[“"\'「]www\.midjourney\.com[”"\'」]上的下載(?:項目)?嗎[？?]$',
        re.IGNORECASE,
    ),
)
_SAFARI_DOWNLOAD_ALLOW_BUTTONS: frozenset[str] = frozenset({"Allow", "允许", "允許"})
_SAFARI_DOWNLOAD_CANCEL_BUTTONS: frozenset[str] = frozenset(
    {"Cancel", "取消", "Don’t Allow", "Don't Allow", "不允许", "不允許"}
)


def _iter_safari_chrome_nodes(e, depth=0):
    """Walk Safari UI chrome nodes outside AXWebArea so web DOM can never spoof native dialogs."""
    if not e or depth > 24:
        return
    if role(e) == "AXWebArea":
        return
    yield e
    for c in a(e, "Children") or []:
        yield from _iter_safari_chrome_nodes(c, depth + 1)


def _is_safari_dialog_container(node) -> bool:
    kind = role(node)
    if kind in ("AXSheet", "AXDialog"):
        return True
    return kind == "AXGroup" and a(node, "Subrole") == "AXDialog"


def _dialog_message_texts(dialog) -> list[str]:
    texts: list[str] = []
    direct = title(dialog)
    if direct:
        norm = " ".join(direct.split())
        if norm:
            texts.append(norm)
    for node in _iter_safari_chrome_nodes(dialog):
        if role(node) == "AXStaticText":
            val = a(node, "Value")
            if val is not None:
                norm = " ".join(str(val).split())
                if norm and norm not in texts:
                    texts.append(norm)
    return texts


def _is_safari_midjourney_download_text(text: str) -> bool:
    norm = " ".join(text.split())
    return any(p.fullmatch(norm) for p in _SAFARI_MJ_DOWNLOAD_DIALOG_PATTERNS)


def _find_safari_permission_dialog_title(w) -> str:
    for node in _iter_safari_chrome_nodes(w):
        if _is_safari_dialog_container(node):
            for text in _dialog_message_texts(node):
                if "midjourney.com" in text.lower():
                    return text
    return ""


def _find_safari_download_dialog(w):
    """Return (label, allow_button) only for an unambiguous Safari www.midjourney.com download dialog."""
    seen_buttons = []
    matches = []
    for node in _iter_safari_chrome_nodes(w):
        if not _is_safari_dialog_container(node):
            continue
        matched_label = next(
            (
                t
                for t in _dialog_message_texts(node)
                if _is_safari_midjourney_download_text(t)
            ),
            "",
        )
        if not matched_label:
            continue
        buttons = [
            n for n in _iter_safari_chrome_nodes(node) if role(n) == "AXButton"
        ]
        if len(buttons) != 2:
            continue
        allow_btns = [
            b for b in buttons if title(b).strip() in _SAFARI_DOWNLOAD_ALLOW_BUTTONS
        ]
        cancel_btns = [
            b for b in buttons if title(b).strip() in _SAFARI_DOWNLOAD_CANCEL_BUTTONS
        ]
        if len(allow_btns) != 1 or len(cancel_btns) != 1:
            continue
        allow_btn = allow_btns[0]
        if a(allow_btn, "Enabled") is False:
            continue
        if any(allow_btn == prev for prev in seen_buttons):
            continue
        seen_buttons.append(allow_btn)
        matches.append((matched_label, allow_btn))
    if len(matches) != 1:
        return None
    return matches[0]


def _try_allow_safari_download_dialog(w, cfg: Config) -> bool:
    if not (cfg.is_safari and cfg.auto_allow_safari_downloads):
        return False
    found = _find_safari_download_dialog(w)
    if found is None:
        return False
    label, allow_btn = found
    try:
        press(allow_btn)
    except ValueError as exc:
        raise ValueError(
            f"macOS Accessibility blocked pressing {cfg.browser_app} download dialog ({label})"
        ) from exc
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if _find_safari_download_dialog(window()) is None:
            return True
    raise ValueError(
        f"{cfg.browser_app} download dialog did not dismiss after pressing Allow ({label})"
    )


def page():
    cfg = get_config()
    w = window()
    if cfg.is_safari:
        web = _select_web_area(list(_iter_web_areas(w)), cfg)
        if web is None:
            if _try_allow_safari_download_dialog(w, cfg):
                end = time.monotonic() + 4.0
                while True:
                    w = window()
                    web = _select_web_area(list(_iter_web_areas(w)), cfg)
                    if web is not None or time.monotonic() >= end:
                        break
                    time.sleep(0.2)
            if web is None:
                dlg = _find_safari_permission_dialog_title(w)
                if dlg:
                    raise ValueError(
                        f"{cfg.browser_app} dialog blocking page ({dlg}). "
                        "Allow downloads for www.midjourney.com in Safari Settings -> Websites -> Downloads."
                    )
    else:
        web = next((e for e in walk(w) if role(e) == "AXWebArea"), None)
    if web is None:
        raise ValueError(f"No active {cfg.browser_app} web page")
    return web


def view():
    cfg = get_config()
    web = page()
    if page_url(web) != cfg.folder_url:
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


_SHARE_MODAL_ALLOWED_BUTTONS: frozenset[str] = frozenset(
    {"copy link", "copy", "invite", "send invite", "done"}
)
_SHARE_MODAL_ALLOWED_STATIC_TEXTS: frozenset[str] = frozenset(
    {"people with access", "who has access", "general access", "members"}
)
_SHARE_MODAL_FORBIDDEN_ROLES: frozenset[str] = frozenset(
    {
        "AXPopUpButton",
        "AXComboBox",
        "AXMenuButton",
        "AXMenuItem",
        "AXHeading",
        "AXLink",
        "AXTable",
        "AXRow",
        "AXOutline",
        "AXCheckBox",
        "AXRadioButton",
    }
)
_OWNER_SUBTREE_FORBIDDEN_ROLES: frozenset[str] = frozenset(
    {
        "AXHeading",
        "AXButton",
        "AXPopUpButton",
        "AXComboBox",
        "AXMenuButton",
        "AXLink",
        "AXTextField",
    }
)


def _static_text_values(e, *, normalize: bool = False) -> list:
    if not normalize:
        return [a(n, "Value") for n in walk(e) if role(n) == "AXStaticText"]
    out = []
    for n in walk(e):
        if role(n) == "AXStaticText":
            val = a(n, "Value")
            if val is not None:
                stripped = str(val).strip()
                if stripped:
                    out.append(stripped)
    return out


def _find_share_modal_container(shown, cfg: Config):
    heading_title = f"Share “{cfg.folder_name}”"
    headings = [
        e for e in shown if role(e) == "AXHeading" and title(e) == heading_title
    ]
    if len(headings) != 1:
        return None
    cur = a(headings[0], "Parent")
    minimal = None
    dialog = None
    for _ in range(16):
        if cur is None or role(cur) in ("AXWebArea", "AXWindow"):
            break
        sub = list(walk(cur))
        has_access = any(
            role(n) == "AXButton" and title(n).startswith("GENERAL ACCESS ")
            for n in sub
        )
        has_close = any(role(n) == "AXButton" and title(n) == "Close" for n in sub)
        if has_access and has_close:
            if minimal is None:
                minimal = cur
            if role(cur) in ("AXDialog", "AXSheet") or (
                a(cur, "Subrole") == "AXApplicationDialog"
            ):
                dialog = cur
        cur = a(cur, "Parent")
    return dialog if dialog is not None else minimal


def _safari_verify_modal_without_list(modal, cfg: Config) -> bool:
    expected = [cfg.owner, "you", "Owner"]
    modal_nodes = list(walk(modal))
    heading_title = f"Share “{cfg.folder_name}”"
    headings = [
        n for n in modal_nodes if role(n) == "AXHeading" and title(n) == heading_title
    ]
    access_btns = [
        n
        for n in modal_nodes
        if role(n) == "AXButton" and title(n).startswith("GENERAL ACCESS Private ")
    ]
    close_btns = [n for n in modal_nodes if role(n) == "AXButton" and title(n) == "Close"]
    if len(headings) != 1 or len(access_btns) != 1 or len(close_btns) != 1:
        return False

    allowed_chrome: set = set()
    for anchor in (headings[0], access_btns[0], close_btns[0]):
        allowed_chrome.update(walk(anchor))
    for n in modal_nodes:
        if n in allowed_chrome:
            continue
        if (
            role(n) == "AXButton"
            and not _is_popup_button(n, cfg)
            and title(n).strip().lower() in _SHARE_MODAL_ALLOWED_BUTTONS
        ):
            allowed_chrome.update(walk(n))

    owner_candidates = []
    for n in modal_nodes:
        if n in allowed_chrome or role(n) != "AXGroup":
            continue
        if _static_text_values(n, normalize=True) != expected:
            continue
        sub = list(walk(n))
        if any(
            role(x) in _OWNER_SUBTREE_FORBIDDEN_ROLES or _is_popup_button(x, cfg)
            for x in sub
        ):
            continue
        owner_candidates.append(n)
    if not owner_candidates:
        return False

    candidate_set = set(owner_candidates)
    outermost = [
        n for n in owner_candidates if a(n, "Parent") not in candidate_set
    ]
    if len(outermost) != 1:
        return False

    accounted = allowed_chrome | set(walk(outermost[0]))
    for n in modal_nodes:
        if n in accounted:
            continue
        n_role = role(n)
        if n_role in _SHARE_MODAL_FORBIDDEN_ROLES or _is_popup_button(n, cfg):
            return False
        if n_role == "AXButton":
            return False
        if n_role == "AXStaticText":
            val = str(a(n, "Value") or "").strip().lower()
            if val and val not in _SHARE_MODAL_ALLOWED_STATIC_TEXTS:
                return False
    return True


def _is_member_list_node(e, cfg: Config) -> bool:
    kind = role(e)
    if kind == "AXList":
        return True
    return (
        cfg.is_safari
        and kind == "AXGroup"
        and a(e, "Subrole") == "AXContentList"
    )


def _has_sole_owner_member_list(shown, cfg: Config) -> bool:
    expected = [cfg.owner, "you", "Owner"]
    if not cfg.is_safari:
        lists = [e for e in shown if role(e) == "AXList"]
        return any(_static_text_values(e) == expected for e in lists)

    modal = _find_share_modal_container(shown, cfg)
    if modal is None:
        return False
    modal_lists = [e for e in walk(modal) if _is_member_list_node(e, cfg)]
    if modal_lists:
        return (
            len(modal_lists) == 1
            and _static_text_values(modal_lists[0], normalize=True) == expected
        )
    # WebKit removes the implicit AXList role from <ul> elements with CSS
    # `list-style: none` unless role="list" is explicitly present. Verify the
    # entire Share modal container strictly by allowlist so any extra member,
    # dropdown, heading, button, or unrecognized text fails closed.
    return _safari_verify_modal_without_list(modal, cfg)


def _has_collapsed_folder_header(nodes, cfg: Config) -> bool:
    rename_btns = [
        e for e in nodes if role(e) == "AXButton" and title(e) == "Rename folder"
    ]
    share_btns = [e for e in nodes if role(e) == "AXButton" and title(e) == "Share"]
    if len(rename_btns) != 1 or len(share_btns) != 1:
        return False
    rename_btn, share_btn = rename_btns[0], share_btns[0]

    def _matches_header_text(el) -> bool:
        if role(el) != "AXStaticText":
            return False
        val = a(el, "Value")
        return val is not None and str(val).strip() == cfg.folder_name

    # When AXParent links exist (real AX tree), locate the common header container
    # holding both "Rename folder" and "Share" without climbing into AXWebArea.
    cur = a(rename_btn, "Parent")
    if cur is not None:
        for _ in range(6):
            if cur is None or role(cur) in ("AXWebArea", "AXWindow"):
                return False
            sub = list(walk(cur))
            if share_btn in sub:
                if any(role(n) == "AXTextArea" for n in sub):
                    return False
                return any(_matches_header_text(n) for n in sub)
            cur = a(cur, "Parent")
        return False

    # Flat node-list fallback (unit tests without Parent wiring): require tight
    # adjacency around Rename folder / Share and exact AXStaticText AXValue match.
    idx_rename = nodes.index(rename_btn)
    idx_share = nodes.index(share_btn)
    if abs(idx_share - idx_rename) > 8:
        return False
    lo = max(0, min(idx_rename, idx_share) - 8)
    hi = max(idx_rename, idx_share) + 1
    window_slice = nodes[lo:hi]
    if any(role(n) == "AXTextArea" for n in window_slice):
        return False
    return any(_matches_header_text(n) for n in window_slice)


_BREADCRUMB_HEADER_ROLES: frozenset[str] = frozenset(
    {"AXGroup", "AXStaticText", "AXImage", "AXHeading"}
)
_BREADCRUMB_ANCHOR_CHILD_ROLES: frozenset[str] = frozenset(
    {"AXGroup", "AXStaticText", "AXImage"}
)
_FOLDERS_INDEX_URL = "https://www.midjourney.com/folders"
_BREADCRUMB_HEADER_MAX_NODES = 24


def _has_breadcrumb_folder_header(nodes, cfg: Config) -> bool:
    """Late-2026 Midjourney folder header: Back / Folders / <name> / More options / Share.

    The header no longer has "Rename folder" and the sidebar no longer links the
    folder; folder actions moved into a "More options" pop-up. Accept only a
    small, self-contained header container (found by climbing real AXParent
    links from the page's single Share button) whose content is exactly that
    breadcrumb, in that order, with no other controls or text. The page URL has
    already been matched exactly to the folder UUID by view(); sole ownership
    and Private access are still verified afterwards in the Share panel.
    """
    share_btns = [e for e in nodes if role(e) == "AXButton" and title(e) == "Share"]
    if len(share_btns) != 1:
        return False
    share_btn = share_btns[0]

    def is_back(el) -> bool:
        return (
            role(el) == "AXLink"
            and title(el) == "Back"
            and url(el) == _FOLDERS_INDEX_URL
        )

    def is_more(el) -> bool:
        return _is_popup_button(el, cfg) and title(el) == "More options"

    def static_value(el) -> str:
        return str(a(el, "Value") or "").strip()

    # Climb at most 4 levels; read at most MAX+1 nodes per level so a large
    # ancestor is rejected without walking the whole page (each level only grows).
    sub = None
    cur = a(share_btn, "Parent")
    for _ in range(4):
        if cur is None or role(cur) in ("AXWebArea", "AXWindow"):
            return False
        level = list(itertools.islice(walk(cur), _BREADCRUMB_HEADER_MAX_NODES + 1))
        if len(level) > _BREADCRUMB_HEADER_MAX_NODES:
            return False
        if any(is_back(n) for n in level):
            sub = level
            break
        cur = a(cur, "Parent")
    if sub is None or share_btn not in sub:
        return False

    backs = [n for n in sub if is_back(n)]
    mores = [n for n in sub if is_more(n)]
    if len(backs) != 1 or len(mores) != 1:
        return False
    back_btn, more_btn = backs[0], mores[0]

    # Anchor controls may only contain display nodes; text inside an anchor must
    # be empty or the anchor's own label.
    accounted: set = set()
    for anchor in (back_btn, more_btn, share_btn):
        accounted.add(anchor)
        for d in list(walk(anchor))[1:]:
            if role(d) not in _BREADCRUMB_ANCHOR_CHILD_ROLES:
                return False
            if role(d) == "AXStaticText" and static_value(d) not in ("", title(anchor)):
                return False
            accounted.add(d)

    texts = []
    for n in sub:
        if n in accounted:
            continue
        kind = role(n)
        if kind not in _BREADCRUMB_HEADER_ROLES:
            return False
        if kind == "AXHeading" and title(n) not in ("", cfg.folder_name):
            return False
        if kind == "AXStaticText" and static_value(n):
            texts.append(n)
    if [static_value(n) for n in texts] != ["Folders", cfg.folder_name]:
        return False
    order = [sub.index(x) for x in (back_btn, texts[0], texts[1], more_btn, share_btn)]
    return order == sorted(order)


def _has_folder_label(nodes, cfg: Config) -> bool:
    if any(
        role(e) == "AXLink"
        and _matches_folder_link(title(e), cfg.folder_name)
        and url(e) == cfg.folder_url
        for e in nodes
    ):
        return True
    if _has_collapsed_folder_header(nodes, cfg):
        return True
    return _has_breadcrumb_folder_header(nodes, cfg)


def auth():
    cfg = get_config()
    w = view()
    nodes = list(walk(w))
    if not _has_folder_label(nodes, cfg):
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
        verified = _has_sole_owner_member_list(shown, cfg)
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
    src = build_open_tab_applescript(cfg)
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
        "browser_engine": cfg.browser_engine,
        "jobs": list(jobs(nodes)),
        "options": values,
        "prompt_empty": draft == "",
        "input_blockers": input_blockers(draft, values),
    }


def _has_detail_folder_link(nodes, cfg: Config) -> bool:
    """Job detail pages still link back to the folder by name and exact folder URL."""
    return any(
        role(e) == "AXLink"
        and _matches_folder_link(title(e), cfg.folder_name)
        and url(e) == cfg.folder_url
        for e in nodes
    )


def detail(job, i):
    cfg = get_config()
    web = page()
    current = urlsplit(page_url(web))
    if (
        current.scheme != "https"
        or current.netloc != "www.midjourney.com"
        or current.path != "/jobs/" + job
        or parse_qs(current.query).get("index") != [str(i)]
    ):
        return None
    nodes = list(walk(web))
    if not _has_detail_folder_link(nodes, cfg):
        return None
    if any(role(e) == "AXButton" and title(e) == "Download image" for e in nodes):
        return nodes


def pnginfo(p):
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size < 10000:
            return None
        b = p.read_bytes()
    except OSError:
        return None
    if not b.startswith(b"\x89PNG\r\n\x1a\n") or b[-8:-4] != b"IEND":
        return None
    width, height = struct.unpack(">II", b[16:24])
    return {
        "path": str(p),
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(b).hexdigest(),
    }


def _download_name_re(owner: str, job: str, index: int) -> re.Pattern[str]:
    return re.compile(
        re.escape(owner)
        + r"_.*_"
        + re.escape(job)
        + "_"
        + str(index)
        + r"(?: \(\d+\)|-\d+)?\.png"
    )


def _snapshot_matching_downloads(
    cfg: Config, job: str, index: int, name_re: re.Pattern[str]
) -> dict[Path, tuple[int, int]]:
    snap: dict[Path, tuple[int, int]] = {}
    for p in cfg.browser_downloads_dir.glob(f"*_{job}_{index}*.png"):
        if not name_re.fullmatch(p.name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        snap[p] = (st.st_mtime_ns, st.st_size)
    return snap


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
        name_re = _download_name_re(cfg.owner, job, i)
        existing = _snapshot_matching_downloads(cfg, job, i, name_re)
        start = time.time() - 1
        press(one(onscreen, "AXButton", "Download image"))

        def newfile():
            if cfg.is_safari:
                w = window()
                if cfg.auto_allow_safari_downloads:
                    _try_allow_safari_download_dialog(w, cfg)
                else:
                    dlg = _find_safari_permission_dialog_title(w)
                    if dlg:
                        raise ValueError(
                            f"{cfg.browser_app} dialog blocking download ({dlg}). "
                            "Allow downloads for www.midjourney.com in Safari Settings -> Websites -> Downloads."
                        )
            paths = cfg.browser_downloads_dir.glob(f"*_{job}_{i}*.png")
            for p in paths:
                if not name_re.fullmatch(p.name):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                prev = existing.get(p)
                is_new_or_updated = prev is None or (st.st_mtime_ns, st.st_size) != prev
                if is_new_or_updated and (prev is None or st.st_mtime >= start):
                    if pnginfo(p):
                        return p

        p = wait_for(newfile, 40)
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
        try:
            same = detail(job, i)
        except ValueError:
            same = None
        if same:
            press(one(same, "AXButton", "Close"))
            wait_for(lambda: page_url(page()) == cfg.folder_url, 15)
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


def _is_popup_button(e, cfg: Config) -> bool:
    kind = role(e)
    if kind == "AXPopUpButton":
        return True
    if cfg.is_safari and kind == "AXButton":
        has_popup = a(e, "HasPopup")
        if isinstance(has_popup, (bool, int)) and bool(has_popup):
            return True
        if isinstance(has_popup, str) and has_popup.strip().lower() not in (
            "",
            "false",
            "0",
        ):
            return True
        popup_val = a(e, "PopupValue")
        if isinstance(popup_val, str) and popup_val.strip().lower() not in (
            "",
            "false",
        ):
            return True
    return False


def _one_option(nodes, label):
    cfg = get_config()
    if not cfg.is_safari:
        return one(nodes, "AXPopUpButton", label)
    xs = [e for e in nodes if _is_popup_button(e, cfg) and title(e) == label]
    if len(xs) != 1:
        raise ValueError(f"{label} count={len(xs)}")
    return xs[0]


def opts(nodes):
    cfg = get_config()
    return [title(e) for e in nodes if _is_popup_button(e, cfg)]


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
        upto = now.index(_one_option(now, "Image · " + effective_aspect))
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
            or page_url(view()) != cfg.folder_url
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
        if (
            not armed
            and a(field, "Value") == line
            and page_url(page()) == cfg.folder_url
        ):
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


def _job_card_nodes(link_el, ident: str, cfg: Config):
    parent = link_el
    for _ in range(3):
        nxt = a(parent, "Parent")
        if cfg.is_safari and (nxt is None or role(nxt) in ("AXWebArea", "AXWindow")):
            break
        parent = nxt
    group = list(walk(parent))
    if not cfg.is_safari:
        return group
    if parent is None or role(parent) in ("AXWebArea", "AXWindow"):
        return group

    def _has_card_signal(ns):
        return any(
            role(e) == "AXButton" and title(e) == "Rerun" for e in ns
        ) or any(
            role(e) == "AXStaticText"
            and re.search(
                r"^(Starting|Submitting|Generating|Queued|Waiting|[0-9]+%)",
                str(a(e, "Value") or ""),
            )
            for e in ns
        )

    if _has_card_signal(group):
        return group
    cur = parent
    for _ in range(3):
        nxt = a(cur, "Parent")
        if nxt is None or role(nxt) in ("AXWebArea", "AXWindow"):
            break
        cand = list(walk(nxt))
        if any(j != ident for j in jobs(cand)):
            break
        cur = nxt
        group = cand
        if _has_card_signal(group):
            break
    return group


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
        group = _job_card_nodes(found[ident][0], ident, cfg)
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
    current = urlsplit(page_url(web))
    if (
        current.scheme != "https"
        or current.netloc != "www.midjourney.com"
        or current.path != f"/jobs/{job}"
        or parse_qs(current.query).get("index") != [str(index - 1)]
    ):
        raise ValueError("Unexpected detail")
    nodes = list(walk(web))
    if not _has_detail_folder_link(nodes, cfg):
        raise ValueError("Wrong folder")
    press(one(nodes, "AXButton", "Close"))
    wait_for(lambda: page_url(page()) == cfg.folder_url)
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
