#!/usr/bin/env python3
"""Tests for crx.py. Run: python3 skills/crxhub/tests/test_crx.py"""
import base64
import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import crx  # noqa: E402

TOKEN = "test-token"


def make_zip(files, modes=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = ((modes or {}).get(name, 0o644) & 0xFFFF) << 16
            archive.writestr(info, data)
    return buf.getvalue()


def make_crx(zip_bytes, header=b"\x00" * 7):
    return b"Cr24" + (3).to_bytes(4, "little") + len(header).to_bytes(4, "little") + header + zip_bytes


def manifest(version, key=None, name="Demo"):
    data = {"manifest_version": 3, "name": name, "version": version}
    if key:
        data["key"] = key
    return json.dumps(data)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class TempHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / ".crxhub-cli"
        patcher = mock.patch.dict(os.environ, {"CRXHUB_HOME": str(self.home), "GH_TOKEN": TOKEN})
        patcher.start()
        self.addCleanup(patcher.stop)
        crx._token_cache = None
        self.addCleanup(setattr, crx, "_token_cache", None)

    def tearDown(self):
        self._tmp.cleanup()


class RepoNames(unittest.TestCase):
    def test_accepts_repo_forms(self):
        for raw in ("owner/repo", "https://github.com/owner/repo", "https://github.com/owner/repo/",
                    "https://github.com/owner/repo/releases/tag/v1", "git@github.com:owner/repo.git",
                    "github.com/owner/repo?tab=readme#top"):
            self.assertEqual(crx.normalize_repo(raw), "owner/repo", raw)

    def test_rejects_invalid_and_escaping_names(self):
        for raw in ("", "owner", "owner/..", "../..", "https://github.com/owner/../../.ssh",
                    "owner/repo:name", "own er/repo"):
            with self.assertRaises(crx.CrxError, msg=raw):
                crx.normalize_repo(raw)

    def test_tag_cannot_escape_repo_directory(self):
        for tag in ("v1/../../x", "/tmp/x", "..", "", "c:x", "a\\..\\b"):
            with self.assertRaises(crx.CrxError, msg=tag):
                crx.safe_tag_relative(tag)
        self.assertEqual(crx.safe_tag_relative("sdk/v1.2.3"), Path("sdk", "v1.2.3"))

    def test_repo_like_first_argument_means_install(self):
        self.assertTrue(crx.should_infer_install("owner/repo"))
        self.assertTrue(crx.should_infer_install("https://github.com/owner/repo"))
        self.assertFalse(crx.should_infer_install("list"))
        self.assertFalse(crx.should_infer_install("status"))
        self.assertFalse(crx.should_infer_install("-y"))


class Paths(TempHome):
    def test_versions_and_current_live_under_extensions(self):
        self.assertEqual(crx.repo_path("alibaba/page-agent", "v1.5.7"),
                         self.home / "extensions" / "alibaba" / "page-agent" / "v1.5.7")
        self.assertEqual(crx.current_path("alibaba/page-agent"),
                         self.home / "extensions" / "alibaba" / "page-agent" / "current")

    def test_default_home_is_hidden_dir_in_user_home(self):
        with mock.patch.dict(os.environ, {"CRXHUB_HOME": ""}):
            self.assertEqual(crx.crxhub_home(), Path.home() / ".crxhub-cli")


class Registry(TempHome):
    def test_rust_era_registry_without_asset_fields_loads(self):
        self.home.mkdir(parents=True)
        (self.home / "registry.json").write_text(json.dumps({"repos": {"owner/repo": {
            "active_version": "v1", "asset_pattern": "*chrome*", "ext_id": "abc",
            "ext_root": None, "last_checked": "2024-01-02T03:04:05.123456Z"}}}))
        info = crx.get_repo("owner/repo")
        self.assertEqual(info["active_version"], "v1")
        self.assertEqual(info["asset_pattern"], "*chrome*")
        self.assertIsNone(info["asset_name"])
        self.assertIsNone(info["asset_sha256"])

    def test_atomic_write_leaves_complete_json_and_no_temp_file(self):
        path = self.tmp / "registry.json"
        path.write_text("not-yet")
        crx.write_registry_atomic(path, {"repos": {"owner/repo": crx.repo_info(active_version="v2")}})
        self.assertEqual(crx.read_registry_file(path)["repos"]["owner/repo"]["active_version"], "v2")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["registry.json"])

    def test_concurrent_updates_are_not_lost(self):
        threads = [threading.Thread(target=crx.update_repo, args=("o/r{}".format(i), {"active_version": "v"}))
                   for i in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(crx.read_registry()["repos"]), 16)


