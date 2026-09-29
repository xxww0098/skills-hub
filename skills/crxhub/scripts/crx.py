#!/usr/bin/env python3
"""crx: download and version browser extensions from GitHub Releases.

Single-file, standard-library-only CLI (Python 3.8+). GitHub access uses
GH_TOKEN / GITHUB_TOKEN, or falls back to `gh auth token`.

State lives under $CRXHUB_HOME (default ~/.crxhub-cli):
  extensions/<owner>/<repo>/<tag>/    cached release (asset + unpacked/)
  extensions/<owner>/<repo>/current/  stable folder the browser loads once
  registry.json                       installed repos, guarded by registry.lock
"""
from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

VERSION = "2.0.0"

API_TIMEOUT = 30
DOWNLOAD_STALL_TIMEOUT = 120
TOKEN_TIMEOUT = 15
MAX_ASSET_BYTES = 512 * 1024 * 1024
MAX_API_BYTES = 8 * 1024 * 1024
MAX_UNPACK_BYTES = 512 * 1024 * 1024
MAX_UNPACK_FILES = 20_000
CHECK_CONCURRENCY = 4
CHUNK_SIZE = 1 << 16

REPO_FIELDS = (
    "active_version",
    "asset_pattern",
    "asset_name",
    "asset_sha256",
    "ext_id",
    "ext_root",
    "last_checked",
)

COMMAND_NAMES = {
    "install", "update", "upgrade", "outdate", "outdated", "uninstall",
    "remove", "cleanup", "info", "list", "help",
}


class CrxError(Exception):
    """User-facing failure; printed as `Error: <message>`."""


class ReleaseNotFound(CrxError):
    pass


class Flags(NamedTuple):
    yes: bool = False
    allow_missing_digest: bool = False
    force: bool = False


# --------------------------------------------------------------------------
# Console output
# --------------------------------------------------------------------------

def _use_color(stream) -> bool:
    return "NO_COLOR" not in os.environ and hasattr(stream, "isatty") and stream.isatty()


def _paint(text: str, code: str, stream=None) -> str:
    stream = stream or sys.stdout
    return "\033[{}m{}\033[0m".format(code, text) if _use_color(stream) else text


def say_info(msg: str) -> None:
    print(_paint(msg, "36"))


def say_ok(msg: str) -> None:
    print(_paint(msg, "32"))


def say_warn(msg: str) -> None:
    print(_paint(msg, "33"))


def say_error(msg: str) -> None:
    print(_paint(msg, "31", sys.stderr), file=sys.stderr)


def dim(text: str) -> str:
    return _paint(text, "2")


def bold(text: str) -> str:
    return _paint(text, "1")


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # enables ANSI escape handling in the Windows console


# --------------------------------------------------------------------------
# Repository names and safe path components
# --------------------------------------------------------------------------

def _is_control(ch: str) -> bool:
    return unicodedata.category(ch) == "Cc"


def is_safe_component(value: str) -> bool:
    if value in ("", ".", ".."):
        return False
    return all(not _is_control(ch) and ch not in "/\\:" for ch in value)


def validate_path_component(kind: str, value: str) -> None:
    if not is_safe_component(value):
        raise CrxError("Invalid {} '{}'. Use one path segment".format(kind, value))


def normalize_repo(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise CrxError("Repository cannot be empty. Use owner/repo or a GitHub URL")
    invalid = CrxError("Invalid repository '{}'. Use owner/repo or a GitHub URL".format(value))

    if value.startswith("git@github.com:"):
        value = value[len("git@github.com:"):]
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    value = value.split("?", 1)[0].split("#", 1)[0].strip("/")
    while value.endswith(".git"):
        value = value[: -len(".git")]

    parts = [part for part in value.split("/") if part]
    if len(parts) < 2:
        raise invalid
    owner, repo = parts[0], parts[1]
    if any(ch.isspace() for ch in owner + repo):
        raise invalid
    validate_path_component("owner", owner)
    validate_path_component("repository", repo)
    return "{}/{}".format(owner, repo)


def safe_tag_relative(tag: str) -> Path:
    if (
        not tag
        or tag[0] in "/\\"
        or ":" in tag
        or any(_is_control(ch) for ch in tag)
    ):
        raise CrxError("Invalid release tag '{}'".format(tag))
    parts = re.split(r"[/\\]", tag)
    if not all(is_safe_component(part) for part in parts):
        raise CrxError("Invalid release tag '{}'".format(tag))
    return Path(*parts)


def is_probably_repo_input(value: str) -> bool:
    value = value.strip()
    return "/" in value or "github.com" in value or value.startswith("git@github.com:")


# --------------------------------------------------------------------------
# Paths and registry
# --------------------------------------------------------------------------

def crxhub_home() -> Path:
    override = os.environ.get("CRXHUB_HOME")
    if override:
        return Path(override)
    return Path.home() / ".crxhub-cli"


def extensions_dir() -> Path:
    return crxhub_home() / "extensions"


def repo_path(repo_key: str, tag: Optional[str] = None) -> Path:
    owner, name = normalize_repo(repo_key).split("/", 1)
    base = extensions_dir() / owner / name
    return base / safe_tag_relative(tag) if tag is not None else base


def current_path(repo_key: str) -> Path:
    return repo_path(repo_key) / "current"


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def empty_registry() -> dict:
    return {"repos": {}}


def repo_info(**fields) -> dict:
    info = {key: None for key in REPO_FIELDS}
    info.update(fields)
    return info


def read_registry_file(path: Path) -> dict:
    if not path.exists():
        return empty_registry()
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as err:
        raise CrxError("Failed to read registry from {}: {}".format(path, err))
    if not content.strip():
        return empty_registry()
    try:
        data = json.loads(content)
    except ValueError as err:
        raise CrxError("Failed to parse registry JSON: {}".format(err))
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, dict):
        raise CrxError("Failed to parse registry JSON: missing 'repos' object")
    return {
        "repos": {
            key: {field: entry.get(field) for field in REPO_FIELDS}
            for key, entry in repos.items()
            if isinstance(entry, dict)
        }
    }