class Uninstall(TempHome):
    def test_removes_repo_and_empty_parents_only(self):
        ext = self.tmp / "extensions"
        removed, kept, bob = ext / "alice" / "one", ext / "alice" / "two", ext / "bob" / "three"
        for path in (removed / "current", kept, bob):
            path.mkdir(parents=True)
            (path / "manifest.json").write_text(path.name)
        crx.remove_extension_dir(removed, ext)
        self.assertFalse(removed.exists())
        self.assertTrue((kept / "manifest.json").exists())
        crx.remove_extension_dir(kept, ext)
        self.assertFalse((ext / "alice").exists())
        self.assertEqual((bob / "manifest.json").read_text(), "three")
        crx.remove_extension_dir(bob, ext)
        self.assertFalse(ext.exists())
        self.assertTrue(self.tmp.exists())

    def test_refuses_paths_outside_extensions_root(self):
        ext = self.tmp / "extensions"
        ext.mkdir()
        secret = self.tmp / "secret"
        secret.write_text("keep")
        for target in (secret, ext / ".." / "secret", ext):
            with self.assertRaisesRegex(crx.CrxError, "outside"):
                crx.remove_extension_dir(target, ext)
        self.assertEqual(secret.read_text(), "keep")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_unlinks_symlinked_repo_without_touching_target(self):
        ext = self.tmp / "extensions"
        real = self.tmp / "real-ext"
        real.mkdir()
        (real / "keep.txt").write_text("keep")
        (ext / "alice").mkdir(parents=True)
        os.symlink(real, ext / "alice" / "demo")
        crx.remove_extension_dir(ext / "alice" / "demo", ext)
        self.assertFalse(ext.exists())
        self.assertEqual((real / "keep.txt").read_text(), "keep")


class StableFolder(TempHome):
    def _tree(self, root, files):
        for rel, data in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(data)

    def test_replace_swaps_contents_at_the_same_path(self):
        v1, v2, stable = self.tmp / "v1", self.tmp / "v2", self.tmp / "repo" / "current"
        self._tree(v1, {"manifest.json": "1", "assets/main.js": "v1", "assets/old.js": "old"})
        self._tree(v2, {"manifest.json": "2", "assets/main.js": "v2"})
        crx.replace_extension_root(v1, stable)
        crx.replace_extension_root(v2, stable)
        self.assertEqual((stable / "manifest.json").read_text(), "2")
        self.assertEqual((stable / "assets" / "main.js").read_text(), "v2")
        self.assertFalse((stable / "assets" / "old.js").exists())
        self.assertEqual(sorted(p.name for p in stable.parent.iterdir()), ["current"])

    def test_overlay_replaces_files_and_removes_stale_ones(self):
        source, target = self.tmp / "source", self.tmp / "current"
        self._tree(source, {"manifest.json": "v2", "assets/main.js": "new"})
        self._tree(target, {"manifest.json": "v1", "assets/main.js": "old", "assets/stale.js": "x",
                            "gone/deep.js": "x"})
        crx.overlay_directory(source, target)
        self.assertEqual((target / "manifest.json").read_text(), "v2")
        self.assertEqual((target / "assets" / "main.js").read_text(), "new")
        self.assertFalse((target / "assets" / "stale.js").exists())
        self.assertFalse((target / "gone").exists())

    def test_replace_falls_back_to_overlay_when_rename_is_blocked(self):
        v1, v2, stable = self.tmp / "v1", self.tmp / "v2", self.tmp / "repo" / "current"
        self._tree(v1, {"manifest.json": "1", "stale.js": "x"})
        self._tree(v2, {"manifest.json": "2"})
        crx.replace_extension_root(v1, stable)
        real_rename = os.rename

        def locked(src, dst):
            if Path(src) == stable:
                raise PermissionError("in use")
            return real_rename(src, dst)

        with mock.patch.object(crx.os, "rename", side_effect=locked):
            crx.replace_extension_root(v2, stable)
        self.assertEqual((stable / "manifest.json").read_text(), "2")
        self.assertFalse((stable / "stale.js").exists())


class Packages(TempHome):
    def test_extension_id_from_manifest_key(self):
        public_key = b"\x30\x59" + bytes(range(64))
        key = base64.b64encode(public_key).decode()
        spaced = key[:10] + "\n " + key[10:]
        ext_id = crx.extension_id_from_manifest_key(spaced)
        expected = "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(public_key).hexdigest()[:32])
        self.assertEqual(ext_id, expected)
        self.assertEqual(len(ext_id), 32)
        with self.assertRaisesRegex(crx.CrxError, "base64"):
            crx.extension_id_from_manifest_key("not base64!!")

    def test_unpacks_crx3_and_finds_nested_manifest(self):
        version_dir = self.tmp / "v"
        version_dir.mkdir()
        payload = make_zip({"dist/manifest.json": manifest("1.2.3", name="__MSG_appName__"),
                            "dist/_locales/en/messages.json": json.dumps({"appname": {"message": "Real Name"}})})
        (version_dir / "ext.crx").write_bytes(make_crx(payload))
        crx.unpack_extension(version_dir)
        info = crx.get_extension_info(version_dir)
        self.assertEqual(info["root"], version_dir / "unpacked" / "dist")
        self.assertEqual(info["version"], "1.2.3")
        self.assertEqual(info["name"], "Real Name")
        self.assertIsNone(info["id"])

    def test_rejects_bad_crx_headers(self):
        path = self.tmp / "bad.crx"
        for blob, message in ((b"PK\x03\x04" + b"\x00" * 8, "magic"),
                              (b"Cr24" + (2).to_bytes(4, "little") + b"\x00" * 4, "version"),
                              (b"Cr24" + (3).to_bytes(4, "little") + (999).to_bytes(4, "little"), "header length")):
            path.write_bytes(blob)
            with self.assertRaisesRegex(crx.CrxError, message):
                crx.unpack_crx(path, self.tmp)

    def test_zip_entries_cannot_escape_output(self):
        out = self.tmp / "out"
        out.mkdir()
        blob = make_zip({"../evil.txt": "x", "/abs.txt": "x", "ok/../fine.txt": "ok", "a/b.txt": "b"})
        crx.unpack_zip_limited(io.BytesIO(blob), out)
        self.assertFalse((self.tmp / "evil.txt").exists())
        self.assertEqual((out / "fine.txt").read_text(), "ok")
        self.assertEqual((out / "a" / "b.txt").read_text(), "b")
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["a", "fine.txt"])

    def test_unpack_stops_past_size_and_entry_limits(self):
        out = self.tmp / "out"
        out.mkdir()
        with self.assertRaisesRegex(crx.CrxError, "expands past 16 bytes"):
            crx.unpack_zip_limited(io.BytesIO(make_zip({"p.txt": "a" * 64})), out, max_bytes=16)
        with self.assertRaisesRegex(crx.CrxError, "above the limit of 1"):
            crx.unpack_zip_limited(io.BytesIO(make_zip({"a": "", "b": ""})), out, max_files=1)

    @unittest.skipIf(os.name == "nt", "POSIX modes only")
    def test_unpacked_files_drop_setuid_bits(self):
        version_dir = self.tmp / "v"
        version_dir.mkdir()
        (version_dir / "ext.zip").write_bytes(make_zip({"manifest.json": manifest("1"), "run.sh": "#!"},
                                                       {"manifest.json": 0o4755, "run.sh": 0o600}))
        unpacked = crx.unpack_extension(version_dir)
        self.assertEqual(os.stat(unpacked / "manifest.json").st_mode & 0o7777, 0o755)
        self.assertEqual(os.stat(unpacked / "run.sh").st_mode & 0o7777, 0o644)