def write_registry_atomic(path: Path, registry: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(registry, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _registry_lock(home: Path, exclusive: bool) -> Iterator[None]:
    home.mkdir(parents=True, exist_ok=True)
    with open(home / "registry.lock", "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            import time

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_registry() -> dict:
    home = crxhub_home()
    with _registry_lock(home, exclusive=False):
        return read_registry_file(home / "registry.json")


def _mutate_registry(change: Callable[[dict], None]) -> None:
    home = crxhub_home()
    with _registry_lock(home, exclusive=True):
        path = home / "registry.json"
        registry = read_registry_file(path)
        change(registry)
        write_registry_atomic(path, registry)


def all_repos(registry: dict) -> List[str]:
    return sorted(registry["repos"])


def get_repo(repo_key: str) -> Optional[dict]:
    return read_registry()["repos"].get(repo_key)


def update_repo(repo_key: str, info: dict) -> None:
    def change(registry: dict) -> None:
        registry["repos"][repo_key] = repo_info(**info)

    _mutate_registry(change)


def remove_repo(repo_key: str) -> None:
    _mutate_registry(lambda registry: registry["repos"].pop(repo_key, None))


def mark_checked(repo_key: str) -> None:
    def change(registry: dict) -> None:
        entry = registry["repos"].get(repo_key)
        if entry is not None:
            entry["last_checked"] = now_utc()

    _mutate_registry(change)


# --------------------------------------------------------------------------
# Filesystem helpers
# --------------------------------------------------------------------------

def _on_rm_error(func, path, _exc_info) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_path(path: Path) -> None:
    """Delete a file, a symlink (not its target), or a directory tree."""
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path, onerror=_on_rm_error)


def remove_quietly(path: Path) -> None:
    if os.path.lexists(path):
        with contextlib.suppress(OSError):
            remove_path(path)


def _lexical(path: Path) -> Path:
    return Path(os.path.normpath(str(path)))


def _is_within(root: Path, target: Path) -> bool:
    return target.parts[: len(root.parts)] == root.parts


def remove_extension_dir(repo_dir: Path, extensions_root: Path) -> None:
    root, target = _lexical(extensions_root), _lexical(repo_dir)
    if not _is_within(root, target) or target == root:
        raise CrxError(
            "Refusing to delete {} because it is outside {}".format(target, root)
        )
    if os.path.lexists(repo_dir):
        remove_path(repo_dir)
    if os.path.lexists(repo_dir):
        raise CrxError("Extension directory still exists at {}".format(repo_dir))

    directory = target.parent
    while _is_within(root, directory):
        if directory.exists():
            if directory.is_symlink() or not directory.is_dir() or any(directory.iterdir()):
                break
            directory.rmdir()
        if directory == root:
            break
        directory = directory.parent


def _walk_payload(source: Path) -> Iterator[Tuple[Path, bool]]:
    """Yield (relative path, is_dir) for every entry; symlinks are refused."""
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames.sort()
        base = Path(dirpath)
        for name in dirnames + sorted(filenames):
            full = base / name
            if full.is_symlink():
                raise CrxError("Unsupported symlink in extension payload: {}".format(full))
            yield full.relative_to(source), name in dirnames


def copy_dir_recursive(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for relative, is_dir in _walk_payload(source):
        destination = target / relative
        if is_dir:
            destination.mkdir(parents=True, exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source / relative, destination)


def overlay_directory(source: Path, target: Path) -> None:
    """Copy source over target in place and delete files source lacks."""
    if target.is_symlink():
        raise CrxError("Refusing to update symlink at {}".format(target))
    target.mkdir(parents=True, exist_ok=True)

    keep = set()
    for relative, is_dir in _walk_payload(source):
        keep.add(relative)
        destination = target / relative
        if is_dir:
            destination.mkdir(parents=True, exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source / relative, destination)

    for dirpath, dirnames, filenames in os.walk(target, topdown=False):
        base = Path(dirpath)
        for name in filenames:
            if (base / name).relative_to(target) not in keep:
                remove_path(base / name)
        for name in dirnames:
            full = base / name
            if full.is_symlink():
                remove_path(full)
            elif full.relative_to(target) not in keep:
                with contextlib.suppress(OSError):
                    full.rmdir()


def replace_extension_root(source: Path, target: Path) -> None:
    """Swap the stable load folder to a copy of source, keeping the same path."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = parent / ".current.next"
    backup = parent / ".current.prev"
    for leftover in (staging, backup):
        if os.path.lexists(leftover):
            remove_path(leftover)

    copy_dir_recursive(source, staging)

    if os.path.lexists(target):
        try:
            os.rename(target, backup)
        except OSError as rename_err:
            # A browser can hold the folder open (Windows); update it in place.
            try:
                overlay_directory(staging, target)
            except (OSError, CrxError) as overlay_err:
                remove_quietly(staging)
                raise CrxError(
                    "Failed to replace stable extension directory at {} ({}): {}".format(
                        target, rename_err, overlay_err
                    )
                )
            remove_quietly(staging)
            return

    try:
        os.rename(staging, target)
    except OSError as err:
        if os.path.lexists(backup):
            with contextlib.suppress(OSError):
                os.rename(backup, target)
        raise CrxError("Failed to replace stable extension directory at {}: {}".format(target, err))

    if os.path.lexists(backup):
        remove_path(backup)


# --------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------

class _StripAuthOnHostChange(urllib.request.HTTPRedirectHandler):
    """Asset downloads redirect to a signed storage URL that rejects tokens."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
            new_host = urllib.parse.urlsplit(new.full_url).netloc.lower()
            if old_host != new_host:
                new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_StripAuthOnHostChange())
_token_lock = threading.Lock()
_token_cache: Optional[str] = None


def github_token() -> str:
    global _token_cache
    with _token_lock:
        if _token_cache:
            return _token_cache
        for key in ("GH_TOKEN", "GITHUB_TOKEN"):
            value = os.environ.get(key, "").strip()
            if value:
                _token_cache = value
                return value
        try:
            proc = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=TOKEN_TIMEOUT,
            )
        except FileNotFoundError:
            raise CrxError("GitHub CLI (`gh`) is required. Install it from https://cli.github.com/")
        except subprocess.TimeoutExpired:
            raise CrxError(
                "GitHub CLI timed out after {} seconds while reading an auth token".format(TOKEN_TIMEOUT)
            )
        token = proc.stdout.strip()
        if proc.returncode != 0 or not token:
            raise CrxError("GitHub CLI is not authenticated. Run: gh auth login")
        _token_cache = token
        return token


def api_root() -> str:
    host = os.environ.get("GH_HOST", "").strip()
    if host and host != "github.com":
        return "https://{}/api/v3".format(host)
    return "https://api.github.com"


def _encode_segment(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def repo_api_prefix(repo_key: str) -> str:
    owner, _, repo = repo_key.partition("/")
    if not owner or not repo:
        raise CrxError("Invalid repository. Use owner/repo")
    return "/repos/{}/{}".format(_encode_segment(owner), _encode_segment(repo))


def api_error(code: int, body: str) -> CrxError:
    message = "HTTP {}".format(code)
    with contextlib.suppress(ValueError, AttributeError):
        parsed = json.loads(body).get("message")
        if isinstance(parsed, str):
            message = parsed
    if code == 401:
        return CrxError("GitHub authentication failed ({}). Run: gh auth login".format(message))
    if code == 404:
        return ReleaseNotFound("Release not found")
    if code == 429 or (code == 403 and "rate limit" in message.lower()):
        return CrxError("GitHub API rate limit exceeded ({})".format(message))
    if code == 403:
        return CrxError("GitHub API forbidden ({})".format(message))
    return CrxError("GitHub API error (HTTP {}: {})".format(code, message))


def _open_github(url: str, accept: str, timeout: int):
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer {}".format(github_token()),
            "Accept": accept,
            "User-Agent": "crxhub",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        return _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as err:
        body = err.read(MAX_API_BYTES).decode("utf-8", errors="replace")
        raise api_error(err.code, body)
    except (urllib.error.URLError, OSError) as err:
        raise CrxError("GitHub request failed: {}".format(getattr(err, "reason", err)))


def parse_release(data) -> dict:
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("tag_name"), str)
        or not isinstance(data.get("assets"), list)
    ):
        raise CrxError("Failed to parse release JSON")
    assets = []
    for asset in data["assets"]:
        if not isinstance(asset, dict) or not isinstance(asset.get("id"), int) or not isinstance(asset.get("name"), str):
            raise CrxError("Failed to parse release JSON")
        digest, size = asset.get("digest"), asset.get("size")
        assets.append({
            "id": asset["id"],
            "name": asset["name"],
            "digest": digest if isinstance(digest, str) else None,
            "size": size if isinstance(size, int) else None,
        })
    return {"tag_name": data["tag_name"], "assets": assets}


def _api_get_release(path: str) -> dict:
    with _open_github(api_root() + path, "application/vnd.github+json", API_TIMEOUT) as response:
        body = response.read(MAX_API_BYTES)
    try:
        return parse_release(json.loads(body))
    except ValueError as err:
        raise CrxError("Failed to parse release JSON: {}".format(err))


def get_latest_release(repo_key: str) -> dict:
    return _api_get_release("{}/releases/latest".format(repo_api_prefix(repo_key)))


def get_release(repo_key: str, tag: str) -> dict:
    return _api_get_release(
        "{}/releases/tags/{}".format(repo_api_prefix(repo_key), _encode_segment(tag))
    )


def resolve_release(repo_key: str, tag: Optional[str]) -> dict:
    """tag=None means the latest release; otherwise try tag, v-tag, bare tag."""
    if tag is None:
        return get_latest_release(repo_key)
    requested = tag.strip()
    bare = requested.lstrip("v")
    candidates: List[str] = []
    for candidate in (requested, "v" + bare, bare):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        try:
            return get_release(repo_key, candidate)
        except ReleaseNotFound:
            continue
    raise CrxError(
        "Release '{}' not found in {}. Use the exact tag shown on GitHub Releases".format(requested, repo_key)
    )


def compare_release(
    local_tag: str,
    local_sha256: Optional[str],
    asset_name: Optional[str],
    release: dict,
) -> Optional[Tuple[str, str]]:
    """None when up to date, else (remote_tag, drift) with drift in
    'release' | 'contents' | 'asset_missing'."""
    remote_tag = release["tag_name"]
    if remote_tag != local_tag:
        return remote_tag, "release"
    if asset_name is None:
        return None
    asset = next((a for a in release["assets"] if a["name"] == asset_name), None)
    if asset is None:
        return remote_tag, "asset_missing"
    remote = asset.get("digest")
    if local_sha256 and remote and remote.startswith("sha256:"):
        if remote[len("sha256:"):].lower() != local_sha256.lower():
            return remote_tag, "contents"
    return None


def describe_drift(local_tag: str, remote_tag: str, drift: str) -> str:
    if drift == "release":
        return "{} → {}".format(local_tag, remote_tag)
    if drift == "contents":
        return "{} contents changed".format(local_tag)
    return "{} no longer publishes the installed asset".format(local_tag)


def safe_asset_file_name(name: str) -> str:
    if (
        name in ("", ".", "..")
        or any(ch in name for ch in "/\\:")
        or any(_is_control(ch) for ch in name)
    ):
        raise CrxError("Invalid release asset name '{}'".format(name))
    return name