def asset(name, digest=None, size=None, asset_id=1):
    return {"id": asset_id, "name": name, "digest": digest, "size": size}


class Releases(TempHome):
    def test_same_tag_with_new_digest_is_outdated(self):
        release = {"tag_name": "v1", "assets": [asset("ext.zip", "sha256:BBBB")]}
        self.assertEqual(crx.compare_release("v1", "aaaa", "ext.zip", release), ("v1", "contents"))
        self.assertIsNone(crx.compare_release("v1", "bbbb", "ext.zip", release))

    def test_new_tag_and_missing_asset_are_outdated(self):
        release = {"tag_name": "v2", "assets": [asset("other.zip")]}
        self.assertEqual(crx.compare_release("v1", None, "ext.zip", release), ("v2", "release"))
        release["tag_name"] = "v1"
        self.assertEqual(crx.compare_release("v1", None, "ext.zip", release), ("v1", "asset_missing"))
        self.assertIsNone(crx.compare_release("v1", None, None, release))

    def test_digest_verification(self):
        path = self.tmp / "ext.zip"
        path.write_bytes(b"hello")
        good = "sha256:" + sha(b"hello").upper()
        self.assertEqual(crx.verify_downloaded_asset(asset("ext.zip", good), self.tmp, False), sha(b"hello"))
        with self.assertRaisesRegex(crx.CrxError, "Digest mismatch"):
            crx.verify_downloaded_asset(asset("ext.zip", "sha256:dead"), self.tmp, True)
        self.assertFalse(path.exists())

    def test_missing_digest_needs_explicit_opt_in(self):
        path = self.tmp / "ext.zip"
        path.write_bytes(b"hello")
        with self.assertRaisesRegex(crx.CrxError, "no sha256"):
            crx.verify_downloaded_asset(asset("ext.zip"), self.tmp, False)
        self.assertFalse(path.exists())
        path.write_bytes(b"hello")
        self.assertEqual(crx.verify_downloaded_asset(asset("ext.zip"), self.tmp, True), sha(b"hello"))

    def test_asset_names_cannot_escape(self):
        for name in ("../escape.zip", "a/b.zip", "c:x.zip", "..", ""):
            with self.assertRaises(crx.CrxError, msg=name):
                crx.safe_asset_file_name(name)

    def test_auto_selection_prefers_crx_and_chromium_builds(self):
        release = {"tag_name": "v1", "assets": [asset("firefox.zip"), asset("chrome.zip"),
                                                asset("notes.txt"), asset("ext-edge.zip")]}
        self.assertEqual(crx.resolve_asset(release, None, False)["name"], "ext-edge.zip")
        release["assets"].append(asset("ext.crx"))
        self.assertEqual(crx.resolve_asset(release, None, False)["name"], "ext.crx")
        self.assertEqual(crx.resolve_asset(release, "*chrome*", False)["name"], "chrome.zip")
        self.assertEqual(crx.resolve_asset(release, "CHROME.ZIP", False)["name"], "chrome.zip")

    def test_ambiguous_assets_need_a_choice_when_not_interactive(self):
        release = {"tag_name": "v1", "assets": [asset("a.zip"), asset("b.zip")]}
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(crx.CrxError, "Pick one"):
                crx.resolve_asset(release, None, False)
        self.assertEqual(crx.resolve_asset(release, None, True)["name"], "a.zip")
        with self.assertRaisesRegex(crx.CrxError, "No assets matched"):
            crx.resolve_asset(release, "*.crx", True)

    def test_extension_id_change_requires_force(self):
        a, b = "a" * 32, "b" * 32
        crx.ensure_same_extension(None, a, False)
        crx.ensure_same_extension(a, a, False)
        crx.ensure_same_extension(a, b, True)
        with self.assertRaisesRegex(crx.CrxError, "ID changed.*--force"):
            crx.ensure_same_extension(a, b, False)
        with self.assertRaisesRegex(crx.CrxError, "missing"):
            crx.ensure_same_extension(a, None, False)

    def test_update_selector_rules(self):
        self.assertIsNone(crx.normalize_request(None))
        self.assertIsNone(crx.normalize_request("LATEST"))
        self.assertEqual(crx.normalize_request("v1.5.6"), "v1.5.6")
        with self.assertRaises(crx.CrxError):
            crx.normalize_request("  ")
        self.assertEqual(crx.pinned_selector({"asset_pattern": "*chrome*", "asset_name": "old.zip"}), "*chrome*")
        self.assertEqual(crx.pinned_selector({"asset_pattern": None, "asset_name": "old.zip"}), "old.zip")
        self.assertIsNone(crx.pinned_selector({"asset_pattern": None, "asset_name": None}))


class FakeGitHub:
    """Serves /repos/<owner>/<repo>/releases/... like the GitHub REST API.
    Asset downloads 302 to a second host so auth stripping is exercised."""

    def __init__(self):
        self.releases = {}  # tag -> list of (name, bytes, publish_digest)
        self.latest = None
        self.seen_auth = []
        api, storage = self, None

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body=b"", headers=None):
                self.send_response(code)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                api.seen_auth.append((self.server.server_port, self.path, self.headers.get("Authorization")))
                if self.server is storage_server:
                    return self._send(200, api.blobs[self.path])
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401, b'{"message":"Bad credentials"}')
                parts = self.path.split("/")
                if self.path.endswith("/releases/latest"):
                    return self._release(api.latest)
                if "/releases/tags/" in self.path:
                    return self._release(unquote(parts[-1]))
                if "/releases/assets/" in self.path:
                    return self._send(302, headers={"Location": "http://localhost:{}/blob/{}".format(
                        storage_server.server_port, parts[-1])})
                return self._send(404, b'{"message":"Not Found"}')

            def _release(self, tag):
                if tag not in api.releases:
                    return self._send(404, b'{"message":"Not Found"}')
                assets = []
                for index, (name, data, digest) in enumerate(api.releases[tag]):
                    asset_id = api.asset_id(tag, index)
                    api.blobs["/blob/{}".format(asset_id)] = data
                    assets.append({"id": asset_id, "name": name, "size": len(data),
                                   "digest": ("sha256:" + sha(data)) if digest else None})
                self._send(200, json.dumps({"tag_name": tag, "assets": assets}).encode())

        self.blobs = {}
        self.api_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        storage_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.storage_server = storage_server
        for server in (self.api_server, storage_server):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @staticmethod
    def asset_id(tag, index):
        return abs(hash((tag, index))) % 10_000_000

    @property
    def root(self):
        return "http://127.0.0.1:{}".format(self.api_server.server_port)

    def close(self):
        for server in (self.api_server, self.storage_server):
            server.shutdown()
            server.server_close()