def download_release_asset(repo_key: str, tag: str, asset: dict, dest_dir: Path) -> None:
    file_name = safe_asset_file_name(asset["name"])
    too_large = CrxError(
        "Asset '{}' from {} {} is larger than {} bytes".format(asset["name"], repo_key, tag, MAX_ASSET_BYTES)
    )
    if (asset.get("size") or 0) > MAX_ASSET_BYTES:
        raise too_large

    url = "{}{}/releases/assets/{}".format(api_root(), repo_api_prefix(repo_key), asset["id"])
    destination = dest_dir / file_name
    copied = 0
    try:
        with _open_github(url, "application/octet-stream", DOWNLOAD_STALL_TIMEOUT) as response, open(
            destination, "wb"
        ) as handle:
            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > MAX_ASSET_BYTES:
                    raise too_large
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as err:
        remove_quietly(destination)
        raise CrxError("Failed to download asset '{}': {}".format(asset["name"], err))
    except CrxError:
        remove_quietly(destination)
        raise

    expected = asset.get("size")
    if expected is not None and copied != expected:
        remove_quietly(destination)
        raise CrxError("Downloaded '{}' is {} bytes, expected {}".format(asset["name"], copied, expected))


def verify_downloaded_asset(asset: dict, dest_dir: Path, allow_missing_digest: bool) -> str:
    """Check the GitHub sha256 digest and return the actual sha256 hex."""
    asset_path = dest_dir / safe_asset_file_name(asset["name"])
    hasher = hashlib.sha256()
    try:
        with open(asset_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
                hasher.update(chunk)
    except OSError as err:
        raise CrxError("Downloaded asset missing at {}: {}".format(asset_path, err))
    actual = hasher.hexdigest()

    expected = asset.get("digest")
    if expected is None:
        if not allow_missing_digest:
            remove_quietly(asset_path)
            raise CrxError(
                "Release asset {} has no sha256 digest. Re-run with --allow-missing-digest "
                "to install it anyway.".format(asset["name"])
            )
        return actual
    if not expected.startswith("sha256:"):
        remove_quietly(asset_path)
        raise CrxError("Unsupported digest for {}: {}".format(asset["name"], expected))
    expected_hex = expected[len("sha256:"):]
    if actual.lower() != expected_hex.lower():
        remove_quietly(asset_path)
        raise CrxError(
            "Digest mismatch for {}: expected sha256:{}, got sha256:{}".format(asset["name"], expected_hex, actual)
        )
    return actual


# --------------------------------------------------------------------------
# Extension packages
# --------------------------------------------------------------------------

def chrome_id_from_bytes(data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def extension_id_from_manifest_key(key: str) -> str:
    compact = "".join(key.split())
    try:
        public_key = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        raise CrxError("manifest.key is not valid base64")
    return chrome_id_from_bytes(public_key)


class _OffsetFile:
    """Read-only view of a file starting at offset (the zip inside a CRX)."""

    def __init__(self, handle, offset: int):
        self._handle = handle
        self._offset = offset
        handle.seek(offset)

    def seek(self, pos: int, whence: int = 0) -> int:
        if whence == 0:
            pos += self._offset
        return self._handle.seek(pos, whence) - self._offset

    def tell(self) -> int:
        return self._handle.tell() - self._offset

    def read(self, size: int = -1) -> bytes:
        return self._handle.read(size)

    def seekable(self) -> bool:
        return True


def _enclosed_name(name: str) -> Optional[Path]:
    """Return a safe relative path for a zip entry, or None to skip it."""
    if "\0" in name or name.startswith(("/", "\\")):
        return None
    parts: List[str] = []
    for part in re.split(r"[/\\]", name):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        if ":" in part:
            return None
        parts.append(part)
    return Path(*parts) if parts else None


def unpack_zip_limited(
    fileobj,
    output_dir: Path,
    max_bytes: int = MAX_UNPACK_BYTES,
    max_files: int = MAX_UNPACK_FILES,
) -> None:
    try:
        archive = zipfile.ZipFile(fileobj)
    except zipfile.BadZipFile as err:
        raise CrxError("Invalid extension archive: {}".format(err))
    with archive:
        entries = archive.infolist()
        if len(entries) > max_files:
            raise CrxError(
                "Extension archive has {} entries, above the limit of {}".format(len(entries), max_files)
            )
        unpacked = 0
        for entry in entries:
            relative = _enclosed_name(entry.filename)
            if relative is None:
                continue
            out_path = output_dir / relative
            if entry.filename.endswith(("/", "\\")):
                out_path.mkdir(parents=True, exist_ok=True)
                continue
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as src, open(out_path, "wb") as dst:
                for chunk in iter(lambda: src.read(CHUNK_SIZE), b""):
                    unpacked += len(chunk)
                    if unpacked > max_bytes:
                        raise CrxError("Extension archive expands past {} bytes".format(max_bytes))
                    dst.write(chunk)
            if os.name != "nt":
                mode = (entry.external_attr >> 16) if entry.create_system == 3 else 0o644
                os.chmod(out_path, 0o755 if mode & 0o111 else 0o644)


def unpack_crx(crx_path: Path, output_dir: Path) -> None:
    with open(crx_path, "rb") as handle:
        header = handle.read(12)
        if len(header) < 12 or header[:4] != b"Cr24":
            raise CrxError("Invalid CRX file: magic={!r}".format(header[:4]))
        version = int.from_bytes(header[4:8], "little")
        if version != 3:
            raise CrxError("Unsupported CRX version: {}".format(version))
        header_len = int.from_bytes(header[8:12], "little")
        zip_offset = 12 + header_len
        if zip_offset > os.fstat(handle.fileno()).st_size:
            raise CrxError("Invalid CRX header length: {}".format(header_len))
        unpack_zip_limited(_OffsetFile(handle, zip_offset), output_dir)


def unpack_extension(dest_dir: Path) -> Path:
    crx_file = zip_file = None
    for entry in sorted(dest_dir.iterdir()):
        suffix = entry.suffix.lower()
        if suffix == ".crx":
            crx_file = entry
        elif suffix == ".zip":
            zip_file = entry

    unpack_dir = dest_dir / "unpacked"
    if os.path.lexists(unpack_dir):
        remove_path(unpack_dir)
    unpack_dir.mkdir(parents=True)

    if crx_file is not None:
        unpack_crx(crx_file, unpack_dir)
    elif zip_file is not None:
        with open(zip_file, "rb") as handle:
            unpack_zip_limited(handle, unpack_dir)
    else:
        raise CrxError("No .crx or .zip file found")
    return unpack_dir


def find_manifest_root(unpack_dir: Path) -> Path:
    if (unpack_dir / "manifest.json").is_file():
        return unpack_dir
    candidates = []
    for dirpath, dirnames, filenames in os.walk(unpack_dir):
        depth = len(Path(dirpath).relative_to(unpack_dir).parts)
        dirnames.sort()
        if depth >= 3:
            dirnames[:] = []  # manifest.json may sit at most 4 levels deep
        if "manifest.json" in filenames:
            candidates.append(Path(dirpath))
    if not candidates:
        raise CrxError("manifest.json not found in extracted extension")
    return min(candidates, key=lambda path: len(path.parts))


def _resolve_i18n(ext_root: Path, value: str, default_locale: Optional[str]) -> str:
    if not (value.startswith("__MSG_") and value.endswith("__") and len(value) > 8):
        return value
    msg_key = value[len("__MSG_"):-2]
    locales = ["en", "en_US"]
    if default_locale and not any(c.lower() == default_locale.lower() for c in locales):
        locales.insert(0, default_locale)
    for locale in locales:
        path = ext_root / "_locales" / locale / "messages.json"
        try:
            messages = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(messages, dict):
            continue
        lowered = msg_key.lower()
        for key in [msg_key] + [k for k in messages if k.lower() == lowered]:
            message = messages.get(key)
            if isinstance(message, dict) and isinstance(message.get("message"), str):
                return message["message"]
    return value


def get_extension_info(version_dir: Path) -> dict:
    """Read name/version/id from <version_dir>/unpacked/**/manifest.json."""
    ext_root = find_manifest_root(version_dir / "unpacked")
    try:
        manifest = json.loads((ext_root / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as err:
        raise CrxError("Failed to read manifest.json: {}".format(err))
    if not isinstance(manifest, dict):
        raise CrxError("manifest.json must be a JSON object")
    name, version = manifest.get("name"), manifest.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        raise CrxError("manifest.json must contain string 'name' and 'version' fields")
    key = manifest.get("key")
    default_locale = manifest.get("default_locale")
    return {
        "root": ext_root,
        "name": _resolve_i18n(ext_root, name, default_locale if isinstance(default_locale, str) else None),
        "version": version,
        "id": extension_id_from_manifest_key(key) if isinstance(key, str) else None,
    }


def get_local_versions(repo_key: str) -> List[str]:
    base = repo_path(repo_key)
    if not base.exists():
        return []
    versions = [
        entry.name
        for entry in base.iterdir()
        if entry.is_dir() and not entry.is_symlink()
        and entry.name not in ("latest", "current") and not entry.name.startswith(".")
    ]
    return sorted(versions, reverse=True)


# --------------------------------------------------------------------------
# install
# --------------------------------------------------------------------------

ASSET_SCORE_RULES = (("edge", 40), ("chrome", 30), ("chromium", 30), ("mv3", 10), ("manifestv3", 10))
ASSET_PENALTY_RULES = (("firefox", -40), ("thunderbird", -40), ("safari", -40), ("opera", -40))


def is_supported_asset(name: str) -> bool:
    return name.lower().endswith((".crx", ".zip"))


def asset_score(name: str) -> int:
    lowered = name.lower()
    score = 100 if lowered.endswith(".crx") else 0
    for needle, weight in ASSET_SCORE_RULES + ASSET_PENALTY_RULES:
        if needle in lowered:
            score += weight
    return score


def match_asset(name: str, selector: str) -> bool:
    if any(ch in selector for ch in "*?["):
        return fnmatch.fnmatchcase(name, selector)
    return name.lower() == selector.lower()


def _asset_list(assets: List[dict]) -> str:
    return "\n".join("  - {}".format(asset["name"]) for asset in assets)


def choose_asset_interactively(candidates: List[dict], prompt: str, auto_yes: bool) -> dict:
    if auto_yes:
        return candidates[0]
    if not sys.stdin.isatty():
        raise CrxError(
            "{}\n{}\nRe-run with -y or pass an asset name/glob.".format(prompt, _asset_list(candidates))
        )
    print(prompt)
    for index, asset in enumerate(candidates, 1):
        print("  {}) {}".format(index, asset["name"]))
    while True:
        try:
            answer = input("Select [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            raise CrxError("Asset selection cancelled")
        if answer.isdigit() and 1 <= int(answer) <= len(candidates):
            return candidates[int(answer) - 1]
        print("Enter a number between 1 and {}".format(len(candidates)))


def resolve_asset(release: dict, selector: Optional[str], auto_yes: bool) -> dict:
    supported = [a for a in release["assets"] if is_supported_asset(a["name"])]
    if not supported:
        raise CrxError(
            "No supported assets found in {}. Expected a .crx or .zip release asset".format(release["tag_name"])
        )

    if selector:
        matches = [a for a in supported if match_asset(a["name"], selector)]
        if not matches:
            raise CrxError(
                "No assets matched '{}'. Available assets:\n{}".format(selector, _asset_list(supported))
            )
        if len(matches) == 1:
            return matches[0]
        return choose_asset_interactively(matches, "Multiple assets matched. Pick one", auto_yes)

    if len(supported) == 1:
        return supported[0]
    ranked = sorted(supported, key=lambda a: asset_score(a["name"]), reverse=True)  # stable
    top = asset_score(ranked[0]["name"])
    if top > 0 and asset_score(ranked[1]["name"]) != top:
        return ranked[0]
    return choose_asset_interactively(ranked, "Multiple browser assets found. Pick one", auto_yes)


def ensure_same_extension(previous: Optional[str], new: Optional[str], force: bool) -> None:
    if force or previous is None:
        return
    if new is None:
        raise CrxError(
            "Installed extension ID {} is missing from the new package. "
            "Re-run with --force to replace it.".format(previous)
        )
    if previous != new:
        raise CrxError(
            "Extension ID changed from {} to {}. Re-run with --force to replace it.".format(previous, new)
        )


def install_release(repo: str, pattern: Optional[str], release: dict, flags: Flags) -> None:
    selector = pattern if pattern and pattern.strip() else None
    previous = get_repo(repo)
    stable = current_path(repo)
    already_loaded = stable.exists()
    root = repo_path(repo)
    root.mkdir(parents=True, exist_ok=True)

    asset = resolve_asset(release, selector, flags.yes)
    tag = release["tag_name"]
    dest = repo_path(repo, tag)  # validates the tag before anything is written
    say_info("Found {} {} ({})".format(repo, tag, asset["name"]))

    staging_root = Path(tempfile.mkdtemp(prefix=".install-", dir=str(root)))
    try:
        staged = staging_root / "version"
        staged.mkdir()
        say_info("Downloading...")
        download_release_asset(repo, tag, asset, staged)
        say_info("Verifying download...")
        sha256 = verify_downloaded_asset(asset, staged, flags.allow_missing_digest)
        say_info("Unpacking...")
        unpack_extension(staged)
        say_info("Inspecting extension...")
        staged_info = get_extension_info(staged)
        say_info("Detected extension: {} ({})".format(staged_info["name"], staged_info["version"]))
        ensure_same_extension(previous and previous.get("ext_id"), staged_info["id"], flags.force)

        backup_root = Path(tempfile.mkdtemp(prefix=".backup-", dir=str(root)))
        try:
            backup = backup_root / "version"
            had_previous = dest.exists()
            if had_previous:
                os.rename(dest, backup)
            committed = False
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.rename(staged, dest)
                final_info = get_extension_info(dest)
                say_info("Updating stable load path...")
                replace_extension_root(final_info["root"], stable)
                committed = True
            finally:
                if not committed:
                    remove_quietly(dest)
                    if had_previous and backup.exists():
                        os.rename(backup, dest)
        finally:
            remove_quietly(backup_root)
    finally:
        remove_quietly(staging_root)

    update_repo(repo, {
        "active_version": tag,
        "asset_pattern": selector,
        "asset_name": asset["name"],
        "asset_sha256": sha256,
        "ext_id": final_info["id"],
        "ext_root": str(stable),
        "last_checked": now_utc(),
    })

    say_ok("\n✓ {} {} installed successfully".format(repo, tag))
    say_info("  Stable load path: {}".format(stable))
    if already_loaded:
        say_info("  Browser path is unchanged. Reload the extension or restart the browser to pick up the new files.")
    else:
        say_info(
            "  Load this folder once from your browser's extensions page. "
            "Future installs and updates will replace these files automatically."
        )


def cmd_install(repo_input: str, pattern: Optional[str], tag: Optional[str], flags: Flags) -> None:
    repo = normalize_repo(repo_input)
    if tag is None:
        say_info("Fetching release info for {}...".format(repo))
    else:
        say_info("Fetching release info for {} ({})...".format(repo, tag))
    install_release(repo, pattern, resolve_release(repo, tag), flags)


# --------------------------------------------------------------------------
# update / outdate
# --------------------------------------------------------------------------

def pinned_selector(current: dict) -> Optional[str]:
    pattern = current.get("asset_pattern")
    if pattern and pattern.strip():
        return pattern
    return current.get("asset_name")


def normalize_request(target: Optional[str]) -> Optional[str]:
    """None means latest; any other value is a release tag."""
    if target is None:
        return None
    target = target.strip()
    if not target:
        raise CrxError("Release selector cannot be empty")
    return None if target.lower() == "latest" else target


def parallel_check(
    registry: dict,
    repos: List[str],
    check: Callable[[str, dict], object],
) -> List[Tuple[str, object, Optional[Exception]]]:
    def one(repo: str):
        current = registry["repos"].get(repo)
        if current is None:
            raise CrxError("Registry entry missing for {}".format(repo))
        return check(repo, current)

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=CHECK_CONCURRENCY) as pool:
        futures = [(repo, pool.submit(one, repo)) for repo in repos]
        for repo, future in futures:
            try:
                results.append((repo, future.result(), None))
            except (CrxError, OSError) as err:
                results.append((repo, None, err))
    return results


def repair_stable_load_path(repo: str, current: dict, flags: Flags) -> bool:
    stable = current_path(repo)
    if (stable / "manifest.json").exists() and current.get("ext_root") == str(stable):
        return False

    active_tag = current.get("active_version")
    if not active_tag:
        raise CrxError("No active version found")
    cached = repo_path(repo, active_tag)
    if not cached.exists():
        raise CrxError(
            "Stable load path is missing and cached files for {} were not found. "
            "Re-run: crx install {}".format(active_tag, repo)
        )
    ext_info = get_extension_info(cached)
    ensure_same_extension(current.get("ext_id"), ext_info["id"], flags.force)
    replace_extension_root(ext_info["root"], stable)
    repaired = dict(current)
    repaired.update(ext_id=ext_info["id"], ext_root=str(stable), last_checked=now_utc())
    update_repo(repo, repaired)
    say_ok("✓ Repaired stable load path: {}".format(stable))
    return True


def update_with_request(
    repo: str,
    current: dict,
    tag: Optional[str],
    flags: Flags,
    latest_release: Optional[dict] = None,
) -> None:
    local_tag = current.get("active_version")
    if not local_tag:
        raise CrxError("No active version found")

    if tag is None:
        say_info("Checking for updates: {}...".format(repo))
        release = latest_release if latest_release is not None else get_latest_release(repo)
    else:
        release = resolve_release(repo, tag)

    drift = compare_release(local_tag, current.get("asset_sha256"), current.get("asset_name"), release)
    if drift is None:
        repaired = repair_stable_load_path(repo, current, flags)
        if not repaired:
            mark_checked(repo)
        suffix = " and stable path was repaired" if repaired else ""
        if tag is None:
            say_ok("✓ {} is up to date ({}){}".format(repo, local_tag, suffix))
        else:
            say_ok("✓ {} is already on {}{}".format(repo, local_tag, suffix))
        return

    remote_tag, kind = drift
    change = describe_drift(local_tag, remote_tag, kind)
    if tag is None:
        say_info("Update available: {}".format(change))
    else:
        say_info("Switching {}: {} (requested {})".format(repo, change, tag))
    install_release(repo, pinned_selector(current), release, flags)
    cleanup_repo(repo, 1)


def cmd_update(repo_input: Optional[str], target: Optional[str], flags: Flags) -> None:
    if repo_input is not None:
        repo = normalize_repo(repo_input)
        current = get_repo(repo)
        if current is None:
            raise CrxError("{} not installed. Run: crx install {}".format(repo, repo))
        update_with_request(repo, current, normalize_request(target), flags)
        return

    registry = read_registry()
    repos = all_repos(registry)
    if not repos:
        say_warn("No installed extensions")
        return
    say_info("Updating {} extension(s)...\n".format(len(repos)))
    checks = parallel_check(registry, repos, lambda repo, current: get_latest_release(repo))
    for repo, release, error in checks:
        print("==> {}".format(repo))
        if error is None:
            try:
                update_with_request(repo, registry["repos"][repo], None, flags, release)
            except (CrxError, OSError) as err:
                error = err
        if error is not None:
            say_error("error: {}".format(error))
        print()


def _outdate_status(repo: str, current: dict) -> Tuple[str, Optional[Tuple[str, str]]]:
    local_tag = current.get("active_version")
    if not local_tag:
        raise CrxError("No active version found")
    release = get_latest_release(repo)
    return local_tag, compare_release(local_tag, current.get("asset_sha256"), current.get("asset_name"), release)


def cmd_outdate(repo_input: Optional[str]) -> None:
    if repo_input is not None:
        repo = normalize_repo(repo_input)
        current = get_repo(repo)
        if current is None:
            raise CrxError("{} not installed. Run: crx install {}".format(repo, repo))
        say_info("Checking for updates: {}...".format(repo))
        local_tag, drift = _outdate_status(repo, current)
        if drift is None:
            say_ok("✓ {} is up to date ({})".format(repo, local_tag))
        else:
            say_warn("Update available: {} {}".format(repo, describe_drift(local_tag, *drift)))
        mark_checked(repo)
        return

    registry = read_registry()
    repos = all_repos(registry)
    if not repos:
        say_warn("No installed extensions")
        return
    say_info("Checking {} extension(s) for updates...\n".format(len(repos)))
    outdated = []
    for repo, status, error in parallel_check(registry, repos, _outdate_status):
        if error is not None:
            say_error("error: {}".format(error))
            continue
        try:
            mark_checked(repo)
        except (CrxError, OSError) as err:
            say_error("error: {}".format(err))
        local_tag, drift = status
        if drift is not None:
            outdated.append("{} {}".format(repo, describe_drift(local_tag, *drift)))
    if not outdated:
        say_ok("✓ All installed extensions are up to date")
    for line in outdated:
        say_warn(line)


# --------------------------------------------------------------------------
# cleanup / info / list / uninstall
# --------------------------------------------------------------------------

def _version_mtime(repo: str, version: str) -> float:
    try:
        return repo_path(repo, version).stat().st_mtime
    except (OSError, CrxError):
        return 0.0


def cleanup_repo(repo: str, keep: int) -> None:
    info = get_repo(repo)
    active = info.get("active_version") if info else None
    inactive = [v for v in get_local_versions(repo) if v != active]
    keep_inactive = max(keep - 1, 0)  # one slot is reserved for the active version
    if len(inactive) <= keep_inactive:
        return

    print(dim("  Active: {} | Keeping latest {}".format(active or "none", keep)))
    ordered = sorted(inactive, key=lambda v: (_version_mtime(repo, v), v), reverse=True)
    for version in ordered[keep_inactive:]:
        remove_path(repo_path(repo, version))
        print("  🗑  {} deleted".format(version))


def cmd_cleanup(repo_input: Optional[str], keep: int) -> None:
    if repo_input is not None:
        repo = normalize_repo(repo_input)
        print("==> {}".format(repo))
        cleanup_repo(repo, keep)
        say_ok("✓ Cleanup complete")
        return

    registry = read_registry()
    repos = all_repos(registry)
    if not repos:
        say_warn("No installed extensions")
        return
    cleaned = False
    for repo in repos:
        versions = get_local_versions(repo)
        active = registry["repos"][repo].get("active_version")
        if len(versions) <= keep or not any(v != active for v in versions):
            continue
        cleaned = True
        print("==> {}".format(repo))
        cleanup_repo(repo, keep)
    if cleaned:
        say_ok("\n✓ Cleanup complete")
    else:
        say_ok("✓ Nothing to cleanup — all extensions are clean")


def _dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                with contextlib.suppress(OSError):
                    total += os.path.getsize(full)
    return total


def format_size(size: int) -> str:
    if size >= 1024 * 1024:
        return "{:.1f} MB".format(size / (1024 * 1024))
    if size >= 1024:
        return "{:.1f} KB".format(size / 1024)
    return "{} B".format(size)


def _format_checked(value: str) -> str:
    match = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", value)
    return "{} {} UTC".format(*match.groups()) if match else value


def cmd_info(repo_input: str) -> None:
    repo = normalize_repo(repo_input)
    info = get_repo(repo)
    if info is None:
        raise CrxError("{} is not installed. Run: crx install {}".format(repo, repo))

    print("{} {}".format(bold(repo), dim(info.get("active_version") or "unknown")))
    for label, key in (("Asset pattern", "asset_pattern"), ("Asset", "asset_name"),
                       ("SHA256", "asset_sha256"), ("Extension ID", "ext_id")):
        if info.get(key):
            print("  {:<14} {}".format(label + ":", info[key]))
    stable = current_path(repo)
    status = _paint("✓", "32") if (stable / "manifest.json").exists() else _paint("✗ broken", "31")
    print("  {:<14} {} [{}]".format("Load path:", stable, status))
    if info.get("last_checked"):
        print("  {:<14} {}".format("Last checked:", _format_checked(info["last_checked"])))
    versions = get_local_versions(repo)
    if versions:
        print("  {:<14} {} version(s): {}".format("Cached:", len(versions), ", ".join(versions)))
    base = repo_path(repo)
    if base.exists():
        print("  {:<14} {}".format("Disk usage:", format_size(_dir_size(base))))


def cmd_list() -> None:
    registry = read_registry()
    repos = all_repos(registry)
    if not repos:
        say_info("No installed extensions")
        return
    for repo in repos:
        version = registry["repos"][repo].get("active_version") or "unknown"
        print("{} {}".format(repo, dim(version)))
        print("  {}".format(_paint(str(current_path(repo)), "36")))


def cmd_uninstall(repo_input: str) -> None:
    repo = normalize_repo(repo_input)
    target = repo_path(repo)
    if not os.path.lexists(target) and get_repo(repo) is None:
        raise CrxError("{} is not installed".format(repo))
    remove_extension_dir(target, extensions_dir())
    remove_repo(repo)
    say_ok("✓ {} removed".format(repo))
    say_info("  If your browser still has this extension loaded, remove it from the browser extensions page.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def should_infer_install(arg: str) -> bool:
    return not arg.startswith("-") and arg not in COMMAND_NAMES and is_probably_repo_input(arg)


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return number


def build_parser() -> Tuple[argparse.ArgumentParser, Dict[str, argparse.ArgumentParser]]:
    # Global flags work before or after the subcommand. SUPPRESS keeps a
    # subparser from resetting a flag that was given before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-y", "--yes", action="store_true", default=argparse.SUPPRESS,
                        help="Auto-select the first matching asset instead of prompting")
    common.add_argument("--allow-missing-digest", action="store_true", default=argparse.SUPPRESS,
                        help="Install a release asset that has no sha256 digest")
    common.add_argument("--force", action="store_true", default=argparse.SUPPRESS,
                        help="Replace an installed extension when its ID changes")

    parser = argparse.ArgumentParser(
        prog="crx",
        parents=[common],
        description="Download and version browser extensions from GitHub Releases",
        epilog="Shorthand: 'crx owner/repo' is 'crx install owner/repo'.",
    )
    parser.add_argument("-V", "--version", action="version", version="crx {}".format(VERSION))
    sub = parser.add_subparsers(metavar="<command>")
    parsers: Dict[str, argparse.ArgumentParser] = {}

    def add(name: str, help_text: str, aliases=()) -> argparse.ArgumentParser:
        p = sub.add_parser(name, parents=[common], help=help_text, description=help_text, aliases=list(aliases))
        for key in (name,) + tuple(aliases):
            parsers[key] = p
        return p

    p = add("install", "Install the latest release")
    p.add_argument("repo", help="GitHub repo or URL")
    p.add_argument("pattern", nargs="?", help="Asset name or glob (e.g. '*chrome*.zip')")
    p.add_argument("-t", "--tag", metavar="TAG", help="Install a specific release tag (e.g. 1.5.6, v1.5.6)")
    p.set_defaults(run=lambda a, f: cmd_install(a.repo, a.pattern, a.tag, f))

    p = add("update", "Update installed extensions", aliases=("upgrade",))
    p.add_argument("repo", nargs="?", help="GitHub repo or URL (omit to update all)")
    p.add_argument("target", nargs="?", metavar="TARGET", help="Release selector: latest or a tag like 1.5.6")
    p.set_defaults(run=_run_update)

    p = add("outdate", "Check which installed extensions are outdated", aliases=("outdated",))
    p.add_argument("repo", nargs="?", help="GitHub repo or URL")
    p.set_defaults(run=lambda a, f: cmd_outdate(a.repo))

    p = add("uninstall", "Uninstall and remove the extension", aliases=("remove",))
    p.add_argument("repo", help="GitHub repo or URL")
    p.set_defaults(run=lambda a, f: cmd_uninstall(a.repo))

    p = add("cleanup", "Remove old versions of installed extensions")
    p.add_argument("repo", nargs="?", help="GitHub repo or URL (omit to cleanup all)")
    p.add_argument("-n", "--keep", type=_non_negative_int, default=1,
                   help="Number of versions to keep (default: 1, active version only)")
    p.set_defaults(run=lambda a, f: cmd_cleanup(a.repo, a.keep))

    p = add("info", "Show details of an installed extension")
    p.add_argument("repo", help="GitHub repo or URL")
    p.set_defaults(run=lambda a, f: cmd_info(a.repo))

    p = add("list", "List installed extensions")
    p.set_defaults(run=lambda a, f: cmd_list())

    p = add("help", "Show help for a command")
    p.add_argument("topic", nargs="?", metavar="COMMAND")
    p.set_defaults(run=None)
    return parser, parsers


def _run_update(args, flags: Flags) -> None:
    if args.repo is None and args.target is not None:
        raise CrxError("A repo is required when selecting a specific release target")
    cmd_update(args.repo, args.target, flags)


def main(argv: Optional[List[str]] = None) -> int:
    _setup_console()
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and should_infer_install(args_list[0]):
        args_list.insert(0, "install")

    parser, parsers = build_parser()
    if not args_list:
        parser.print_help()
        return 2
    args = parser.parse_args(args_list)
    run = getattr(args, "run", None)
    if run is None:
        topic = getattr(args, "topic", None)
        if topic and topic not in parsers:
            parser.error("unknown command '{}'".format(topic))
        (parsers[topic] if topic else parser).print_help()
        return 0 if hasattr(args, "topic") else 2

    flags = Flags(
        yes=getattr(args, "yes", False),
        allow_missing_digest=getattr(args, "allow_missing_digest", False),
        force=getattr(args, "force", False),
    )
    try:
        run(args, flags)
    except (CrxError, OSError) as err:
        print("Error: {}".format(err), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