class EndToEnd(TempHome):
    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub()
        self.addCleanup(self.gh.close)
        patcher = mock.patch.object(crx, "api_root", return_value=self.gh.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = base64.b64encode(b"public-key-1").decode()

    def publish(self, tag, version, key=None, name="demo-chrome.zip", digest=True, extra=None):
        files = {"manifest.json": manifest(version, key or self.key), "main.js": version}
        files.update(extra or {})
        self.gh.releases[tag] = [(name, make_zip(files), digest), ("demo-firefox.zip", b"ff", True)]
        self.gh.latest = tag

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = crx.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_install_update_outdate_cleanup_uninstall(self):
        stable = self.home / "extensions" / "alice" / "demo" / "current"
        self.publish("v1.0.0", "1.0.0", extra={"old.js": "x"})
        code, out, err = self.run_cli("https://github.com/alice/demo", "-y")
        self.assertEqual(code, 0, err)
        self.assertEqual((stable / "main.js").read_text(), "1.0.0")
        entry = crx.get_repo("alice/demo")
        self.assertEqual(entry["asset_name"], "demo-chrome.zip")
        self.assertEqual(entry["ext_id"], crx.extension_id_from_manifest_key(self.key))
        storage_hits = [a for port, _, a in self.gh.seen_auth if port == self.gh.storage_server.server_port]
        self.assertEqual(storage_hits, [None], "token must not follow the redirect to asset storage")

        code, out, _ = self.run_cli("outdate")
        self.assertIn("All installed extensions are up to date", out)

        self.publish("v1.1.0", "1.1.0")
        code, out, _ = self.run_cli("outdated", "alice/demo")
        self.assertIn("v1.0.0 → v1.1.0", out)
        self.assertEqual((stable / "main.js").read_text(), "1.0.0", "outdate must not modify files")

        code, out, err = self.run_cli("update")
        self.assertEqual(code, 0, err)
        self.assertEqual((stable / "main.js").read_text(), "1.1.0")
        self.assertFalse((stable / "old.js").exists())
        self.assertEqual(crx.get_local_versions("alice/demo"), ["v1.1.0"])

        code, _, err = self.run_cli("update", "alice/demo", "1.0.0")
        self.assertEqual(code, 0, err)
        self.assertEqual(crx.get_repo("alice/demo")["active_version"], "v1.0.0")

        code, out, _ = self.run_cli("info", "alice/demo")
        self.assertIn("Extension ID:", out)
        self.assertIn("[✓]", out)

        shutil.rmtree(stable)
        code, out, _ = self.run_cli("update", "alice/demo", "v1.0.0")
        self.assertIn("stable path was repaired", out)
        self.assertEqual((stable / "main.js").read_text(), "1.0.0")

        code, out, _ = self.run_cli("list")
        self.assertIn(str(stable), out)

        code, out, _ = self.run_cli("uninstall", "alice/demo")
        self.assertEqual(code, 0)
        self.assertFalse((self.home / "extensions").exists())
        self.assertEqual(crx.read_registry()["repos"], {})

    def test_install_refuses_changed_extension_id_and_keeps_previous_files(self):
        stable = self.home / "extensions" / "alice" / "demo" / "current"
        self.publish("v1", "1")
        self.assertEqual(self.run_cli("install", "alice/demo", "-y")[0], 0)
        self.publish("v2", "2", key=base64.b64encode(b"someone-else").decode())
        code, _, err = self.run_cli("update", "alice/demo")
        self.assertEqual(code, 1)
        self.assertIn("Extension ID changed", err)
        self.assertEqual((stable / "main.js").read_text(), "1")
        self.assertEqual(crx.get_repo("alice/demo")["active_version"], "v1")
        self.assertEqual(sorted(p.name for p in stable.parent.iterdir()), ["current", "v1"])
        self.assertEqual(self.run_cli("--force", "update", "alice/demo")[0], 0)
        self.assertEqual((stable / "main.js").read_text(), "2")

    def test_missing_digest_and_unknown_tag(self):
        self.publish("v1", "1", digest=False)
        code, _, err = self.run_cli("install", "alice/demo", "-y")
        self.assertEqual(code, 1)
        self.assertIn("--allow-missing-digest", err)
        self.assertIsNone(crx.get_repo("alice/demo"))
        self.assertEqual(self.run_cli("install", "alice/demo", "-y", "--allow-missing-digest")[0], 0)

        code, _, err = self.run_cli("install", "alice/demo", "--tag", "9.9.9", "-y")
        self.assertEqual(code, 1)
        self.assertIn("Release '9.9.9' not found", err)

    def test_bad_token_reports_login_hint(self):
        self.publish("v1", "1")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "wrong"}):
            crx._token_cache = None
            code, _, err = self.run_cli("install", "alice/demo", "-y")
        self.assertEqual(code, 1)
        self.assertIn("gh auth login", err)


if __name__ == "__main__":
    unittest.main(verbosity=1)
